-- Suggestions from the optional AI review, kept until applied or dismissed.
CREATE TABLE ai_suggestions (
  id INTEGER PRIMARY KEY,
  scope TEXT NOT NULL,
  action TEXT NOT NULL CHECK (action IN ('merge', 'conflict', 'delete', 'rewrite')),
  revisions TEXT NOT NULL,
  keep_id TEXT,
  content TEXT,
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX ai_suggestions_scope ON ai_suggestions (scope);
