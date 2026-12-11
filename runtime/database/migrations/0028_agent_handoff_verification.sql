CREATE TABLE agent_handoffs_v2 (
    handoff_id TEXT PRIMARY KEY,
    user_ref TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    goal_id TEXT NOT NULL REFERENCES personal_goals(goal_id),
    goal_revision INTEGER NOT NULL,
    task_id TEXT NOT NULL REFERENCES personal_goal_tasks(task_id),
    task_updated_at TEXT NOT NULL,
    task_status TEXT NOT NULL,
    executor TEXT NOT NULL CHECK(executor IN ('codex','claude_code')),
    status TEXT NOT NULL CHECK(status IN ('pending','ready','needs_verification','user_verified','rejected','cancelled')),
    approval_code TEXT,
    goal_title TEXT NOT NULL,
    goal_criteria TEXT NOT NULL,
    goal_deadline TEXT NOT NULL,
    task_title TEXT NOT NULL,
    task_criteria TEXT NOT NULL,
    return_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    return_evidence_rowid INTEGER NOT NULL DEFAULT 0,
    verification_evidence_id TEXT REFERENCES goal_evidence(evidence_id),
    verification_note TEXT
);
INSERT INTO agent_handoffs_v2 (
    handoff_id,user_ref,project_id,goal_id,goal_revision,task_id,task_updated_at,
    task_status,executor,status,approval_code,goal_title,goal_criteria,goal_deadline,
    task_title,task_criteria,return_summary,created_at,updated_at,return_evidence_rowid)
SELECT handoff_id,user_ref,project_id,goal_id,goal_revision,task_id,task_updated_at,
    task_status,executor,status,approval_code,goal_title,goal_criteria,goal_deadline,
    task_title,task_criteria,return_summary,created_at,updated_at,
    COALESCE((SELECT MAX(rowid) FROM goal_evidence WHERE task_id=agent_handoffs.task_id),0)
FROM agent_handoffs;
DROP TABLE agent_handoffs;
ALTER TABLE agent_handoffs_v2 RENAME TO agent_handoffs;
CREATE UNIQUE INDEX agent_handoffs_active_task_idx ON agent_handoffs(task_id)
    WHERE status IN ('pending','ready','needs_verification');
CREATE INDEX agent_handoffs_scope_idx ON agent_handoffs(user_ref,project_id,created_at);
CREATE UNIQUE INDEX agent_handoffs_pending_code_idx ON agent_handoffs(user_ref,approval_code) WHERE status='pending';
