"""Database and migration behaviour."""

from __future__ import annotations

from pathlib import Path

import pytest

from aimemory.db import Database, from_iso, to_iso, utcnow


def test_migrate_creates_schema(tmp_path: Path) -> None:
    db = Database(tmp_path / "memory.db")
    db.migrate()
    with db.connect() as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")
        }
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert {"memories", "memories_fts"} <= tables
    assert version == 5


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "memory.db")
    db.migrate()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO memories (id, scope, kind, title, content, tags, source, content_hash,"
            " revision, created_at, updated_at) VALUES"
            " ('a','default','note','t','c','','ui','h',1,'2024-01-01T00:00:00Z',"
            "'2024-01-01T00:00:00Z')"
        )
    db.migrate()
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1


def test_data_survives_reconnect(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    first = Database(path)
    first.migrate()
    with first.connect() as conn:
        conn.execute(
            "INSERT INTO memories (id, scope, kind, title, content, tags, source, content_hash,"
            " revision, created_at, updated_at) VALUES"
            " ('a','default','fact','t','c','','ui','h',1,'2024-01-01T00:00:00Z',"
            "'2024-01-01T00:00:00Z')"
        )
    second = Database(path)
    with second.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1


def test_fts_triggers_keep_index_in_sync(tmp_path: Path) -> None:
    db = Database(tmp_path / "memory.db")
    db.migrate()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO memories (id, scope, kind, title, content, tags, source, content_hash,"
            " revision, created_at, updated_at) VALUES"
            " ('a','default','fact','Build tool','uses pnpm as package manager','','ui','h',1,"
            "'2024-01-01T00:00:00Z','2024-01-01T00:00:00Z')"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'pnpm'"
            ).fetchone()[0]
            == 1
        )
        conn.execute("UPDATE memories SET content = 'uses npm instead' WHERE id = 'a'")
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'pnpm'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'npm'"
            ).fetchone()[0]
            == 1
        )
        conn.execute("DELETE FROM memories WHERE id = 'a'")
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'npm'"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "query", ["pnpm", 'quote"injection', "AND OR NOT", "*", "", "a-b", "tag:build"]
)
def test_fts_query_is_safe(tmp_path: Path, query: str) -> None:
    from aimemory.service import _fts_query

    generated = _fts_query(query)
    assert '"' not in generated.replace('"', "", 0) or generated.count('"') % 2 == 0
    db = Database(tmp_path / "memory.db")
    db.migrate()
    with db.connect() as conn:
        if generated:
            conn.execute("SELECT * FROM memories_fts WHERE memories_fts MATCH ?", (generated,))


def test_iso_round_trip() -> None:
    now = utcnow()
    assert from_iso(to_iso(now)) == now.replace(microsecond=now.microsecond // 1000 * 1000)
