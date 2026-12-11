CREATE TABLE goal_reviews (
    review_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    assessment TEXT NOT NULL CHECK(assessment IN ('on_track','at_risk','blocked','achieved')),
    summary TEXT NOT NULL,
    next_step TEXT NOT NULL,
    reviewed_at TEXT NOT NULL
);

CREATE INDEX goal_reviews_goal_idx ON goal_reviews(user_ref, goal_id, reviewed_at);
