CREATE TABLE memories (
    memory_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN
        ('User','Preference','Project','Decision','Knowledge','Task')),
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source = 'user_explicit'),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','disabled')),
    UNIQUE (user_ref, category, key)
);

CREATE INDEX memories_user_status_idx ON memories(user_ref, status);
