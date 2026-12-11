-- Explicit finite budgets. Amounts are canonical decimal text, compared by the budget controller.
CREATE TABLE conversation_model_budgets (
    budget_id TEXT PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    scope_type TEXT NOT NULL CHECK(scope_type IN ('user','project')),
    project_id TEXT REFERENCES projects(project_id),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK(starts_at<expires_at),
    max_calls INTEGER NOT NULL CHECK(typeof(max_calls)='integer' AND max_calls>0),
    max_per_call_amount TEXT NOT NULL CHECK(max_per_call_amount NOT GLOB '*[^0-9.]*' AND max_per_call_amount NOT GLOB '*.*.*'
        AND max_per_call_amount GLOB '[0-9]*' AND max_per_call_amount GLOB '*[0-9]' AND max_per_call_amount GLOB '*[1-9]*'),
    max_window_amount TEXT NOT NULL CHECK(max_window_amount NOT GLOB '*[^0-9.]*' AND max_window_amount NOT GLOB '*.*.*'
        AND max_window_amount GLOB '[0-9]*' AND max_window_amount GLOB '*[0-9]' AND max_window_amount GLOB '*[1-9]*'),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    authorization_ref TEXT NOT NULL UNIQUE REFERENCES automation_grants(grant_id),
    version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>0),
    status TEXT NOT NULL CHECK(status IN ('active','revoked')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((scope_type='user' AND project_id IS NULL) OR
          (scope_type='project' AND project_id IS NOT NULL))
);
CREATE INDEX conversation_user_budget_window
    ON conversation_model_budgets(user_id,exact_model_identity,starts_at,expires_at) WHERE project_id IS NULL;
CREATE INDEX conversation_project_budget_window
    ON conversation_model_budgets(user_id,project_id,exact_model_identity,starts_at,expires_at) WHERE project_id IS NOT NULL;

-- A revoked envelope keeps its window and charges; reactivation or replacement
-- within that window cannot replenish it. Activation validates the Grant and
-- checks overlaps while holding the same write transaction as this trigger.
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
    OR NEW.currency IS NOT OLD.currency OR NEW.authorization_ref IS NOT OLD.authorization_ref
    OR NEW.version IS NOT OLD.version OR NEW.created_at IS NOT OLD.created_at
    OR OLD.status='revoked'
BEGIN
    SELECT RAISE(ABORT,'conversation budget terms are immutable');
END;

CREATE TABLE conversation_model_calls (
    call_id TEXT PRIMARY KEY NOT NULL,
    user_budget_id TEXT NOT NULL REFERENCES conversation_model_budgets(budget_id),
    project_budget_id TEXT REFERENCES conversation_model_budgets(budget_id),
    user_id TEXT NOT NULL CHECK(length(user_id)>0),
    project_id TEXT REFERENCES projects(project_id),
    session_id TEXT NOT NULL REFERENCES harness_sessions(session_id),
    task_id TEXT REFERENCES harness_tasks(task_id),
    turn_id TEXT NOT NULL CHECK(length(turn_id)>0),
    call_ordinal INTEGER NOT NULL CHECK(typeof(call_ordinal)='integer' AND call_ordinal>0),
    call_stage TEXT NOT NULL CHECK(call_stage IN ('planner','answer')),
    exact_model_identity TEXT NOT NULL CHECK(length(exact_model_identity)>0),
    reserved_amount TEXT NOT NULL CHECK(reserved_amount NOT GLOB '*[^0-9.]*' AND reserved_amount NOT GLOB '*.*.*'
        AND reserved_amount GLOB '[0-9]*' AND reserved_amount GLOB '*[0-9]' AND reserved_amount GLOB '*[1-9]*'),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    normalized_usage TEXT CHECK(normalized_usage IS NULL OR (json_valid(normalized_usage) AND json_type(normalized_usage)='object')),
    actual_cost TEXT,
    status TEXT NOT NULL CHECK(status IN ('reserved','known','unknown')),
    outcome TEXT CHECK(outcome IN ('completed','failed','invalid_output','timeout','unknown','dispatch_failed')),
    created_at TEXT NOT NULL,
    reserved_at TEXT NOT NULL,
    dispatched_at TEXT,
    settled_at TEXT,
    CHECK((project_id IS NULL)=(project_budget_id IS NULL)),
    CHECK(project_budget_id IS NULL OR user_budget_id<>project_budget_id),
    CHECK((status='known')=(actual_cost IS NOT NULL)),
    CHECK((status='reserved')=(settled_at IS NULL)),
    CHECK((status='reserved')=(outcome IS NULL)),
    UNIQUE(session_id,turn_id,call_ordinal)
);
CREATE INDEX conversation_model_calls_user_budget ON conversation_model_calls(user_budget_id);
CREATE INDEX conversation_model_calls_project_budget ON conversation_model_calls(project_budget_id);
CREATE INDEX conversation_model_calls_bucket ON conversation_model_calls(user_id,exact_model_identity,status);
