CREATE TABLE goal_task_dependencies (
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id) ON DELETE CASCADE,
    prerequisite_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, prerequisite_id),
    CHECK (task_id != prerequisite_id)
);
CREATE INDEX goal_task_dependencies_prerequisite_idx
    ON goal_task_dependencies(prerequisite_id);
