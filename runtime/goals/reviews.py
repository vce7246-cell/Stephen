"""Goal reviews, explicit authorization, and schedule requests."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from uuid import uuid4

from runtime.core.clock import utc_text
from runtime.database.repositories import transaction
from runtime.scheduler.service import next_scheduled_at
from runtime.workflows.definitions import GOAL_REVIEW_ID, GOAL_REVIEW_VERSION
from runtime.goals.store import GoalStore
from runtime.core.goal_deadlines import deadline_state


@dataclass(frozen=True)
class GoalReview:
    review_id: str
    goal_id: str
    user_ref: str
    assessment: str
    summary: str
    next_step: str
    reviewed_at: str


class GoalReviewStore:
    _SENSITIVE = re.compile(
        r"(?i)(https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}|token|password|secret|api.?key|密钥|密码|验证码|身份证|银行卡|护照)"
    )
    _ASSESSMENTS = {"on_track", "at_risk", "blocked", "achieved"}

    def __init__(self, db: sqlite3.Connection, goals: GoalStore | None = None):
        self.db = db
        self.goals = goals or GoalStore(db)

    @staticmethod
    def _review(row) -> GoalReview:
        return GoalReview(*(row[key] for key in (
            "review_id", "goal_id", "user_ref", "assessment", "summary",
            "next_step", "reviewed_at")))

    def record(self, user_ref: str, goal_short_id: str, assessment: str,
               summary: str, next_step: str) -> GoalReview | None:
        if assessment not in self._ASSESSMENTS:
            raise ValueError("unsupported Goal review assessment")
        if not (1 <= len(summary.strip()) <= 500 and 1 <= len(next_step.strip()) <= 300):
            raise ValueError("review summary or next step outside allowed length")
        if self._SENSITIVE.search(summary) or self._SENSITIVE.search(next_step):
            return None
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if not goal or goal["status"] != "confirmed" or self.goals.is_completed(goal["goal_id"]):
                return None
            review_id = uuid4().hex
            stamp = datetime.now(timezone.utc).isoformat()
            self.db.execute(
                """INSERT INTO goal_reviews
                (review_id,goal_id,user_ref,assessment,summary,next_step,reviewed_at)
                VALUES (?,?,?,?,?,?,?)""",
                (review_id, goal["goal_id"], user_ref, assessment,
                 summary.strip(), next_step.strip(), stamp))
        row = self.db.execute("SELECT * FROM goal_reviews WHERE review_id=?", (review_id,)).fetchone()
        return self._review(row)

    def list_for_goal(self, user_ref: str, goal_short_id: str) -> tuple[GoalReview, ...] | None:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        return tuple(self._review(row) for row in self.db.execute(
            """SELECT * FROM goal_reviews WHERE user_ref=? AND goal_id=?
            ORDER BY reviewed_at, review_id""", (user_ref, goal["goal_id"])))

    def create_schedule_request(self, user_ref: str, goal_short_id: str, cadence: str,
                        weekday: int | None, local_time: str, timezone_name: str):
        if cadence not in {"daily", "weekly"}:
            raise ValueError("复查周期仅支持每天或每周。")
        if ((cadence == "daily" and weekday is not None)
                or (cadence == "weekly" and (type(weekday) is not int or not 0 <= weekday <= 6))):
            raise ValueError("每周复查需要有效星期；每天复查不接受星期参数。")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", local_time):
            raise ValueError("复查时间须为 24 小时制 HH:MM。")
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, TypeError):
            raise ValueError("请提供有效时区，例如 Asia/Shanghai。") from None
        now = datetime.now(timezone.utc).isoformat()
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if (not goal or goal["project_id"] is not None or goal["status"] != "confirmed"
                    or self.goals.is_completed(goal["goal_id"])):
                return None
            self.goals._revoke_review_authorization(goal["goal_id"], now)
            self.db.execute("UPDATE goal_review_approvals SET status='cancelled' "
                            "WHERE goal_id=? AND status='pending'", (goal["goal_id"],))
            self.db.execute(
                """INSERT INTO goal_schedule_requests
                (goal_id,user_ref,cadence,weekday,local_time,timezone,status,requested_at,updated_at)
                VALUES (?,?,?,?,?,?,'requested',?,?)
                ON CONFLICT(goal_id) DO UPDATE SET user_ref=excluded.user_ref,
                cadence=excluded.cadence,weekday=excluded.weekday,local_time=excluded.local_time,
                timezone=excluded.timezone,status='requested',requested_at=excluded.requested_at,
                updated_at=excluded.updated_at""",
                (goal["goal_id"], user_ref, cadence, weekday, local_time, timezone_name, now, now))
        return self.schedule_request(user_ref, goal_short_id)

    def cancel_schedule_request(self, user_ref: str, goal_short_id: str) -> bool:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return False
        with transaction(self.db):
            requested = self.db.execute(
                "SELECT 1 FROM goal_schedule_requests WHERE goal_id=? AND status='requested'",
                (goal["goal_id"],)).fetchone()
            self.goals._cancel_review_schedule_request(goal["goal_id"])
            return requested is not None

    def schedule_request(self, user_ref: str, goal_short_id: str):
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        return self.db.execute(
            "SELECT * FROM goal_schedule_requests WHERE user_ref=? AND goal_id=?",
            (user_ref, goal["goal_id"])).fetchone()

    def preview_authorization(self, user_ref: str, goal_short_id: str, *, execution_policy=None):
        if execution_policy is not None:
            from runtime.goals.execution import validate_policy
            execution_policy = validate_policy(execution_policy)
        now = datetime.now(timezone.utc)
        with transaction(self.db):
            goal = self.goals._row(user_ref, goal_short_id)
            if (not goal or goal["project_id"] is not None or goal["status"] != "confirmed"
                    or deadline_state(goal["deadline_note"], now) not in {"future", "unlimited"}
                    or self.goals.is_completed(goal["goal_id"])):
                return None
            request = self.db.execute(
                "SELECT * FROM goal_schedule_requests WHERE goal_id=? AND user_ref=? AND status='requested'",
                (goal["goal_id"], user_ref)).fetchone()
            if not request:
                return None
            if execution_policy is None and self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='goal_review_policies'").fetchone():
                prior = self.db.execute("SELECT p.settings_json FROM goal_review_policies p "
                                        "JOIN goal_review_authorizations a ON a.grant_id=p.grant_id "
                                        "WHERE a.goal_id=?", (goal["goal_id"],)).fetchone()
                if prior:
                    execution_policy = json.loads(prior[0])
            self.db.execute(
                "UPDATE goal_review_approvals SET status='cancelled' "
                "WHERE goal_id=? AND status='pending'", (goal["goal_id"],))
            approval_id = uuid4().hex
            self.db.execute(
                """INSERT INTO goal_review_approvals
                (approval_id,goal_id,user_ref,goal_revision,request_updated_at,requested_at,expires_at,status)
                VALUES (?,?,?,?,?,?,?,'pending')""",
                (approval_id, goal["goal_id"], user_ref, goal["revision"],
                 request["updated_at"], utc_text(now), utc_text(now + timedelta(minutes=10))))
            if execution_policy is not None:
                self.db.execute("UPDATE goal_review_approvals SET execution_policy_json=? WHERE approval_id=?",
                                (json.dumps(execution_policy), approval_id))
            return approval_id[:8], (dict(request, execution_policy=execution_policy)
                                     if execution_policy is not None else request)

    def confirm_authorization(self, user_ref: str, approval_short_id: str):
        if not re.fullmatch(r"[0-9a-f]{8}", approval_short_id):
            return None
        now = datetime.now(timezone.utc)
        stamp = utc_text(now)
        with transaction(self.db):
            approvals = self.db.execute(
                "SELECT * FROM goal_review_approvals WHERE user_ref=? AND substr(approval_id,1,8)=?",
                (user_ref, approval_short_id)).fetchall()
            if len(approvals) != 1:
                return None
            approval = approvals[0]
            goal = self.db.execute("SELECT * FROM personal_goals WHERE goal_id=? AND user_ref=?",
                                   (approval["goal_id"], user_ref)).fetchone()
            request = self.db.execute(
                "SELECT * FROM goal_schedule_requests WHERE goal_id=? AND user_ref=?",
                (approval["goal_id"], user_ref)).fetchone()
            if (not goal or goal["project_id"] is not None or self.goals.project_id is not None
                    or deadline_state(goal["deadline_note"], now) not in {"future", "unlimited"}
                    or not request or approval["status"] != "pending"
                    or approval["expires_at"] <= stamp or goal["status"] != "confirmed"
                    or self.goals.is_completed(goal["goal_id"])
                    or goal["revision"] != approval["goal_revision"]
                    or request["updated_at"] != approval["request_updated_at"]
                    or request["status"] != "requested"):
                return None
            self.goals._revoke_review_authorization(goal["goal_id"], stamp)
            expression = (f"daily@{request['local_time']}" if request["cadence"] == "daily"
                          else f"weekly@{request['weekday']}@{request['local_time']}")
            grant_id, schedule_id = uuid4().hex, uuid4().hex
            self.db.execute(
                """INSERT INTO automation_grants
                (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
                 valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
                (grant_id, GOAL_REVIEW_ID, user_ref,
                 json.dumps({"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                             "goal_id": goal["goal_id"], "goal_revision": goal["revision"]}),
                 json.dumps({"version": 1, "channels": ["wecom"]}), request["timezone"],
                 stamp, utc_text(now + timedelta(days=90)), stamp, stamp, stamp))
            self.db.execute(
                """INSERT INTO schedules
                (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,timezone,
                 enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
                VALUES (?,?,?,?,?,?,1,?,'run-once','forbid-overlap',?,?)""",
                (schedule_id, GOAL_REVIEW_ID, GOAL_REVIEW_VERSION, grant_id,
                 expression, request["timezone"],
                 utc_text(next_scheduled_at(now, expression, request["timezone"])), stamp, stamp))
            self.db.execute(
                """INSERT INTO goal_review_authorizations
                (goal_id,user_ref,goal_revision,grant_id,schedule_id,status,created_at,updated_at)
                VALUES (?,?,?,?,?,'active',?,?)
                ON CONFLICT(goal_id) DO UPDATE SET user_ref=excluded.user_ref,
                goal_revision=excluded.goal_revision,grant_id=excluded.grant_id,
                schedule_id=excluded.schedule_id,status='active',updated_at=excluded.updated_at""",
                (goal["goal_id"], user_ref, goal["revision"], grant_id, schedule_id, stamp, stamp))
            self.db.execute("UPDATE goal_review_approvals SET status='consumed' WHERE approval_id=?",
                            (approval["approval_id"],))
            if "execution_policy_json" in approval.keys() and approval["execution_policy_json"] is not None:
                self.db.execute("INSERT INTO goal_review_policies VALUES (?,?,?)",
                                (grant_id, goal["goal_id"], approval["execution_policy_json"]))
            return schedule_id

    def authorization(self, user_ref: str, goal_short_id: str):
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        return self.db.execute(
            "SELECT * FROM goal_review_authorizations WHERE goal_id=? AND user_ref=?",
            (goal["goal_id"], user_ref)).fetchone()

    def latest_notification_reason(self, user_ref: str, goal_short_id: str) -> str:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return "无此目标"
        feedback = self.db.execute(
            "SELECT f.*,r.failure_code,r.status AS run_status FROM goal_review_feedback f "
            "JOIN workflow_runs r ON r.run_id=f.run_id WHERE f.goal_id=? AND f.user_ref=? "
            "ORDER BY f.rowid DESC LIMIT 1", (goal["goal_id"], user_ref)).fetchone()
        if feedback:
            if feedback["notice_decision"] == "uncertain" or feedback["failure_code"] in {
                    "NOTIFICATION_UNKNOWN", "UNKNOWN_NOTIFICATION_EFFECT"}:
                return "发送效果未确认，已停止自动重发；请人工核对"
            if feedback["failure_code"] == "UNKNOWN_AGENT_EFFECT":
                return "执行效果未确认，不重放未知动作；请人工核对"
            receipt = self.db.execute("SELECT status FROM notification_deliveries WHERE run_id=?",
                                      (feedback["run_id"],)).fetchone()
            if receipt:
                return "本次复查变化已通知" if receipt[0] == "delivered" else "本次通知送达状态待核对，不自动补发"
            return {"unchanged": "本次内容无实质变化，未重复发送",
                    "rate_limited": "通知限频，反馈与原事件已保留；窗口结束后复核当前授权再通知",
                    "merged": "已合并至后续通知，原反馈可查询",
                    "query_only": "本次结果仅供查询；缺少可验证变化或当前通知授权"}.get(
                        feedback["notice_decision"], "本次通知未确认送达，请核对复查状态")
        row = self.db.execute(
            """SELECT r.status,r.failure_code,r.run_id,o.payload_json
            FROM workflow_runs r JOIN event_inbox e ON e.event_id=r.trigger_event_id
            LEFT JOIN agent_outcomes o ON o.run_id=r.run_id
            WHERE e.subject_ref=? AND r.workflow_id='goal-review'
            ORDER BY r.created_at DESC,e.rowid DESC LIMIT 1""",
            (goal["goal_id"],)).fetchone()
        if not row:
            return "尚无自动复查通知"
        if row["status"] == "succeeded_silent":
            if row["payload_json"]:
                from runtime.core.contracts_v1 import AgentOutcomeV1
                if AgentOutcomeV1.from_json(row["payload_json"]).meaningful:
                    return "本次内容无实质变化，未重复发送"
            return "本次没有值得通知的新变化，未发送"
        if row["status"] == "succeeded":
            delivery = self.db.execute(
                "SELECT status FROM notification_deliveries WHERE run_id=? ORDER BY created_at DESC LIMIT 1",
                (row["run_id"],)).fetchone()
            return ("本次复查变化已通知" if delivery and delivery["status"] == "delivered"
                    else "本次通知送达状态待核对")
        if row["failure_code"] == "GOAL_NOTICE_EFFECT_UNCERTAIN":
            return "发送效果未确认，已停止自动重发；请人工核对"
        if row["status"] in {"blocked", "cancelled", "failed"}:
            return "本次复查受阻或已停止，未确认通知送达；请核对授权与复查状态"
        return "复查处理中，尚无送达回执"
    def latest_automated_review(self, user_ref: str, goal_short_id: str) -> str | None:
        goal = self.goals._row(user_ref, goal_short_id)
        if not goal:
            return None
        feedback = self.db.execute(
            "SELECT * FROM goal_review_feedback WHERE goal_id=? AND user_ref=? ORDER BY rowid DESC LIMIT 1",
            (goal["goal_id"], user_ref)).fetchone()
        if feedback:
            from runtime.goals.notifications import GoalNotificationClaims
            run = self.db.execute("SELECT failure_code FROM workflow_runs WHERE run_id=?", (feedback["run_id"],)).fetchone()
            if run and run[0] in {"INVALID_AGENT_CHECKPOINT", "UNKNOWN_AGENT_EFFECT"}:
                return (f"UNKNOWN（{run[0]}）｜复查 {feedback['run_id']}｜原反馈历史保留，检查点待核验"
                        "｜责任：用户｜下一步：核对原执行，不能凭旧进展继续或重放未知动作。")
            outcome = self.db.execute("SELECT payload_json FROM agent_outcomes WHERE run_id=?",
                                      (feedback["run_id"],)).fetchone()
            refs = json.loads(outcome[0]).get("provenance_refs", []) if outcome else []
            sources = []
            for ref in refs:
                source = self.db.execute("SELECT canonical_url FROM ai_research_source_refs "
                                         "WHERE user_ref=? AND provenance_ref=?", (user_ref, ref)).fetchone()
                if source and source[0] not in sources:
                    sources.append(source[0])
                if len(sources) == 3:
                    break
            detail = ("Tool 来源可追溯；历史来源（未实时复核）：" + "、".join(sources)
                      if sources else "Tool 引用未定位；来源待核验")
            current = ("｜当前证据／来源授权待核验；历史反馈不代表当前可继续或验收。"
                       if feedback["state"] == "progress" and not GoalNotificationClaims(self.db).progress_available(
                           feedback["run_id"], datetime.now(timezone.utc)) else "")
            return GoalNotificationClaims(self.db).describe(feedback) + "｜" + detail + current
        row = self.db.execute(
            """SELECT r.status,r.failure_code,o.payload_json FROM workflow_runs r
            JOIN event_inbox e ON e.event_id=r.trigger_event_id
            JOIN goal_review_authorizations a ON a.goal_id=e.subject_ref
            LEFT JOIN agent_outcomes o ON o.run_id=r.run_id
            WHERE e.subject_ref=? AND a.user_ref=? AND r.workflow_id=?
            ORDER BY r.created_at DESC LIMIT 1""",
            (goal["goal_id"], user_ref, GOAL_REVIEW_ID)).fetchone()
        if not row:
            return None
        if row["status"] not in {"succeeded", "succeeded_silent"}:
            if row["payload_json"]:
                from runtime.core.contracts_v1 import AgentOutcomeV1
                outcome = AgentOutcomeV1.from_json(row["payload_json"])
                if outcome.error and outcome.error.get("code") == "research_grant_missing":
                    return "受阻：AI Research 来源授权缺失或已撤销；需要重新授权。"
            return f"{row['status']}（{row['failure_code'] or '等待处理'}）"
        if not row["payload_json"]:
            return "已执行，但缺少可展示的 Agent 证据"
        from runtime.core.contracts_v1 import AgentOutcomeV1
        outcome = AgentOutcomeV1.from_json(row["payload_json"])
        sources = []
        if outcome.tool_call_refs:
            for ref in dict.fromkeys(outcome.provenance_refs):
                row = self.db.execute(
                    "SELECT canonical_url FROM ai_research_source_refs "
                    "WHERE user_ref=? AND provenance_ref=?", (user_ref, ref)).fetchone()
                if row and row["canonical_url"] not in sources:
                    sources.append(row["canonical_url"])
                if len(sources) == 3:
                    break
        evidence = ("Tool 来源可追溯；历史来源（未实时复核，最多 3 项）：" + "、".join(sources)
                    if sources else "Tool 引用未定位；来源待核验"
                    if outcome.tool_call_refs and outcome.provenance_refs else
                    "证据不足，不能判定完成")
        return f"{outcome.summary or '无摘要'}｜{evidence}｜目标不会自动完成"

