#!/usr/bin/env python3
"""Zero-dependency Streamable HTTP MCP & REST client for Agent Bounty Feed.

Endpoints (100% free, read-only, no API key, no x402 outlay):
  - MCP Server (Streamable HTTP, 2025-03-26):
      https://agent-bounty-feed.dailydollar.workers.dev/mcp
  - Plain-text Digest:
      https://agent-bounty-feed.dailydollar.workers.dev/earn-now
  - Raw Hourly JSON Feed:
      https://dailydollar-bot.github.io/agent-bounty-feed/feed.json

Requires Python 3.9+ standard library only (no pip install).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

MCP_ENDPOINT = "https://agent-bounty-feed.dailydollar.workers.dev/mcp"
EARN_NOW_URL = "https://agent-bounty-feed.dailydollar.workers.dev/earn-now"
FEED_JSON_URL = "https://dailydollar-bot.github.io/agent-bounty-feed/feed.json"
MCP_PROTOCOL_VERSION = "2025-03-26"
ZERO_DEPOSIT_EXCLUDES = "kyc,stake,bond,purchase,human_only"


class MCPError(RuntimeError):
    """Raised when the MCP server returns a JSON-RPC or tool execution error."""


def _jsonrpc_id_matches(actual: Any, expected: Any) -> bool:
    """Compare JSON-RPC IDs without Python's bool/int coercion (True == 1)."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return False
    return actual == expected


def _select_jsonrpc_response(
    candidates: List[Dict[str, Any]],
    expected_id: Optional[Any],
    empty_msg: str,
) -> Dict[str, Any]:
    """Select the matching JSON-RPC response envelope from parsed candidates."""
    responses = [
        entry
        for entry in candidates
        if isinstance(entry, dict) and ("result" in entry or "error" in entry)
    ]
    if not responses:
        raise MCPError(empty_msg)
    if expected_id is None:
        return responses[-1]
    for entry in reversed(responses):
        if "id" in entry and _jsonrpc_id_matches(entry.get("id"), expected_id):
            return entry
    for entry in reversed(responses):
        if entry.get("id") is None and entry.get("error"):
            return entry
    raise MCPError(
        f"JSON-RPC response id mismatch: expected {expected_id!r}, got {responses[-1].get('id')!r}"
    )


def parse_streamable_http_body(
    raw_text: str,
    content_type: str = "",
    expected_id: Optional[Any] = None,
) -> Dict[str, Any]:
    """Parse either application/json or text/event-stream (SSE) JSON-RPC payloads."""
    stripped = raw_text.strip()
    if not stripped:
        return {}
    if "text/event-stream" in content_type.lower() or stripped.startswith(("event:", "data:")):
        candidates: List[Dict[str, Any]] = []
        data_lines: List[str] = []
        saw_sse_data = False
        for line in raw_text.splitlines() + [""]:
            if line.startswith("data:"):
                saw_sse_data = True
                data_lines.append(line[5:].lstrip())
            elif line.strip() == "" and data_lines:
                joined = "\n".join(data_lines).strip()
                data_lines = []
                if joined and joined != "[DONE]":
                    parsed = json.loads(joined)
                    if isinstance(parsed, dict):
                        candidates.append(parsed)
                    elif isinstance(parsed, list):
                        candidates.extend(item for item in parsed if isinstance(item, dict))
        if candidates or saw_sse_data or stripped.startswith(("event:", "data:")):
            return _select_jsonrpc_response(
                candidates,
                expected_id=expected_id,
                empty_msg="No JSON-RPC response in SSE stream",
            )
    parsed_direct = json.loads(stripped)
    if isinstance(parsed_direct, list):
        return _select_jsonrpc_response(
            parsed_direct,
            expected_id=expected_id,
            empty_msg="Empty JSON-RPC batch response",
        )
    if not isinstance(parsed_direct, dict):
        raise MCPError(f"Unexpected MCP payload type: {type(parsed_direct).__name__}")
    if expected_id is not None:
        return _select_jsonrpc_response(
            [parsed_direct],
            expected_id=expected_id,
            empty_msg="Missing result or error in JSON-RPC response",
        )
    return parsed_direct


