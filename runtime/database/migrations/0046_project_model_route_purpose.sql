ALTER TABLE project_model_routes ADD COLUMN purpose TEXT NOT NULL DEFAULT 'answer'
    CHECK(purpose IN ('answer','intent'));
