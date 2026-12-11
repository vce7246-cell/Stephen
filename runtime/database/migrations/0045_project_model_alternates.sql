CREATE TABLE project_model_access_next (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    role TEXT NOT NULL CHECK(role IN ('primary','alternate')),
    user_ref TEXT NOT NULL,
    model_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','disabled')),
    approval_code TEXT,
    requested_at TEXT NOT NULL,
    approved_at TEXT,
    PRIMARY KEY(project_id,role)
);
INSERT INTO project_model_access_next
    SELECT project_id,'primary',user_ref,model_id,status,approval_code,requested_at,approved_at
    FROM project_model_access;
DROP TABLE project_model_access;
ALTER TABLE project_model_access_next RENAME TO project_model_access;
