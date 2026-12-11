CREATE TABLE projects (
    project_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(user_ref, name)
);
CREATE INDEX projects_user_status_idx ON projects(user_ref, status);

CREATE TABLE user_mode (
    user_ref TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(project_id),
    updated_at TEXT NOT NULL
);

CREATE TABLE project_memories (
    memory_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('Decision','Knowledge')),
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source='user_explicit'),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','disabled')),
    UNIQUE(project_id, category, key)
);
CREATE INDEX project_memories_scope_idx ON project_memories(user_ref, project_id, status);
