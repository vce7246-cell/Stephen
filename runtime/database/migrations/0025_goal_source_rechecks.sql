CREATE TABLE goal_source_rechecks (
    recheck_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL REFERENCES goal_progress_evidence(evidence_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('available','indeterminate','authorization_required')),
    checked_at TEXT NOT NULL
);
CREATE INDEX goal_source_rechecks_evidence_idx
    ON goal_source_rechecks(user_ref,evidence_id,checked_at);
