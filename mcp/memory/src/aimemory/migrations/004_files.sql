-- Repository files a memory is about, as a JSON array of paths.
ALTER TABLE memories ADD COLUMN files TEXT NOT NULL DEFAULT '[]';
