-- Preserve historical classifications and terminal records; classify only by user decision.
ALTER TABLE personal_goal_tasks ADD COLUMN necessity TEXT NOT NULL DEFAULT 'unclassified'
    CHECK(necessity IN ('required','reference','unclassified'));
ALTER TABLE goal_personal_task_links ADD COLUMN necessity TEXT NOT NULL DEFAULT 'unclassified'
    CHECK(necessity IN ('required','reference','unclassified'));
ALTER TABLE personal_goals ADD COLUMN completion_mode TEXT NOT NULL DEFAULT 'milestones'
    CHECK(completion_mode IN ('milestones','direct'));
ALTER TABLE goal_completions ADD COLUMN gate_fingerprint TEXT;

CREATE TABLE goal_task_milestones (
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    milestone_id TEXT NOT NULL REFERENCES goal_milestones(milestone_id),
    PRIMARY KEY(task_id,milestone_id)
);
