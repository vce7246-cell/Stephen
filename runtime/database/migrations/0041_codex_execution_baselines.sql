CREATE TABLE codex_execution_baselines (
    execution_id TEXT PRIMARY KEY REFERENCES codex_executions(execution_id),
    base_revision TEXT NOT NULL CHECK(base_revision='unborn' OR length(base_revision) IN (40,64))
);
