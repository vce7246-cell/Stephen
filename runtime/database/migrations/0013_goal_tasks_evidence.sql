CREATE TABLE personal_goal_tasks (
    task_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    title TEXT NOT NULL,
    success_criteria TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('planned','in_progress','blocked','completed','cancelled')),
    block_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX personal_goal_tasks_goal_idx ON personal_goal_tasks(user_ref, goal_id, created_at);

CREATE TABLE goal_evidence (
    evidence_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    user_ref TEXT NOT NULL,
    evidence_type TEXT NOT NULL CHECK(evidence_type = 'user_confirmation'),
    summary TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE INDEX goal_evidence_task_idx ON goal_evidence(user_ref, task_id, recorded_at);
