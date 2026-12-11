-- Explicitly selected files and their derived context; original context history is retained.
CREATE TABLE project_file_reads (
    read_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    read_at TEXT NOT NULL,
    root_version TEXT NOT NULL,
    state_version TEXT,
    draft_json TEXT,
    imported_at TEXT
);
CREATE INDEX project_file_reads_scope ON project_file_reads(user_ref, project_id);
CREATE TABLE project_file_context_refs (
    entry_id TEXT PRIMARY KEY REFERENCES project_context_entries(entry_id),
    read_id TEXT NOT NULL REFERENCES project_file_reads(read_id),
    quote TEXT NOT NULL
);
