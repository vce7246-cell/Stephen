PRAGMA defer_foreign_keys=ON;

CREATE TABLE notification_deliveries_new (
    notification_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    automation_grant_id TEXT NOT NULL REFERENCES automation_grants(grant_id),
    channel TEXT NOT NULL CHECK(channel IN ('mock','wecom')),
    recipient_ref TEXT NOT NULL,
    priority TEXT NOT NULL,
    data_classification TEXT NOT NULL,
    title TEXT NOT NULL,
    content_ref TEXT,
    deduplication_key TEXT NOT NULL,
    collapse_key TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending','sending','delivered','failed','unknown','cancelled')),
    deliver_after_at TEXT,
    expires_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    provider_receipt_ref TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    updated_at TEXT NOT NULL,
    intent_id TEXT REFERENCES notification_intents(notification_id),
    effect_certainty TEXT CHECK(effect_certainty IN ('no_effect','observed','unknown')),
    retry_after_at TEXT,
    UNIQUE(channel, deduplication_key)
);

INSERT INTO notification_deliveries_new
SELECT * FROM notification_deliveries;

DROP TABLE notification_deliveries;
ALTER TABLE notification_deliveries_new RENAME TO notification_deliveries;
