CREATE TABLE personal_response_model_access (
    user_ref TEXT PRIMARY KEY,
    route_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','disabled')),
    approval_code TEXT,
    requested_at TEXT NOT NULL,
    approved_at TEXT,
    default_route TEXT NOT NULL CHECK(default_route IN ('primary','independent'))
);
