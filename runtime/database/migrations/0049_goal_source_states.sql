-- Preserve every historical recheck while allowing an explicit invalid result.
CREATE TABLE goal_source_rechecks_next (
    recheck_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL REFERENCES goal_progress_evidence(evidence_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('available','invalid','indeterminate','authorization_required')),
    checked_at TEXT NOT NULL
);
INSERT INTO goal_source_rechecks_next SELECT * FROM goal_source_rechecks ORDER BY rowid;
DROP TABLE goal_source_rechecks;
ALTER TABLE goal_source_rechecks_next RENAME TO goal_source_rechecks;
CREATE INDEX goal_source_rechecks_evidence_idx
    ON goal_source_rechecks(user_ref,evidence_id,checked_at);
