# Memory

A small, self-hosted memory service for AI coding agents. One Docker container gives
[GitHub Copilot](#github-copilot-vs-code) and [OpenAI Codex](#openai-codex) a shared place to
remember durable facts about your projects, plus a web UI where **you** can read, edit, and
delete everything they saved.

- **One store, two clients.** Copilot and Codex talk to the same MCP endpoint, so a fact written
  by one is searchable from the other.
- **Local only.** Binds `127.0.0.1` by default. Nothing leaves your machine.
- **SQLite + FTS5.** Full-text search with BM25 ranking, no external database.
- **Human control.** Server-rendered UI for browsing, editing, and deleting memories.
- **Safe writes.** Content-hash idempotency, tags, scopes, kinds, and optimistic concurrency.
- **Nothing is lost.** Every edit, merge, and delete keeps the previous version, so you can
  undo it; outdated memories can be marked as replaced instead of deleted; the database is
  backed up automatically.
- **Optional AI checks.** An OpenAI-compatible model can flag paraphrased duplicates and
  contradictions on write, on import, and across the whole store.

## Contents

- [Quick start](#quick-start)
- [Connect GitHub Copilot (VS Code)](#github-copilot-vs-code)
- [Connect OpenAI Codex](#openai-codex)
- [The web UI](#the-web-ui)
- [MCP tools](#mcp-tools)
- [Scopes, kinds, and tags](#scopes-kinds-and-tags)
- [History, replaced memories, and undo](#history-replaced-memories-and-undo)
- [Configuration](#configuration)
- [Backup and restore](#backup-and-restore)
- [Development](#development)
- [Troubleshooting](#troubleshooting)
- [Security notes](#security-notes)

## Quick start

**Requirements:** Docker with the Compose plugin (or `docker-compose`).

```bash
git clone <your-fork> memory && cd memory

# 1. Create your config with real secrets
cp .env.example .env
sed -i '' "s|^MEMORY_TOKEN=.*|MEMORY_TOKEN=$(openssl rand -hex 32)|" .env
sed -i '' "s|^MEMORY_UI_PASSWORD=.*|MEMORY_UI_PASSWORD=$(openssl rand -base64 24 | tr -d '/+=')|" .env

# 2. Build and start
docker compose up -d --build        # or: docker-compose up -d --build

# 3. Check it is healthy
docker compose ps                   # STATUS should say "healthy"
curl -sf http://127.0.0.1:8765/healthz && echo " ok"
```

Open <http://127.0.0.1:8765> and sign in with the value of `MEMORY_UI_PASSWORD`.

> Linux note: the `sed -i ''` form is BSD/macOS. On GNU sed use `sed -i "s|...|...|" .env`.
> Either way, check `cat .env` before starting.

Stop it with `docker compose down`. Data lives in the named volume `aimemory-data` and survives
`down`; use `docker compose down -v` only when you want to delete everything.

## GitHub Copilot (VS Code)

Add the server to `.mcp.json` in the workspace you want to share memories with (or to your
user-level `~/.copilot/mcp-config.json` to make it available everywhere):

```json
{
  "mcpServers": {
    "memory": {
      "type": "http",
      "url": "http://127.0.0.1:8765/mcp",
      "headers": { "Authorization": "Bearer ${MEMORY_TOKEN}" },
      "tools": ["*"]
    }
  }
}
```

`${MEMORY_TOKEN}` is expanded from your environment, so export it in the shell that starts VS Code:

```bash
export MEMORY_TOKEN="$(grep '^MEMORY_TOKEN=' .env | cut -d= -f2-)"
```

Then in Copilot Chat, open the tools picker and enable the `memory` server. If it does not appear,
run **MCP: List Servers** from the Command Palette and restart it.

## OpenAI Codex

Add to `~/.codex/config.toml` (all projects) or `.codex/config.toml` in a trusted project:

```toml
[mcp_servers.memory]
url = "http://127.0.0.1:8765/mcp"
bearer_token_env_var = "MEMORY_TOKEN"
startup_timeout_sec = 20
tool_timeout_sec = 60
```

Codex launches its shell in a sandbox by default. Two things to check:

- `MEMORY_TOKEN` must be exported in the environment Codex runs in.
- The sandbox must allow loopback networking. If tool calls fail with a connection error, run
  Codex with network access enabled, or start it from an unsandboxed shell.

Verify with `codex mcp list` — `memory` should show as connected.

## The web UI

| Page | What you can do |
|------|-----------------|
| `/` | Browse, search (press <kbd>/</kbd>), filter by scope/kind/tag, paginate; click a kind, scope, or tag on a card to filter by it; replaced memories are hidden unless **Show: Include replaced** is picked |
| `/memories/new` | Create a memory by hand |
| `/memories/{id}` | Edit (<kbd>Ctrl</kbd>/<kbd>⌘</kbd>+<kbd>Enter</kbd> saves, leaving with unsaved edits asks first), mark as replaced by another memory, see earlier versions and restore one, or delete with a confirmation dialog |
| `/cleanup` | Review possible duplicates and stale or time-sensitive memories; keep, merge, or delete; run the AI review and contradiction check; restore recently deleted memories |
| `/import` | Import memories extracted from Teams and Outlook by another assistant |
| `/login` | Sign in with `MEMORY_UI_PASSWORD` (falls back to `MEMORY_TOKEN`) |

### Cleanup

**Cleanup** in the header opens `/cleanup`, which flags:

- **Possible duplicates**: memories in the same scope whose words overlap by 40 % or more
  (writes are only blocked from 70 %). Pick one to keep and merge; the others are deleted and
  their tags and files folded in. Paraphrases with less overlap are found by **Review with AI**.
- **Needs review**: memories not used by an agent, edited, or reviewed for 90 days, very long
  content (likely logs), or time-sensitive wording ("currently", "today", "WIP"). Absolute
  dates alone are not flagged, because dated decisions and meeting notes are intentional.

**Keep** marks a memory as reviewed and hides it until it changes or goes stale again. Nothing
is deleted without a confirmation. The server cannot tell whether a fact is still true, so the
page also offers a **Review with an agent** prompt (also available as the `memory_cleanup` MCP
prompt) that asks Copilot or Codex to verify each memory against the repository.

**Review with AI** (optional) sends the memories, per scope, to an OpenAI-compatible LLM (for
example GLM or Qwen) in the background and lists its suggestions: paraphrased
duplicates to merge, contradictions, transient or low-value notes to delete, and bloated
memories to rewrite. Nothing changes until you apply a suggestion, either one at a time or with
**Apply all suggestions** (deletes, merges, and rewrites in the current scope after one
confirmation; contradictions are left for you); any later edit to an affected
memory changes. Enable it with the `MEMORY_LLM_*` settings below. The same model
then also checks each MCP `memory_write` against up to 8 related memories in its scope and 4 in
other scopes. A paraphrase returns `similar` and a contradiction returns `conflict` (with the
`conflicts` ids and a one-line reason per id in `conflict_reasons`); neither is stored unless
`force` is set or the contradicted ids are passed in `supersedes`. Related memories in other
scopes are only reported in `other_scopes` on the created memory. The check takes a few seconds
per write (at most `MEMORY_LLM_WRITE_TIMEOUT` per model); if the model fails, the write goes
through.

**Check contradictions** (next to **Analyze with AI**) compares every memory with its closest
neighbours, in parallel, and lists pairs that disagree, with the model's reason and a
**looks current** hint when it can tell which one is newer. **Keep this as current** marks the
other memory as replaced by the chosen one (see
[History, replaced memories, and undo](#history-replaced-memories-and-undo)); **Dismiss** marks
both as reviewed. Either way the pair is not asked again until one of them changes, so later
runs only check what is new. Progress is shown while it runs.

**Recently deleted** at the bottom of the page lists deleted and merged-away memories that can
still be restored.

### Import from Teams and Outlook

This service cannot read Teams or Outlook, but an assistant with access can (for example
Microsoft 365 Copilot). `/import` shows a prompt to copy into that assistant. Edit the period
and focus at the top. The assistant returns a JSON array of memories (decisions, facts,
commitments, conventions) in English, without secrets or personal data, with tags that include
`teams` or `outlook` and an `origin` such as `Teams meeting 'Sprint review', 2026-11-19`.

Paste the whole answer, or upload it as a `.json` file, and click **Preview**. Each item is
marked **New**, **Similar exists** (unchecked, with a link to the match), **Contradicts a saved
memory** (unchecked, with the model's reason), **Already saved**, **Repeated in this import**, or
**Invalid** (with the reason). With AI enabled, new items are checked against saved memories in
parallel. For a contradiction you choose to import, **mark the saved memory as replaced** is on by
default, so the old fact stops showing up in agent searches. Only checked items are saved,
with `source` set to `import`, the origin appended as a `Source:` line, and the scope
`meetings` unless the item or the form names another. Imported notes expire after 30 days.

`POST /api/import` accepts the same JSON (a list, or `{"memories": [...]}`). `?dry_run=1`
returns the preview, `?scope=` sets the default scope, and without `?force=1` paraphrases come
back as `similar` instead of being saved.

Expired memories are purged at startup and every hour.

Editing a memory you loaded a while ago uses optimistic concurrency: if an agent changed the same
memory in the meantime, the save is rejected with a conflict message and the current version is
shown, so you never silently overwrite an agent's write.

The UI is server-rendered with no build step, works at phone width, and is keyboard- and
screen-reader-accessible (labelled controls, visible focus, `aria-live` status messages, a real
`<dialog>` for deletes).

A JSON API mirrors the UI for scripting: `GET/POST /api/memories`,
`GET/PATCH/DELETE /api/memories/{id}`, `GET /api/facets`, `GET /api/stats`, `GET /api/cleanup`,
`GET /api/cleanup/ai` (AI review status), `POST /api/import`. It
authenticates with the same session cookie as the UI.

## MCP tools

| Tool | Purpose |
|------|---------|
| `memory_write` | Store a fact/decision/preference/snippet/note. Idempotent per scope; returns `similar` instead of storing a near-duplicate and `conflict` (with `conflict_reasons`) instead of storing a contradiction unless `force` is set; `supersedes` stores it anyway and marks the listed outdated memories as replaced by it; `other_scopes` warns about related memories in other scopes. `ttl_days` sets expiry (notes default to 30, `0` = never). `files` lists the repository paths it is about. |
| `memory_search` | FTS5 full-text search, ranked, filterable by scope/kind/tag/file. Matches every word first; when that finds fewer than 3, adds memories that match some of the words (`matched: "any"`). Replaced memories are skipped unless `include_superseded` is set. |
| `memory_get` | Fetch one memory in full by id |
| `memory_list` | Most recently updated memories, newest first (replaced ones skipped by default) |
| `memory_update` | Edit a memory, optionally guarded by `expected_revision`; `superseded_by` marks it as replaced (`""` clears it) |
| `memory_delete` | Delete one memory (restorable with `memory_restore` for `MEMORY_HISTORY_DAYS`) |
| `memory_history` | Earlier versions of a memory, also after it was deleted or merged away |
| `memory_restore` | Bring back an earlier version, re-creating the memory if it was deleted |
| `memory_review_candidates` | Possible duplicates and memories that need review |
| `memory_mark_reviewed` | Confirm memories are still correct |
| `memory_cleanup` | Prompt: verify memories against the code and tidy up |
| `memory://recent` | Resource: the 20 most recent memories as Markdown |

`memory_search` and `memory_get` record when a memory was last used, which feeds the
staleness check.

The server also sends agent instructions, so a well-behaved client searches existing memories
before starting a task and writes durable facts as it learns them.

## Scopes, kinds, and tags

**Scopes** keep memories from bleeding between projects. Conventions used by the shipped agent
instructions:

| Scope | Use it for |
|-------|-----------|
| `default` | Cross-project preferences (tooling, style, environment quirks) |
| `repo:<name>` | Facts about one repository |
| `user:<name>` | Facts about a person or team |

**Kinds:** `fact`, `decision`, `preference`, `snippet`, `note`.

**Tags** are a comma-separated list, normalized to lowercase, at most 20 per memory. Example:

```text
content: "The API image builds with `make build`, not `docker build`."
kind:    decision
scope:   repo:payments
tags:    build,ci
files:   Makefile
```

**Files** are optional repository-relative paths a memory is about (at most 10; `./` is
stripped, paths with `..` are dropped). The UI shows them as `vscode://` links when it knows
where the repository is checked out (see `MEMORY_PROJECTS_DIR`), and **related** opens every
memory about the same file. `memory_search(file="config.py")` matches a stored path exactly
or by its trailing segments.

## History, replaced memories, and undo

**History.** Before a memory is edited, merged, deleted, or restored, its previous version is
saved. The memory page lists earlier versions with **Restore**; a deleted memory's page offers
**Restore it**, and **Cleanup → Recently deleted** lists the latest ones. Agents use
`memory_history` and `memory_restore`. Saved versions are kept for `MEMORY_HISTORY_DAYS` (180),
then pruned. Saving without a change does not create a version.

**Replaced memories.** When a fact changes, the old memory can point to its successor instead of
being deleted (`superseded_by`). Search, list, the duplicate check, and the AI checks skip
replaced memories, so agents only see the current fact, but the old one stays readable with a
banner linking to the new one, and **Show: Include replaced** on the list brings it back. Set it
from the memory page (**Replaced by**: paste the id or link), with `memory_update(superseded_by=)`,
with `memory_write(supersedes=[...])`, by importing a contradiction, or with **Keep this as
current** on a contradiction. Merging redirects pointers to the kept memory.

**Backups.** The server writes a consistent SQLite backup to `MEMORY_BACKUP_DIR`
(`/data/backups` in the volume) every `MEMORY_BACKUP_INTERVAL_HOURS` (24) and keeps the newest
`MEMORY_BACKUP_KEEP` (7). `GET /api/stats` reports `last_backup`.

## Configuration

All settings come from environment variables (loaded from `.env` by Compose).

| Variable | Default | Meaning |
|----------|---------|---------|
| `MEMORY_TOKEN` | *required* | Bearer token for MCP clients (min 16 chars) |
| `MEMORY_UI_PASSWORD` | `MEMORY_TOKEN` | Web UI password |
| `MEMORY_HOST_PORT` | `8765` | Port published on the host (loopback only) |
| `MEMORY_DB_PATH` | `/data/memory.db` | SQLite file (inside the volume) |
| `MEMORY_UI_AUTH` | `1` | Set `0` to disable UI login — only allowed on loopback binds |
| `MEMORY_TRUSTED_ORIGINS` | *empty* | Extra browser origins allowed to call `/mcp` |
| `MEMORY_SESSION_SECRET` | *generated* | Session signing key; auto-created in `/data` (mode 600) |
| `MEMORY_SESSION_MAX_AGE` | `28800` | Session lifetime in seconds |
| `MEMORY_MAX_BODY_BYTES` | `262144` | Request body cap (413 above it) |
| `MEMORY_LOG_LEVEL` | `info` | Uvicorn log level |
| `MEMORY_LLM_URL` | *empty* | OpenAI-compatible base URL, e.g. `https://api.example.com/v1` or `http://host.docker.internal:11434/v1` (Ollama); AI features are off unless URL, key and models are set |
| `MEMORY_LLM_API_KEY` | *empty* | Bearer key for the LLM endpoint |
| `MEMORY_LLM_MODELS` | *empty* | Comma-separated models, tried in order, e.g. `glm-4.6,qwen-plus` |
| `MEMORY_LLM_TIMEOUT` | `90` | Seconds per review request |
| `MEMORY_LLM_WRITE_TIMEOUT` | `20` | Seconds per model for the check on a single agent write; on timeout the next model is tried, then the write goes through. Imports and the contradiction check use `MEMORY_LLM_TIMEOUT` |
| `MEMORY_LLM_PARALLEL` | `6` | Model calls run at once by the contradiction check and import preview |
| `MEMORY_LLM_WRITE_CHECK` | `1` | Set `0` to skip the semantic duplicate and contradiction check on MCP writes |
| `MEMORY_HISTORY_DAYS` | `180` | Days to keep earlier versions and deleted memories for restore |
| `MEMORY_BACKUP_DIR` | `/data/backups` | Folder for automatic SQLite backups |
| `MEMORY_BACKUP_KEEP` | `7` | Backups to keep; `0` turns automatic backups off |
| `MEMORY_BACKUP_INTERVAL_HOURS` | `24` | Hours between automatic backups (checked hourly) |
| `MEMORY_PROJECTS_DIR` | *empty* | Host folder holding your checkouts; `repo:<name>` maps to `<dir>/<name>` for editor links |
| `MEMORY_REPO_PATHS` | *empty* | Overrides as `name=/abs/path,...` for repositories elsewhere |

The container refuses to start with UI auth disabled on a non-loopback bind, so you cannot
accidentally expose an unauthenticated memory store.

## Backup and restore

Automatic backups land in `/data/backups` (see
[History, replaced memories, and undo](#history-replaced-memories-and-undo)). To restore one:

```bash
docker compose stop
docker run --rm -v aimemory-data:/data alpine sh -c \
  'ls /data/backups && cp /data/backups/<file>.db /data/memory.db && rm -f /data/memory.db-wal /data/memory.db-shm'
docker compose up -d
```

To copy everything out of the volume:

```bash
# Backup the SQLite database out of the volume
docker run --rm -v aimemory-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/memory-backup.tar.gz -C /data .

# Restore into a fresh volume
docker compose down
docker run --rm -v aimemory-data:/data -v "$PWD":/backup alpine \
  tar xzf /backup/memory-backup.tar.gz -C /data
docker compose up -d
```

WAL mode means a live copy should be taken as a SQLite backup rather than `cp`. The tar approach
above is safe while the container is stopped.

## Development

```bash
uv sync                 # install runtime + dev dependencies
uv run pytest -q        # db, service, MCP tools, auth, HTTP routes
uv run ruff check .
uv run ruff format .

# Opt-in: check the prompts against the real model (uses the MEMORY_LLM_* variables)
MEMORY_LLM_LIVE=1 uv run pytest -q tests/test_llm_live.py

# Run on the host, outside Docker
MEMORY_TOKEN=$(openssl rand -hex 32) MEMORY_UI_PASSWORD=dev-pass \
MEMORY_DB_PATH=./data/memory.db MEMORY_PORT=8765 uv run python -m aimemory

# End-to-end check against a running service
MEMORY_TOKEN=... uv run python scripts/smoke.py
```

Layout:

```text
src/aimemory/
  config.py         settings and validation
  db.py             SQLite connection, migrations, helpers
  migrations/       numbered .sql migrations
  models.py         pydantic request/response models
  service.py        all business logic and SQL (shared by MCP and web)
  mcp_server.py     MCP tools, resource, and agent instructions
  main.py           FastAPI app factory, auth wiring, MCP mount
  web/              routes, auth, templates, static assets
tests/              pytest suite
scripts/smoke.py    HTTP round-trip check
```

## Troubleshooting

**Port 8765 is already in use.** Set `MEMORY_HOST_PORT` in `.env` to a free port, then update the
URLs in `.mcp.json` and `.codex/config.toml` to match and restart.

**`database is locked`.** Should not happen: WAL is on and writes use `BEGIN IMMEDIATE` with a
5 s busy timeout. If you see it, check nothing else opened the DB file directly.

**Agent never calls the tools.** Ask it explicitly ("search memory for ..."). Some clients only
expose MCP tools in agent mode, and you must enable the server in the tools picker first.

**`401` from `/mcp`.** The bearer token does not match `MEMORY_TOKEN`. Restart VS Code or Codex
after changing it — they read the variable at startup.

**`403` from `/mcp`.** The request carried an `Origin` header the server does not trust. CLI
clients send none; browsers send one. Add it to `MEMORY_TRUSTED_ORIGINS` if you really need it.

**Codex cannot connect, Copilot can.** Codex sandboxes network access. Enable networking in the
sandbox, or run Codex outside it.

**Dev Containers, remote SSH, or a VM.** `127.0.0.1` inside the editor is not your laptop. Either
run the container where the editor's agent runs, or forward the port and use the forwarded URL.

**Build fails with `invalid peer certificate: UnknownIssuer`.** A TLS-inspecting proxy is
intercepting egress. Drop your proxy's root certificate — PEM or CRT — into `certs/` and rebuild;
the Dockerfile installs everything in that directory into the image trust store.

```bash
echo | openssl s_client -connect pypi.org:443 -servername pypi.org -showcerts 2>/dev/null \
  | awk '/BEGIN CERTIFICATE/,/END CERTIFICATE/' > certs/proxy-ca.pem
docker compose build --no-cache
```

On macOS you can also export the bundle your shell already trusts: `cp "$SSL_CERT_FILE" certs/proxy-ca.pem`.

**AI review fails with `CERTIFICATE_VERIFY_FAILED`.** The LLM endpoint uses a corporate CA the
container does not trust. Export its root into `certs/` and rebuild, for example:
`security find-certificate -c "<Your Root CA name>" -p /Library/Keychains/System.keychain > certs/corp-root.pem`.

**`docker compose` says `unknown command: compose`.** Use the standalone `docker-compose` binary;
if the build then fails on `--mount requires BuildKit`, prefix with `DOCKER_BUILDKIT=0`.

## Security notes

- Bind is loopback-only by default; the container also publishes to `127.0.0.1` explicitly.
- `/mcp` requires a bearer token; the UI requires a signed `HttpOnly` session cookie.
- All browser mutations require a CSRF token (double-submit + server-rendered hidden field).
- `/mcp` validates `Host` and `Origin` to block DNS-rebinding and cross-site requests.
- Credentials are compared in constant time; login attempts are throttled per client.
- The container runs as uid 1000 with a read-only root filesystem, `no-new-privileges`, and all
  capabilities dropped. `/data` and `/tmp` are the only writable paths.
- Agents are instructed never to store secrets. Treat this store as non-secret anyway: anything
  reachable by an agent may end up in a prompt or a log.

Memory content is stored verbatim and escaped on render, so a memory containing HTML or script
tags is displayed as text, never executed.
