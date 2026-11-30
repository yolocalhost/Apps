"""MCP tool surface tests using the in-memory transport."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.client.transports import FastMCPTransport
from fastmcp.exceptions import ToolError

from aimemory.mcp_server import build_mcp
from aimemory.service import MemoryService

EXPECTED_TOOLS = {
    "memory_write",
    "memory_search",
    "memory_get",
    "memory_list",
    "memory_update",
    "memory_delete",
    "memory_review_candidates",
    "memory_mark_reviewed",
    "memory_history",
    "memory_restore",
}


@pytest.fixture
def mcp(service: MemoryService):  # noqa: ANN201
    return build_mcp(service)


@pytest.fixture
async def mcp_client(mcp):  # noqa: ANN001, ANN201
    async with Client(transport=mcp) as client:
        yield client


async def test_lists_expected_tools(mcp_client: Client[FastMCPTransport]) -> None:
    tools = await mcp_client.list_tools()
    names = {tool.name for tool in tools}
    assert names == EXPECTED_TOOLS
    write = next(tool for tool in tools if tool.name == "memory_write")
    assert write.annotations is not None
    assert write.annotations.idempotent_hint is True
    search = next(tool for tool in tools if tool.name == "memory_search")
    assert search.annotations is not None
    assert search.annotations.read_only_hint is True


async def test_write_search_get_round_trip(mcp_client: Client[FastMCPTransport]) -> None:
    written = await mcp_client.call_tool(
        "memory_write",
        {
            "content": "The project deploys with Docker Compose.",
            "kind": "decision",
            "scope": "repo:memory",
            "tags": "docker,deploy",
        },
    )
    payload = written.structured_content or {}
    assert payload["action"] == "created"
    memory_id = payload["id"]

    hits = await mcp_client.call_tool("memory_search", {"query": "deploys"})
    assert hits.structured_content is not None
    assert hits.structured_content["total"] == 1

    fetched = await mcp_client.call_tool("memory_get", {"memory_id": memory_id})
    assert fetched.structured_content is not None
    assert fetched.structured_content["content"] == "The project deploys with Docker Compose."


async def test_duplicate_write_is_idempotent(mcp_client: Client[FastMCPTransport]) -> None:
    first = await mcp_client.call_tool("memory_write", {"content": "One fact", "scope": "s"})
    second = await mcp_client.call_tool("memory_write", {"content": "One  fact", "scope": "s"})
    assert first.structured_content is not None
    assert second.structured_content is not None
    assert second.structured_content["action"] == "unchanged"
    assert second.structured_content["id"] == first.structured_content["id"]


async def test_update_and_delete(mcp_client: Client[FastMCPTransport]) -> None:
    created = await mcp_client.call_tool("memory_write", {"content": "Original"})
    assert created.structured_content is not None
    memory_id = created.structured_content["id"]

    updated = await mcp_client.call_tool(
        "memory_update", {"memory_id": memory_id, "content": "Revised", "expected_revision": 1}
    )
    assert updated.structured_content is not None
    assert updated.structured_content["revision"] == 2

    with pytest.raises(ToolError, match="conflict"):
        await mcp_client.call_tool(
            "memory_update", {"memory_id": memory_id, "content": "Stale", "expected_revision": 1}
        )

    deleted = await mcp_client.call_tool("memory_delete", {"memory_id": memory_id})
    assert deleted.structured_content is not None
    assert deleted.structured_content["deleted"] is True

    with pytest.raises(ToolError, match="not_found"):
        await mcp_client.call_tool("memory_get", {"memory_id": memory_id})


async def test_list_returns_summaries(mcp_client: Client[FastMCPTransport]) -> None:
    await mcp_client.call_tool("memory_write", {"content": "alpha note", "kind": "note"})
    await mcp_client.call_tool("memory_write", {"content": "beta fact", "kind": "fact"})
    listing = await mcp_client.call_tool("memory_list", {"kind": "fact", "limit": 10})
    assert listing.structured_content is not None
    assert len(listing.structured_content["result"]) == 1


async def test_recent_resource(mcp_client: Client[FastMCPTransport]) -> None:
    await mcp_client.call_tool("memory_write", {"content": "Resource check", "title": "Hello"})
    resources = await mcp_client.list_resources()
    assert any(str(resource.uri) == "memory://recent" for resource in resources)
    content = await mcp_client.read_resource("memory://recent")
    text = content[0].text  # type: ignore[union-attr]
    assert "Hello" in text


async def test_server_instructions_are_present(mcp_client: Client[FastMCPTransport]) -> None:
    instructions = mcp_client.instructions or ""
    assert "memory_search" in instructions
    assert "credentials" in instructions
