ALTER TABLE personal_tasks ADD COLUMN archived_at TEXT;

CREATE INDEX personal_tasks_archive_idx
    ON personal_tasks(status, archived_at, due_time);
