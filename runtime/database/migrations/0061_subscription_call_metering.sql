-- Preserve legacy monetary rows and constraints; add count-only subscription terms.
-- Copy to replacement tables with foreign keys enabled, then swap child before parents.

CREATE TABLE conversation_model_budgets_0061 (
    budget_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    scope_type TEXT NOT NULL CHECK(scope_type IN ('user','project')),
    project_id TEXT REFERENCES projects(project_id),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK(starts_at<expires_at),
    max_calls INTEGER NOT NULL CHECK(typeof(max_calls)='integer' AND max_calls>0),
    max_per_call_amount TEXT CHECK(max_per_call_amount NOT GLOB '*[^0-9.]*' AND max_per_call_amount NOT GLOB '*.*.*'
        AND max_per_call_amount GLOB '[0-9]*' AND max_per_call_amount GLOB '*[0-9]' AND max_per_call_amount GLOB '*[1-9]*'),
    max_window_amount TEXT CHECK(max_window_amount NOT GLOB '*[^0-9.]*' AND max_window_amount NOT GLOB '*.*.*'
        AND max_window_amount GLOB '[0-9]*' AND max_window_amount GLOB '*[0-9]' AND max_window_amount GLOB '*[1-9]*'),
    currency TEXT CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    authorization_ref TEXT NOT NULL UNIQUE REFERENCES automation_grants(grant_id),
    version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>0),
    status TEXT NOT NULL CHECK(status IN ('active','revoked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metering_kind TEXT NOT NULL DEFAULT 'money',
    CHECK((metering_kind='money' AND max_per_call_amount IS NOT NULL AND max_window_amount IS NOT NULL AND currency IS NOT NULL)
        OR (metering_kind='subscription_calls' AND max_per_call_amount IS NULL AND max_window_amount IS NULL AND currency IS NULL)),
    CHECK((scope_type='user' AND project_id IS NULL) OR
          (scope_type='project' AND project_id IS NOT NULL))
);

CREATE TABLE conversation_canary_batches_0061 (
    batch_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    project_id TEXT REFERENCES projects(project_id),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK(starts_at<expires_at),
    max_calls INTEGER NOT NULL CHECK(typeof(max_calls)='integer' AND max_calls>0),
    max_per_call_amount TEXT CHECK(max_per_call_amount NOT GLOB '*[^0-9.]*' AND max_per_call_amount NOT GLOB '*.*.*'
        AND max_per_call_amount GLOB '[0-9]*' AND max_per_call_amount GLOB '*[0-9]' AND max_per_call_amount GLOB '*[1-9]*'),
    max_total_amount TEXT CHECK(max_total_amount NOT GLOB '*[^0-9.]*' AND max_total_amount NOT GLOB '*.*.*'
        AND max_total_amount GLOB '[0-9]*' AND max_total_amount GLOB '*[0-9]' AND max_total_amount GLOB '*[1-9]*'),
    currency TEXT CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    authorization_ref TEXT NOT NULL CHECK(length(authorization_ref)>0),
    status TEXT NOT NULL CHECK(status IN ('active','expired','closed','blocked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metering_kind TEXT NOT NULL DEFAULT 'money',
    CHECK((metering_kind='money' AND max_per_call_amount IS NOT NULL AND max_total_amount IS NOT NULL AND currency IS NOT NULL)
        OR (metering_kind='subscription_calls' AND max_per_call_amount IS NULL AND max_total_amount IS NULL AND currency IS NULL AND project_id IS NOT NULL AND max_calls<=5))
);

CREATE TABLE conversation_model_calls_0061 (
    call_id TEXT PRIMARY KEY NOT NULL,
    user_budget_id TEXT NOT NULL REFERENCES conversation_model_budgets_0061(budget_id),
    project_budget_id TEXT REFERENCES conversation_model_budgets_0061(budget_id),
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    project_id TEXT REFERENCES projects(project_id),
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    task_id TEXT REFERENCES harness_tasks(task_id),
    turn_id TEXT NOT NULL CHECK(length(turn_id)>0),
    call_ordinal INTEGER NOT NULL CHECK(typeof(call_ordinal)='integer' AND call_ordinal>0),
    call_stage TEXT NOT NULL CHECK(call_stage IN ('planner','answer')),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    reserved_amount TEXT CHECK(reserved_amount NOT GLOB '*[^0-9.]*' AND reserved_amount NOT GLOB '*.*.*'
        AND reserved_amount GLOB '[0-9]*' AND reserved_amount GLOB '*[0-9]' AND reserved_amount GLOB '*[1-9]*'),
    currency TEXT CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    normalized_usage TEXT CHECK(normalized_usage IS NULL OR (json_valid(normalized_usage) AND json_type(normalized_usage)='object')),
    actual_cost TEXT,
    status TEXT NOT NULL CHECK(status IN ('reserved','known','unknown')),
    outcome TEXT CHECK(outcome IN ('completed','failed','invalid_output','timeout','unknown','dispatch_failed')),
    created_at TEXT NOT NULL,
    reserved_at TEXT NOT NULL,
    dispatched_at TEXT,
    settled_at TEXT,
    canary_batch_id TEXT REFERENCES conversation_canary_batches_0061,
    metering_kind TEXT NOT NULL DEFAULT 'money',
    CHECK((metering_kind='money' AND reserved_amount IS NOT NULL AND currency IS NOT NULL AND (status='known')=(actual_cost IS NOT NULL))
        OR (metering_kind='subscription_calls' AND reserved_amount IS NULL AND currency IS NULL AND actual_cost IS NULL AND canary_batch_id IS NOT NULL AND project_id IS NOT NULL
        AND (status<>'known' OR (dispatched_at IS NOT NULL AND outcome='completed' AND normalized_usage IS NOT NULL)))),
    CHECK((project_id IS NULL)=(project_budget_id IS NULL)),
    CHECK(project_budget_id IS NULL OR user_budget_id<>project_budget_id),
    CHECK((status='reserved')=(settled_at IS NULL)),
    CHECK((status='reserved')=(outcome IS NULL)),
    UNIQUE(session_id,turn_id,call_ordinal)
);

INSERT INTO conversation_model_budgets_0061 (budget_id,user_id,scope_type,project_id,exact_model_identity,starts_at,expires_at,max_calls,max_per_call_amount,max_window_amount,currency,authorization_ref,version,status,created_at,updated_at)
    SELECT budget_id,user_id,scope_type,project_id,exact_model_identity,starts_at,expires_at,max_calls,max_per_call_amount,max_window_amount,currency,authorization_ref,version,status,created_at,updated_at FROM conversation_model_budgets ORDER BY rowid;

INSERT INTO conversation_canary_batches_0061 (batch_id,user_id,project_id,exact_model_identity,starts_at,expires_at,max_calls,max_per_call_amount,max_total_amount,currency,authorization_ref,status,created_at,updated_at)
    SELECT batch_id,user_id,project_id,exact_model_identity,starts_at,expires_at,max_calls,max_per_call_amount,max_total_amount,currency,authorization_ref,status,created_at,updated_at FROM conversation_canary_batches ORDER BY rowid;

INSERT INTO conversation_model_calls_0061 (call_id,user_budget_id,project_budget_id,user_id,project_id,session_id,task_id,turn_id,call_ordinal,call_stage,exact_model_identity,reserved_amount,currency,normalized_usage,actual_cost,status,outcome,created_at,reserved_at,dispatched_at,settled_at,canary_batch_id)
    SELECT call_id,user_budget_id,project_budget_id,user_id,project_id,session_id,task_id,turn_id,call_ordinal,call_stage,exact_model_identity,reserved_amount,currency,normalized_usage,actual_cost,status,outcome,created_at,reserved_at,dispatched_at,settled_at,canary_batch_id FROM conversation_model_calls ORDER BY rowid;

DROP TABLE conversation_model_calls;

DROP TABLE conversation_canary_batches;

DROP TABLE conversation_model_budgets;

ALTER TABLE conversation_model_budgets_0061 RENAME TO conversation_model_budgets;

ALTER TABLE conversation_canary_batches_0061 RENAME TO conversation_canary_batches;

ALTER TABLE conversation_model_calls_0061 RENAME TO conversation_model_calls;

CREATE INDEX conversation_user_budget_window
    ON conversation_model_budgets(user_id,exact_model_identity,starts_at,expires_at) WHERE project_id IS NULL;

CREATE INDEX conversation_project_budget_window
    ON conversation_model_budgets(user_id,project_id,exact_model_identity,starts_at,expires_at) WHERE project_id IS NOT NULL;

CREATE INDEX conversation_model_calls_user_budget ON conversation_model_calls(user_budget_id);

CREATE INDEX conversation_model_calls_project_budget ON conversation_model_calls(project_budget_id);

CREATE INDEX conversation_model_calls_bucket ON conversation_model_calls(user_id,exact_model_identity,status);

CREATE INDEX conversation_canary_batches_identity
    ON conversation_canary_batches(user_id,project_id,exact_model_identity,status);

CREATE INDEX conversation_model_calls_canary_batch ON conversation_model_calls(canary_batch_id);

CREATE TRIGGER conversation_model_budget_no_overlap BEFORE INSERT ON conversation_model_budgets
WHEN EXISTS (SELECT 1 FROM conversation_model_budgets b WHERE b.user_id=NEW.user_id
    AND b.project_id IS NEW.project_id AND b.exact_model_identity=NEW.exact_model_identity
    AND b.starts_at<NEW.expires_at AND NEW.starts_at<b.expires_at)
BEGIN
    SELECT RAISE(ABORT,'conversation budget window overlaps');
END;

CREATE TRIGGER conversation_model_budget_immutable BEFORE UPDATE ON conversation_model_budgets
WHEN NEW.budget_id IS NOT OLD.budget_id OR NEW.user_id IS NOT OLD.user_id
    OR NEW.scope_type IS NOT OLD.scope_type OR NEW.project_id IS NOT OLD.project_id
    OR NEW.exact_model_identity IS NOT OLD.exact_model_identity OR NEW.starts_at IS NOT OLD.starts_at
    OR NEW.expires_at IS NOT OLD.expires_at OR NEW.max_calls IS NOT OLD.max_calls
    OR NEW.max_per_call_amount IS NOT OLD.max_per_call_amount OR NEW.max_window_amount IS NOT OLD.max_window_amount
    OR NEW.metering_kind IS NOT OLD.metering_kind OR NEW.currency IS NOT OLD.currency OR NEW.authorization_ref IS NOT OLD.authorization_ref
    OR NEW.version IS NOT OLD.version OR NEW.created_at IS NOT OLD.created_at
    OR OLD.status='revoked'
BEGIN
    SELECT RAISE(ABORT,'conversation budget terms are immutable');
END;

CREATE UNIQUE INDEX conversation_subscription_one_inflight
    ON conversation_model_calls(metering_kind)
    WHERE metering_kind='subscription_calls' AND status='reserved';

CREATE UNIQUE INDEX conversation_subscription_one_batch_per_grant
    ON conversation_canary_batches(authorization_ref)
    WHERE metering_kind='subscription_calls';
