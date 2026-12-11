CREATE TABLE agent_handoffs (
    handoff_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    goal_revision INTEGER NOT NULL,
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    task_updated_at TEXT NOT NULL,
    task_status TEXT NOT NULL,
    executor TEXT NOT NULL CHECK(executor IN ('codex','claude_code')),
    status TEXT NOT NULL CHECK(status IN ('pending','ready','needs_verification','cancelled')),
    approval_code TEXT,
    goal_title TEXT NOT NULL,
    goal_criteria TEXT NOT NULL,
    goal_deadline TEXT NOT NULL,
    task_title TEXT NOT NULL,
    task_criteria TEXT NOT NULL,
    return_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX agent_handoffs_active_task_idx ON agent_handoffs(task_id)
    WHERE status IN ('pending','ready','needs_verification');
CREATE INDEX agent_handoffs_scope_idx ON agent_handoffs(user_ref,project_id,created_at);
CREATE UNIQUE INDEX agent_handoffs_pending_code_idx ON agent_handoffs(user_ref,approval_code) WHERE status='pending';
