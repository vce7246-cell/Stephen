CREATE TABLE daily_task_context (
    user_ref TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    approved_plan TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES personal_goal_tasks(task_id),
    approval_code TEXT NOT NULL,
    PRIMARY KEY (user_ref, session_id, project_id, approved_plan)
);
