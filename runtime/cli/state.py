"""Opaque version of the authenticated user's current scoped control state."""

import hashlib
import json

from runtime.memory.store import MemoryStore
from runtime.scope.store import ScopeStore


def control_revision(db, user_ref):
    scope_store = ScopeStore(db)
    project = scope_store.current(user_ref)
    scope = project.project_id if project else None
    # Hash scoped state. The token never exposes project memory or evidence contents.
    queries = (
        ("SELECT goal_id,revision,status,confirmed_at,updated_at,completion_mode,termination_requested_revision,termination_requested_at FROM personal_goals "
         "WHERE user_ref=? AND project_id IS ? ORDER BY goal_id", (user_ref, scope)),
        ("SELECT t.task_id,t.status,t.updated_at,t.block_reason,t.necessity FROM personal_goal_tasks t "
         "JOIN personal_goals g ON g.goal_id=t.goal_id "
         "WHERE t.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY t.task_id",
         (user_ref, user_ref, scope)),
        ("SELECT d.task_id,d.prerequisite_id FROM goal_task_dependencies d "
         "JOIN personal_goal_tasks t ON t.task_id=d.task_id "
         "JOIN personal_goals g ON g.goal_id=t.goal_id "
         "WHERE t.user_ref=? AND g.user_ref=? AND g.project_id IS ? "
         "ORDER BY d.task_id,d.prerequisite_id", (user_ref, user_ref, scope)),
        ("SELECT e.evidence_id,e.recorded_at,e.valid,e.invalidated_at FROM goal_evidence e "
         "JOIN personal_goal_tasks t ON t.task_id=e.task_id "
         "JOIN personal_goals g ON g.goal_id=t.goal_id "
         "WHERE e.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY e.evidence_id",
         (user_ref, user_ref, scope)),
        ("SELECT e.evidence_id,e.valid,e.resolved_at FROM goal_progress_evidence e "
         "JOIN personal_goals g ON g.goal_id=e.goal_id "
         "WHERE e.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY e.evidence_id",
         (user_ref, user_ref, scope)),
        ("SELECT m.milestone_id,m.status,m.updated_at FROM goal_milestones m "
         "JOIN personal_goals g ON g.goal_id=m.goal_id "
         "WHERE m.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY m.milestone_id",
         (user_ref, user_ref, scope)),
        ("SELECT r.review_id,r.reviewed_at FROM goal_reviews r "
         "JOIN personal_goals g ON g.goal_id=r.goal_id "
         "WHERE r.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY r.review_id",
         (user_ref, user_ref, scope)),
        ("SELECT f.run_id,f.goal_revision,f.state,f.reason_code,f.notice_decision,f.change_epoch "
         "FROM goal_review_feedback f JOIN personal_goals g ON g.goal_id=f.goal_id "
         "WHERE f.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY f.run_id",
         (user_ref, user_ref, scope)),
        ("SELECT d.dispute_id,d.status,d.resolved_at FROM goal_evidence_disputes d "
         "JOIN personal_goals g ON g.goal_id=d.goal_id "
         "WHERE d.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY d.dispute_id",
         (user_ref, user_ref, scope)),
        ("SELECT d.dispute_id,d.status,d.resolved_at FROM task_evidence_disputes d "
         "JOIN personal_goals g ON g.goal_id=d.goal_id "
         "WHERE d.user_ref=? AND g.project_id IS ? ORDER BY d.dispute_id",
         (user_ref, scope)),
        ("SELECT s.goal_id,s.status,s.updated_at FROM goal_schedule_requests s "
         "JOIN personal_goals g ON g.goal_id=s.goal_id "
         "WHERE s.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY s.goal_id",
         (user_ref, user_ref, scope)),
        ("SELECT a.goal_id,a.status,a.updated_at FROM goal_review_authorizations a "
         "JOIN personal_goals g ON g.goal_id=a.goal_id "
         "WHERE a.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY a.goal_id",
         (user_ref, user_ref, scope)),
        ("SELECT p.grant_id,p.settings_json FROM goal_review_policies p "
         "JOIN personal_goals g ON g.goal_id=p.goal_id "
         "WHERE g.user_ref=? AND g.project_id IS ? ORDER BY p.grant_id", (user_ref, scope)),
        ("SELECT a.approval_id,a.status,a.expires_at FROM goal_review_approvals a "
         "JOIN personal_goals g ON g.goal_id=a.goal_id "
         "WHERE a.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY a.approval_id",
         (user_ref, user_ref, scope)),
        ("SELECT project_id,role,model_id,status,approval_code,requested_at,approved_at "
         "FROM project_model_access WHERE user_ref=? AND project_id IS ? ORDER BY role",
         (user_ref, scope)),
        ("SELECT l.task_id,l.relation,l.necessity,l.linked_at,t.status FROM goal_personal_task_links l "
         "JOIN personal_goals g ON g.goal_id=l.goal_id "
         "JOIN personal_tasks t ON t.task_id=l.task_id "
         "WHERE l.user_ref=? AND g.user_ref=? AND g.project_id IS ? ORDER BY l.task_id",
         (user_ref, user_ref, scope)),
        ("SELECT h.handoff_id,h.status,h.updated_at,h.verification_evidence_id "
         "FROM agent_handoffs h WHERE h.user_ref=? AND h.project_id IS ? ORDER BY h.handoff_id",
         (user_ref, scope)),
        ("SELECT execution_id,handoff_id,status,started_at,finished_at FROM codex_executions "
         "WHERE user_ref=? AND project_id IS ? ORDER BY execution_id", (user_ref, scope)),
        ("SELECT c.goal_id,c.confirmed_at,c.goal_revision,c.requested_at,c.gate_fingerprint FROM goal_completions c "
         "JOIN personal_goals g ON g.goal_id=c.goal_id "
         "WHERE g.user_ref=? AND g.project_id IS ? ORDER BY c.goal_id", (user_ref, scope)),
    )
    state = [scope]
    state.append([tuple(row) for row in db.execute(
        "SELECT project_id,name,status,sensitivity,updated_at FROM projects WHERE user_ref=? ORDER BY project_id",
        (user_ref,))])
    if scope is None:
        state.append(MemoryStore(db).control_revision_rows(user_ref))
        state.append([tuple(row) for row in db.execute(
            "SELECT grant_id,status,expires_at,confirmed_at,updated_at FROM automation_grants "
            "WHERE user_ref=? AND workflow_id='daily-ai-research-briefing' ORDER BY grant_id",
            (user_ref,))])
        state.append([tuple(row) for row in db.execute(
            "SELECT route_key,status,approval_code,requested_at,approved_at,default_route "
            "FROM personal_response_model_access WHERE user_ref=?", (user_ref,))])
        state.append([tuple(row) for row in db.execute(
            "SELECT route_key,status,approval_code,requested_at,approved_at,default_route "
            "FROM personal_primary_response_access WHERE user_ref=?", (user_ref,))])
        state.append([tuple(row) for row in db.execute(
            "SELECT route_key,status,approval_code,requested_at,approved_at "
            "FROM planner_fallback_access WHERE user_ref=?", (user_ref,))])
        state.append([tuple(row) for row in db.execute(
            "SELECT route_key,status,approval_code,requested_at,approved_at,default_route "
            "FROM personal_planning_model_access WHERE user_ref=?", (user_ref,))])
    state.append([tuple(row) for row in db.execute(
        "SELECT grant_id,status,scope_json,expires_at,updated_at FROM automation_grants "
        "WHERE user_ref=? AND workflow_id='conversation-context' ORDER BY grant_id", (user_ref,))])
    state.append([tuple(row) for row in db.execute(
        "SELECT project_id,updated_at FROM user_mode WHERE user_ref=?", (user_ref,))])
    state.append([tuple(row) for row in db.execute(
        "SELECT entry_id,field,value,source,verification,valid_until,status,updated_at "
        "FROM project_context_entries WHERE user_ref=? AND project_id IS ? ORDER BY entry_id",
        (user_ref, scope))])
    # The project-memory slot is part of the digest even in personal mode.
    state.append(scope_store.memory_control_revision_rows(user_ref, scope))
    for sql, parameters in queries:
        state.append([tuple(row) for row in db.execute(sql, parameters)])
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()









