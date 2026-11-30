# Copilot instructions

You have a `memory` MCP server that is shared with Codex and with the user's web UI.

- Search before you work: `memory_search` with the repo or topic name.
- Save durable facts, preferences, and decisions with `memory_write`; one atomic fact per
  memory. Prefer `scope: "repo:<name>"` for project facts and `scope: "default"` for
  cross-project preferences.
- Update stale facts with `memory_update` instead of writing a near-duplicate, or write the
  new fact with `supersedes` so the outdated memory is marked as replaced.
- Never write credentials, tokens, private keys, or customer data into memory.
- The memory list is human-readable: write clear titles and Markdown content.

For this codebase: Python + uv, FastAPI + FastMCP, pytest. The MCP tools and the web UI
must both call `src/aimemory/service.py`; do not duplicate logic. Run `uv run pytest -q`
after changes.
