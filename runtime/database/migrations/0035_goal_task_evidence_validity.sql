ALTER TABLE goal_evidence ADD COLUMN valid INTEGER NOT NULL DEFAULT 1 CHECK(valid IN (0,1));
ALTER TABLE goal_evidence ADD COLUMN invalidated_at TEXT;
ALTER TABLE goal_evidence ADD COLUMN invalid_reason TEXT;
