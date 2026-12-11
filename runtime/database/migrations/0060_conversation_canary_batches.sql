-- Independent, additive Canary batch envelope. Existing conversation calls remain valid with NULL batch_id.
CREATE TABLE conversation_canary_batches (
    batch_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    project_id TEXT REFERENCES projects(project_id),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK(starts_at<expires_at),
    max_calls INTEGER NOT NULL CHECK(typeof(max_calls)='integer' AND max_calls>0),
    max_per_call_amount TEXT NOT NULL CHECK(max_per_call_amount NOT GLOB '*[^0-9.]*' AND max_per_call_amount NOT GLOB '*.*.*'
        AND max_per_call_amount GLOB '[0-9]*' AND max_per_call_amount GLOB '*[0-9]' AND max_per_call_amount GLOB '*[1-9]*'),
    max_total_amount TEXT NOT NULL CHECK(max_total_amount NOT GLOB '*[^0-9.]*' AND max_total_amount NOT GLOB '*.*.*'
        AND max_total_amount GLOB '[0-9]*' AND max_total_amount GLOB '*[0-9]' AND max_total_amount GLOB '*[1-9]*'),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    authorization_ref TEXT NOT NULL CHECK(length(authorization_ref)>0),
    status TEXT NOT NULL CHECK(status IN ('active','expired','closed','blocked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX conversation_canary_batches_identity
    ON conversation_canary_batches(user_id,project_id,exact_model_identity,status);
ALTER TABLE conversation_model_calls ADD COLUMN canary_batch_id TEXT REFERENCES conversation_canary_batches(batch_id);
CREATE INDEX conversation_model_calls_canary_batch ON conversation_model_calls(canary_batch_id);
