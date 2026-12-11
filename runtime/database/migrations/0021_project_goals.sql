ALTER TABLE personal_goals ADD COLUMN project_id TEXT REFERENCES projects(project_id);
CREATE INDEX personal_goals_scope_idx ON personal_goals(user_ref, project_id, updated_at);
