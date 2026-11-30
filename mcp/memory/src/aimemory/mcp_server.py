"""MCP tool surface for the memory service."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .models import (
    DeleteResult,
    Memory,
    MemoryRevision,
    MemorySummary,
    ReviewCandidates,
    SearchResults,
    UpdateRequest,
    WriteRequest,
    WriteResult,
)
from .service import MemoryError, MemoryService, cleanup_prompt

INSTRUCTIONS = """\
This server is the user's long-term memory, shared by GitHub Copilot and Codex.

Use it, do not guess:
- Before starting a task, call `memory_search` with the project or topic name.
- Search before you write. If a matching memory exists, change it with
  `memory_update` instead of writing a new one.
- When the user states a durable fact, preference, or decision, call `memory_write`.
  Store one atomic fact per memory. Never store transient state, logs, task
  progress, or chat summaries.
- Never store credentials, tokens, private keys, or customer data.

Scopes: use `default` for cross-project preferences and `repo:<name>` for
project-specific facts. When a memory is about specific files, pass their
repository-relative paths in `files` (e.g. ["src/app.py"]); find memories about a
file with `memory_search(file=...)`. Kinds: fact, decision, preference, snippet, note.
Notes written here expire after 30 days unless `ttl_days` says otherwise
(0 = never); use fact, decision, or preference for lasting knowledge.
Writes are idempotent: identical content in the same scope returns the existing
memory. Near-duplicates return `action: "similar"` with the matching ids and
nothing is stored: update one of them, or call again with `force: true` only
if the new memory is genuinely different. When an LLM is configured, a memory
that contradicts one in the same scope returns `action: "conflict"` with the
`conflicts` ids and nothing is stored: update the outdated memory with the
current fact, or write the new one with `supersedes: [<old id>]` so the old one is
kept as history but hidden from search. `conflict_reasons` says what differs.
Force the write only if both must stay current.
`other_scopes` on a created memory lists similar or contradicting memories in
other scopes; check them and update or delete any that are outdated.
Search hides memories replaced by newer ones (`superseded_by`); pass
`include_superseded: true` to see them. When search returns `matched: "any"`,
fewer memories contained every word, so later results match only some words.
Edits and deletes keep earlier versions: `memory_history` lists them and
`memory_restore` brings one back (also for a deleted memory).
To tidy up, use the `memory_cleanup` prompt or `memory_review_candidates`,
then `memory_update`, `memory_delete`, or `memory_mark_reviewed`.
The user can read and edit every memory in the web UI, so write text that is
understandable to a human.
"""


def build_mcp(service: MemoryService, auth: object | None = None) -> FastMCP:
    mcp = FastMCP(
        name="aimemory",
        instructions=INSTRUCTIONS,
        auth=auth,  # type: ignore[arg-type]
        mask_error_details=False,
    )

    def guard(fn):  # noqa: ANN001, ANN202 - decorator shim for domain errors
        from functools import wraps

        @wraps(fn)
        def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            try:
                return fn(*args, **kwargs)
            except MemoryError as exc:
                raise ValueError(f"{exc.code}: {exc}") from exc

        return wrapper

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Write a memory",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
        )
    )
    @guard
    def memory_write(
        content: Annotated[str, Field(description="The fact or note to remember, in Markdown.")],
        title: Annotated[str | None, Field(description="Short human-readable title.")] = None,
        kind: Annotated[
            str, Field(description="One of: fact, decision, preference, snippet, note.")
        ] = "note",
        scope: Annotated[
            str, Field(description="Namespace, e.g. 'default' or 'repo:my-project'.")
        ] = "default",
        tags: Annotated[
            str | None, Field(description="Comma-separated tags, e.g. 'build,tooling'.")
        ] = None,
        files: Annotated[
            list[str] | None,
            Field(description="Repo-relative paths this memory is about, e.g. ['src/app.py']."),
        ] = None,
        ttl_days: Annotated[
            int | None,
            Field(
                ge=0,
                le=3650,
                description="Days until the memory expires. 0 = never. Notes default to 30.",
            ),
        ] = None,
        force: Annotated[
            bool,
            Field(description="Store even if a similar or contradicting memory already exists."),
        ] = False,
        supersedes: Annotated[
            list[str] | None,
            Field(
                description="Ids of outdated memories this one replaces; they are kept as "
                "history and hidden from search."
            ),
        ] = None,
    ) -> WriteResult:
        """Store a durable fact, decision, preference, or snippet. Idempotent per scope.

        Returns action "similar" (near-duplicate) or "conflict" (contradicts a memory, with
        `conflict_reasons`) without storing; `other_scopes` warns about related memories in
        other scopes.
        """
        return service.write(
            WriteRequest(
                content=content,
                title=title,
                kind=kind,
                scope=scope,
                tags=tags,
                files=files or [],
                source="mcp",
                ttl_days=ttl_days,
                allow_similar=force,
                supersedes=supersedes or [],
            )
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Search memories", read_only_hint=True, idempotent_hint=True
        )
    )
    @guard
    def memory_search(
        query: Annotated[str, Field(description="Keywords or phrase to search for.")] = "",
        scope: Annotated[str | None, Field(description="Restrict to one scope.")] = None,
        kind: Annotated[str | None, Field(description="Restrict to one kind.")] = None,
        tag: Annotated[str | None, Field(description="Restrict to one tag.")] = None,
        file: Annotated[
            str | None,
            Field(description="Only memories about this file path (or a path ending in it)."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Max results (1-50).")] = 10,
        include_superseded: Annotated[
            bool, Field(description="Also return memories replaced by newer ones.")
        ] = False,
    ) -> SearchResults:
        """Full-text search over saved memories. Call this before starting a task.

        Memories containing every word come first; if there are few, ones with only some
        of the words follow and `matched` is "any".
        """
        results = service.search(
            query,
            scope=scope,
            kind=kind,
            tag=tag,
            file=file,
            limit=limit,
            include_superseded=include_superseded,
        )
        service.record_use([item.id for item in results.results])
        return results

    @mcp.tool(
        annotations=ToolAnnotations(title="Get a memory", read_only_hint=True, idempotent_hint=True)
    )
    @guard
    def memory_get(
        memory_id: Annotated[str, Field(description="Exact memory id.")],
    ) -> Memory:
        """Fetch one memory in full by id."""
        memory = service.get(memory_id)
        service.record_use([memory_id])
        return memory

    @mcp.tool(
        annotations=ToolAnnotations(
            title="List memories", read_only_hint=True, idempotent_hint=True
        )
    )
    @guard
    def memory_list(
        scope: Annotated[str | None, Field(description="Restrict to one scope.")] = None,
        kind: Annotated[str | None, Field(description="Restrict to one kind.")] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Max results (1-50).")] = 20,
        include_superseded: Annotated[
            bool, Field(description="Also list memories replaced by newer ones.")
        ] = False,
    ) -> list[MemorySummary]:
        """List the most recently updated memories, newest first."""
        return service.page(
            scope=scope,
            kind=kind,
            per_page=limit,
            page=1,
            include_superseded=include_superseded,
        ).results

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Update a memory",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
        )
    )
    @guard
    def memory_update(
        memory_id: Annotated[str, Field(description="Exact memory id.")],
        content: Annotated[str | None, Field(description="Replacement content.")] = None,
        title: Annotated[str | None, Field(description="Replacement title.")] = None,
        kind: Annotated[str | None, Field(description="Replacement kind.")] = None,
        scope: Annotated[str | None, Field(description="Replacement scope.")] = None,
        tags: Annotated[str | None, Field(description="Replacement tags.")] = None,
        files: Annotated[
            list[str] | None,
            Field(description="Replacement file paths; [] clears them, omit to keep."),
        ] = None,
        expected_revision: Annotated[
            int | None, Field(description="Revision you last read; rejects stale edits.")
        ] = None,
        superseded_by: Annotated[
            str | None,
            Field(
                description='Id of the newer memory that replaces this one; "" marks it '
                "current again, omit to keep."
            ),
        ] = None,
    ) -> Memory:
        """Edit an existing memory, optionally guarded by the revision you read.

        The previous version is kept; see `memory_history`.
        """
        return service.update(
            memory_id,
            UpdateRequest(
                expected_revision=expected_revision,
                content=content,
                title=title,
                kind=kind,  # type: ignore[arg-type]
                scope=scope,
                tags=tags,
                files=files,
                superseded_by=superseded_by,
            ),
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Delete a memory",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
        )
    )
    @guard
    def memory_delete(
        memory_id: Annotated[str, Field(description="Exact memory id.")],
    ) -> DeleteResult:
        """Delete one memory. Its last version stays in history for `memory_restore`."""
        return service.delete(memory_id)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Show earlier versions of a memory", read_only_hint=True, idempotent_hint=True
        )
    )
    @guard
    def memory_history(
        memory_id: Annotated[str, Field(description="Exact memory id, also of a deleted one.")],
    ) -> list[MemoryRevision]:
        """Earlier versions saved before each edit, merge, delete, or restore; newest first."""
        return service.history(memory_id)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Restore an earlier version",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
        )
    )
    @guard
    def memory_restore(
        memory_id: Annotated[str, Field(description="Exact memory id.")],
        revision: Annotated[int, Field(description="Revision from `memory_history`.")],
    ) -> Memory:
        """Bring back an earlier version; re-creates the memory if it was deleted."""
        return service.restore(memory_id, revision)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="List memories that need review", read_only_hint=True, idempotent_hint=True
        )
    )
    @guard
    def memory_review_candidates(
        scope: Annotated[str | None, Field(description="Restrict to one scope.")] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Max items per group.")] = 50,
    ) -> ReviewCandidates:
        """Possible duplicates and memories that look stale or time-sensitive."""
        return service.review_candidates(scope=scope, limit=limit)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Mark memories as reviewed",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
        )
    )
    @guard
    def memory_mark_reviewed(
        memory_ids: Annotated[list[str], Field(description="Ids verified as still correct.")],
    ) -> dict[str, int]:
        """Confirm memories are still accurate so cleanup stops flagging them."""
        return {"reviewed": service.mark_reviewed(memory_ids)}

    @mcp.prompt(
        name="memory_cleanup",
        description="Review saved memories against the code and remove outdated ones.",
    )
    def memory_cleanup(scope: str = "") -> str:
        return cleanup_prompt(scope or None)

    @mcp.resource(
        "memory://recent",
        name="Recent memories",
        description="The 20 most recently updated memories as Markdown.",
        mime_type="text/markdown",
    )
    def recent() -> str:
        items = service.recent(limit=20)
        if not items:
            return "# Recent memories\n\nNo memories saved yet."
        blocks = ["# Recent memories", ""]
        for item in items:
            blocks.append(f"## {item.title}")
            blocks.append(f"- id: `{item.id}`")
            blocks.append(
                f"- scope: `{item.scope}` · kind: `{item.kind}` · revision: `{item.revision}`"
            )
            if item.tags:
                blocks.append(f"- tags: {', '.join(item.tags)}")
            blocks.append("")
            blocks.append(item.content)
            blocks.append("")
        return "\n".join(blocks)

    return mcp
