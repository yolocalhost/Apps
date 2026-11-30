# Agent instructions

This repository stores the local memory service that GitHub Copilot and Codex share.

## Memory

This service is the primary store for durable knowledge across sessions, for this and every
other repository. Both agents connect to the same MCP server (`memory`) at
`http://127.0.0.1:8765/mcp`.

- **Before starting a task**, call `memory_search` with the project name or topic. Once per
  task is enough. When working on this repository, use scope `repo:memory`.
- For work that depends on Teams meeting notes, search the relevant project scope with
  tag `meeting`. Search the shared `meetings` scope by project and topic for unmatched
  notes and older imports. Use the source meeting date and time to judge recency, and
  verify decisions against their authoritative sources.
- **When the user states a durable fact, preference, decision, or a reusable snippet**, call
  `memory_write` with `kind` set appropriately. Store one atomic fact per memory.
- **Update rather than duplicate**: use `memory_search` followed by `memory_update` when a
  stored fact has changed. If `memory_write` returns `action: "similar"`, update the listed
  memory instead of forcing a new one. If it returns `action: "conflict"`, update the
  contradicted memory with the current fact, or write the new one with `supersedes` set to
  the outdated ids so they are marked as replaced (force only to keep dated history), and
  check memories listed in `other_scopes`.
- **Undo**: `memory_history` lists earlier versions (also of deleted memories) and
  `memory_restore` brings one back.
- **Files**: when a memory is about specific files, pass their repository-relative paths in
  `files` (e.g. `["src/aimemory/service.py"]`). Use `memory_search(file=...)` to find what is
  known about a file before changing it.
- **Notes expire** after 30 days by default; use `fact`, `decision`, or `preference` for
  lasting knowledge.
- **Never store secrets**, tokens, private keys, customer data, or transient logs.
- **Scopes**: `default` for cross-project preferences, `repo:<name>` for project-specific
  facts. Never invent a new scope for a single chat message.
- Write titles and content a human can read in the web UI at <http://127.0.0.1:8765/>.
- The code and this file stay authoritative for current behavior. When a memory entry
  conflicts with them, trust the repository and correct the memory.

## Working on this codebase

- Python 3.12+, `uv` for dependency management, FastAPI + FastMCP.
- Run `uv run pytest -q` before proposing a change.
- The MCP surface and the web UI share `src/aimemory/service.py`; never duplicate business
  logic in a route or a tool.
- Keep user content escaped: templates rely on Jinja auto-escaping, and FTS snippets are
  escaped before match markers are added.
