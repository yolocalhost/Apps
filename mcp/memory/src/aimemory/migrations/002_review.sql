-- Review and usage tracking for the cleanup workflow.
ALTER TABLE memories ADD COLUMN reviewed_at TEXT;
ALTER TABLE memories ADD COLUMN last_used_at TEXT;
ALTER TABLE memories ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0;

-- Re-index FTS only when indexed columns change, not on usage or review bookkeeping.
DROP TRIGGER memories_au;
CREATE TRIGGER memories_au AFTER UPDATE OF title, content, tags ON memories BEGIN
  INSERT INTO memories_fts (memories_fts, rowid, title, content, tags)
  VALUES ('delete', old.rowid, old.title, old.content, old.tags);
  INSERT INTO memories_fts (rowid, title, content, tags)
  VALUES (new.rowid, new.title, new.content, new.tags);
END;
