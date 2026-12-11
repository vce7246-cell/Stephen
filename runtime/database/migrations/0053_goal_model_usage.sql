-- Provider-reported usage only; historical usage and outcomes remain unknown.
ALTER TABLE goal_model_meter ADD COLUMN usage_json TEXT;
ALTER TABLE goal_model_meter ADD COLUMN outcome TEXT NOT NULL DEFAULT 'unknown'
    CHECK(outcome IN ('unknown','completed','failed','timeout','invalid_output'));
