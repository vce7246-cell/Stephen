CREATE TABLE project_task_executions (
    execution_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    goal_revision INTEGER NOT NULL,
    plan_version TEXT NOT NULL,
    state_revision TEXT NOT NULL,
    root_version TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    files_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ready','cancelled','running','succeeded','failed','unknown')),
    session_id TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    result_json TEXT NOT NULL DEFAULT '{}',
    evidence_id TEXT REFERENCES goal_progress_evidence(evidence_id)
);
CREATE INDEX project_task_executions_scope_idx ON project_task_executions(user_ref,project_id,task_id);
CREATE UNIQUE INDEX project_task_executions_active_idx ON project_task_executions(project_id) WHERE status='running';