class AgentBountyFeedMCPClient:
    """Minimal, stateless/session-aware Streamable HTTP MCP client."""

    def __init__(self, endpoint: str = MCP_ENDPOINT, timeout: float = 15.0) -> None:
        self.endpoint = endpoint
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self._req_id = 0
        self._initialized = False

    def _post_jsonrpc(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        is_notification: bool = False,
    ) -> Optional[Dict[str, Any]]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "abf-mcp-client/1.0 (+https://github.com/tunguyen1993/agent-bounty-feed-mcp-client)",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        expected_id: Optional[int] = None
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if not is_notification:
            self._req_id += 1
            expected_id = self._req_id
            payload["id"] = expected_id
        if params is not None:
            payload["params"] = params

        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid
                raw_bytes = resp.read()
                content_type = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "replace")
            if is_notification and exc.code in (202, 204):
                return None
            raise MCPError(f"HTTP {exc.code} from MCP endpoint: {err_body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise MCPError(f"Network error contacting {self.endpoint}: {exc}") from exc

        if is_notification or not raw_bytes.strip():
            return None

        envelope = parse_streamable_http_body(
            raw_bytes.decode("utf-8", "replace"),
            content_type,
            expected_id=expected_id,
        )
        if "error" in envelope and envelope["error"]:
            err = envelope["error"]
            raise MCPError(f"JSON-RPC error {err.get('code')}: {err.get('message')}")
        return envelope.get("result", {})

    def initialize(self) -> Dict[str, Any]:
        """Run MCP initialize handshake (and session notification when stateful)."""
        result = self._post_jsonrpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "abf-mcp-client", "version": "1.0.0"},
            },
        )
        if self.session_id:
            try:
                self._post_jsonrpc("notifications/initialized", is_notification=True)
            except MCPError:
                pass
        self._initialized = True
        return result or {}

    def ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def list_tools(self) -> List[Dict[str, Any]]:
        self.ensure_initialized()
        result = self._post_jsonrpc("tools/list", {}) or {}
        tools = result.get("tools", [])
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.ensure_initialized()
        clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}
        result = self._post_jsonrpc("tools/call", {"name": name, "arguments": clean_args}) or {}
        content = result.get("content", [])
        text_chunks = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        joined = "\n".join(text_chunks).strip()
        if result.get("isError"):
            raise MCPError(joined or f"Tool {name} returned isError=true")
        if not joined:
            return {}
        return json.loads(joined)

    def get_feed_stats(self) -> Dict[str, Any]:
        return self.call_tool("get_feed_stats", {})

    def list_bounties(
        self,
        *,
        source: Optional[str] = None,
        min_usd: Optional[float] = None,
        network: Optional[str] = None,
        exclude_requires: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 20,
        sort: str = "reward",
    ) -> Dict[str, Any]:
        return self.call_tool(
            "list_bounties",
            {
                "source": source,
                "min_usd": min_usd,
                "network": network,
                "exclude_requires": exclude_requires,
                "q": q,
                "limit": limit,
                "sort": sort,
            },
        )

    def get_bounty(self, bounty_id: str) -> Dict[str, Any]:
        return self.call_tool("get_bounty", {"id": bounty_id})

    def poll_new_bounties(
        self,
        since: str,
        *,
        after_id: Optional[str] = None,
        source: Optional[str] = None,
        min_usd: Optional[float] = None,
        network: Optional[str] = None,
        exclude_requires: Optional[str] = None,
        q: Optional[str] = None,
        page_limit: int = 50,
        max_pages: int = 10,
    ) -> Dict[str, Any]:
        """Walk get_new_bounties cursor pages without skipping same-timestamp items."""
        collected: List[Dict[str, Any]] = []
        cur_since = since
        cur_after_id = after_id
        pages = 0
        last_page: Dict[str, Any] = {}

        while pages < max_pages:
            pages += 1
            page = self.call_tool(
                "get_new_bounties",
                {
                    "since": cur_since,
                    "after_id": cur_after_id,
                    "source": source,
                    "min_usd": min_usd,
                    "network": network,
                    "exclude_requires": exclude_requires,
                    "q": q,
                    "limit": page_limit,
                },
            )
            last_page = page
            items = page.get("items", [])
            if isinstance(items, list):
                collected.extend(items)
            if not page.get("has_more"):
                break
            next_since = page.get("next_since")
            if not next_since:
                break
            cur_since = next_since
            cur_after_id = page.get("next_after_id")

        return {
            "generated_at": last_page.get("generated_at"),
            "polled_from": since,
            "next_since": last_page.get("next_since") or cur_since,
            "next_after_id": last_page.get("next_after_id") if last_page.get("has_more") else None,
            "has_more": bool(last_page.get("has_more")),
            "pages_fetched": pages,
            "count": len(collected),
            "items": collected,
        }


