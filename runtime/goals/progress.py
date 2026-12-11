"""Goal-level milestones, source-labelled evidence and explicit completion."""

import json
import re
import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore


@dataclass(frozen=True)
class Milestone:
    milestone_id: str
    goal_id: str
    title: str
    expected_evidence: str
    due_note: str | None
    status: str
    next_step: str | None


class GoalProgressStore:
    _SENSITIVE = re.compile(
        r"(?i)(https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}|token|password|secret|api.?key|密钥|密码|验证码|身份证|银行卡|护照)"
    )

    def __init__(self, db: sqlite3.Connection, goals: GoalStore | None = None):
        self.db = db
        self.goals = goals or GoalStore(db)

    def _task_problem(self, user_ref, task):
        from runtime.goals.tasks import GoalTaskStore
        tasks = GoalTaskStore(self.db, self.goals)
        if (tasks.progress_status(user_ref, task["task_id"][:8]) != "completed"
                or not tasks.prerequisites_ready(user_ref, task["task_id"])):
            return f"必要任务 {task['task_id'][:8]} 未完成、证据失效或前置任务待核验。"
        return None

    def _confirmation_source(self, goal, summary):
        """Store explicit evidence-to-standard edges on the acceptance record."""
        parts = re.split(r"[；;]引用(任务|目标)证据[：:]", summary)
        summary = parts[0].strip()
        if not 1 <= len(summary) <= 500 or self._SENSITIVE.search(summary):
            raise ValueError("证据须为1–500字的非敏感用户确认摘要。")
        if len(parts) == 1:
            if "引用任务证据" in summary or "引用目标证据" in summary:
                raise ValueError("引用须使用：；引用任务证据/引用目标证据：证据短ID=所支撑标准。")
            return summary, None
        data = {}
        for index in range(1, len(parts), 2):
            kind = parts[index]
            key = "task_evidence_refs" if kind == "任务" else "progress_evidence_refs"
            if key in data:
                raise ValueError("同类引用段只能出现一次。")
            refs = data[key] = []
            for item in parts[index + 1].split("|"):
                match = re.fullmatch(r"\s*([0-9a-fA-F]{8})=([^|]{1,200})\s*", item)
                if not match or not match[2].strip() or self._SENSITIVE.search(match[2]):
                    raise ValueError("引用格式：证据短ID=所支撑标准，用|分隔，合计最多10项。")
                if kind == "任务":
                    rows = self.db.execute(
                        "SELECT e.evidence_id FROM goal_evidence e JOIN personal_goal_tasks t ON t.task_id=e.task_id "
                        "WHERE e.user_ref=? AND t.user_ref=? AND t.goal_id=? AND substr(e.evidence_id,1,8)=?",
                        (goal["user_ref"], goal["user_ref"], goal["goal_id"], match[1].lower())).fetchall()
                else:
                    rows = self.db.execute(
                        "SELECT * FROM goal_progress_evidence WHERE user_ref=? AND goal_id=? AND substr(evidence_id,1,8)=?",
                        (goal["user_ref"], goal["goal_id"], match[1].lower())).fetchall()
                if len(rows) != 1:
                    raise ValueError("引用须为本人同一目标及作用域内的明确证据。")
                ref = {"evidence_id": rows[0]["evidence_id"], "criterion": match[2].strip()}
                if kind == "任务":
                    origins = self.db.execute(
                        "SELECT handoff_id FROM agent_handoffs WHERE verification_evidence_id=? AND user_ref=? AND goal_id=?",
                        (ref["evidence_id"], goal["user_ref"], goal["goal_id"])).fetchall()
                    if len(origins) > 1:
                        raise ValueError("引用证据的交接来源不明确。")
                    if origins:
                        ref["handoff_id"] = origins[0]["handoff_id"]
                else:
                    ref["source_snapshot"] = self._source_snapshot(goal, rows[0])
                if ref not in refs:
                    refs.append(ref)
                if sum(len(items) for items in data.values()) > 10:
                    raise ValueError("每次验收最多引用10项证据支撑关系。")
        source = json.dumps(data, ensure_ascii=False, sort_keys=True)
        problem = self._reference_problem(goal, source)
        if problem:
            raise ValueError(problem)
        return summary, source

    @staticmethod
    def _source_identity(goal, evidence):
        return {"kind": "progress", "evidence_id": evidence["evidence_id"], "goal_id": evidence["goal_id"],
                "user_ref": evidence["user_ref"], "project_id": goal["project_id"],
                "goal_revision": evidence["goal_revision"], "source_type": evidence["evidence_type"],
                "source_run_id": evidence["source_run_id"], "source_ref": evidence["source_ref"],
                "summary": evidence["summary"], "recorded_at": evidence["recorded_at"]}

    def _source_snapshot(self, goal, evidence):
        return hashlib.sha256(json.dumps(self._source_identity(goal, evidence),
                                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def _source_state(self, goal, evidence):
        if evidence["evidence_type"] == "pending_verification":
            if self.db.execute("SELECT 1 FROM goal_source_rechecks WHERE evidence_id=? AND status='invalid'",
                               (evidence["evidence_id"],)).fetchone():
                return "invalid"
            checked = self.latest_source_recheck(goal["user_ref"], evidence["evidence_id"])
            if checked and checked["status"] == "authorization_required":
                return "authorization_required"
            return "indeterminate"
        if not evidence["valid"] or evidence["goal_revision"] != goal["revision"]:
            return "invalid"
        if evidence["evidence_type"] == "tool_verified":
            try:
                refs = json.loads(evidence["source_ref"] or "[]")
            except (ValueError, TypeError):
                return "indeterminate"
            if (not isinstance(refs, list) or not 1 <= len(refs) <= 5
                    or any(not isinstance(ref, str) or not ref for ref in refs)):
                return "indeterminate"
            origin = self.db.execute(
                "SELECT r.workflow_id,g.user_ref,e.subject_ref FROM workflow_runs r "
                "JOIN automation_grants g ON g.grant_id=r.automation_grant_id "
                "JOIN event_inbox e ON e.event_id=r.trigger_event_id WHERE r.run_id=?",
                (evidence["source_run_id"],)).fetchone()
            if (not origin or origin["workflow_id"] != "goal-review" or origin["user_ref"] != goal["user_ref"]
                    or origin["subject_ref"] != goal["goal_id"]):
                return "indeterminate"
            checked = self.latest_source_recheck(goal["user_ref"], evidence["evidence_id"])
            if checked:
                return checked["status"]
        return "available"

    def evidence_identity(self, user_ref, short_id):
        if not re.fullmatch(r"[0-9a-f]{8}", short_id):
            return None
        rows = self.db.execute(
            "SELECT e.* FROM goal_progress_evidence e JOIN personal_goals g ON g.goal_id=e.goal_id "
            "WHERE e.user_ref=? AND g.user_ref=? AND g.project_id IS ? AND substr(e.evidence_id,1,8)=?",
            (user_ref, user_ref, self.goals.project_id, short_id)).fetchall()
        if len(rows) != 1:
            return None
        goal = self.goals._row(user_ref, rows[0]["goal_id"][:8])
        if not goal:
            return None
        with transaction(self.db):
            self._refresh_references(goal)
            evidence = self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?",
                                       (rows[0]["evidence_id"],)).fetchone()
            return self._source_identity(goal, evidence) | {"availability": self._source_state(goal, evidence)}

    def _reference_problem(self, goal, source, ancestry=()):
        try:
            data = json.loads(source)
            if (not isinstance(data, dict) or not data
                    or set(data) - {"task_evidence_refs", "progress_evidence_refs"}
                    or any(not isinstance(items, list) or not items for items in data.values())
                    or not 1 <= sum(len(items) for items in data.values()) <= 10):
                return "引用关系格式不可核验。"
            for ref in data.get("progress_evidence_refs", []):
                if (not isinstance(ref, dict) or set(ref) != {"evidence_id", "criterion", "source_snapshot"}
                        or not isinstance(ref["evidence_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", ref["evidence_id"])
                        or not isinstance(ref["criterion"], str) or not ref["criterion"].strip()
                        or not isinstance(ref["source_snapshot"], str) or not re.fullmatch(r"[0-9a-f]{64}", ref["source_snapshot"])):
                    return "引用关系格式不可核验。"
                if ref["evidence_id"] in ancestry:
                    return "证据引用存在循环。"
                evidence = self.db.execute(
                    "SELECT * FROM goal_progress_evidence WHERE evidence_id=? AND user_ref=? AND goal_id=?",
                    (ref["evidence_id"], goal["user_ref"], goal["goal_id"])).fetchone()
                if not evidence or self._source_snapshot(goal, evidence) != ref["source_snapshot"]:
                    return "引用来源、版本或原始记录已变化，须重新核验。"
                state = self._source_state(goal, evidence)
                if state != "available":
                    return f"引用目标证据 {ref['evidence_id'][:8]} 当前状态 {state}，不能支持验收。"
                if evidence["evidence_type"] == "user_confirmation" and evidence["source_ref"]:
                    problem = self._reference_problem(goal, evidence["source_ref"], (*ancestry, evidence["evidence_id"]))
                    if problem:
                        return problem
            for ref in data.get("task_evidence_refs", []):
                if (not isinstance(ref, dict) or set(ref) not in (
                        {"evidence_id", "criterion"}, {"evidence_id", "criterion", "handoff_id"})
                        or not isinstance(ref["evidence_id"], str)
                        or not re.fullmatch(r"[0-9a-f]{32}", ref["evidence_id"])
                        or not isinstance(ref["criterion"], str) or not ref["criterion"].strip()):
                    return "引用关系格式不可核验。"
                evidence = self.db.execute(
                    "SELECT e.valid,t.status FROM goal_evidence e JOIN personal_goal_tasks t ON t.task_id=e.task_id "
                    "WHERE e.evidence_id=? AND e.user_ref=? AND t.user_ref=? AND t.goal_id=?",
                    (ref["evidence_id"], goal["user_ref"], goal["user_ref"], goal["goal_id"])).fetchone()
                if not evidence or not evidence["valid"] or evidence["status"] == "cancelled":
                    return f"引用任务证据 {ref['evidence_id'][:8]} 已失效、撤回或不属于当前目标。"
                handoffs = self.db.execute(
                    "SELECT * FROM agent_handoffs WHERE verification_evidence_id=? AND user_ref=? AND goal_id=?",
                    (ref["evidence_id"], goal["user_ref"], goal["goal_id"])).fetchall()
                if "handoff_id" in ref and (not isinstance(ref["handoff_id"], str)
                        or not re.fullmatch(r"[0-9a-f]{32}", ref["handoff_id"])
                        or len(handoffs) != 1 or handoffs[0]["handoff_id"] != ref["handoff_id"]):
                    return "引用时的交接与当前验收证据不一致，须重新核验。"
                for handoff in handoffs:
                    if handoff["status"] != "user_verified":
                        return "引用的交接验收已撤回或待核验。"
                    if handoff["executor"] == "codex":
                        from runtime.router.artifacts import AgentArtifactStore
                        if not AgentArtifactStore(self.db).checked_for_handoff(
                                goal["user_ref"], goal["project_id"], handoff["handoff_id"]):
                            return "引用证据的交付产物已变化、撤回或当前不可核验。"
        except (ValueError, TypeError, KeyError, RecursionError):
            return "引用关系格式不可核验。"
        return None

    def _refresh_references(self, goal):
        if not goal:
            return
        rows = self.db.execute(
            "SELECT * FROM goal_progress_evidence WHERE goal_id=? AND user_ref=? "
            "AND evidence_type='user_confirmation' AND valid=1 AND source_ref IS NOT NULL",
            (goal["goal_id"], goal["user_ref"])).fetchall()
        for evidence in rows:
            problem = self._reference_problem(goal, evidence["source_ref"])
            if not problem:
                continue
            stamp = datetime.now(timezone.utc).isoformat()
            reason = "引用证据待重新核验：" + problem
            if self.goals.is_completed(goal["goal_id"]):
                if not self.db.execute(
                        "SELECT 1 FROM goal_evidence_disputes WHERE evidence_id=? AND status='open'",
                        (evidence["evidence_id"],)).fetchone():
                    self.db.execute(
                        "INSERT INTO goal_evidence_disputes "
                        "(dispute_id,goal_id,evidence_id,user_ref,reason,status,reported_at) "
                        "VALUES (?,?,?,?,?,'open',?)",
                        (uuid4().hex, goal["goal_id"], evidence["evidence_id"], goal["user_ref"], reason, stamp))
                continue
            self.db.execute(
                "UPDATE goal_progress_evidence SET valid=0,resolved_at=?,resolution_note=? "
                "WHERE goal_id=? AND milestone_id IS ? AND evidence_type='user_confirmation' AND valid=1",
                (stamp, reason, goal["goal_id"], evidence["milestone_id"]))
            self.db.execute(
                "UPDATE goal_milestones SET status='planned',updated_at=? "
                "WHERE milestone_id=? AND status='verified'", (stamp, evidence["milestone_id"]))
            self.db.execute("DELETE FROM goal_completions WHERE goal_id=? AND confirmed_at IS NULL",
                            (goal["goal_id"],))

    def _completion_problem(self, user_ref, goal):
        """One gate for both the request and final, transactional confirmation."""
        self._refresh_references(goal)
        if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
            return "仅本人已确认且未完成的目标可申请完成。"
        gid = goal["goal_id"]
        if not goal["success_criteria"]:
            return "完成标准尚未确认。"
        for table in ("goal_evidence_disputes", "task_evidence_disputes"):
            if self.db.execute(f"SELECT 1 FROM {table} WHERE goal_id=? AND status='open'",
                               (gid,)).fetchone():
                return "目标或任务仍有未处理的证据争议。"
        if self.db.execute(
                "SELECT 1 FROM goal_progress_evidence WHERE goal_id=? "
                "AND evidence_type='pending_verification' AND resolved_at IS NULL", (gid,)).fetchone():
            return "目标仍有未处理的待核验证据。"
        if self.db.execute(
                "SELECT 1 FROM agent_handoffs h LEFT JOIN goal_evidence e "
                "ON e.evidence_id=h.verification_evidence_id AND e.task_id=h.task_id "
                "AND e.user_ref=h.user_ref WHERE h.goal_id=? AND "
                "(h.status IN ('pending','ready','needs_verification') OR "
                "(h.status='user_verified' AND COALESCE(e.valid,0)<>1))", (gid,)).fetchone():
            return "交接尚未核验或其验收证据已失效。"
        if self.db.execute(
                "SELECT 1 FROM codex_executions x JOIN agent_handoffs h ON h.handoff_id=x.handoff_id "
                "WHERE h.goal_id=? AND x.status IN ('running','unknown')", (gid,)).fetchone():
            return "外部执行尚在进行或效果未知；取消交接不能消除未知效果。"
        tasks = self.db.execute(
            "SELECT * FROM personal_goal_tasks WHERE goal_id=? AND user_ref=?",
            (gid, user_ref)).fetchall()
        links = self.db.execute(
            "SELECT l.necessity,t.status,t.completed_at FROM goal_personal_task_links l "
            "JOIN personal_tasks t ON t.task_id=l.task_id AND t.user_id=l.user_ref "
            "WHERE l.goal_id=? AND l.user_ref=?", (gid, user_ref)).fetchall()
        if any(row["necessity"] == "unclassified" for row in [*tasks, *links]):
            return "历史任务必要性待分类；专属/独立关系不能代替必要/参考分类。"
        for task in tasks:
            if task["necessity"] == "required":
                problem = self._task_problem(user_ref, task)
                if problem:
                    return problem
        if any(row["necessity"] == "required" and
               (row["status"] != "completed" or not row["completed_at"]) for row in links):
            return "必要的个人Task尚未完成。"
        milestones = self.db.execute(
            "SELECT * FROM goal_milestones WHERE goal_id=? AND user_ref=?", (gid, user_ref)).fetchall()
        if goal["completion_mode"] == "direct":
            if milestones:
                return "无里程碑计划与现有里程碑冲突，不能绕过未完成的阶段。"
            if not self.db.execute(
                    "SELECT 1 FROM goal_progress_evidence WHERE goal_id=? AND user_ref=? "
                    "AND milestone_id IS NULL AND evidence_type='user_confirmation' "
                    "AND valid=1 AND goal_revision=?", (gid, user_ref, goal["revision"])).fetchone():
                return "无里程碑计划须记录对当前全部完成标准的用户直接确认证据。"
        else:
            if not milestones or any(row["status"] != "verified" for row in milestones):
                return "全部里程碑须有证据并经用户确认；无里程碑须显式设置并确认完成计划。"
            for milestone in milestones:
                if not self.db.execute(
                        "SELECT 1 FROM goal_progress_evidence WHERE milestone_id=? AND user_ref=? "
                        "AND goal_revision=? AND evidence_type='user_confirmation' AND valid=1",
                        (milestone["milestone_id"], user_ref, goal["revision"])).fetchone():
                    return "里程碑证据不足、已失效或不属于当前目标修订。"
        return None

    def _completion_fingerprint(self, goal):
        gid = goal["goal_id"]
        state = [tuple(goal)]
        related = set()
        pending = [row[0] for row in self.db.execute(
            "SELECT source_ref FROM goal_progress_evidence WHERE goal_id=? AND goal_revision=? "
            "AND evidence_type='user_confirmation' AND valid=1 AND source_ref IS NOT NULL", (gid, goal["revision"]))]
        while pending:
            try:
                refs = json.loads(pending.pop()).get("progress_evidence_refs", [])
                for ref in refs:
                    eid = ref["evidence_id"]
                    if eid in related:
                        continue
                    related.add(eid)
                    row = self.db.execute("SELECT * FROM goal_progress_evidence WHERE goal_id=? AND evidence_id=?",
                                          (gid, eid)).fetchone()
                    if row and row["evidence_type"] == "user_confirmation" and row["source_ref"]:
                        pending.append(row["source_ref"])
            except (ValueError, TypeError, KeyError, AttributeError):
                continue  # The completion gate has already rejected malformed active references.
        for table in ("personal_goal_tasks", "goal_milestones", "goal_progress_evidence",
                      "goal_personal_task_links", "agent_handoffs", "task_evidence_disputes",
                      "goal_evidence_disputes", "goal_source_rechecks"):
            rows = self.db.execute(f"SELECT * FROM {table} WHERE goal_id=? ORDER BY rowid", (gid,))
            state.append([tuple(row) for row in rows
                          if (table != "goal_progress_evidence" or row["evidence_type"] != "tool_verified"
                              or row["evidence_id"] in related)
                          and (table != "goal_source_rechecks" or row["evidence_id"] in related)])
        for sql in (
            "SELECT e.* FROM goal_evidence e JOIN personal_goal_tasks t ON t.task_id=e.task_id WHERE t.goal_id=? ORDER BY e.rowid",
            "SELECT x.* FROM codex_executions x JOIN agent_handoffs h ON h.handoff_id=x.handoff_id WHERE h.goal_id=? ORDER BY x.rowid",
            "SELECT a.* FROM agent_artifacts a JOIN agent_handoffs h ON h.handoff_id=a.handoff_id WHERE h.goal_id=? ORDER BY a.rowid",
            "SELECT l.* FROM goal_task_milestones l JOIN personal_goal_tasks t ON t.task_id=l.task_id WHERE t.goal_id=? ORDER BY l.rowid",
            "SELECT d.* FROM goal_task_dependencies d JOIN personal_goal_tasks t ON t.task_id=d.task_id WHERE t.goal_id=? ORDER BY d.rowid",
            "SELECT t.* FROM personal_tasks t JOIN goal_personal_task_links l ON l.task_id=t.task_id WHERE l.goal_id=? ORDER BY t.rowid",
        ):
            state.append([tuple(row) for row in self.db.execute(sql, (gid,))])
        return hashlib.sha256(json.dumps(state, ensure_ascii=False).encode()).hexdigest()

    def link_task(self, user_ref: str, milestone_short_id: str, task_short_id: str) -> bool:
        from runtime.goals.tasks import GoalTaskStore
        with transaction(self.db):
            milestone = self._row(user_ref, milestone_short_id)
            task = GoalTaskStore(self.db, self.goals)._task_row(user_ref, task_short_id)
            goal = self.goals._row(user_ref, milestone["goal_id"][:8]) if milestone else None
            if (not goal or not task or task["goal_id"] != goal["goal_id"]
                    or goal["status"] == "terminated" or self.goals.is_completed(goal["goal_id"])):
                return False
            if self.db.execute("SELECT 1 FROM goal_task_milestones WHERE task_id=? AND milestone_id=?",
                               (task["task_id"], milestone["milestone_id"])).fetchone():
                return True
            self.goals._revise_plan(goal)
            self.db.execute("INSERT INTO goal_task_milestones VALUES (?,?)",
                            (task["task_id"], milestone["milestone_id"]))
        return True

    def confirm_direct_evidence(self, user_ref: str, goal_short_id: str, summary: str) -> bool:
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if (not goal or goal["status"] != "confirmed" or goal["completion_mode"] != "direct"
                    or self.goals.is_completed(goal["goal_id"]) or self.db.execute(
                        "SELECT 1 FROM goal_milestones WHERE goal_id=?", (goal["goal_id"],)).fetchone()):
                return False
            summary, source = self._confirmation_source(goal, summary)
            self._refresh_references(goal)
            self.db.execute(
                "INSERT INTO goal_progress_evidence "
                "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,source_ref,valid,recorded_at) "
                "VALUES (?,?,?,?,'user_confirmation',?,?,1,?)",
                (uuid4().hex, goal["goal_id"], user_ref, goal["revision"], summary, source,
                 datetime.now(timezone.utc).isoformat()))
        return True

    @staticmethod
    def _milestone(row) -> Milestone:
        return Milestone(*(row[key] for key in (
            "milestone_id", "goal_id", "title", "expected_evidence", "due_note",
            "status", "next_step")))

    def _row(self, user_ref: str, short_id: str):
        if not re.fullmatch(r"[0-9a-f]{8}", short_id):
            return None
        rows = self.db.execute(
            "SELECT m.* FROM goal_milestones m JOIN personal_goals g ON g.goal_id=m.goal_id "
            "WHERE m.user_ref=? AND g.user_ref=? AND g.project_id IS ? "
            "AND substr(m.milestone_id,1,8)=?",
            (user_ref, user_ref, self.goals.project_id, short_id)).fetchall()
        if len(rows) > 1:
            raise ValueError("ambiguous milestone ID")
        return rows[0] if rows else None

    def list_for_goal(self, user_ref: str, goal_short_id: str) -> tuple[Milestone, ...] | None:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        with transaction(self.db):
            self._refresh_references(goal)
        return tuple(self._milestone(row) for row in self.db.execute(
            "SELECT * FROM goal_milestones WHERE goal_id=? AND user_ref=? "
            "ORDER BY created_at,milestone_id", (goal["goal_id"], user_ref)))

    def evidence_for_goal(self, user_ref: str, goal_short_id: str):
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        with transaction(self.db):
            self._refresh_references(goal)
        return tuple(self.db.execute(
            "SELECT * FROM goal_progress_evidence WHERE goal_id=? AND user_ref=? "
            "ORDER BY recorded_at,evidence_id", (goal["goal_id"], user_ref)))

    def acknowledge_pending(self, user_ref: str, evidence_short_id: str,
                            note: str) -> bool:
        if (not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or not 1 <= len(note.strip()) <= 200 or self._SENSITIVE.search(note)):
            return False
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT e.evidence_id FROM goal_progress_evidence e "
                "JOIN personal_goals g ON g.goal_id=e.goal_id AND g.user_ref=e.user_ref "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? "
                "AND e.evidence_type='pending_verification' AND e.resolved_at IS NULL "
                "AND g.status='confirmed' AND g.project_id IS ?",
                (user_ref, evidence_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1:
                return False
            return self.db.execute(
                "UPDATE goal_progress_evidence SET resolved_at=?,resolution_note=? "
                "WHERE evidence_id=? AND resolved_at IS NULL",
                (datetime.now(timezone.utc).isoformat(), note.strip(), rows[0]["evidence_id"])
            ).rowcount == 1

    def latest_source_recheck(self, user_ref: str, evidence_id: str):
        return self.db.execute(
            "SELECT status,checked_at,recheck_id FROM goal_source_rechecks "
            "WHERE user_ref=? AND evidence_id=? ORDER BY rowid DESC LIMIT 1",
            (user_ref, evidence_id)).fetchone()

    def recheck_source(self, user_ref: str, evidence_short_id: str, research) -> str | None:
        if (self.goals.project_id is not None or not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or research is None or research.connection.user_ref != user_ref):
            return None
        def evidence_row():
            rows = self.db.execute(
                "SELECT e.* FROM goal_progress_evidence e JOIN personal_goals g "
                "ON g.goal_id=e.goal_id AND g.user_ref=e.user_ref "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? "
                "AND g.project_id IS NULL AND e.source_run_id IS NOT NULL",
                (user_ref, evidence_short_id)).fetchall()
            return rows[0] if len(rows) == 1 else None
        evidence = evidence_row()
        if evidence is None:
            return None
        source_goal = self.goals._row(user_ref, evidence["goal_id"][:8])
        if source_goal is None:
            return None
        source_snapshot = self._source_snapshot(source_goal, evidence)
        try:
            refs = json.loads(evidence["source_ref"] or "[]")
        except (ValueError, TypeError):
            return None
        if (not isinstance(refs, list) or not 1 <= len(refs) <= 5
                or any(not isinstance(ref, str) or not ref for ref in refs)):
            return None
        previous_check = self.latest_source_recheck(user_ref, evidence["evidence_id"])
        previous_version = tuple(previous_check) if previous_check else None
        try:
            statuses = [research.recheck_source(ref) for ref in dict.fromkeys(refs)]
        except Exception:
            statuses = ["indeterminate"]
        status = ("invalid" if "invalid" in statuses else
                  "authorization_required" if "authorization_required" in statuses else
                  "available" if all(item == "available" for item in statuses) else
                  "indeterminate")
        with transaction(self.db):
            current = evidence_row()
            checked = self.latest_source_recheck(user_ref, evidence["evidence_id"])
            if (current is None or current["source_ref"] != evidence["source_ref"]
                    or current["goal_revision"] != evidence["goal_revision"]
                    or current["valid"] != evidence["valid"]
                    or self._source_snapshot(source_goal, current) != source_snapshot
                    or (tuple(checked) if checked else None) != previous_version):
                return None
            self.db.execute(
                "INSERT INTO goal_source_rechecks VALUES (?,?,?,?,?,?)",
                (uuid4().hex, evidence["evidence_id"], evidence["goal_id"], user_ref,
                 status, datetime.now(timezone.utc).isoformat()))
            if status == "invalid":
                self.db.execute(
                    "UPDATE goal_progress_evidence SET valid=0,resolved_at=COALESCE(resolved_at,?),"
                    "resolution_note=COALESCE(resolution_note,'来源明确失效或撤回') WHERE evidence_id=?",
                    (datetime.now(timezone.utc).isoformat(), evidence["evidence_id"]))
            self._refresh_references(self.goals._row(user_ref, evidence["goal_id"][:8]))
        return status

    def disputes_for_goal(self, user_ref: str, goal_short_id: str):
        goal = self.goals._row(user_ref, goal_short_id)
        if goal is None:
            return None
        with transaction(self.db):
            self._refresh_references(goal)
        return tuple(self.db.execute(
            "SELECT * FROM goal_evidence_disputes WHERE goal_id=? AND user_ref=? "
            "ORDER BY reported_at,dispute_id", (goal["goal_id"], user_ref)))

    def report_completed_dispute(self, user_ref: str, evidence_short_id: str,
                                 reason: str) -> str | None:
        if (not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or not 1 <= len(reason.strip()) <= 200 or self._SENSITIVE.search(reason)):
            return None
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT e.evidence_id,e.goal_id FROM goal_progress_evidence e "
                "JOIN personal_goals g ON g.goal_id=e.goal_id AND g.user_ref=e.user_ref "
                "JOIN goal_completions c ON c.goal_id=g.goal_id AND c.confirmed_at IS NOT NULL "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? "
                "AND g.project_id IS ? AND e.valid=1",
                (user_ref, evidence_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1 or not self.goals._row(user_ref, rows[0]["goal_id"][:8]):
                return None
            if self.db.execute("SELECT 1 FROM goal_evidence_disputes "
                               "WHERE evidence_id=? AND status='open'",
                               (rows[0]["evidence_id"],)).fetchone():
                return None
            dispute_id = uuid4().hex
            self.db.execute(
                "INSERT INTO goal_evidence_disputes "
                "(dispute_id,goal_id,evidence_id,user_ref,reason,status,reported_at) "
                "VALUES (?,?,?,?,?,'open',?)",
                (dispute_id, rows[0]["goal_id"], rows[0]["evidence_id"],
                 user_ref, reason.strip(), datetime.now(timezone.utc).isoformat()))
        return dispute_id

    def resolve_completed_dispute(self, user_ref: str, dispute_short_id: str,
                                  note: str) -> bool:
        if (not re.fullmatch(r"[0-9a-f]{8}", dispute_short_id)
                or not 1 <= len(note.strip()) <= 200 or self._SENSITIVE.search(note)):
            return False
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT d.dispute_id,e.* FROM goal_evidence_disputes d "
                "JOIN goal_progress_evidence e ON e.evidence_id=d.evidence_id AND e.goal_id=d.goal_id AND e.user_ref=d.user_ref "
                "JOIN personal_goals g ON g.goal_id=d.goal_id AND g.user_ref=d.user_ref "
                "WHERE d.user_ref=? AND substr(d.dispute_id,1,8)=? "
                "AND d.status='open' AND g.project_id IS ?",
                (user_ref, dispute_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1 or not self.goals._row(user_ref, rows[0]["goal_id"][:8]):
                return False
            evidence = rows[0]
            goal = self.goals._row(user_ref, evidence["goal_id"][:8])
            if evidence["evidence_type"] == "tool_verified" and self._source_state(goal, evidence) != "available":
                return False
            if evidence["evidence_type"] == "user_confirmation" and evidence["source_ref"]:
                try:
                    refs = json.loads(evidence["source_ref"])
                except (ValueError, TypeError):
                    return False
                if "progress_evidence_refs" in refs and self._reference_problem(goal, evidence["source_ref"]):
                    return False
            self.db.execute(
                "UPDATE goal_evidence_disputes SET status='user_resolved',resolved_at=?, "
                "resolution_note=? WHERE dispute_id=? AND status='open'",
                (datetime.now(timezone.utc).isoformat(), note.strip(), rows[0]["dispute_id"]))
        return True

    def invalidate_evidence(self, user_ref: str, evidence_short_id: str,
                            reason: str) -> bool:
        if (not re.fullmatch(r"[0-9a-f]{8}", evidence_short_id)
                or not 1 <= len(reason.strip()) <= 200
                or self._SENSITIVE.search(reason)):
            return False
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT e.* FROM goal_progress_evidence e "
                "JOIN personal_goals g ON g.goal_id=e.goal_id AND g.user_ref=e.user_ref "
                "WHERE e.user_ref=? AND substr(e.evidence_id,1,8)=? AND e.valid=1 "
                "AND g.project_id IS ?",
                (user_ref, evidence_short_id, self.goals.project_id)).fetchall()
            if len(rows) != 1:
                return False
            evidence = rows[0]
            goal = self.goals._row(user_ref, evidence["goal_id"][:8])
            if not goal or self.goals.is_completed(goal["goal_id"]):
                return False
            stamp = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                "UPDATE goal_progress_evidence SET valid=0,resolved_at=?,resolution_note=? "
                "WHERE evidence_id=? AND valid=1",
                (stamp, reason.strip(), evidence["evidence_id"]))
            if evidence["milestone_id"]:
                self.db.execute("UPDATE goal_milestones SET status='planned',updated_at=? "
                                "WHERE milestone_id=? AND status='verified'",
                                (stamp, evidence["milestone_id"]))
            if evidence["evidence_type"] == "user_confirmation":
                self.db.execute("DELETE FROM goal_completions WHERE goal_id=? AND confirmed_at IS NULL",
                                (goal["goal_id"],))
            self._refresh_references(goal)
        return True

    def add(self, user_ref: str, goal_short_id: str, title: str,
            expected_evidence: str, due_note: str | None = None) -> Milestone | None:
        if not (1 <= len(title.strip()) <= 120 and 1 <= len(expected_evidence.strip()) <= 200):
            raise ValueError("里程碑名称和预期证据须为 1–120/1–200 字。")
        if (self._SENSITIVE.search(title) or self._SENSITIVE.search(expected_evidence)
                or due_note and (len(due_note) > 100 or self._SENSITIVE.search(due_note))):
            raise ValueError("里程碑不得包含敏感正文或链接。")
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if not goal or goal["status"] == "terminated" or self.goals.is_completed(goal["goal_id"]):
                return None
            if goal["completion_mode"] == "direct":
                raise ValueError("当前为无里程碑计划；请先显式改为里程碑计划并重新确认。")
            stamp = datetime.now(timezone.utc).isoformat()
            if goal["status"] in {"confirmed", "paused"}:
                self.goals._revise_plan(goal)
            milestone_id = uuid4().hex
            self.db.execute(
                "INSERT INTO goal_milestones "
                "(milestone_id,goal_id,user_ref,title,expected_evidence,due_note,status,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,'planned',?,?)",
                (milestone_id, goal["goal_id"], user_ref, title.strip(),
                 expected_evidence.strip(), due_note, stamp, stamp))
        return self._milestone(self._row(user_ref, milestone_id[:8]))

    def confirm_evidence(self, user_ref: str, milestone_short_id: str,
                         summary: str) -> Milestone | None:
        with transaction(self.db):
            milestone = self._row(user_ref, milestone_short_id)
            goal = (self.db.execute("SELECT * FROM personal_goals WHERE goal_id=? AND user_ref=?",
                                    (milestone["goal_id"], user_ref)).fetchone() if milestone else None)
            self._refresh_references(goal)
            milestone = self._row(user_ref, milestone_short_id)
            if (not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"])
                    or milestone["status"] in {"verified", "skipped"}):
                return None
            supports = self.db.execute(
                "SELECT t.* FROM goal_task_milestones l JOIN personal_goal_tasks t ON t.task_id=l.task_id "
                "WHERE l.milestone_id=?", (milestone["milestone_id"],)).fetchall()
            if any(task["necessity"] == "unclassified" or
                   task["necessity"] == "required" and self._task_problem(user_ref, task)
                   for task in supports):
                return None
            summary, source = self._confirmation_source(goal, summary)
            stamp = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                "INSERT INTO goal_progress_evidence "
                "(evidence_id,goal_id,milestone_id,user_ref,goal_revision,evidence_type,summary,source_ref,valid,recorded_at) "
                "VALUES (?,?,?,?,?,'user_confirmation',?,?,1,?)",
                (uuid4().hex, goal["goal_id"], milestone["milestone_id"], user_ref,
                 goal["revision"], summary, source, stamp))
            self.db.execute(
                "UPDATE goal_milestones SET status='verified',next_step=NULL,updated_at=? "
                "WHERE milestone_id=?", (stamp, milestone["milestone_id"]))
        return self._milestone(self._row(user_ref, milestone_short_id))

    def record_automated(self, run, event, outcome, now: datetime) -> None:
        if not event["subject_ref"] or not outcome.tool_call_refs:
            return
        with transaction(self.db):
            goal = self.db.execute(
                "SELECT goal_id,user_ref,revision,status FROM personal_goals "
                "WHERE goal_id=? AND project_id IS NULL",
                (event["subject_ref"],)).fetchone()
            if not goal:
                return
            verified = bool(outcome.status == "completed" and outcome.tool_call_refs
                            and outcome.provenance_refs and goal["status"] == "confirmed"
                            and not self.goals.is_completed(goal["goal_id"]))
            refs = [ref[:300] for ref in outcome.provenance_refs[:5]
                    if isinstance(ref, str)]
            self.db.execute(
                "INSERT OR IGNORE INTO goal_progress_evidence "
                "(evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,source_ref,"
                "source_run_id,valid,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, goal["goal_id"], goal["user_ref"], goal["revision"],
                 "tool_verified" if verified else "pending_verification",
                 "自动复查取得授权来源" if verified else "自动复查结果待核验",
                 json.dumps(refs, ensure_ascii=False), run["run_id"],
                 int(verified), now.isoformat()))

    def request_completion(self, user_ref: str, goal_short_id: str) -> tuple[bool, str]:
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            problem = self._completion_problem(user_ref, goal)
            if problem:
                return False, problem
            stamp = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                "INSERT INTO goal_completions(goal_id,user_ref,goal_revision,requested_at,gate_fingerprint) "
                "VALUES (?,?,?,?,?) ON CONFLICT(goal_id) DO UPDATE SET "
                "goal_revision=excluded.goal_revision,requested_at=excluded.requested_at,confirmed_at=NULL,"
                "gate_fingerprint=excluded.gate_fingerprint",
                (goal["goal_id"], user_ref, goal["revision"], stamp, self._completion_fingerprint(goal)))
        return True, (f"完成标准：{goal['success_criteria']}。必要任务、证据及交接已核对；"
                      "请在 10 分钟内明确确认完成该目标，状态变化后须重新申请。")

    def complete(self, user_ref: str, goal_short_id: str) -> bool:
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            request = (self.db.execute(
                "SELECT * FROM goal_completions WHERE goal_id=? AND user_ref=?",
                (goal["goal_id"], user_ref)).fetchone() if goal else None)
            now = datetime.now(timezone.utc)
            if (not goal or goal["status"] != "confirmed" or not request
                    or request["confirmed_at"] or request["goal_revision"] != goal["revision"]
                    or now - datetime.fromisoformat(request["requested_at"]) > timedelta(minutes=10)):
                return False
            if (self._completion_problem(user_ref, goal) or not request["gate_fingerprint"]
                    or request["gate_fingerprint"] != self._completion_fingerprint(goal)):
                return False
            self.goals._cancel_review_schedule_request(goal["goal_id"])
            self.goals._sync_dedicated_reminders(goal["goal_id"], "cancel")
            self.db.execute("UPDATE goal_completions SET confirmed_at=? WHERE goal_id=?",
                            (now.isoformat(), goal["goal_id"]))
        return True



