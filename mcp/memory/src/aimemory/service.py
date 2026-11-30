"""Business logic shared by the MCP tools and the web UI."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import uuid
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError as PydanticError

from .db import Database, from_iso, split_tags, to_iso, utcnow
from .models import (
    MAX_TAGS,
    MAX_TITLE,
    DeletedMemory,
    DeleteResult,
    DuplicateGroup,
    ImportItem,
    ImportPreview,
    ImportResult,
    Memory,
    MemoryRevision,
    MemorySummary,
    Page,
    ReviewCandidates,
    ReviewItem,
    SearchResults,
    Suggestion,
    UpdateRequest,
    WriteCheck,
    WriteRequest,
    WriteResult,
    normalize_files,
    normalize_tags,
)

logger = logging.getLogger("aimemory.service")

# Optional semantic check: (title, content, candidates) -> repeated and contradicted memories.
SameAs = Callable[[str, str, list[Memory]], WriteCheck]
Progress = Callable[[int, int], None]

SORT_FIELDS = {"updated": "updated_at", "created": "created_at", "title": "title"}

STALE_DAYS = 90
NOTE_TTL_DAYS = 30
SIMILARITY_THRESHOLD = 0.7
# Review lists pairs for a human, so it can afford a looser match than the write-time block.
REVIEW_SIMILARITY_THRESHOLD = 0.4
LONG_CONTENT_CHARS = 2000
REVIEW_LIMIT = 50
SEMANTIC_CANDIDATES = 8
CROSS_SCOPE_CANDIDATES = 4
TRANSIENT_WORDS = re.compile(
    r"\b(today|yesterday|tomorrow|currently|right now|for now|this week|this session|"
    r"temporar(?:y|ily)|wip|in progress)\b",
    flags=re.IGNORECASE,
)
MAX_IMPORT = 200
# Search adds results that contain only some of the words when fewer full matches exist.
ANY_WORDS_BELOW = 3
MAX_SUPERSEDE_CHAIN = 50
BACKUP_PATTERN = "memory-*.db"
ORIGIN_MARK = "\n\nSource: "
CODE_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", flags=re.DOTALL)


class MemoryError(Exception):
    """Base class for domain errors."""

    code = "memory_error"
    status = 400


class NotFound(MemoryError):
    code = "not_found"
    status = 404


class Conflict(MemoryError):
    code = "conflict"
    status = 409


class ValidationError(MemoryError):
    code = "validation_error"
    status = 422


def content_hash(content: str) -> str:
    normalized = " ".join(content.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def derive_title(content: str) -> str:
    first_line = next((line.strip() for line in content.splitlines() if line.strip()), "")
    cleaned = re.sub(r"^[#>*\-\s]+", "", first_line).strip()
    if not cleaned:
        cleaned = content.strip()
    return cleaned[:MAX_TITLE] if cleaned else "Untitled memory"


def _row_files(row: sqlite3.Row) -> list[str]:
    return json.loads(row["files"] or "[]")


def _filter_file(where: list[str], params: list[object], file: str | None) -> None:
    """Match a stored path exactly or by its trailing path segments."""
    clean = normalize_files([file]) if file else []
    if clean:
        where.append(
            "EXISTS (SELECT 1 FROM json_each(m.files) WHERE value = ? OR value LIKE ? ESCAPE '\\')"
        )
        escaped = clean[0].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.extend([clean[0], f"%/{escaped}"])


def _row_to_memory(row: sqlite3.Row) -> Memory:
    return Memory(
        id=row["id"],
        scope=row["scope"],
        kind=row["kind"],
        title=row["title"],
        content=row["content"],
        tags=split_tags(row["tags"]),
        files=_row_files(row),
        source=row["source"],
        revision=row["revision"],
        created_at=from_iso(row["created_at"]),  # type: ignore[arg-type]
        updated_at=from_iso(row["updated_at"]),  # type: ignore[arg-type]
        expires_at=from_iso(row["expires_at"]),
        reviewed_at=from_iso(row["reviewed_at"]),
        last_used_at=from_iso(row["last_used_at"]),
        use_count=row["use_count"],
        superseded_by=row["superseded_by"],
    )


def _row_to_summary(row: sqlite3.Row) -> MemorySummary:
    return MemorySummary(
        id=row["id"],
        scope=row["scope"],
        kind=row["kind"],
        title=row["title"],
        snippet=(row["snippet"] or "")[:400],
        tags=split_tags(row["tags"]),
        files=_row_files(row),
        source=row["source"],
        revision=row["revision"],
        updated_at=from_iso(row["updated_at"]),  # type: ignore[arg-type]
        superseded_by=row["superseded_by"],
    )


def _row_to_revision(row: sqlite3.Row) -> MemoryRevision:
    return MemoryRevision(
        memory_id=row["memory_id"],
        revision=row["revision"],
        scope=row["scope"],
        kind=row["kind"],
        title=row["title"],
        content=row["content"],
        tags=split_tags(row["tags"]),
        files=_row_files(row),
        superseded_by=row["superseded_by"],
        change=row["change"],
        changed_at=from_iso(row["changed_at"]),  # type: ignore[arg-type]
    )


def _fts_query(query: str, *, any_word: bool = False) -> str:
    """Turn user input into a safe FTS5 query of prefix terms.

    By default every word must match. With ``any_word`` one word is enough; short words
    are dropped then because they would match almost everything.
    """
    terms = list(dict.fromkeys(re.findall(r"\w+", query, flags=re.UNICODE)))
    if not any_word:
        return " AND ".join(f'"{term}"*' for term in terms)
    terms = [term for term in terms if len(term) >= 3 or term.isdigit()]
    return " OR ".join(f'"{term}"*' for term in terms) if len(terms) > 1 else ""


def _marks(items: Collection[object]) -> str:
    return ",".join("?" for _ in items)


def _snapshot(conn: sqlite3.Connection, row: sqlite3.Row, change: str, now: str) -> None:
    """Save the current version of a memory before it is changed or deleted."""
    conn.execute(
        "INSERT INTO memory_revisions (memory_id, revision, scope, kind, title, content, tags, "
        "files, source, created_at, expires_at, superseded_by, change, changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["id"],
            row["revision"],
            row["scope"],
            row["kind"],
            row["title"],
            row["content"],
            row["tags"],
            row["files"],
            row["source"],
            row["created_at"],
            row["expires_at"],
            row["superseded_by"],
            change,
            now,
        ),
    )


def _filters(
    scope: str | None,
    kind: str | None,
    tag: str | None,
    file: str | None,
    include_superseded: bool,
) -> tuple[list[str], list[object]]:
    where: list[str] = ["(m.expires_at IS NULL OR m.expires_at > ?)"]
    params: list[object] = [to_iso(utcnow())]
    if not include_superseded:
        where.append("m.superseded_by IS NULL")
    if scope:
        where.append("m.scope = ?")
        params.append(scope)
    if kind:
        where.append("m.kind = ?")
        params.append(kind)
    if tag:
        clean_tag = normalize_tags([tag])
        if clean_tag:
            where.append("(',' || m.tags || ',') LIKE ?")
            params.append(f"%,{clean_tag},%")
    _filter_file(where, params, file)
    return where, params


def tokens(title: str, content: str) -> frozenset[str]:
    words = re.findall(r"\w+", f"{title} {content}".lower(), flags=re.UNICODE)
    return frozenset(word for word in words if len(word) >= 3 or word.isdigit())


def similarity(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _word_weight(word: str) -> tuple[int, str]:
    return len(word), word


def _retitle(memory: Memory, content: str) -> str | None:
    """New title for rewritten content, unless the user chose the current title by hand."""
    if memory.title == derive_title(memory.content):
        return derive_title(content)
    return None


def _root(parent: list[int], item: int) -> int:
    while parent[item] != item:
        parent[item] = parent[parent[item]]
        item = parent[item]
    return item


def _updated_key(memory: Memory) -> datetime:
    return memory.updated_at


def _group_score(group: DuplicateGroup) -> float:
    return group.similarity


def _first(pair: tuple[float, Memory]) -> float:
    return pair[0]


def _last_activity(memory: Memory) -> datetime:
    stamps = [memory.updated_at, memory.last_used_at, memory.reviewed_at]
    return max(stamp for stamp in stamps if stamp is not None)


def _review_item_key(item: ReviewItem) -> datetime:
    return _last_activity(item.memory)


def _reviewed_since_change(memory: Memory) -> bool:
    return memory.reviewed_at is not None and memory.reviewed_at >= memory.updated_at


def duplicate_groups(memories: list[Memory]) -> list[DuplicateGroup]:
    """Cluster memories of the same scope whose word sets overlap enough."""
    by_scope: dict[str, list[Memory]] = {}
    for memory in memories:
        by_scope.setdefault(memory.scope, []).append(memory)

    groups: list[DuplicateGroup] = []
    for members in by_scope.values():
        words = [tokens(memory.title, memory.content) for memory in members]
        parent = list(range(len(members)))
        best: dict[int, float] = {}
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                score = similarity(words[i], words[j])
                if score < REVIEW_SIMILARITY_THRESHOLD:
                    continue
                root_i, root_j = _root(parent, i), _root(parent, j)
                parent[root_j] = root_i
                best[root_i] = max(score, best.get(root_i, 0.0), best.pop(root_j, 0.0))

        clusters: dict[int, list[Memory]] = {}
        for index, memory in enumerate(members):
            clusters.setdefault(_root(parent, index), []).append(memory)
        for root, cluster in clusters.items():
            if len(cluster) < 2:
                continue
            newest_change = max(memory.updated_at for memory in cluster)
            if all(
                memory.reviewed_at is not None and memory.reviewed_at >= newest_change
                for memory in cluster
            ):
                continue
            cluster.sort(key=_updated_key, reverse=True)
            score = round(best.get(root, 0.0), 2)
            groups.append(DuplicateGroup(similarity=score, memories=cluster))
    groups.sort(key=_group_score, reverse=True)
    return groups


def review_reasons(memory: Memory, now: datetime) -> list[str]:
    reasons: list[str] = []
    idle_days = (now - _last_activity(memory)).days
    if idle_days >= STALE_DAYS:
        reasons.append(f"Not used or reviewed for {idle_days} days")
    if _reviewed_since_change(memory):
        return reasons
    if len(memory.content) > LONG_CONTENT_CHARS:
        reasons.append(f"Long content ({len(memory.content)} characters), may be a log or summary")
    match = TRANSIENT_WORDS.search(memory.content)
    if match:
        reasons.append(f"Time-sensitive wording: “{match.group(0)}”")
    return reasons


def cleanup_prompt(scope: str | None = None) -> str:
    target = f"scope `{scope}`" if scope else "all scopes"
    scope_arg = f'scope="{scope}"' if scope else "no scope filter"
    return (
        f"Review my saved memories in {target} using the `memory` MCP server.\n\n"
        f"1. Call `memory_review_candidates` ({scope_arg}).\n"
        "2. For each possible duplicate group, keep the most accurate memory, fold any "
        "missing detail into it with `memory_update`, and `memory_delete` the rest.\n"
        "3. For each memory that needs review, check it against the current code, "
        "configuration, and docs of the repository it describes:\n"
        "   - still true: call `memory_mark_reviewed` with its id;\n"
        "   - partly outdated: fix it with `memory_update`;\n"
        "   - wrong, transient, or no longer useful: `memory_delete` it.\n"
        "   If a memory lists `files`, check they still exist; update the paths or the "
        "memory when files moved, and delete it when what it describes is gone.\n"
        "4. Only judge memories you can verify. Skip the rest and list them for me.\n"
        "5. Finish with a short table: memory title, action taken, reason."
    )


def parse_import(text: str) -> list[Any]:
    """Read a JSON array (optionally inside a code fence) or JSON Lines into raw entries."""
    raw = text.strip()
    fence = CODE_FENCE.search(raw)
    if fence:
        raw = fence.group(1).strip()
    if not raw:
        raise ValidationError("Paste the JSON the assistant returned, or choose a .json file.")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        try:
            data = [json.loads(line) for line in raw.splitlines() if line.strip()]
        except json.JSONDecodeError:
            raise ValidationError(
                f"This is not valid JSON: {exc.msg} at line {exc.lineno}, column {exc.colno}."
            ) from exc
    if isinstance(data, dict):
        data = data.get("memories", [data])
    if not isinstance(data, list):
        raise ValidationError("Expected a JSON array of memories.")
    if len(data) > MAX_IMPORT:
        raise ValidationError(f"Import at most {MAX_IMPORT} memories at a time (got {len(data)}).")
    return data


def _pydantic_message(exc: PydanticError) -> str:
    parts = []
    for error in exc.errors():
        field = ".".join(str(item) for item in error["loc"]) or "item"
        parts.append(f"{field}: {error['msg']}")
    return "; ".join(parts)


def without_origin(content: str) -> str:
    """Drop the appended import origin so it does not dilute similarity checks."""
    return content.rsplit(ORIGIN_MARK, 1)[0]


def import_request(entry: Any, default_scope: str) -> WriteRequest:
    """Turn one imported entry into a write; the origin is appended to the content."""
    if not isinstance(entry, dict):
        raise ValidationError("each memory must be a JSON object")
    try:
        item = ImportItem.model_validate(entry)
        content = item.content.strip()
        origin = (item.origin or "").strip()
        if origin:
            content = f"{content}{ORIGIN_MARK}{origin}"
        return WriteRequest(
            content=content,
            title=item.title or None,
            kind=item.kind,
            scope=(item.scope or "").strip() or default_scope,
            tags=item.tags,
            ttl_days=item.ttl_days,
            source="import",
            allow_similar=True,
        )
    except PydanticError as exc:
        raise ValidationError(_pydantic_message(exc)) from exc


# First 180 characters on one line, with an ellipsis when the content is longer.
PLAIN_SNIPPET = (
    "CASE WHEN length(m.content) > 180 "
    "THEN rtrim(substr(replace(m.content, char(10), ' '), 1, 180)) || '…' "
    "ELSE replace(m.content, char(10), ' ') END"
)


class MemoryService:
    def __init__(
        self,
        database: Database,
        same_as: SameAs | None = None,
        *,
        batch_same_as: SameAs | None = None,
        parallel: int = 6,
        backup_dir: Path | None = None,
    ) -> None:
        self.db = database
        self.same_as = same_as
        # Import checks run many calls at once, so they may be given a more patient judge.
        self.batch_same_as = batch_same_as
        self.parallel = max(1, parallel)
        self.backup_dir = backup_dir

    # ---------------- reads ----------------

    def get(self, memory_id: str) -> Memory:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            raise NotFound(f"memory {memory_id} does not exist")
        return _row_to_memory(row)

    def recent(self, limit: int = 20) -> list[Memory]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at > ?) "
                "AND superseded_by IS NULL ORDER BY updated_at DESC LIMIT ?",
                (to_iso(utcnow()), limit),
            ).fetchall()
        return [_row_to_memory(row) for row in rows]

    def search(
        self,
        query: str = "",
        *,
        scope: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        file: str | None = None,
        limit: int = 10,
        include_superseded: bool = False,
    ) -> SearchResults:
        """Best matches first. Memories with every word come before ones with only some."""
        limit = max(1, min(int(limit), 50))
        where, params = _filters(scope, kind, tag, file, include_superseded)
        fts = _fts_query(query)
        matched: Literal["all", "any"] = "all"
        with self.db.connect() as conn:
            if fts:
                rows = self._fts_rows(conn, fts, where, params, limit)
                total = (
                    len(rows) if len(rows) < limit else self._count_fts(conn, fts, where, params)
                )
                loose = _fts_query(query, any_word=True)
                if loose and len(rows) < min(limit, ANY_WORDS_BELOW):
                    seen = {row["id"] for row in rows}
                    extra = [
                        row
                        for row in self._fts_rows(conn, loose, where, params, limit)
                        if row["id"] not in seen
                    ][: limit - len(rows)]
                    if extra:
                        rows = [*rows, *extra]
                        total = self._count_fts(conn, loose, where, params)
                        matched = "any"
            else:
                sql = (
                    f"SELECT m.*, {PLAIN_SNIPPET} AS snippet "
                    f"FROM memories m WHERE {' AND '.join(where)} "
                    "ORDER BY m.updated_at DESC LIMIT ?"
                )
                rows = conn.execute(sql, [*params, limit]).fetchall()
                total = self._count_plain(conn, where, params)
        return SearchResults(
            total=total, results=[_row_to_summary(row) for row in rows], matched=matched
        )

    def page(
        self,
        *,
        query: str = "",
        scope: str | None = None,
        kind: str | None = None,
        tag: str | None = None,
        file: str | None = None,
        sort: str = "updated",
        direction: Literal["asc", "desc"] = "desc",
        page: int = 1,
        per_page: int = 20,
        include_superseded: bool = True,
    ) -> Page:
        page = max(1, int(page))
        per_page = max(1, min(int(per_page), 100))
        order_column = SORT_FIELDS.get(sort, "updated_at")
        order = "DESC" if direction == "desc" else "ASC"
        where, params = _filters(scope, kind, tag, file, include_superseded)
        offset = (page - 1) * per_page
        matched: Literal["all", "any"] = "all"

        fts = _fts_query(query)
        with self.db.connect() as conn:
            if fts:
                total = self._count_fts(conn, fts, where, params)
                loose = _fts_query(query, any_word=True)
                if not total and loose:
                    fts, matched = loose, "any"
                    total = self._count_fts(conn, fts, where, params)
                rows = self._fts_rows(conn, fts, where, params, per_page, offset)
            else:
                total = self._count_plain(conn, where, params)
                sql = (
                    f"SELECT m.*, {PLAIN_SNIPPET} AS snippet "
                    f"FROM memories m WHERE {' AND '.join(where)} "
                    f"ORDER BY m.{order_column} {order} LIMIT ? OFFSET ?"
                )
                rows = conn.execute(sql, [*params, per_page, offset]).fetchall()

        return Page(
            total=total,
            page=page,
            per_page=per_page,
            pages=max(1, math.ceil(total / per_page)) if total else 1,
            results=[_row_to_summary(row) for row in rows],
            matched=matched,
        )

    def facets(self) -> dict[str, list[str]]:
        with self.db.connect() as conn:
            scopes = [
                row[0] for row in conn.execute("SELECT DISTINCT scope FROM memories ORDER BY scope")
            ]
            kinds = [
                row[0] for row in conn.execute("SELECT DISTINCT kind FROM memories ORDER BY kind")
            ]
            raw_tags = [row[0] for row in conn.execute("SELECT tags FROM memories")]
        tags: dict[str, None] = {}
        for value in raw_tags:
            for tag in split_tags(value):
                tags.setdefault(tag, None)
        return {"scopes": scopes, "kinds": kinds, "tags": list(tags)[: MAX_TAGS * 10]}

    # ---------------- writes ----------------

    def write(self, request: WriteRequest, check: WriteCheck | None = None) -> WriteResult:
        """Store a memory unless it repeats or contradicts one in the same scope.

        ``check`` is a model verdict computed beforehand (imports run them in parallel);
        when it is None the optional model is asked here.
        """
        now_dt = utcnow()
        now = to_iso(now_dt)
        digest = content_hash(request.content)
        title = (request.title or derive_title(request.content)).strip() or "Untitled memory"
        expires_at = request.expires_at
        ttl_days = request.ttl_days
        if ttl_days is None and request.kind == "note" and request.source != "ui":
            ttl_days = NOTE_TTL_DAYS
        if expires_at is None and ttl_days:
            expires_at = now_dt + timedelta(days=ttl_days)
        body = without_origin(request.content) if request.source == "import" else request.content
        supersedes = list(dict.fromkeys(request.supersedes))
        if check is None:
            check = WriteCheck()
            if not request.allow_similar and self.same_as is not None:
                check = self._semantic_check(
                    request.scope, title, body, digest, now, exclude=supersedes
                )
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if supersedes:
                    found = {
                        row["id"]
                        for row in conn.execute(
                            f"SELECT id FROM memories WHERE id IN ({_marks(supersedes)})",
                            supersedes,
                        )
                    }
                    missing = [item for item in supersedes if item not in found]
                    if missing:
                        raise NotFound(f"memory {missing[0]} does not exist")
                existing = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? AND content_hash = ?",
                    (request.scope, digest),
                ).fetchone()
                if existing is not None:
                    replaced = self._supersede(conn, supersedes, existing["id"])
                    conn.execute("COMMIT")
                    memory = _row_to_memory(existing)
                    return WriteResult(
                        id=memory.id,
                        action="unchanged",
                        revision=memory.revision,
                        memory=memory,
                        superseded=replaced,
                    )

                other_scopes: list[str] = []
                if not request.allow_similar:
                    matches = self._similar(
                        conn, request.scope, title, body, now, exclude=supersedes
                    )
                    flagged = [
                        memory
                        for memory in self._live_by_ids(
                            conn, check.same + check.conflicts, now, limit=None
                        )
                        if memory.id not in supersedes
                    ]
                    local = {m.id for m in flagged if m.scope == request.scope}
                    if not matches:
                        matches = [m for m in flagged if m.id in check.same and m.id in local]
                    if matches:
                        conn.execute("COMMIT")
                        best = matches[0]
                        return WriteResult(
                            id=best.id,
                            action="similar",
                            revision=best.revision,
                            memory=best,
                            similar=[memory.id for memory in matches],
                        )
                    conflicts = [m for m in flagged if m.id in check.conflicts and m.id in local]
                    if conflicts:
                        conn.execute("COMMIT")
                        best = conflicts[0]
                        ids = [memory.id for memory in conflicts]
                        return WriteResult(
                            id=best.id,
                            action="conflict",
                            revision=best.revision,
                            memory=best,
                            conflicts=ids,
                            conflict_reasons={
                                key: value for key, value in check.reasons.items() if key in ids
                            },
                        )
                    lexical = self._similar(
                        conn, request.scope, title, body, now, other_scopes=True
                    )
                    other_scopes = list(
                        dict.fromkeys(
                            [m.id for m in lexical] + [m.id for m in flagged if m.id not in local]
                        )
                    )

                memory_id = str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO memories (id, scope, kind, title, content, tags, files, source, "
                    "content_hash, revision, created_at, updated_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (
                        memory_id,
                        request.scope,
                        request.kind,
                        title,
                        request.content,
                        normalize_tags(request.tags),
                        json.dumps(request.files),
                        request.source,
                        digest,
                        now,
                        now,
                        to_iso(expires_at),
                    ),
                )
                replaced = self._supersede(conn, supersedes, memory_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        memory = _row_to_memory(row)  # type: ignore[arg-type]
        return WriteResult(
            id=memory.id,
            action="created",
            revision=memory.revision,
            memory=memory,
            other_scopes=other_scopes,
            superseded=replaced,
        )

    def update(self, memory_id: str, request: UpdateRequest) -> Memory:
        """Change a memory; the previous version is kept in its history.

        Setting only ``superseded_by`` does not create a new revision.
        """
        now = to_iso(utcnow())
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
                if row is None:
                    raise NotFound(f"memory {memory_id} does not exist")
                if (
                    request.expected_revision is not None
                    and request.expected_revision != row["revision"]
                ):
                    raise Conflict(
                        f"memory {memory_id} was changed elsewhere "
                        f"(expected revision {request.expected_revision}, found {row['revision']})"
                    )

                pointer = row["superseded_by"]
                if request.superseded_by is not None:
                    pointer = self._check_successor(
                        conn, memory_id, request.superseded_by.strip() or None
                    )
                content = request.content if request.content is not None else row["content"]
                title = request.title if request.title is not None else row["title"]
                title = title.strip() or derive_title(content)
                kind = request.kind or row["kind"]
                scope = request.scope or row["scope"]
                tags = row["tags"] if request.tags is None else normalize_tags(request.tags)
                files = row["files"] if request.files is None else json.dumps(request.files)
                digest = content_hash(content)
                fields = (scope, kind, title, content, tags, files)
                unchanged = fields == tuple(
                    row[name] for name in ("scope", "kind", "title", "content", "tags", "files")
                )

                if unchanged:
                    if pointer != row["superseded_by"]:
                        conn.execute(
                            "UPDATE memories SET superseded_by = ? WHERE id = ?",
                            (pointer, memory_id),
                        )
                    conn.execute("COMMIT")
                else:
                    clash = conn.execute(
                        "SELECT id FROM memories WHERE scope = ? AND content_hash = ? AND id <> ?",
                        (scope, digest, memory_id),
                    ).fetchone()
                    if clash is not None:
                        raise ValidationError(
                            f"an identical memory already exists in scope {scope!r} ({clash['id']})"
                        )
                    _snapshot(conn, row, "update", now)
                    conn.execute(
                        "UPDATE memories SET scope = ?, kind = ?, title = ?, content = ?, "
                        "tags = ?, files = ?, content_hash = ?, superseded_by = ?, "
                        "revision = revision + 1, updated_at = ? WHERE id = ?",
                        (*fields, digest, pointer, now, memory_id),
                    )
                    conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return _row_to_memory(row)  # type: ignore[arg-type]

    def delete(self, memory_id: str) -> DeleteResult:
        if not self.delete_many([memory_id]):
            raise NotFound(f"memory {memory_id} does not exist")
        return DeleteResult(id=memory_id, deleted=True)

    def purge_expired(self) -> int:
        with self.db.connect() as conn:
            cursor = conn.execute(
                "DELETE FROM memories WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (to_iso(utcnow()),),
            )
        return cursor.rowcount

    # ---------------- history ----------------

    def history(self, memory_id: str) -> list[MemoryRevision]:
        """Saved earlier versions of a memory, newest first."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_revisions WHERE memory_id = ? ORDER BY id DESC",
                (memory_id,),
            ).fetchall()
            if (
                not rows
                and not conn.execute("SELECT 1 FROM memories WHERE id = ?", (memory_id,)).fetchone()
            ):
                raise NotFound(f"memory {memory_id} does not exist and has no history")
        return [_row_to_revision(row) for row in rows]

    def replaced_by(self, memory_id: str) -> list[Memory]:
        """Memories marked as superseded by this one."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE superseded_by = ? ORDER BY updated_at DESC",
                (memory_id,),
            ).fetchall()
        return [_row_to_memory(row) for row in rows]

    def deleted_memories(self, limit: int = 20) -> list[DeletedMemory]:
        """Recently deleted or merged-away memories that can still be restored."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT r.* FROM memory_revisions r "
                "WHERE r.id = (SELECT MAX(id) FROM memory_revisions WHERE memory_id = r.memory_id) "
                "AND r.change IN ('delete', 'merge') "
                "AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.id = r.memory_id) "
                "ORDER BY r.id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            DeletedMemory(
                memory_id=row["memory_id"],
                revision=row["revision"],
                scope=row["scope"],
                title=row["title"],
                deleted_at=from_iso(row["changed_at"]),  # type: ignore[arg-type]
            )
            for row in rows
        ]

    def restore(self, memory_id: str, revision: int) -> Memory:
        """Bring back a saved version, re-creating the memory if it was deleted."""
        now = to_iso(utcnow())
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                saved = conn.execute(
                    "SELECT * FROM memory_revisions WHERE memory_id = ? AND revision = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (memory_id, revision),
                ).fetchone()
                if saved is None:
                    raise NotFound(f"memory {memory_id} has no saved revision {revision}")
                digest = content_hash(saved["content"])
                clash = conn.execute(
                    "SELECT id FROM memories WHERE scope = ? AND content_hash = ? AND id <> ?",
                    (saved["scope"], digest, memory_id),
                ).fetchone()
                if clash is not None:
                    raise ValidationError(
                        f"an identical memory already exists in scope {saved['scope']!r} "
                        f"({clash['id']})"
                    )
                fields = (
                    saved["scope"],
                    saved["kind"],
                    saved["title"],
                    saved["content"],
                    saved["tags"],
                    saved["files"],
                    digest,
                )
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
                if row is not None:
                    _snapshot(conn, row, "restore", now)
                    conn.execute(
                        "UPDATE memories SET scope = ?, kind = ?, title = ?, content = ?, "
                        "tags = ?, files = ?, content_hash = ?, revision = revision + 1, "
                        "updated_at = ? WHERE id = ?",
                        (*fields, now, memory_id),
                    )
                else:
                    top = conn.execute(
                        "SELECT MAX(revision) FROM memory_revisions WHERE memory_id = ?",
                        (memory_id,),
                    ).fetchone()[0]
                    pointer = saved["superseded_by"]
                    if (
                        pointer
                        and not conn.execute(
                            "SELECT 1 FROM memories WHERE id = ?", (pointer,)
                        ).fetchone()
                    ):
                        pointer = None
                    expires_at = saved["expires_at"]
                    if expires_at and expires_at <= now:
                        expires_at = None
                    conn.execute(
                        "INSERT INTO memories (id, scope, kind, title, content, tags, files, "
                        "content_hash, source, revision, created_at, updated_at, expires_at, "
                        "superseded_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            memory_id,
                            *fields,
                            saved["source"],
                            top + 1,
                            saved["created_at"],
                            now,
                            expires_at,
                            pointer,
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return _row_to_memory(row)  # type: ignore[arg-type]

    def prune_history(self, days: int) -> int:
        """Forget saved versions older than ``days``; 0 keeps them forever."""
        if days <= 0:
            return 0
        cutoff = to_iso(utcnow() - timedelta(days=days))
        with self.db.connect() as conn:
            cursor = conn.execute("DELETE FROM memory_revisions WHERE changed_at < ?", (cutoff,))
        return cursor.rowcount

    def set_superseded(self, memory_ids: list[str], successor_id: str) -> list[str]:
        """Mark memories as replaced by ``successor_id``; returns the ids that were marked."""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if not conn.execute(
                    "SELECT 1 FROM memories WHERE id = ?", (successor_id,)
                ).fetchone():
                    raise NotFound(f"memory {successor_id} does not exist")
                marked = self._supersede(conn, list(dict.fromkeys(memory_ids)), successor_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return marked

    # ---------------- cleanup ----------------

    def live_memories(
        self, scope: str | None = None, *, include_superseded: bool = False
    ) -> list[Memory]:
        sql = "SELECT * FROM memories WHERE (expires_at IS NULL OR expires_at > ?)"
        params: list[object] = [to_iso(utcnow())]
        if not include_superseded:
            sql += " AND superseded_by IS NULL"
        if scope:
            sql += " AND scope = ?"
            params.append(scope)
        with self.db.connect() as conn:
            return [_row_to_memory(row) for row in conn.execute(sql, params)]

    def review_candidates(
        self, scope: str | None = None, limit: int = REVIEW_LIMIT
    ) -> ReviewCandidates:
        now = utcnow()
        memories = self.live_memories(scope)

        groups = duplicate_groups(memories)
        review: list[ReviewItem] = []
        for memory in memories:
            reasons = review_reasons(memory, now)
            if reasons:
                review.append(ReviewItem(memory=memory, reasons=reasons))
        review.sort(key=_review_item_key)
        return ReviewCandidates(
            duplicates=groups[:limit],
            review=review[:limit],
            duplicates_total=len(groups),
            review_total=len(review),
        )

    def mark_reviewed(self, memory_ids: list[str]) -> int:
        ids = list(dict.fromkeys(memory_ids))
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        with self.db.connect() as conn:
            cursor = conn.execute(
                f"UPDATE memories SET reviewed_at = ? WHERE id IN ({marks})",
                [to_iso(utcnow()), *ids],
            )
        return cursor.rowcount

    def record_use(self, memory_ids: list[str]) -> None:
        ids = list(dict.fromkeys(memory_ids))
        if not ids:
            return
        marks = ",".join("?" for _ in ids)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE memories SET last_used_at = ?, use_count = use_count + 1 "
                f"WHERE id IN ({marks})",
                [to_iso(utcnow()), *ids],
            )

    def delete_many(self, memory_ids: list[str]) -> int:
        ids = list(dict.fromkeys(memory_ids))
        if not ids:
            return 0
        now = to_iso(utcnow())
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    f"SELECT * FROM memories WHERE id IN ({_marks(ids)})", ids
                ).fetchall()
                for row in rows:
                    _snapshot(conn, row, "delete", now)
                conn.execute(f"DELETE FROM memories WHERE id IN ({_marks(ids)})", ids)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return len(rows)

    def merge(self, keep_id: str, memory_ids: list[str]) -> Memory:
        """Keep one memory, fold the others' tags and files into it, and delete the others."""
        others = [memory_id for memory_id in dict.fromkeys(memory_ids) if memory_id != keep_id]
        now = to_iso(utcnow())
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                keep = conn.execute("SELECT * FROM memories WHERE id = ?", (keep_id,)).fetchone()
                if keep is None:
                    raise NotFound(f"memory {keep_id} does not exist")
                tags = split_tags(keep["tags"])
                files = _row_files(keep)
                if others:
                    marks = _marks(others)
                    for row in conn.execute(
                        f"SELECT * FROM memories WHERE id IN ({marks})", others
                    ).fetchall():
                        _snapshot(conn, row, "merge", now)
                        tags.extend(split_tags(row["tags"]))
                        files.extend(_row_files(row))
                    conn.execute(f"DELETE FROM memories WHERE id IN ({marks})", others)
                    conn.execute(
                        f"UPDATE memories SET superseded_by = ? WHERE superseded_by IN ({marks})",
                        [keep_id, *others],
                    )
                    conn.execute(
                        "UPDATE memories SET superseded_by = NULL WHERE id = ? "
                        "AND superseded_by = ?",
                        (keep_id, keep_id),
                    )
                merged_tags = normalize_tags(tags)
                merged_files = json.dumps(normalize_files(files))
                if merged_tags != keep["tags"] or merged_files != keep["files"]:
                    _snapshot(conn, keep, "merge", now)
                    conn.execute(
                        "UPDATE memories SET tags = ?, files = ?, revision = revision + 1, "
                        "updated_at = ? WHERE id = ?",
                        (merged_tags, merged_files, now, keep_id),
                    )
                conn.execute("UPDATE memories SET reviewed_at = ? WHERE id = ?", (now, keep_id))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (keep_id,)).fetchone()
        return _row_to_memory(row)  # type: ignore[arg-type]

    # ---------------- import ----------------

    def import_preview(self, text: str, default_scope: str = "meetings") -> list[ImportPreview]:
        """Validate pasted memories and say which are new, saved, similar, or contradicting."""
        now = to_iso(utcnow())
        items: list[ImportPreview] = []
        seen: set[tuple[str, str]] = set()
        with self.db.connect() as conn:
            for index, entry in enumerate(parse_import(text)):
                try:
                    request = import_request(entry, default_scope)
                except ValidationError as exc:
                    items.append(ImportPreview(index=index, status="invalid", error=str(exc)))
                    continue
                digest = content_hash(request.content)
                key = (request.scope, digest)
                title = request.title or derive_title(request.content)
                if key in seen:
                    items.append(ImportPreview(index=index, status="repeat", request=request))
                    continue
                seen.add(key)
                row = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? AND content_hash = ?", key
                ).fetchone()
                if row is not None:
                    status, matches = "exists", [_row_to_memory(row)]
                else:
                    body = without_origin(request.content)
                    matches = self._similar(conn, request.scope, title, body, now)
                    status = "similar" if matches else "new"
                items.append(
                    ImportPreview(
                        index=index,
                        status=status,  # type: ignore[arg-type]
                        request=request,
                        matches=matches[:3],
                    )
                )
        fresh = [item for item in items if item.status == "new" and item.request is not None]
        checks = self._semantic_checks([item.request for item in fresh])  # type: ignore[misc]
        with self.db.connect() as conn:
            for item, check in zip(fresh, checks, strict=True):
                scope = item.request.scope  # type: ignore[union-attr]
                local = [
                    memory
                    for memory in self._live_by_ids(conn, check.same + check.conflicts, now)
                    if memory.scope == scope
                ]
                same = [memory for memory in local if memory.id in check.same]
                conflicts = [memory for memory in local if memory.id in check.conflicts]
                if same:
                    item.status, item.matches = "similar", same[:3]
                elif conflicts:
                    item.status, item.matches = "conflict", conflicts[:3]
                    item.reasons = {
                        memory.id: check.reasons[memory.id]
                        for memory in conflicts
                        if memory.id in check.reasons
                    }
        return items

    def import_items(
        self,
        text: str,
        default_scope: str = "meetings",
        *,
        picks: set[int] | None = None,
        allow_similar: bool = False,
        supersedes: dict[int, list[str]] | None = None,
    ) -> ImportResult:
        """Write the chosen entries (all when picks is None); invalid ones are counted.

        ``supersedes`` maps an entry index to outdated memories that entry replaces.
        """
        counts = {"created": 0, "unchanged": 0, "similar": 0, "conflict": 0, "invalid": 0}
        requests: list[WriteRequest] = []
        for index, entry in enumerate(parse_import(text)):
            if picks is not None and index not in picks:
                continue
            try:
                request = import_request(entry, default_scope)
            except ValidationError:
                counts["invalid"] += 1
                continue
            replaced = (supersedes or {}).get(index, [])
            requests.append(
                request.model_copy(update={"allow_similar": allow_similar, "supersedes": replaced})
            )
        if allow_similar:
            checks = [WriteCheck() for _ in requests]
        else:
            checks = self._semantic_checks(requests)
        results: list[WriteResult] = []
        for request, check in zip(requests, checks, strict=True):
            result = self.write(request, check)
            counts[result.action] = counts.get(result.action, 0) + 1
            results.append(result)
        return ImportResult(**counts, results=results)

    # ---------------- AI suggestions ----------------

    def replace_suggestions(
        self, scope: str | None, items: list[dict[str, object]], origin: str = "review"
    ) -> int:
        """Store fresh results of one AI job, replacing that job's earlier ones for the scope."""
        now = to_iso(utcnow())
        rows = [
            (
                item["scope"],
                item["action"],
                json.dumps(item["revisions"]),
                item["keep_id"],
                item["content"],
                item["reason"],
                now,
                origin,
            )
            for item in items
        ]
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if scope:
                    conn.execute(
                        "DELETE FROM ai_suggestions WHERE scope = ? AND origin = ?",
                        (scope, origin),
                    )
                else:
                    conn.execute("DELETE FROM ai_suggestions WHERE origin = ?", (origin,))
                conn.executemany(
                    "INSERT INTO ai_suggestions "
                    "(scope, action, revisions, keep_id, content, reason, created_at, origin) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return len(rows)

    def suggestions(self, scope: str | None = None) -> list[Suggestion]:
        """Pending AI suggestions; ones whose memories changed since the review are dropped."""
        sql = "SELECT * FROM ai_suggestions"
        params: list[object] = []
        if scope:
            sql += " WHERE scope = ?"
            params.append(scope)
        result: list[Suggestion] = []
        stale: list[int] = []
        with self.db.connect() as conn:
            for row in conn.execute(f"{sql} ORDER BY id", params).fetchall():
                memories = self._current(conn, json.loads(row["revisions"]))
                if memories is None:
                    stale.append(row["id"])
                    continue
                result.append(
                    Suggestion(
                        id=row["id"],
                        scope=row["scope"],
                        action=row["action"],
                        reason=row["reason"],
                        keep_id=row["keep_id"],
                        content=row["content"],
                        memories=memories,
                        created_at=from_iso(row["created_at"]),
                        origin=row["origin"],
                    )
                )
            if stale:
                marks = ",".join("?" for _ in stale)
                conn.execute(f"DELETE FROM ai_suggestions WHERE id IN ({marks})", stale)
        return result

    def dismiss_suggestion(self, suggestion_id: int) -> bool:
        """Drop a suggestion. A dismissed conflict marks its memories reviewed, so the
        contradiction check skips the pair until one of them changes."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT action, revisions FROM ai_suggestions WHERE id = ?", (suggestion_id,)
            ).fetchone()
            conn.execute("DELETE FROM ai_suggestions WHERE id = ?", (suggestion_id,))
        if row is None:
            return False
        if row["action"] == "conflict":
            self.mark_reviewed(list(json.loads(row["revisions"])))
        return True

    def apply_suggestion(self, suggestion_id: int, keep_id: str | None = None) -> str:
        """Apply one AI suggestion and return a short message for the user.

        A conflict is applied by marking every other memory as replaced by the current one
        (``keep_id``, or the one the model picked).
        """
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM ai_suggestions WHERE id = ?", (suggestion_id,)
            ).fetchone()
            if row is None:
                raise NotFound("that suggestion was already handled")
            revisions = json.loads(row["revisions"])
            current = keep_id or row["keep_id"]
            if row["action"] == "conflict" and current not in revisions:
                raise ValidationError(
                    "choose which memory is current, or resolve the conflict by editing"
                )
            memories = self._current(conn, revisions)
            conn.execute("DELETE FROM ai_suggestions WHERE id = ?", (suggestion_id,))
        if memories is None:
            raise Conflict("the memories changed after the review; run it again")
        ids = [memory.id for memory in memories]
        if row["action"] == "conflict":
            older = [memory_id for memory_id in ids if memory_id != current]
            self.set_superseded(older, current)
            self.mark_reviewed(ids)
            kept = next(memory for memory in memories if memory.id == current)
            noun = "memory" if len(older) == 1 else "memories"
            return f"Marked {len(older)} {noun} as replaced by “{kept.title}”"
        if row["action"] == "delete":
            self.delete_many(ids)
            return f"Deleted “{memories[0].title}”"
        if row["action"] == "rewrite":
            memory = self.update(
                ids[0],
                UpdateRequest(
                    content=row["content"],
                    title=_retitle(memories[0], row["content"]),
                    expected_revision=memories[0].revision,
                ),
            )
            self.mark_reviewed([memory.id])
            return f"Rewrote “{memory.title}”"
        keep = row["keep_id"] if row["keep_id"] in ids else ids[0]
        memory = self.merge(keep, ids)
        if row["content"]:
            memory = self.update(
                keep,
                UpdateRequest(content=row["content"], title=_retitle(memory, row["content"])),
            )
        removed = len(ids) - 1
        return f"Merged {removed} memor{'y' if removed == 1 else 'ies'} into “{memory.title}”"

    def apply_suggestions(self, scope: str | None = None) -> tuple[dict[str, int], int]:
        """Apply every pending delete, merge, and rewrite suggestion; contradictions are left.

        Returns applied counts per action and how many suggestions failed (stale or gone).
        """
        applied = {"delete": 0, "merge": 0, "rewrite": 0}
        failed = 0
        for item in self.suggestions(scope):
            if item.action not in applied:
                continue
            try:
                self.apply_suggestion(item.id)
            except MemoryError:
                failed += 1
                continue
            applied[item.action] += 1
        return applied, failed

    def check_contradictions(
        self,
        judge: SameAs,
        scope: str | None = None,
        progress: Progress | None = None,
    ) -> tuple[int, int]:
        """Ask the model about each memory against its closest neighbours in the same scope.

        Conflicts are stored as suggestions (replacing the previous run's). Pairs reviewed
        since their last change are skipped. Returns (conflicts found, failed model calls).
        """
        now = to_iso(utcnow())
        jobs: list[tuple[Memory, list[Memory]]] = []
        asked: set[frozenset[str]] = set()
        with self.db.connect() as conn:
            for memory in self.live_memories(scope):
                neighbours = []
                for other in self._candidates(
                    conn, memory.scope, memory.title, memory.content, now, exclude=[memory.id]
                ):
                    pair = frozenset((memory.id, other.id))
                    if pair in asked or (
                        _reviewed_since_change(memory) and _reviewed_since_change(other)
                    ):
                        continue
                    asked.add(pair)
                    neighbours.append(other)
                if neighbours:
                    jobs.append((memory, neighbours))

        found: dict[frozenset[str], dict[str, object]] = {}
        failed = 0
        if progress:
            progress(0, len(jobs))
        with ThreadPoolExecutor(max_workers=self.parallel) as pool:
            futures = [
                pool.submit(judge, memory.title, memory.content, neighbours)
                for memory, neighbours in jobs
            ]
            for done, ((memory, neighbours), future) in enumerate(
                zip(jobs, futures, strict=True), start=1
            ):
                try:
                    check = future.result()
                except Exception:
                    logger.warning("contradiction check of %s failed", memory.id, exc_info=True)
                    failed += 1
                else:
                    by_id = {other.id: other for other in neighbours}
                    for other_id in check.conflicts:
                        pair = frozenset((memory.id, other_id))
                        if other_id not in by_id or pair in found:
                            continue
                        current = check.current.get(other_id)
                        keep = {"new": memory.id, "existing": other_id}.get(current or "")
                        pair_memories = [memory, by_id[other_id]]
                        found[pair] = {
                            "scope": memory.scope,
                            "action": "conflict",
                            "revisions": {item.id: item.revision for item in pair_memories},
                            "keep_id": keep,
                            "content": None,
                            "reason": check.reasons.get(other_id)
                            or "These memories contradict each other.",
                        }
                if progress:
                    progress(done, len(jobs))
        if jobs and failed == len(jobs):
            raise RuntimeError("every model call failed; check the AI settings and logs")
        self.replace_suggestions(scope, list(found.values()), origin="contradictions")
        return len(found), failed

    # ---------------- backups ----------------

    @staticmethod
    def backups(directory: Path) -> list[Path]:
        """Backup files in the directory, oldest first."""
        return sorted(directory.glob(BACKUP_PATTERN)) if directory.is_dir() else []

    def backup(self, directory: Path, keep: int) -> Path:
        """Copy the live database to a timestamped file and drop all but the newest ``keep``."""
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"memory-{utcnow():%Y%m%d-%H%M%S}.db"
        with self.db.connect() as conn:
            copy = sqlite3.connect(target)
            try:
                conn.backup(copy)
            finally:
                copy.close()
        target.chmod(0o600)
        existing = self.backups(directory)
        for old in existing[: max(0, len(existing) - max(1, keep))]:
            old.unlink(missing_ok=True)
        return target

    def backup_if_due(self, directory: Path, keep: int, interval_hours: float) -> Path | None:
        """Back up when the newest backup is older than the interval; ``keep`` 0 disables."""
        if keep <= 0:
            return None
        existing = self.backups(directory)
        if existing:
            age = utcnow().timestamp() - existing[-1].stat().st_mtime
            if age < interval_hours * 3600:
                return None
        return self.backup(directory, keep)

    def stats(self) -> dict[str, object]:
        with self.db.connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            by_scope = {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT scope, COUNT(*) FROM memories GROUP BY scope ORDER BY scope"
                )
            }
            latest = conn.execute("SELECT MAX(updated_at) FROM memories").fetchone()[0]
            superseded = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE superseded_by IS NOT NULL"
            ).fetchone()[0]
            revisions = conn.execute("SELECT COUNT(*) FROM memory_revisions").fetchone()[0]
            size = self.db.path.stat().st_size if self.db.path.exists() else 0
        last_backup = None
        if self.backup_dir is not None:
            existing = self.backups(self.backup_dir)
            if existing:
                last_backup = datetime.fromtimestamp(existing[-1].stat().st_mtime, UTC)
        return {
            "total": total,
            "by_scope": by_scope,
            "latest_update": from_iso(latest),
            "database_bytes": size,
            "superseded": superseded,
            "saved_versions": revisions,
            "last_backup": last_backup,
        }

    # ---------------- helpers ----------------

    def _semantic_checks(self, requests: list[WriteRequest]) -> list[WriteCheck]:
        """Model verdicts for many writes at once, asked in parallel."""
        if self.same_as is None or not requests:
            return [WriteCheck() for _ in requests]
        now = to_iso(utcnow())

        def check(request: WriteRequest) -> WriteCheck:
            title = (request.title or derive_title(request.content)).strip()
            body = request.content
            if request.source == "import":
                body = without_origin(body)
            return self._semantic_check(
                request.scope,
                title,
                body,
                content_hash(request.content),
                now,
                exclude=request.supersedes,
                judge=self.batch_same_as,
            )

        with ThreadPoolExecutor(max_workers=min(self.parallel, len(requests))) as pool:
            return list(pool.map(check, requests))

    def _semantic_check(
        self,
        scope: str,
        title: str,
        content: str,
        digest: str,
        now: str,
        *,
        exclude: Collection[str] = (),
        judge: SameAs | None = None,
    ) -> WriteCheck:
        """Ask the optional model whether the new text repeats or contradicts memories.

        Candidates come from the target scope and, for a warning only, from other scopes.
        A failing model never blocks the write.
        """
        if self.same_as is None:
            return WriteCheck()
        same_as = judge or self.same_as
        with self.db.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM memories WHERE scope = ? AND content_hash = ?", (scope, digest)
            ).fetchone():
                return WriteCheck()
            if self._similar(conn, scope, title, content, now, exclude=exclude):
                return WriteCheck()
            candidates = self._candidates(conn, scope, title, content, now, exclude=exclude)
            candidates += self._candidates(
                conn,
                scope,
                title,
                content,
                now,
                other_scopes=True,
                limit=CROSS_SCOPE_CANDIDATES,
                exclude=exclude,
            )
        if not candidates:
            return WriteCheck()
        try:
            return same_as(title, content, candidates)
        except Exception:
            logger.warning("semantic duplicate check failed; storing anyway", exc_info=True)
            return WriteCheck()

    @staticmethod
    def _candidates(
        conn: sqlite3.Connection,
        scope: str,
        title: str,
        content: str,
        now: str,
        *,
        other_scopes: bool = False,
        limit: int = SEMANTIC_CANDIDATES,
        exclude: Collection[str] = (),
    ) -> list[Memory]:
        """Current memories in the scope (or outside it) sharing the most distinctive words."""
        words = sorted(tokens(title, content), key=_word_weight, reverse=True)[:16]
        if not words:
            return []
        skip = list(exclude)
        rows = conn.execute(
            "SELECT m.* FROM memories_fts JOIN memories m ON m.rowid = memories_fts.rowid "
            f"WHERE memories_fts MATCH ? AND m.scope {'!=' if other_scopes else '='} ? "
            "AND (m.expires_at IS NULL OR m.expires_at > ?) AND m.superseded_by IS NULL "
            f"AND m.id NOT IN ({_marks(skip)}) "
            "ORDER BY bm25(memories_fts, 4.0, 1.0, 2.0) LIMIT ?",
            (" OR ".join(f'"{word}"' for word in words), scope, now, *skip, limit),
        ).fetchall()
        return [_row_to_memory(row) for row in rows]

    @staticmethod
    def _live_by_ids(
        conn: sqlite3.Connection, memory_ids: list[str], now: str, *, limit: int | None = 5
    ) -> list[Memory]:
        found: list[Memory] = []
        for memory_id in dict.fromkeys(memory_ids):
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND (expires_at IS NULL OR expires_at > ?)",
                (memory_id, now),
            ).fetchone()
            if row is not None:
                found.append(_row_to_memory(row))
        return found if limit is None else found[:limit]

    @staticmethod
    def _supersede(conn: sqlite3.Connection, memory_ids: list[str], successor_id: str) -> list[str]:
        """Point memories at their successor; the successor stops pointing at any of them."""
        ids = [memory_id for memory_id in memory_ids if memory_id != successor_id]
        if not ids:
            return []
        conn.execute(
            f"UPDATE memories SET superseded_by = ? WHERE id IN ({_marks(ids)})",
            [successor_id, *ids],
        )
        conn.execute(
            f"UPDATE memories SET superseded_by = NULL WHERE id = ? "
            f"AND superseded_by IN ({_marks(ids)})",
            [successor_id, *ids],
        )
        return ids

    @staticmethod
    def _check_successor(
        conn: sqlite3.Connection, memory_id: str, successor_id: str | None
    ) -> str | None:
        """Validate a superseded_by target: it must exist and must not lead back here."""
        if successor_id is None:
            return None
        if successor_id == memory_id:
            raise ValidationError("a memory cannot replace itself")
        current: str | None = successor_id
        for _ in range(MAX_SUPERSEDE_CHAIN):
            row = conn.execute(
                "SELECT superseded_by FROM memories WHERE id = ?", (current,)
            ).fetchone()
            if row is None:
                if current == successor_id:
                    raise NotFound(f"memory {successor_id} does not exist")
                break
            current = row["superseded_by"]
            if current is None:
                break
            if current == memory_id:
                raise ValidationError(f"memory {successor_id} is already replaced by this one")
        return successor_id

    @staticmethod
    def _current(conn: sqlite3.Connection, revisions: dict[str, int]) -> list[Memory] | None:
        """Return the memories if all still exist at the recorded revisions."""
        memories: list[Memory] = []
        for memory_id, revision in revisions.items():
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if row is None or row["revision"] != revision:
                return None
            memories.append(_row_to_memory(row))
        return memories

    @staticmethod
    def _similar(
        conn: sqlite3.Connection,
        scope: str,
        title: str,
        content: str,
        now: str,
        *,
        other_scopes: bool = False,
        exclude: Collection[str] = (),
    ) -> list[Memory]:
        """Return current memories in the scope (or outside it) overlapping the text."""
        new_words = tokens(title, content)
        scored: list[tuple[float, Memory]] = []
        for row in conn.execute(
            f"SELECT * FROM memories WHERE scope {'!=' if other_scopes else '='} ? "
            "AND (expires_at IS NULL OR expires_at > ?) AND superseded_by IS NULL",
            (scope, now),
        ):
            if row["id"] in exclude:
                continue
            score = similarity(new_words, tokens(row["title"], row["content"]))
            if score >= SIMILARITY_THRESHOLD:
                scored.append((score, _row_to_memory(row)))
        scored.sort(key=_first, reverse=True)
        return [memory for _, memory in scored[:5]]

    @staticmethod
    def _fts_rows(
        conn: sqlite3.Connection,
        fts: str,
        where: list[str],
        params: list[object],
        limit: int,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT m.*, snippet(memories_fts, 1, '[', ']', '…', 20) AS snippet, "
            "bm25(memories_fts, 4.0, 1.0, 2.0) AS rank FROM memories_fts "
            "JOIN memories m ON m.rowid = memories_fts.rowid "
            f"WHERE memories_fts MATCH ? AND {' AND '.join(where)} "
            "ORDER BY rank LIMIT ? OFFSET ?",
            [fts, *params, limit, offset],
        ).fetchall()

    @staticmethod
    def _count_plain(conn: sqlite3.Connection, where: list[str], params: list[object]) -> int:
        return conn.execute(
            f"SELECT COUNT(*) FROM memories m WHERE {' AND '.join(where)}", params
        ).fetchone()[0]

    @staticmethod
    def _count_fts(
        conn: sqlite3.Connection, fts: str, where: list[str], params: list[object]
    ) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM memories_fts JOIN memories m "
            f"ON m.rowid = memories_fts.rowid WHERE memories_fts MATCH ? AND {' AND '.join(where)}",
            [fts, *params],
        ).fetchone()[0]
