CREATE TABLE agent_artifacts (
    artifact_id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL REFERENCES agent_handoffs(handoff_id),
    execution_id TEXT NOT NULL REFERENCES codex_executions(execution_id),
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','checked','retracted')),
    review_note TEXT,
    registered_at TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE(handoff_id, relative_path, sha256)
);
CREATE INDEX agent_artifacts_task_idx ON agent_artifacts(user_ref, project_id, task_id, registered_at);