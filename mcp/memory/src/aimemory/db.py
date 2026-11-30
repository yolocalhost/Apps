"""SQLite access, migrations, and row mapping."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
MIGRATION_PATTERN = "*.sql"


class Database:
    """Thin wrapper that owns connections and schema versioning."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._memory = str(self.path) == ":memory:"

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if not self._memory:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            if not self._memory:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            yield conn
        finally:
            conn.close()

    def migrate(self) -> None:
        with self.connect() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            for number, path in enumerate(sorted(MIGRATIONS_DIR.glob(MIGRATION_PATTERN)), start=1):
                if number <= version:
                    continue
                script = path.read_text(encoding="utf-8")
                try:
                    conn.executescript(
                        f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;"
                    )
                except Exception:
                    conn.executescript("ROLLBACK;")
                    raise


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def split_tags(value: str) -> list[str]:
    return [tag for tag in value.split(",") if tag]


def join_tags(values: Iterable[str]) -> str:
    return ",".join(values)
