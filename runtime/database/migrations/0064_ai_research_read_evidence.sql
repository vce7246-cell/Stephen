CREATE TABLE ai_research_run_searches (
    search_call_ref TEXT PRIMARY KEY,
    workflow_run_id TEXT NOT NULL,
    read_call_ref TEXT UNIQUE,
    status TEXT NOT NULL,
    rule_version INTEGER NOT NULL
);
CREATE INDEX ai_research_run_searches_run_idx ON ai_research_run_searches(workflow_run_id);
CREATE INDEX ai_research_source_refs_search_idx ON ai_research_source_refs(search_call_ref);

CREATE TABLE ai_research_read_items (
    provenance_ref TEXT PRIMARY KEY REFERENCES ai_research_source_refs(provenance_ref),
    excerpt_kind TEXT NOT NULL,
    char_count INTEGER NOT NULL CHECK(char_count >= 0),
    truncated INTEGER NOT NULL CHECK(truncated IN (0,1)),
    reliable INTEGER NOT NULL CHECK(reliable IN (0,1)),
    reason TEXT,
    fetch_error TEXT,
    CHECK ((reliable = 1 AND reason IS NULL) OR (reliable = 0 AND reason IS NOT NULL))
);

CREATE VIEW ai_research_run_coverage AS
SELECT a.workflow_run_id, a.search_call_ref, a.read_call_ref, a.status, a.rule_version,
       COUNT(s.provenance_ref) AS discovered, COUNT(i.provenance_ref) AS read_count,
       COALESCE(SUM(i.reliable), 0) AS reliable
FROM ai_research_run_searches a
LEFT JOIN ai_research_source_refs s ON s.search_call_ref = a.search_call_ref
LEFT JOIN ai_research_read_items i ON i.provenance_ref = s.provenance_ref
GROUP BY a.workflow_run_id, a.search_call_ref;
