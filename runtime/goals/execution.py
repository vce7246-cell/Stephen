"""Goal-local admission and independent durable meters, not an authorization system."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.core.clock import utc_text
from runtime.database.repositories import Repository, transaction
from runtime.model_errors import LLMClientError


_execution = ContextVar("goal_execution", default=None)


@contextmanager
def execution_scope(control, run, token, clock):
    scope = _execution.set((control, run, token, clock))
    try:
        yield
    finally:
        _execution.reset(scope)


def current_execution():
    return _execution.get()


class ProviderReply(str):
    """Optional billing receipt from a provider adapter; absent cost stays UNKNOWN."""
    def __new__(cls, text, *, cost=None, currency=None, usage=None):
        value = super().__new__(cls, text)
        value.actual_cost, value.currency, value.usage = cost, currency, usage
        return value


def normalized_model_usage(usage):
    counters = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                                           "input_tokens", "output_tokens")
                if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0}
    return json.dumps(counters) if counters else None


def amount(value):
    if not isinstance(value, (str, Decimal, int)) or isinstance(value, bool):
        raise ValueError("cost must be an exact decimal")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("invalid cost") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("invalid cost")
    return result


def validate_policy(policy):
    keys = {"merge_seconds", "review_interval_seconds", "reviews_per_day",
            "notification_interval_seconds", "model_calls_per_day", "cost_per_day",
            "cost_per_call", "currency"}
    if not isinstance(policy, dict) or set(policy) - {"periodic_recap"} != keys:
        raise ValueError("explicit execution policy fields required")
    if "periodic_recap" in policy and type(policy["periodic_recap"]) is not bool:
        raise ValueError("periodic_recap must be an explicit boolean")
    for key in keys - {"cost_per_day", "cost_per_call", "currency"}:
        if type(policy[key]) is not int or policy[key] < 0:
            raise ValueError("invalid execution limit")
    if (not isinstance(policy["currency"], str) or len(policy["currency"]) != 3
            or not policy["currency"].isascii() or not policy["currency"].isupper()
            or not policy["currency"].isalpha()):
        raise ValueError("explicit billing currency required")
    if amount(policy["cost_per_call"]) > amount(policy["cost_per_day"]):
        raise ValueError("per-call reservation exceeds daily cost limit")
    return dict(policy, cost_per_day=str(amount(policy["cost_per_day"])),
                cost_per_call=str(amount(policy["cost_per_call"])))


class GoalExecutionControl:
    def __init__(self, db):
        self.db = db
        self.repository = Repository(db)

    def goal(self, run):
        if run["workflow_id"] != "goal-review":
            return None
        return self.db.execute(
            "SELECT g.*,a.grant_id,a.schedule_id,s.timezone FROM personal_goals g "
            "JOIN goal_review_authorizations a ON a.goal_id=g.goal_id AND a.user_ref=g.user_ref "
            "JOIN schedules s ON s.schedule_id=a.schedule_id "
            "WHERE a.grant_id=? AND a.schedule_id=? AND g.project_id IS NULL",
            (run["automation_grant_id"], run["schedule_id"])).fetchone()

    def policy(self, goal_id):
        row = self.db.execute("SELECT p.settings_json FROM goal_review_policies p "
                              "JOIN goal_review_authorizations a ON a.grant_id=p.grant_id "
                              "WHERE p.goal_id=? AND a.status='active'", (goal_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def proposed_policy(self, user, short_id, changes, now):
        """Resolve a scoped policy patch for preview; never creates or expands a Grant."""
        rows = self.db.execute(
            "SELECT g.goal_id,a.grant_id,a.schedule_id FROM personal_goals g "
            "JOIN goal_review_authorizations a ON a.goal_id=g.goal_id AND a.user_ref=g.user_ref "
            "WHERE g.user_ref=? AND substr(g.goal_id,1,?)=? AND g.project_id IS NULL AND a.status='active'",
            (user, len(short_id), short_id)).fetchall()
        if len(rows) != 1 or not self.repository.valid_goal_review(
                rows[0]["schedule_id"], rows[0]["grant_id"], rows[0]["goal_id"], now):
            return None
        goal = rows[0]
        current = self.policy(goal["goal_id"])
        if not isinstance(changes, dict) or not changes:
            raise ValueError("explicit policy changes required")
        proposed = validate_policy(dict(current or {}, **changes))
        if current and current["currency"] != proposed["currency"] and self.db.execute(
                "SELECT 1 FROM goal_model_meter WHERE goal_id=?", (goal["goal_id"],)).fetchone():
            raise ValueError("existing billing records prevent changing currency")
        return dict(goal_id=goal["goal_id"], grant_id=goal["grant_id"], current=current, proposed=proposed)

    def configure_policy(self, user, short_id, changes, now):
        """Trusted confirmed-control operation; preserves usage and existing authority."""
        with transaction(self.db):
            result = self.proposed_policy(user, short_id, changes, now)
            if result is None:
                return None
            self.db.execute("INSERT INTO goal_review_policies VALUES (?,?,?) "
                            "ON CONFLICT(grant_id) DO UPDATE SET settings_json=excluded.settings_json",
                            (result["grant_id"], result["goal_id"], json.dumps(result["proposed"])))
            return result["proposed"]

    def decision(self, run, reason, now, retry_at=None):
        self.db.execute("INSERT INTO goal_control_decisions(run_id,reason,retry_at,recorded_at) VALUES (?,?,?,?)",
                        (run["run_id"], reason, utc_text(retry_at) if retry_at else None, utc_text(now)))

    def acquire(self, run, now):
        with transaction(self.db):
            goal = self.goal(run)
            if not goal:
                return None
            old = self.db.execute("SELECT * FROM goal_review_leases WHERE goal_id=?", (goal["goal_id"],)).fetchone()
            if old and old["expires_at"] > utc_text(now):
                return None
            if old:
                calls = self.db.execute("SELECT 1 FROM goal_model_meter WHERE run_id=? AND status IN ('reserved','unknown')",
                                        (old["run_id"],)).fetchone()
                self.db.execute("UPDATE goal_model_meter SET status='unknown',finished_at=? "
                                "WHERE run_id=? AND status='reserved'", (utc_text(now), old["run_id"]))
                step = self.db.execute("SELECT 1 FROM workflow_steps WHERE run_id=? AND status IN ('running','unknown')",
                                       (old["run_id"],)).fetchone()
                if calls or step:
                    self.db.execute("UPDATE workflow_steps SET status='unknown',updated_at=? WHERE run_id=? AND status='running'",
                                    (utc_text(now),old["run_id"]))
                    self.decision(run, "EXPIRED_EXECUTION_UNKNOWN", now)
                    return None  # An unknown live/remote effect is not permission to run another copy.
                self.db.execute("DELETE FROM goal_review_leases WHERE goal_id=?", (goal["goal_id"],))
            token = uuid4().hex
            self.db.execute("INSERT INTO goal_review_leases VALUES (?,?,?,?)",
                            (goal["goal_id"], run["run_id"], token, utc_text(now + timedelta(minutes=5))))
            return token

    def owns(self, run_id, token, now):
        return self.db.execute("SELECT 1 FROM goal_review_leases WHERE run_id=? AND token=? AND expires_at>?",
                               (run_id, token, utc_text(now))).fetchone() is not None

    def release(self, run_id, token):
        with transaction(self.db):
            return bool(self.db.execute("DELETE FROM goal_review_leases WHERE run_id=? AND token=?",
                                        (run_id, token)).rowcount)

    def _day(self, goal, now):
        if now.utcoffset() is None:
            raise ValueError("aware clock required")
        return now.astimezone(ZoneInfo(goal["timezone"])).date().isoformat()

    def usage(self, user, short_id, now):
        rows = self.db.execute("SELECT g.*,s.timezone FROM personal_goals g "
                               "LEFT JOIN goal_review_authorizations a ON a.goal_id=g.goal_id "
                               "LEFT JOIN schedules s ON s.schedule_id=a.schedule_id "
                               "WHERE g.user_ref=? AND substr(g.goal_id,1,?)=? AND g.project_id IS NULL",
                               (user, len(short_id), short_id)).fetchall()
        if len(rows) != 1 or not rows[0]["timezone"]:
            return None
        goal = rows[0]; day = self._day(goal, now)
        reviews = self.db.execute("SELECT count(*) FROM goal_review_meter WHERE goal_id=? AND local_day=?",
                                  (goal["goal_id"], day)).fetchone()[0]
        historical = self.db.execute("SELECT r.started_at FROM workflow_runs r JOIN automation_grants a "
                                     "ON a.grant_id=r.automation_grant_id WHERE r.workflow_id='goal-review' "
                                     "AND a.user_ref=? AND json_extract(a.scope_json,'$.goal_id')=? "
                                     "AND r.started_at IS NOT NULL AND NOT EXISTS "
                                     "(SELECT 1 FROM goal_review_meter m WHERE m.run_id=r.run_id)",
                                     (user,goal["goal_id"])).fetchall()
        unmetered_today = sum(self._day(goal,datetime.fromisoformat(row[0]))==day for row in historical)
        calls = self.db.execute("SELECT * FROM goal_model_meter WHERE goal_id=? AND local_day=?",
                                (goal["goal_id"], day)).fetchall()
        policy = self.policy(goal["goal_id"])
        currency = policy["currency"] if policy else None
        currencies = {row["currency"] for row in calls if row["status"] == "known"}
        if currency is None and len(currencies) == 1:
            currency = next(iter(currencies))
        unknown = sum(row["status"] != "known" for row in calls)
        unresolved = self.db.execute("SELECT count(*) FROM goal_model_meter WHERE goal_id=? AND status!='known'",
                                     (goal["goal_id"],)).fetchone()[0]
        foreign = sum(row["status"] == "known" and row["currency"] != currency for row in calls)
        breaches = sum(amount(row["actual_cost"]) > amount(row["ceiling"]) for row in self.db.execute(
            "SELECT actual_cost,ceiling FROM goal_model_meter WHERE goal_id=? AND status='known'", (goal["goal_id"],)))
        return dict(reviews=reviews, model_calls=len(calls),
                    known_cost=str(sum((amount(row["actual_cost"]) for row in calls if row["status"] == "known"
                                        and row["currency"] == currency), Decimal(0))) if len(currencies) <= 1 or currency else None,
                    currency=currency, other_currency_records=foreign,
                    unknown_costs=unknown, unresolved_costs=unresolved, cost_complete=not (unresolved or foreign or historical), local_day=day,
                    calls=[dict(row) for row in calls],
                    usage_known_calls=sum(row["usage_json"] is not None for row in calls),
                    bound_breaches=breaches, unmetered_reviews_today=unmetered_today,
                    historical_usage_unknown=bool(historical), limits=policy)

    def review_limit(self, run, now):
        goal = self.goal(run); policy = self.policy(goal["goal_id"])
        if self.db.execute("SELECT 1 FROM goal_review_meter WHERE run_id=?", (run["run_id"],)).fetchone():
            return None
        if not policy:  # No invented limits on historical grants; real model path is fail-closed below.
            return None
        usage = self.usage(goal["user_ref"], goal["goal_id"], now)
        if usage["unmetered_reviews_today"]:
            return "REVIEW_USAGE_UNKNOWN"
        if usage["reviews"] >= policy["reviews_per_day"]:
            return "REVIEW_LIMIT"
        last = self.db.execute("SELECT MAX(started_at) FROM goal_review_meter WHERE goal_id=?", (goal["goal_id"],)).fetchone()[0]
        if last and now < datetime.fromisoformat(last) + timedelta(seconds=policy["review_interval_seconds"]):
            return "REVIEW_INTERVAL"
        return None

    def record_review(self, run, now):
        with transaction(self.db):
            goal = self.goal(run)
            self.db.execute("INSERT OR IGNORE INTO goal_review_meter VALUES (?,?,?,?)",
                            (run["run_id"], goal["goal_id"], utc_text(now), self._day(goal, now)))

    def reserve_model(self, run, token, now, provider_id, model_id):
        with transaction(self.db):
            goal = self.goal(run)
            reason = None
            if (not goal or not self.owns(run["run_id"], token, now) or not self.repository.valid_goal_review(
                    run["schedule_id"], run["automation_grant_id"], goal["goal_id"], now)):
                reason = "GOAL_OR_LEASE_INVALID"
            policy = self.policy(goal["goal_id"]) if goal else None
            if reason is None:
                usage = self.usage(goal["user_ref"], goal["goal_id"], now)
                if not policy:
                    reason = "BUDGET_CONFIGURATION_REQUIRED"
                elif usage["historical_usage_unknown"]:
                    reason = "HISTORICAL_MODEL_USAGE_UNKNOWN"
                elif self.db.execute("SELECT 1 FROM goal_model_meter WHERE goal_id=? AND status IN ('reserved','unknown')",
                                     (goal["goal_id"],)).fetchone():
                    reason = "COST_UNKNOWN"
                elif usage["other_currency_records"]:
                    reason = "COST_CURRENCY_MISMATCH"
                elif usage["bound_breaches"]:
                    reason = "COST_BOUND_BREACH"
                elif usage["model_calls"] >= policy["model_calls_per_day"]:
                    reason = "MODEL_CALL_LIMIT"
                elif (amount(usage["known_cost"]) >= amount(policy["cost_per_day"])
                      or amount(usage["known_cost"]) + amount(policy["cost_per_call"]) > amount(policy["cost_per_day"])):
                    reason = "COST_LIMIT"
            if reason:
                self.decision(run, reason, now)
            else:
                call = uuid4().hex
                self.db.execute("INSERT INTO goal_model_meter "
                                "(call_id,run_id,goal_id,provider_id,model_id,started_at,local_day,status,ceiling,currency,actual_cost,finished_at) "
                                "VALUES (?,?,?,?,?,?,?,'reserved',?,?,NULL,NULL)",
                                (call, run["run_id"], goal["goal_id"], provider_id, model_id, utc_text(now),
                                 self._day(goal, now), policy["cost_per_call"], policy["currency"]))
                return call
        raise LLMClientError(reason)

    def finish_model(self, call_id, cost, currency, now, *, usage=None, outcome="unknown"):
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM goal_model_meter WHERE call_id=?", (call_id,)).fetchone()
            if not row or row["status"] != "reserved":
                return
            try:
                value = str(amount(cost)) if currency == row["currency"] else None
            except ValueError:
                value = None
            # Retain only provider token counters, never response bodies or credentials.
            self.db.execute("UPDATE goal_model_meter SET status=?,actual_cost=?,finished_at=?,usage_json=?,outcome=? WHERE call_id=?",
                            ("known" if value is not None else "unknown", value, utc_text(now),
                             normalized_model_usage(usage), outcome, call_id))

    def model_rows(self, run_id):
        return self.db.execute("SELECT * FROM goal_model_meter WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()

    def describe(self, user, short_id, now):
        usage = self.usage(user, short_id, now)
        if usage is None:
            return ""
        decision = self.db.execute("SELECT d.reason FROM goal_control_decisions d JOIN workflow_runs r ON r.run_id=d.run_id "
                                   "JOIN goal_review_authorizations a ON a.grant_id=r.automation_grant_id "
                                   "WHERE a.user_ref=? AND substr(a.goal_id,1,?)=? ORDER BY d.decision_id DESC LIMIT 1",
                                   (user,len(short_id),short_id)).fetchone()
        return (f"复查与预算（{usage['local_day']}）：复查 {usage['reviews']} 次，模型调用 {usage['model_calls']} 次；"
                f"已知费用 {usage['known_cost']} {usage['currency'] or '币种待确认'}，"
                f"本日未知费用 {usage['unknown_costs']} 项，未决费用共 {usage['unresolved_costs']} 项；费用完整性 {'可核对' if usage['cost_complete'] else 'UNKNOWN'}；"
                f"限制：{json.dumps(usage['limits'], ensure_ascii=False) if usage['limits'] else '未配置；真实模型路径受阻'}；"
                f"历史未计量：{'UNKNOWN，不能推断零消耗' if usage['historical_usage_unknown'] else '无'}；"
                f"最近门禁：{decision[0] if decision else '无'}。" +
                "\n最近调用（费用与用量独立核对；未提供用量即 UNKNOWN）：" +
                ("\n".join(f"Call {row['call_id']}｜Run {row['run_id']}｜{row['provider_id']}/{row['model_id']}｜"
                           f"{row['outcome']}｜用量 {row['usage_json'] or 'UNKNOWN'}｜"
                           f"费用 {row['actual_cost'] if row['status'] == 'known' else 'UNKNOWN'} {row['currency']}"
                           for row in usage['calls'][-5:]) or "暂无调用"))

    def history(self, user, short_id):
        goals = self.db.execute("SELECT goal_id FROM personal_goals WHERE user_ref=? AND project_id IS NULL "
                                "AND substr(goal_id,1,?)=?", (user,len(short_id),short_id)).fetchall()
        if len(goals) != 1:
            return None
        goal_id = goals[0][0]
        return dict(feedback=[dict(x) for x in self.db.execute(
            "SELECT * FROM goal_review_feedback WHERE goal_id=? AND user_ref=? ORDER BY rowid",(goal_id,user))],
            events=[dict(x) for x in self.db.execute(
                "SELECT l.* FROM goal_review_event_links l JOIN event_inbox e ON e.event_id=l.event_id "
                "WHERE e.subject_ref=? ORDER BY e.rowid",(goal_id,))],
            decisions=[dict(x) for x in self.db.execute(
                "SELECT d.* FROM goal_control_decisions d JOIN workflow_runs r ON r.run_id=d.run_id "
                "JOIN automation_grants a ON a.grant_id=r.automation_grant_id "
                "WHERE a.user_ref=? AND json_extract(a.scope_json,'$.goal_id')=? ORDER BY d.decision_id",(user,goal_id))])

    def event_gate(self, event, run, now):
        goal = self.goal(run); policy = self.policy(goal["goal_id"])
        window = policy["merge_seconds"] if policy else 0
        ready = datetime.fromisoformat(event["received_at"]) + timedelta(seconds=window)
        if ready > now:
            self.defer(event, run, "EVENT_WINDOW", now, ready)
            return "EVENT_WINDOW"
        return None

    def defer(self, event, run, reason, now, ready):
        with transaction(self.db):
            self.db.execute("UPDATE event_inbox SET available_at=?,processing_status='pending',claimed_until_at=NULL "
                            "WHERE event_id=?", (utc_text(ready), event["event_id"]))
            self.decision(run, reason, now, ready)

    def merge_events(self, event, run, now):
        goal = self.goal(run); policy = self.policy(goal["goal_id"])
        if not policy or not policy["merge_seconds"]:
            return
        end = datetime.fromisoformat(event["received_at"]) + timedelta(seconds=policy["merge_seconds"])
        with transaction(self.db):
            events = self.db.execute("SELECT * FROM event_inbox WHERE schedule_id=? AND subject_ref=? "
                                     "AND received_at<=? AND processing_status IN ('pending','claimed')",
                                     (run["schedule_id"], goal["goal_id"], utc_text(end))).fetchall()
            for item in events:
                if not self.repository.valid_goal_task_event(item):
                    continue
                self.db.execute("INSERT OR IGNORE INTO goal_review_event_links VALUES (?,?,?)",
                                (item["event_id"], run["run_id"], item["event_type"]))
                if item["event_id"] != event["event_id"]:
                    self.db.execute("UPDATE event_inbox SET processing_status='dispatched',claimed_until_at=NULL WHERE event_id=?",
                                    (item["event_id"],))

    def notice_slot(self, feedback, now):
        policy = self.policy(feedback["goal_id"])
        if not policy or not policy["notification_interval_seconds"]:
            return True
        row = self.db.execute("SELECT * FROM goal_notice_slots WHERE goal_id=?", (feedback["goal_id"],)).fetchone()
        if row and row["run_id"] != feedback["run_id"] and row["next_at"] > utc_text(now):
            self.db.execute("INSERT INTO goal_notice_queue VALUES (?,?,?,'pending') "
                            "ON CONFLICT(run_id) DO UPDATE SET available_at=excluded.available_at,status='pending'",
                            (feedback["run_id"], feedback["goal_id"], row["next_at"]))
            return False
        self.db.execute("INSERT INTO goal_notice_slots VALUES (?,?,?) "
                        "ON CONFLICT(goal_id) DO UPDATE SET run_id=excluded.run_id,next_at=excluded.next_at",
                        (feedback["goal_id"], feedback["run_id"], utc_text(now+timedelta(seconds=policy["notification_interval_seconds"]))))
        return True
