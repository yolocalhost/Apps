-- Initial schema for the local memory store.
CREATE TABLE memories (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL DEFAULT 'default',
  kind TEXT NOT NULL CHECK (kind IN ('fact', 'decision', 'preference', 'snippet', 'note')),
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'unknown',
  content_hash TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT
);

CREATE UNIQUE INDEX ux_memories_scope_hash ON memories (scope, content_hash);
CREATE INDEX ix_memories_updated_at ON memories (updated_at DESC);
CREATE INDEX ix_memories_scope ON memories (scope);
CREATE INDEX ix_memories_kind ON memories (kind);

CREATE VIRTUAL TABLE memories_fts USING fts5 (
  title,
  content,
  tags,
  content = 'memories',
  content_rowid = 'rowid',
  tokenize = "unicode61 remove_diacritics 2"
);

CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts (rowid, title, content, tags)
  VALUES (new.rowid, new.title, new.content, new.tags);
END;

CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts (memories_fts, rowid, title, content, tags)
  VALUES ('delete', old.rowid, old.title, old.content, old.tags);
END;

CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN
  INSERT INTO memories_fts (memories_fts, rowid, title, content, tags)
  VALUES ('delete', old.rowid, old.title, old.content, old.tags);
  INSERT INTO memories_fts (rowid, title, content, tags)
  VALUES (new.rowid, new.title, new.content, new.tags);
END;
