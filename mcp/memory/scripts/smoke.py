"""End-to-end smoke test against a running container.

Usage:
    MEMORY_TOKEN=... uv run python scripts/smoke.py [--url http://127.0.0.1:8765/mcp]
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport


async def run(url: str, token: str) -> int:
    transport = StreamableHttpTransport(url=url, auth=token)
    async with Client(transport) as client:
        tools = await client.list_tools()
        names = sorted(tool.name for tool in tools)
        print(f"tools: {names}")

        marker = uuid.uuid4().hex[:8]
        written = await client.call_tool(
            "memory_write",
            {
                "content": f"Smoke test marker {marker}",
                "title": f"Smoke {marker}",
                "kind": "note",
                "scope": "smoke",
                "tags": "smoke,ci",
            },
        )
        payload = written.structured_content or {}
        memory_id = payload.get("id")
        assert payload.get("action") == "created", payload
        print(f"write: created {memory_id}")

        found = await client.call_tool("memory_search", {"query": marker})
        total = (found.structured_content or {}).get("total")
        assert total == 1, f"expected 1 hit, got {total}"
        print(f"search: {total} hit")

        fetched = await client.call_tool("memory_get", {"memory_id": memory_id})
        assert marker in str((fetched.structured_content or {}).get("content")), "content mismatch"
        print("get: ok")

        deleted = await client.call_tool("memory_delete", {"memory_id": memory_id})
        assert (deleted.structured_content or {}).get("deleted") is True
        print("delete: ok")

    print("smoke test passed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("MEMORY_URL", "http://127.0.0.1:8765/mcp"))
    parser.add_argument("--token", default=os.environ.get("MEMORY_TOKEN", ""))
    args = parser.parse_args()

    import asyncio

    if not args.token:
        print("MEMORY_TOKEN is not set", file=sys.stderr)
        return 2
    return asyncio.run(run(args.url, args.token))


if __name__ == "__main__":
    raise SystemExit(main())
