ALTER TABLE projects ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'standard'
    CHECK(sensitivity IN ('standard','sensitive'));
