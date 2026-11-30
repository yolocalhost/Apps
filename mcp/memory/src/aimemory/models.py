"""Domain models shared by the MCP server, web UI, and JSON API."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

KIND = Literal["fact", "decision", "preference", "snippet", "note"]
SOURCE = Literal["copilot", "codex", "ui", "mcp", "import", "unknown"]

KINDS: tuple[str, ...] = ("fact", "decision", "preference", "snippet", "note")
MAX_TITLE = 200
MAX_CONTENT = 32_000
MAX_TAGS = 20
MAX_SCOPE = 80
MAX_FILES = 10
MAX_PATH = 300
MAX_SUPERSEDES = 10


def normalize_tags(tags: str | list[str] | None) -> str:
    """Return a canonical, comma-separated, de-duplicated tag list."""
    if tags is None:
        return ""
    items = tags.split(",") if isinstance(tags, str) else list(tags)
    seen: dict[str, None] = {}
    for item in items:
        clean = " ".join(item.strip().lower().split())
        if clean:
            seen.setdefault(clean[:40], None)
    return ",".join(list(seen)[:MAX_TAGS])


def normalize_files(value: Any) -> list[str]:
    """Return de-duplicated file paths with forward slashes and no "./" or ".." segments.

    Accepts a list or a string with one path per line (commas also separate).
    """
    if value is None:
        return []
    items = re.split(r"[\n,]", value) if isinstance(value, str) else list(value)
    seen: dict[str, None] = {}
    for item in items:
        path = str(item).strip().strip("`'\"").replace("\\", "/")
        path = re.sub(r"^(\./)+", "", path)
        if not path or len(path) > MAX_PATH or ".." in path.split("/"):
            continue
        seen.setdefault(path, None)
    return list(seen)[:MAX_FILES]


class Memory(BaseModel):
    id: str
    scope: str
    kind: KIND
    title: str
    content: str
    tags: list[str]
    files: list[str] = Field(default_factory=list)
    source: str
    revision: int
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    reviewed_at: datetime | None = None
    last_used_at: datetime | None = None
    use_count: int = 0
    superseded_by: str | None = None


class MemorySummary(BaseModel):
    id: str
    scope: str
    kind: KIND
    title: str
    snippet: str
    tags: list[str]
    files: list[str] = Field(default_factory=list)
    source: str
    revision: int
    updated_at: datetime
    superseded_by: str | None = None


class WriteRequest(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_CONTENT)
    title: str | None = Field(default=None, max_length=MAX_TITLE)
    kind: KIND = "note"
    scope: str = Field(default="default", min_length=1, max_length=MAX_SCOPE)
    tags: str | list[str] | None = None
    files: list[str] = Field(default_factory=list)
    source: SOURCE = "unknown"
    expires_at: datetime | None = None
    ttl_days: int | None = Field(default=None, ge=0, le=3650)
    allow_similar: bool = False
    supersedes: list[str] = Field(default_factory=list, max_length=MAX_SUPERSEDES)

    @field_validator("content")
    @classmethod
    def _content_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value.strip()

    @field_validator("scope")
    @classmethod
    def _scope_token(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("scope must not be blank")
        return clean

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: str | list[str] | None) -> str:
        return normalize_tags(value)

    @field_validator("files", mode="before")
    @classmethod
    def _files(cls, value: Any) -> list[str]:
        return normalize_files(value)


class UpdateRequest(BaseModel):
    expected_revision: int | None = None
    title: str | None = Field(default=None, max_length=MAX_TITLE)
    content: str | None = Field(default=None, max_length=MAX_CONTENT)
    kind: KIND | None = None
    scope: str | None = Field(default=None, min_length=1, max_length=MAX_SCOPE)
    tags: str | list[str] | None = None
    files: list[str] | None = None
    # "" clears the link; None leaves it unchanged.
    superseded_by: str | None = None

    @field_validator("content")
    @classmethod
    def _content_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("content must not be blank")
        return value.strip() if value is not None else None

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: str | list[str] | None) -> str | None:
        if value is None:
            return None
        return normalize_tags(value)

    @field_validator("files", mode="before")
    @classmethod
    def _files(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return normalize_files(value)


class WriteCheck(BaseModel):
    """Model verdict on a new memory: ids that repeat it and ids that contradict it."""

    same: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    reasons: dict[str, str] = Field(default_factory=dict)
    # Per conflicting id: "new" or "existing" when the model can tell which one is current.
    current: dict[str, str] = Field(default_factory=dict)


class WriteResult(BaseModel):
    id: str
    action: Literal["created", "unchanged", "updated", "similar", "conflict"]
    revision: int
    memory: Memory
    similar: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    conflict_reasons: dict[str, str] = Field(
        default_factory=dict, description="Why each listed memory contradicts the new one."
    )
    other_scopes: list[str] = Field(
        default_factory=list,
        description="Similar or contradicting memories in other scopes; a warning only.",
    )
    superseded: list[str] = Field(
        default_factory=list, description="Memories now marked as replaced by this one."
    )


class ImportItem(BaseModel):
    """One memory produced by an external assistant, before it becomes a WriteRequest."""

    content: str = Field(min_length=1, max_length=MAX_CONTENT)
    title: str | None = Field(default=None, max_length=MAX_TITLE)
    kind: KIND = "note"
    scope: str | None = Field(default=None, max_length=MAX_SCOPE)
    tags: str | list[str] | None = None
    ttl_days: int | None = Field(default=None, ge=0, le=3650)
    origin: str | None = Field(default=None, max_length=300)


class ImportPreview(BaseModel):
    index: int
    status: Literal["new", "exists", "similar", "conflict", "repeat", "invalid"]
    request: WriteRequest | None = None
    error: str | None = None
    matches: list[Memory] = Field(default_factory=list)
    reasons: dict[str, str] = Field(default_factory=dict)


class ImportResult(BaseModel):
    created: int
    unchanged: int
    similar: int
    invalid: int
    conflict: int = 0
    results: list[WriteResult] = Field(default_factory=list)


class ReviewItem(BaseModel):
    memory: Memory
    reasons: list[str]


class DuplicateGroup(BaseModel):
    similarity: float
    memories: list[Memory]


class ReviewCandidates(BaseModel):
    duplicates: list[DuplicateGroup]
    review: list[ReviewItem]
    duplicates_total: int
    review_total: int


class Suggestion(BaseModel):
    id: int
    scope: str
    action: Literal["merge", "conflict", "delete", "rewrite"]
    reason: str
    keep_id: str | None = None
    content: str | None = None
    memories: list[Memory]
    created_at: datetime
    origin: Literal["review", "contradictions"] = "review"


class SearchRequest(BaseModel):
    query: str = Field(default="", max_length=512)
    scope: str | None = None
    kind: str | None = None
    tag: str | None = None
    file: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


MATCH = Literal["all", "any"]


class SearchResults(BaseModel):
    total: int
    results: list[MemorySummary]
    matched: MATCH = Field(
        default="all",
        description='"any" when too few memories contain every word, so results that '
        "contain only some of the words were added after the full matches.",
    )


class Page(BaseModel):
    total: int
    page: int
    per_page: int
    pages: int
    results: list[MemorySummary]
    matched: MATCH = "all"


class MemoryRevision(BaseModel):
    """A previous version of a memory, saved before it was changed or deleted."""

    memory_id: str
    revision: int
    scope: str
    kind: KIND
    title: str
    content: str
    tags: list[str]
    files: list[str] = Field(default_factory=list)
    superseded_by: str | None = None
    change: Literal["update", "merge", "delete", "restore"]
    changed_at: datetime


class DeletedMemory(BaseModel):
    memory_id: str
    revision: int
    scope: str
    title: str
    deleted_at: datetime


class DeleteResult(BaseModel):
    id: str
    deleted: bool
