CREATE TABLE goal_schedule_requests (
    goal_id TEXT PRIMARY KEY REFERENCES personal_goals(goal_id),
    user_ref TEXT NOT NULL,
    cadence TEXT NOT NULL CHECK(cadence IN ('daily','weekly')),
    weekday INTEGER CHECK(weekday BETWEEN 0 AND 6),
    local_time TEXT NOT NULL,
    timezone TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('requested','disabled')),
    requested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((cadence='daily' AND weekday IS NULL) OR (cadence='weekly' AND weekday IS NOT NULL))
);
CREATE INDEX goal_schedule_requests_user_idx ON goal_schedule_requests(user_ref, status);
