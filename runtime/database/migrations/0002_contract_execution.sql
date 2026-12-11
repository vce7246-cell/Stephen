CREATE TABLE agent_outcomes (
    outcome_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES workflow_runs(run_id),
    step_id TEXT NOT NULL UNIQUE REFERENCES workflow_steps(step_id),
    contract_version TEXT NOT NULL CHECK(contract_version = '1.0'),
    status TEXT NOT NULL,
    meaningful INTEGER CHECK(meaningful IN (0,1)),
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    created_at TEXT NOT NULL
);

CREATE INDEX agent_outcomes_run_idx ON agent_outcomes(run_id);
