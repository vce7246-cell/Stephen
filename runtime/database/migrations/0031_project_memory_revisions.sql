CREATE TABLE project_memory_revisions (
    memory_id TEXT NOT NULL REFERENCES project_memories(memory_id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    replaced_at TEXT NOT NULL,
    PRIMARY KEY(memory_id, revision)
);
