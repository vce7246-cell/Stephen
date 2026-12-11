CREATE TABLE automation_grants (
    grant_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    user_ref TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    notification_scope_json TEXT NOT NULL,
    timezone TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('draft','active','revoked','expired','superseded')),
    valid_from_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    confirmed_at TEXT,
    revoked_at TEXT,
    supersedes_grant_id TEXT REFERENCES automation_grants(grant_id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE schedules (
    schedule_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    workflow_version TEXT NOT NULL,
    automation_grant_id TEXT NOT NULL REFERENCES automation_grants(grant_id),
    expression TEXT NOT NULL,
    timezone TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    next_run_at TEXT NOT NULL,
    last_logical_date TEXT,
    misfire_policy TEXT NOT NULL CHECK(misfire_policy IN ('skip','run-once')),
    concurrency_policy TEXT NOT NULL CHECK(concurrency_policy = 'forbid-overlap'),
    lease_owner TEXT,
    lease_until_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE event_inbox (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    schedule_id TEXT REFERENCES schedules(schedule_id),
    source_event_ref TEXT,
    subject_ref TEXT,
    deduplication_key TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    correlation_id TEXT,
    causation_id TEXT,
    trace_id TEXT,
    payload_ref TEXT,
    data_classification TEXT NOT NULL,
    processing_status TEXT NOT NULL CHECK(processing_status IN ('pending','claimed','dispatched','duplicate','dead_letter')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    claimed_until_at TEXT,
    UNIQUE(source, deduplication_key)
);

CREATE TABLE workflow_runs (
    run_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    workflow_version TEXT NOT NULL,
    trigger_event_id TEXT NOT NULL REFERENCES event_inbox(event_id),
    schedule_id TEXT REFERENCES schedules(schedule_id),
    automation_grant_id TEXT REFERENCES automation_grants(grant_id),
    logical_date TEXT,
    status TEXT NOT NULL CHECK(status IN ('queued','validating','running','succeeded','succeeded_silent','skipped','blocked','failed','cancelled')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    result_ref TEXT,
    failure_code TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(schedule_id, logical_date)
);

CREATE TABLE workflow_steps (
    step_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    step_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','succeeded','unknown')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    input_ref TEXT,
    output_ref TEXT,
    observed_effects_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, step_key)
);

CREATE TABLE notification_deliveries (
    notification_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    automation_grant_id TEXT NOT NULL REFERENCES automation_grants(grant_id),
    channel TEXT NOT NULL CHECK(channel = 'mock'),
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
    UNIQUE(channel, deduplication_key)
);

CREATE TABLE idempotency_keys (
    key TEXT PRIMARY KEY,
    operation_kind TEXT NOT NULL,
    run_id TEXT REFERENCES workflow_runs(run_id),
    step_id TEXT REFERENCES workflow_steps(step_id),
    notification_id TEXT REFERENCES notification_deliveries(notification_id),
    status TEXT NOT NULL,
    result_ref TEXT,
    expires_at TEXT
);

CREATE INDEX event_inbox_pending_idx ON event_inbox(processing_status, received_at);
CREATE INDEX schedules_due_idx ON schedules(enabled, next_run_at);
