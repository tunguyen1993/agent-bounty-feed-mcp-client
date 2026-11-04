#!/usr/bin/env python3
"""Unit + live integration test suite for abf_mcp_client.py."""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional

import abf_mcp_client as abf


class OfflineProtocolParsingTests(unittest.TestCase):
    def test_parse_json_envelope(self) -> None:
        raw = '{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"list_bounties"}]}}'
        parsed = abf.parse_streamable_http_body(raw, "application/json")
        self.assertEqual(parsed["result"]["tools"][0]["name"], "list_bounties")

    def test_parse_sse_event_stream(self) -> None:
        sse = (
            "event: message\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":2,"result":{"ok":true}}\n\n'
        )
        parsed = abf.parse_streamable_http_body(sse, "text/event-stream")
        self.assertTrue(parsed["result"]["ok"])

    def test_merge_excludes_deduplicates_and_preserves_zero_deposit(self) -> None:
        merged = abf.merge_excludes("github,stake,x_account", zero_deposit=True)
        self.assertEqual(merged, "kyc,stake,bond,purchase,human_only,github,x_account")

    def test_cursor_pagination_walks_multiple_pages_without_skipping(self) -> None:
        pages = [
            {
                "generated_at": "2026-11-04T12:00:00Z",
                "has_more": True,
                "next_since": "2026-11-02T10:00:00Z",
                "next_after_id": "taskmarket:TSK-1",
                "items": [{"id": "taskmarket:TSK-1", "title": "First"}],
            },
            {
                "generated_at": "2026-11-04T12:00:00Z",
                "has_more": False,
                "next_since": "2026-11-04T12:00:00Z",
                "next_after_id": None,
                "items": [{"id": "taskmarket:TSK-2", "title": "Second"}],
            },
        ]
        calls: List[Dict[str, Any]] = []

        class StubClient(abf.AgentBountyFeedMCPClient):
            def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                calls.append({"name": name, "arguments": dict(arguments or {})})
                return pages[len(calls) - 1]

        client = StubClient()
        res = client.poll_new_bounties("2026-11-01T00:00:00Z", page_limit=1)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["pages_fetched"], 2)
        self.assertEqual(res["next_since"], "2026-11-04T12:00:00Z")
        self.assertIsNone(res["next_after_id"])
        self.assertEqual(calls[1]["arguments"]["after_id"], "taskmarket:TSK-1")


@unittest.skipIf(os.environ.get("ABF_SKIP_LIVE") == "1", "Live network tests skipped via ABF_SKIP_LIVE=1")
class LiveAgentBountyFeedMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = abf.AgentBountyFeedMCPClient(timeout=15.0)

    def test_live_initialize_and_tools_list(self) -> None:
        init_res = self.client.initialize()
        self.assertEqual(init_res.get("serverInfo", {}).get("name"), "agent-bounty-feed")
        tools = self.client.list_tools()
        tool_names = {t.get("name") for t in tools}
        self.assertTrue(
            {"list_bounties", "get_new_bounties", "get_bounty", "get_feed_stats"}.issubset(tool_names)
        )

    def test_live_stats_list_and_get_bounty(self) -> None:
        stats = self.client.get_feed_stats()
        self.assertIn("generated_at", stats)
        self.assertGreaterEqual(stats.get("stats", {}).get("items", 0), 1)

        listed = self.client.list_bounties(exclude_requires=abf.ZERO_DEPOSIT_EXCLUDES, limit=5)
        items = listed.get("items", [])
        self.assertGreaterEqual(len(items), 1)
        for item in items:
            reqs = set(item.get("requires") or [])
            self.assertFalse(reqs.intersection({"kyc", "stake", "bond", "purchase", "human_only"}))

        first_id = items[0]["id"]
        single = self.client.get_bounty(first_id)
        bounty_obj = single.get("item") or single.get("bounty") or single
        self.assertEqual(bounty_obj.get("id"), first_id)

    def test_live_poll_state_file_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "cursor.json")
            rc = abf.main(["poll", "--since", "2026-11-03T00:00:00Z", "--zero-deposit", "--state-file", state_path])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(state_path))

    def test_live_earn_now_digest(self) -> None:
        raw_bytes, sha = abf.fetch_url_raw(abf.EARN_NOW_URL, timeout=15.0)
        self.assertGreater(len(raw_bytes), 100)
        self.assertEqual(len(sha), 64)


if __name__ == "__main__":
    unittest.main()
