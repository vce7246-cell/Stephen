CREATE TABLE ai_research_source_refs (
    provenance_ref TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    grant_ref TEXT NOT NULL REFERENCES automation_grants(grant_id),
    search_call_ref TEXT NOT NULL,
    source_catalog_version TEXT NOT NULL,
    source_id TEXT NOT NULL,
    stable_id TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE INDEX ai_research_source_refs_owner_idx
    ON ai_research_source_refs(user_ref,grant_ref,search_call_ref);
