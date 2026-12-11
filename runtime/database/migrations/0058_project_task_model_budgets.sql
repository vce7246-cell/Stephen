-- Explicit project Task proposal budgets; no review Grant or schedule is reused.
CREATE TABLE project_task_model_budgets (
    budget_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    model_identity TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    plan_version TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    state_revision TEXT NOT NULL,
    root_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    settings_json TEXT NOT NULL,
    cost_basis_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','consumed','revoked')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);
CREATE INDEX project_task_model_budget_scope ON project_task_model_budgets(user_ref,project_id,task_id);
CREATE TABLE project_task_model_runs (
    run_id TEXT PRIMARY KEY REFERENCES workflow_runs(run_id),
    budget_id TEXT NOT NULL UNIQUE REFERENCES project_task_model_budgets(budget_id),
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    execution_id TEXT REFERENCES project_task_executions(execution_id),
    UNIQUE(user_ref,project_id,task_id,input_hash)
);
