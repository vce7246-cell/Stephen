-- Historical source observations have no inferred version and remain unknown.
ALTER TABLE ai_research_source_refs ADD COLUMN source_version TEXT;

CREATE TABLE goal_review_feedback (
    run_id TEXT PRIMARY KEY REFERENCES workflow_runs(run_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('progress','blocked','no_change','unknown','needs_confirmation')),
    reason_code TEXT NOT NULL,
    facts_json TEXT NOT NULL,
    changed_facts_json TEXT NOT NULL,
    evidence_refs_json TEXT NOT NULL,
    next_step TEXT NOT NULL,
    actions TEXT NOT NULL,
    notice_decision TEXT NOT NULL DEFAULT 'query_only',
    change_epoch INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL
);
CREATE INDEX goal_review_feedback_goal_idx ON goal_review_feedback(user_ref,goal_id,goal_revision);