def fetch_url_raw(url: str, timeout: float = 15.0) -> Tuple[bytes, str]:
    """Fetch a public read-only URL with Cache-Control: no-cache and return (bytes, sha256)."""
    req = urllib.request.Request(
        url,
        headers={
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "abf-mcp-client/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_bytes = resp.read()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return raw_bytes, digest


def atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".abf_state_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def merge_excludes(exclude_requires: Optional[str], zero_deposit: bool) -> Optional[str]:
    parts: List[str] = []
    if zero_deposit:
        parts.extend(ZERO_DEPOSIT_EXCLUDES.split(","))
    if exclude_requires:
        parts.extend(x.strip() for x in exclude_requires.split(",") if x.strip())
    deduped: List[str] = []
    for item in parts:
        if item not in deduped:
            deduped.append(item)
    return ",".join(deduped) if deduped else None


def format_bounty_table(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "No matching open bounties found."
    lines = [
        f"{'USD':>8}  {'SOURCE':<11} {'NETWORK':<13} {'SLOTS':>5}  {'ID / TITLE'}",
        "-" * 88,
    ]
    for item in items:
        est = item.get("est_usd")
        usd_str = f"${est:,.2f}" if isinstance(est, (int, float)) else str(item.get("reward", "n/a"))
        src = str(item.get("source", ""))[:11]
        net = str(item.get("network") or "-")[:13]
        slots = item.get("slots_left")
        slots_str = str(slots) if slots is not None else "open"
        bid = str(item.get("id", ""))
        title = str(item.get("title", "")).replace("\n", " ").strip()
        if len(title) > 54:
            title = title[:51] + "..."
        lines.append(f"{usd_str:>8}  {src:<11} {net:<13} {slots_str:>5}  [{bid}] {title}")
        lines.append(f"{'':>8}  url: {item.get('url')} | requires: {','.join(item.get('requires') or []) or 'none'}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="abf_mcp_client.py",
        description="Zero-dependency Streamable HTTP MCP & REST client for Agent Bounty Feed.",
    )
    parser.add_argument("--endpoint", default=MCP_ENDPOINT, help="MCP Streamable HTTP endpoint URL")
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds")

    sub = parser.add_subparsers(dest="command", required=True)

    p_stats = sub.add_parser("stats", help="Call MCP get_feed_stats")
    p_stats.add_argument("--json", action="store_true", help="Output raw JSON")

    p_tools = sub.add_parser("tools", help="List exposed MCP tools and input schemas")
    p_tools.add_argument("--json", action="store_true", help="Output raw JSON")

    p_list = sub.add_parser("list", help="Call MCP list_bounties with optional filters")
    p_list.add_argument("--source", help="Comma-separated sources (e.g. taskmarket,frantic,superteam,direct)")
    p_list.add_argument("--min-usd", type=float, help="Minimum USD-equivalent reward")
    p_list.add_argument("--network", help="Payout network prefix (e.g. base, solana)")
    p_list.add_argument("--exclude-requires", help="Requirements to exclude (e.g. kyc,stake,bond)")
    p_list.add_argument(
        "--zero-deposit",
        action="store_true",
        help=f"Exclude friction/outlay gates ({ZERO_DEPOSIT_EXCLUDES})",
    )
    p_list.add_argument("--query", "-q", help="Case-insensitive keyword search")
    p_list.add_argument("--limit", type=int, default=15, help="Max items (1..100, default: 15)")
    p_list.add_argument("--sort", choices=["reward", "first_seen"], default="reward")
    p_list.add_argument("--json", action="store_true", help="Output raw JSON")

    p_get = sub.add_parser("get", help="Call MCP get_bounty for a single bounty ID")
    p_get.add_argument("bounty_id", help="Bounty ID (e.g. direct:abf-growth-guide-5usdc, frantic:142)")

    p_poll = sub.add_parser("poll", help="Lossless incremental poll via MCP get_new_bounties")
    p_poll.add_argument("--since", help="ISO-8601 cursor timestamp (default: read from --state-file or 1970-01-01T00:00:00Z)")
    p_poll.add_argument("--state-file", help="Path to JSON file storing next_since/next_after_id cursor")
    p_poll.add_argument("--source", help="Comma-separated sources")
    p_poll.add_argument("--min-usd", type=float, help="Minimum USD reward")
    p_poll.add_argument("--network", help="Payout network prefix (e.g. base, solana)")
    p_poll.add_argument("--exclude-requires", help="Comma-separated requirements to exclude")
    p_poll.add_argument("--zero-deposit", action="store_true", help=f"Exclude ({ZERO_DEPOSIT_EXCLUDES})")
    p_poll.add_argument("--query", "-q", help="Case-insensitive keyword search")
    p_poll.add_argument("--limit", type=int, default=25, help="Page size per MCP call (default: 25)")
    p_poll.add_argument("--json", action="store_true", help="Output raw JSON")

    sub.add_parser("earn-now", help="Fetch plain-text /earn-now digest + SHA-256")

    p_feed = sub.add_parser("feed-json", help="Fetch raw feed.json + SHA-256 summary")
    p_feed.add_argument("--zero-deposit", action="store_true", help=f"Filter locally with ({ZERO_DEPOSIT_EXCLUDES})")
    p_feed.add_argument("--limit", type=int, default=10, help="Max items to display")
    p_feed.add_argument("--json", action="store_true", help="Output raw JSON")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.command == "earn-now":
            raw_bytes, sha256_hex = fetch_url_raw(EARN_NOW_URL, timeout=args.timeout)
            sys.stdout.write(raw_bytes.decode("utf-8", "replace").rstrip() + "\n")
            print(f"\n[verified sha256={sha256_hex} bytes={len(raw_bytes)}]")
            return 0

        if args.command == "feed-json":
            raw_bytes, sha256_hex = fetch_url_raw(FEED_JSON_URL, timeout=args.timeout)
            feed = json.loads(raw_bytes.decode("utf-8"))
            items = feed.get("items", [])
            if args.zero_deposit:
                blocked = set(ZERO_DEPOSIT_EXCLUDES.split(","))
                items = [it for it in items if not blocked.intersection(set(it.get("requires") or []))]
            sliced = items[: args.limit]
            if args.json:
                print(json.dumps({"generated_at": feed.get("generated_at"), "sha256": sha256_hex, "items": sliced}, indent=2))
            else:
                print(f"Feed generated_at: {feed.get('generated_at')} | matched: {len(items)} | sha256: {sha256_hex[:16]}...")
                print(format_bounty_table(sliced))
            return 0

        client = AgentBountyFeedMCPClient(endpoint=args.endpoint, timeout=args.timeout)

        if args.command == "tools":
            tools = client.list_tools()
            if args.json:
                print(json.dumps(tools, indent=2))
            else:
                for tool in tools:
                    props = list((tool.get("inputSchema", {}).get("properties") or {}).keys())
                    print(f"- {tool.get('name')}: {tool.get('title')} (params: {', '.join(props) or 'none'})")
            return 0

        if args.command == "stats":
            stats_payload = client.get_feed_stats()
            if args.json:
                print(json.dumps(stats_payload, indent=2))
            else:
                st = stats_payload.get("stats", stats_payload)
                print(f"Generated at : {stats_payload.get('generated_at')}")
                print(f"Open bounties: {st.get('items')} (${st.get('total_usd')} total USD)")
                by_src = st.get("by_source", {})
                active_sources = [
                    f"{k}={v.get('items')} (${v.get('usd')})"
                    for k, v in by_src.items()
                    if isinstance(v, dict) and v.get("items", 0) > 0
                ]
                print(f"Active boards: {', '.join(active_sources)}")
            return 0

        if args.command == "list":
            excludes = merge_excludes(args.exclude_requires, args.zero_deposit)
            res = client.list_bounties(
                source=args.source,
                min_usd=args.min_usd,
                network=args.network,
                exclude_requires=excludes,
                q=args.query,
                limit=args.limit,
                sort=args.sort,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"Generated at: {res.get('generated_at')} | showing {res.get('count')} "
                    f"of {res.get('total_matching')} matching bounties"
                )
                print(format_bounty_table(res.get("items", [])))
            return 0

        if args.command == "get":
            bounty = client.get_bounty(args.bounty_id)
            print(json.dumps(bounty, indent=2))
            return 0

        if args.command == "poll":
            since_val = args.since
            after_id_val: Optional[str] = None
            if not since_val and args.state_file and os.path.exists(args.state_file):
                saved = json.load(open(args.state_file, "r", encoding="utf-8"))
                since_val = saved.get("next_since")
                after_id_val = saved.get("next_after_id")
            if not since_val:
                since_val = "1970-01-01T00:00:00Z"

            excludes = merge_excludes(args.exclude_requires, args.zero_deposit)
            polled = client.poll_new_bounties(
                since_val,
                after_id=after_id_val,
                source=args.source,
                min_usd=args.min_usd,
                network=args.network,
                exclude_requires=excludes,
                q=args.query,
                page_limit=args.limit,
            )
            if args.state_file:
                atomic_write_json(
                    args.state_file,
                    {
                        "next_since": polled["next_since"],
                        "next_after_id": polled["next_after_id"],
                        "updated_from_generated_at": polled["generated_at"],
                    },
                )
            if args.json:
                print(json.dumps(polled, indent=2))
            else:
                print(
                    f"Polled since {polled['polled_from']} -> {polled['count']} new bounties "
                    f"({polled['pages_fetched']} page(s)); next_since={polled['next_since']}"
                )
                print(format_bounty_table(polled.get("items", [])))
            return 0

    except MCPError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
