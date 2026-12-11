CREATE TABLE personal_tasks (
    task_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    due_time TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','completed','cancelled','expired')),
    created_at TEXT NOT NULL,
    completed_at TEXT,
    source TEXT NOT NULL CHECK(source = 'user_explicit'),
    grant_id TEXT NOT NULL REFERENCES automation_grants(grant_id)
);

CREATE UNIQUE INDEX personal_tasks_pending_once_idx
    ON personal_tasks(user_id, title, due_time) WHERE status='pending';
CREATE INDEX personal_tasks_due_idx ON personal_tasks(status, due_time);
