CREATE TABLE project_model_routes (
    route_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('completed','failed')),
    reason_code TEXT,
    at_utc TEXT NOT NULL
);
CREATE INDEX project_model_routes_scope_idx
    ON project_model_routes(user_ref,project_id,at_utc);
