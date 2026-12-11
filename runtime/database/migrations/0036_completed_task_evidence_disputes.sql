CREATE TABLE task_evidence_disputes (
    dispute_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    evidence_id TEXT NOT NULL REFERENCES goal_evidence(evidence_id),
    user_ref TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','user_resolved')),
    reported_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution_note TEXT
);
CREATE UNIQUE INDEX task_evidence_disputes_open_idx
    ON task_evidence_disputes(evidence_id) WHERE status='open';
CREATE INDEX task_evidence_disputes_task_idx
    ON task_evidence_disputes(user_ref,task_id,reported_at);
