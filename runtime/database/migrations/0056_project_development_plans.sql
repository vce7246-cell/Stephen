-- Immutable, project-scoped planning drafts. No existing business data is rewritten.
CREATE TABLE project_development_plans (
    plan_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    user_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ready','clarification','superseded','cancelled','created')),
    request_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    state_version TEXT NOT NULL,
    context_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    previous_plan_id TEXT REFERENCES project_development_plans(plan_id),
    goal_id TEXT REFERENCES personal_goals(goal_id),
    task_ids_json TEXT,
    confirmed_at TEXT
);
CREATE INDEX project_development_plans_scope ON project_development_plans(user_ref,project_id);
