CREATE TABLE goal_personal_task_links (
    task_id TEXT PRIMARY KEY REFERENCES personal_tasks(task_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    relation TEXT NOT NULL CHECK(relation IN ('dedicated','reference')),
    linked_at TEXT NOT NULL
);
CREATE INDEX goal_personal_task_links_goal_idx ON goal_personal_task_links(user_ref,goal_id,relation);
