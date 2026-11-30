-- Previous versions of memories, so edits, merges and deletes can be undone.
CREATE TABLE memory_revisions (
  id INTEGER PRIMARY KEY,
  memory_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  scope TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  tags TEXT NOT NULL DEFAULT '',
  files TEXT NOT NULL DEFAULT '[]',
  source TEXT NOT NULL DEFAULT 'unknown',
  created_at TEXT NOT NULL,
  expires_at TEXT,
  superseded_by TEXT,
  change TEXT NOT NULL CHECK (change IN ('update', 'merge', 'delete', 'restore')),
  changed_at TEXT NOT NULL
);
CREATE INDEX ix_memory_revisions_memory ON memory_revisions (memory_id, revision DESC);
CREATE INDEX ix_memory_revisions_changed ON memory_revisions (changed_at);

-- A memory replaced by a newer one stays as history but is hidden from search by default.
ALTER TABLE memories ADD COLUMN superseded_by TEXT;
CREATE INDEX ix_memories_superseded_by ON memories (superseded_by);

-- Which job produced a suggestion, so re-running one job does not wipe the other's results.
ALTER TABLE ai_suggestions ADD COLUMN origin TEXT NOT NULL DEFAULT 'review';
