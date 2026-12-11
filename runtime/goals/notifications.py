"""Durable, conservative change detection before Goal Review notification effects."""

import hashlib
import json
import re
from datetime import datetime

from runtime.core.clock import utc_text
from runtime.database.repositories import transaction
from runtime.core.contracts_v1 import NotificationProposalV1, VERSION


class GoalNotificationClaims:
    def __init__(self, db):
        self.db = db

    def _source_facts(self, user_ref, outcome, now):
        facts = []
        for ref in dict.fromkeys(outcome.provenance_refs):
            row = self.db.execute("SELECT * FROM ai_research_source_refs WHERE user_ref=? AND provenance_ref=?",
                                  (user_ref, ref)).fetchone()
            if not row or row["search_call_ref"] not in outcome.tool_call_refs:
                return [], "SOURCE_VERSION_UNKNOWN"
            version = row["source_version"] or ""
            known = bool(re.fullmatch(r"body:[0-9a-f]{64}", version))
            if version.startswith("updated:"):
                try:
                    known = datetime.fromisoformat(version[8:]).utcoffset() is not None
                except ValueError:
                    known = False
            if not known or any(not row[key] for key in ("source_catalog_version", "source_id", "stable_id", "canonical_url")):
                return [], "SOURCE_VERSION_UNKNOWN"
            grant = self.db.execute("SELECT * FROM automation_grants WHERE grant_id=?", (row["grant_ref"],)).fetchone()
            from runtime.ai_research.grants import active_source_grants
            if (not grant or grant["user_ref"] != user_ref or grant["status"] != "active" or not grant["confirmed_at"]
                    or row["grant_ref"] not in active_source_grants(self.db, user_ref, now)):
                return [], "research_grant_missing"
            scope = json.loads(grant["scope_json"])
            if (row["source_catalog_version"] != scope.get("source_catalog_version")
                    or row["source_id"] not in scope.get("sources", [])):
                return [], "SOURCE_VERSION_UNKNOWN"
            facts.append([row["source_id"], row["stable_id"], row["canonical_url"], version])
        return facts, None

    def progress_available(self, run_id, now):
        feedback = self.db.execute("SELECT * FROM goal_review_feedback WHERE run_id=?", (run_id,)).fetchone()
        if not feedback:
            return False
        if feedback["state"] not in {"progress", "no_change"}:
            return feedback["state"] in {"blocked", "needs_confirmation"}
        goal = self.db.execute("SELECT status,revision FROM personal_goals WHERE goal_id=? AND user_ref=? AND project_id IS NULL",
                               (feedback["goal_id"], feedback["user_ref"])).fetchone()
        if (not goal or goal["status"] != "confirmed" or goal["revision"] != feedback["goal_revision"]
                or self.db.execute("SELECT 1 FROM goal_completions WHERE goal_id=? AND confirmed_at IS NOT NULL",
                                   (feedback["goal_id"],)).fetchone()):
            return False
        saved = self.db.execute("SELECT payload_json FROM agent_outcomes WHERE run_id=?", (run_id,)).fetchone()
        from runtime.core.contracts_v1 import AgentOutcomeV1
        if not saved:
            return False
        facts, problem = self._source_facts(feedback["user_ref"], AgentOutcomeV1.from_json(saved[0]), now)
        evidence = self.db.execute("SELECT * FROM goal_progress_evidence WHERE source_run_id=? AND goal_id=? AND user_ref=?",
                                   (run_id, feedback["goal_id"], feedback["user_ref"])).fetchone()
        checked = self.db.execute("SELECT status FROM goal_source_rechecks WHERE evidence_id=? ORDER BY rowid DESC LIMIT 1",
                                  (evidence["evidence_id"],)).fetchone() if evidence else None
        return (not problem and sorted(set(tuple(item) for item in facts)) ==
                sorted(tuple(item) for item in json.loads(feedback["facts_json"]))
                and bool(evidence and evidence["valid"] and evidence["evidence_type"] == "tool_verified"
                         and evidence["goal_revision"] == feedback["goal_revision"])
                and (not checked or checked[0] == "available"))

    def record(self, goal_id, run, outcome, now, failure_code=None):
        """Persist a derived review, without changing the outcome or Goal evidence."""
        with transaction(self.db):
            prior = self.db.execute("SELECT * FROM goal_review_feedback WHERE run_id=?",
                                    (run["run_id"],)).fetchone()
            if prior:
                return prior
            goal = self.db.execute("SELECT * FROM personal_goals WHERE goal_id=? AND project_id IS NULL", (goal_id,)).fetchone()
            grant = self.db.execute("SELECT * FROM automation_grants WHERE grant_id=?",
                                    (run["automation_grant_id"],)).fetchone()
            event = self.db.execute("SELECT * FROM event_inbox WHERE event_id=?", (run["trigger_event_id"],)).fetchone()
            if (not goal or not grant or grant["user_ref"] != goal["user_ref"]
                    or run["workflow_id"] != "goal-review" or not event or event["subject_ref"] != goal_id):
                raise ValueError("invalid Goal feedback binding")
            revision = json.loads(grant["scope_json"])["goal_revision"]
            state, reason, facts = "unknown", "UNKNOWN_AGENT_EFFECT", []
            next_step = "核对原执行及投递效果；不要重试未知动作，在原会话接管。"
            if outcome is not None:
                if outcome.status in {"needs_confirmation", "needs_input"}:
                    state, reason = "needs_confirmation", "AGENT_" + outcome.status.upper()
                    next_step = "回到原审批／请求上下文核对具体动作与缺项；收到消息不等于批准。"
                elif outcome.status != "completed":
                    code = (outcome.error or {}).get("code")
                    reason = code if code in {"provider_unavailable", "research_grant_missing", "harness_blocked",
                                              "source_unavailable", "BUDGET_CONFIGURATION_REQUIRED", "MODEL_CALL_LIMIT",
                                              "COST_UNKNOWN", "COST_LIMIT", "COST_CURRENCY_MISMATCH", "COST_BOUND_BREACH",
                                              "HISTORICAL_MODEL_USAGE_UNKNOWN", "GOAL_OR_LEASE_INVALID"} else "EXECUTION_BLOCKED"
                    state = "unknown" if (outcome.error or {}).get("effect_certainty") == "unknown" else "blocked"
                    if state == "blocked":
                        next_step = "检查原模型／研究来源授权或补充资料；确认范围后再继续，不自动重试。"
                    if reason == "research_grant_missing":
                        next_step = "AI Research 来源授权缺失或已撤销；核对原授权，必要时重新预览，不扩大权限。"
                    elif reason.isupper() and reason != "EXECUTION_BLOCKED":
                        next_step = "预算或执行门禁受阻；核对独立用量、费用未知项和当前授权，不自动扩额或重试。"
                elif not outcome.tool_call_refs or not outcome.provenance_refs:
                    state, reason = "blocked", "EVIDENCE_INSUFFICIENT"
                    next_step = "补充可核验来源或用户证据，再按原验收机制核对；不能由摘要确认完成。"
                else:
                    state, reason = "progress", "NEW_SOURCE_VERSION"
                    next_step = "核对来源及对应标准，必要时补充Evidence并人工验收；目标不会自动完成。"
                    facts, problem = self._source_facts(goal["user_ref"], outcome, now)
                    if problem:
                        state, reason = ("blocked" if problem == "research_grant_missing" else "unknown"), problem
                        next_step = ("AI Research 来源授权缺失或已撤销；核对原授权，不扩大权限。" if state == "blocked" else
                                     "来源身份／版本未能证明，请人工核对；不把新引用或摘要改写算作新进展。")
            if (goal["status"] != "confirmed" or goal["revision"] != revision or self.db.execute(
                    "SELECT 1 FROM goal_completions WHERE goal_id=? AND confirmed_at IS NOT NULL", (goal_id,)).fetchone()):
                state, reason, facts = "unknown", "GOAL_STATE_CHANGED", []
                next_step = "目标状态或修订已变化；核对当前计划与证据，不沿用旧审批或自动恢复。"
            if failure_code and outcome is None:
                reason = failure_code if failure_code in {"UNKNOWN_AGENT_EFFECT", "INVALID_AGENT_CHECKPOINT"} else reason
            facts = sorted(set(tuple(item) for item in facts))
            known = {tuple(item) for row in self.db.execute(
                "SELECT facts_json FROM goal_review_feedback WHERE goal_id=? AND goal_revision=? "
                "AND state IN ('progress','no_change')", (goal_id, revision)) for item in json.loads(row[0])}
            changed = [item for item in facts if item not in known]
            if state == "progress" and not changed:
                state, reason = "no_change", "NO_NEW_FACTS"
                next_step = "没有可证明的新变化，按原约定继续；需要调整时由用户明确提出。"
            epoch = 0
            if state in {"blocked", "needs_confirmation"}:
                last = self.db.execute("SELECT state,reason_code,change_epoch FROM goal_review_feedback "
                                       "WHERE goal_id=? AND goal_revision=? ORDER BY rowid DESC LIMIT 1",
                                       (goal_id, revision)).fetchone()
                epoch = (last["change_epoch"] if last and last["state"] == state and last["reason_code"] == reason
                         else self.db.execute("SELECT COALESCE(MAX(change_epoch),0)+1 FROM goal_review_feedback "
                                              "WHERE goal_id=? AND goal_revision=?", (goal_id, revision)).fetchone()[0])
            evidence = [row[0] for row in self.db.execute(
                "SELECT evidence_id FROM goal_progress_evidence WHERE source_run_id=? AND goal_id=? AND user_ref=?",
                (run["run_id"], goal_id, goal["user_ref"]))]
            actions = f"已记录复查；工具调用引用 {len(outcome.tool_call_refs) if outcome else 0} 项，未自动验收。"
            self.db.execute(
                "INSERT INTO goal_review_feedback "
                "(run_id,goal_id,user_ref,goal_revision,state,reason_code,facts_json,changed_facts_json,"
                "evidence_refs_json,next_step,actions,recorded_at,change_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run["run_id"], goal_id, goal["user_ref"], revision, state, reason,
                 json.dumps(facts), json.dumps(changed), json.dumps(evidence), next_step, actions, utc_text(now), epoch))
            return self.db.execute("SELECT * FROM goal_review_feedback WHERE run_id=?", (run["run_id"],)).fetchone()

    def describe(self, row):
        label = {"progress": "新进展", "blocked": "受阻", "no_change": "普通无变化",
                 "unknown": "UNKNOWN（待核验）", "needs_confirmation": "待确认"}[row["state"]]
        summary = ""
        if row["state"] in {"progress", "no_change"}:
            saved = self.db.execute("SELECT payload_json FROM agent_outcomes WHERE run_id=?", (row["run_id"],)).fetchone()
            text = (json.loads(saved[0]).get("summary") or "")[:120] if saved else ""
            from runtime.goals.progress import GoalProgressStore
            if text and not GoalProgressStore._SENSITIVE.search(text):
                summary = "｜结果摘要（工具／模型说明，非验收）：" + " ".join(text.split())
        return (f"{label}｜变化原因：{row['reason_code']}｜复查 {row['run_id']}（修订 {row['goal_revision']}）"
                f"｜已做：{row['actions']}｜证据引用：{','.join(json.loads(row['evidence_refs_json'])) or '暂无有效成果'}"
                f"｜责任：用户｜下一步：{row['next_step']}" + summary)

    def _recap_period(self, feedback):
        from runtime.goals.execution import GoalExecutionControl
        policy = GoalExecutionControl(self.db).policy(feedback["goal_id"])
        if not policy or not policy.get("periodic_recap") or feedback["state"] == "unknown":
            return None
        event = self.db.execute(
            "SELECT e.payload_ref,s.expression,s.timezone FROM workflow_runs r "
            "JOIN event_inbox e ON e.event_id=r.trigger_event_id JOIN schedules s ON s.schedule_id=r.schedule_id "
            "WHERE r.run_id=? AND e.event_type='schedule.due' AND e.source='scheduler'", (feedback["run_id"],)).fetchone()
        return list(event) if event else None

    def proposal(self, feedback):
        recap = self._recap_period(feedback)
        if feedback["state"] not in {"progress", "blocked", "needs_confirmation"} and not recap:
            return None
        goal = self.db.execute("SELECT title FROM personal_goals WHERE goal_id=?", (feedback["goal_id"],)).fetchone()
        title = ("周期回顾｜" if recap else "") + f"Goal {goal['title']}（{feedback['goal_id'][:8]}）｜" + self.describe(feedback)
        merged = self.db.execute("SELECT f.state,f.reason_code FROM goal_notice_queue q "
                                 "JOIN goal_review_feedback f ON f.run_id=q.run_id WHERE q.goal_id=? AND q.status='pending'",
                                 (feedback["goal_id"],)).fetchall()
        if merged:
            title += (f"｜合并保留 {len(merged)} 项反馈（不计独立成果）：" +
                      "、".join(dict.fromkeys(row["state"]+"/"+row["reason_code"] for row in merged[:3])) +
                      "；历史及原执行可在目标详情核对。")
        return NotificationProposalV1(VERSION, feedback["run_id"], "goal-review", "normal", [],
                                      "persisted Goal review fact; not business completion", title)

    def claim(self, goal_id: str, run_id: str, outcome, now) -> str:
        with transaction(self.db):
            feedback = self.db.execute("SELECT * FROM goal_review_feedback WHERE goal_id=? AND run_id=?",
                                       (goal_id, run_id)).fetchone()
            if not feedback:
                return "uncertain"
            recap = self._recap_period(feedback)
            candidates = {tuple(item) for item in json.loads(
                feedback["changed_facts_json"] if feedback["state"] == "progress" else feedback["facts_json"])}
            # Old unknown claims have no trusted business mapping. Never replay them.
            for pending in self.db.execute(
                    "SELECT c.run_id,f.changed_facts_json,f.state FROM goal_notification_claims c "
                    "LEFT JOIN goal_review_feedback f ON f.run_id=c.run_id "
                    "WHERE c.goal_id=? AND c.status='pending'", (goal_id,)).fetchall():
                receipt = self.db.execute("SELECT 1 FROM notification_deliveries WHERE run_id=? AND status='delivered'",
                                          (pending["run_id"],)).fetchone()
                if receipt:
                    self.delivered(goal_id, pending["run_id"], now)
                elif pending["changed_facts_json"] is None or (recap and pending["state"] == "no_change") or candidates.intersection(
                        tuple(item) for item in json.loads(pending["changed_facts_json"])):
                    return "uncertain"
            if feedback["state"] == "no_change" and not recap:
                return "unchanged"
            if feedback["state"] == "unknown":
                return "query_only"
            content = [feedback["goal_revision"], feedback["state"],
                       json.loads(feedback["changed_facts_json"]) if feedback["state"] == "progress"
                       else [feedback["reason_code"], feedback["change_epoch"]]]
            if recap:
                content = [feedback["goal_revision"], "periodic_recap", recap]
            fingerprint = hashlib.sha256(json.dumps(
                content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            prior = self.db.execute(
                "SELECT status,run_id FROM goal_notification_claims WHERE goal_id=? AND fingerprint=?",
                (goal_id, fingerprint)).fetchone()
            if prior:
                if prior["status"] == "delivered":
                    return "unchanged"
                receipt = self.db.execute(
                    "SELECT 1 FROM notification_deliveries WHERE run_id=? AND status='delivered'",
                    (prior["run_id"],)).fetchone()
                if receipt:
                    self.db.execute("UPDATE goal_notification_claims SET status='delivered', "
                                    "updated_at=? WHERE goal_id=? AND fingerprint=?",
                                    (utc_text(now), goal_id, fingerprint))
                    return "unchanged"
                return "uncertain"
            from runtime.goals.execution import GoalExecutionControl
            if not GoalExecutionControl(self.db).notice_slot(feedback, now):
                return "rate_limited"
            self.db.execute(
                "INSERT INTO goal_notification_claims VALUES (?,?,?,'pending',?,?)",
                (goal_id, fingerprint, run_id, utc_text(now), utc_text(now)))
        return "new"

    def delivered(self, goal_id: str, run_id: str, now) -> bool:
        with transaction(self.db):
            confirmed = self.db.execute(
                "SELECT 1 FROM notification_deliveries WHERE run_id=? AND status='delivered'",
                (run_id,)).fetchone()
            if confirmed is None:
                return False
            updated = self.db.execute(
                "UPDATE goal_notification_claims SET status='delivered',updated_at=? "
                "WHERE goal_id=? AND run_id=? AND status IN ('pending','delivered')",
                (utc_text(now), goal_id, run_id))
            self.db.execute("UPDATE goal_notice_queue SET status='merged' WHERE goal_id=? AND status='pending' "
                            "AND run_id!=? AND run_id IN (SELECT run_id FROM goal_review_feedback WHERE rowid<"
                            "(SELECT rowid FROM goal_review_feedback WHERE run_id=?))", (goal_id,run_id,run_id))
            return updated.rowcount == 1


