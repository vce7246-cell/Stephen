"""The runtime's only state mutation boundary. All transitions use short transactions."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.core.clock import utc_text
from runtime.core.goal_deadlines import deadline_state
from runtime.core.contracts_v1 import (
    AgentOutcomeV1, ContractValidationError, DeliveryReceiptV1, NotificationIntentV1,
)


@contextmanager
def transaction(db: sqlite3.Connection):
    if db.in_transaction:
        savepoint = "nested_" + uuid4().hex
        db.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
        except BaseException:
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Repository:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def one(self, table: str, key: str, value: str):
        if (table, key) not in {
            ("automation_grants", "grant_id"), ("schedules", "schedule_id"),
            ("event_inbox", "event_id"), ("workflow_runs", "run_id"),
            ("notification_deliveries", "run_id"),
        }:
            raise ValueError("unsupported lookup")
        return self.db.execute(f"SELECT * FROM {table} WHERE {key}=?", (value,)).fetchone()

    def seed_demo(self, now: datetime, due_at: datetime, timezone: str, expression: str) -> None:
        stamp = utc_text(now)
        with transaction(self.db):
            self.db.execute(
                """INSERT OR IGNORE INTO automation_grants
                (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
                 valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("demo-mock-grant", "demo-daily-check", "local-demo",
                 json.dumps({"version": 1, "capabilities": ["mock.agent"]}),
                 json.dumps({"version": 1, "channels": ["mock"]}), timezone,
                 "active", utc_text(now - timedelta(seconds=1)),
                 utc_text(now + timedelta(days=90)), stamp, stamp, stamp),
            )
            self.db.execute(
                """INSERT OR IGNORE INTO schedules
                (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,timezone,
                 enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
                VALUES (?,?,?,?,?,?,1,?,'run-once','forbid-overlap',?,?)""",
                ("demo-daily-schedule", "demo-daily-check", "1", "demo-mock-grant",
                 expression, timezone, utc_text(due_at), stamp, stamp),
            )

    def valid_grant(self, grant_id: str, workflow_id: str, now: datetime, *, notification: bool = False) -> bool:
        grant = self.one("automation_grants", "grant_id", grant_id)
        stamp = utc_text(now)
        if not grant or grant["workflow_id"] != workflow_id or grant["status"] != "active":
            return False
        if not (grant["valid_from_at"] <= stamp < grant["expires_at"]) or not grant["confirmed_at"]:
            return False
        if notification:
            channel = "wecom" if workflow_id in {"daily-personal-briefing", "goal-review"} else "mock"
            return channel in json.loads(grant["notification_scope_json"]).get("channels", [])
        capabilities = {"demo-daily-check": {"mock.agent"},
                        "conversation-context": set(),
                        "daily-calendar-briefing": {"calendar-read"},
                        "daily-personal-briefing": set(),
                        "personal-task-reminder": {"task-manage"},
                        "fake-action-test": {"fake-action-create"},
                        "interactive-calendar-write": {"calendar-create", "calendar-update"},
                        "daily-ai-research-briefing": {
                            "ai-research-search", "ai-research-read"},
                        "goal-review": {"ai-research-search", "ai-research-read"}}.get(workflow_id)
        scope = json.loads(grant["scope_json"])
        actual = set(scope.get("capabilities", []))
        return capabilities is not None and capabilities <= actual and (
            workflow_id != "daily-personal-briefing" or scope ==
            {"version": 1, "capabilities": []}) and (
            workflow_id != "personal-task-reminder" or
            (scope == {"version": 1, "capabilities": ["task-manage"]}
             and json.loads(grant["notification_scope_json"]) ==
             {"version": 1, "channels": ["wecom"]}))

    def valid_goal_review(self, schedule_id: str, grant_id: str, goal_id: str,
                          now: datetime, *, notification: bool = False) -> bool:
        row = self.db.execute(
            """SELECT a.*,g.status AS goal_status,g.revision AS current_revision,g.deadline_note,
            r.status AS request_status,s.enabled,s.automation_grant_id,s.expression,
            s.timezone AS schedule_timezone
            FROM goal_review_authorizations a
            JOIN personal_goals g ON g.goal_id=a.goal_id AND g.user_ref=a.user_ref
            JOIN goal_schedule_requests r ON r.goal_id=a.goal_id AND r.user_ref=a.user_ref
            JOIN schedules s ON s.schedule_id=a.schedule_id
            WHERE a.goal_id=? AND a.schedule_id=? AND a.grant_id=?""",
            (goal_id, schedule_id, grant_id)).fetchone()
        grant = self.one("automation_grants", "grant_id", grant_id)
        if (not row or not grant or row["status"] != "active"
                or deadline_state(row["deadline_note"], now) not in {"future", "unlimited"}
                or row["goal_status"] != "confirmed" or row["request_status"] != "requested"
                or self.db.execute("SELECT 1 FROM goal_completions WHERE goal_id=? "
                                   "AND confirmed_at IS NOT NULL", (goal_id,)).fetchone()
                or row["current_revision"] != row["goal_revision"] or not row["enabled"]
                or row["automation_grant_id"] != grant_id or grant["user_ref"] != row["user_ref"]
                or grant["timezone"] != row["schedule_timezone"]):
            return False
        scope = {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                 "goal_id": goal_id, "goal_revision": row["goal_revision"]}
        request = self.db.execute("SELECT * FROM goal_schedule_requests WHERE goal_id=?",
                                  (goal_id,)).fetchone()
        expected_expression = (f"daily@{request['local_time']}" if request["cadence"] == "daily"
                               else f"weekly@{request['weekday']}@{request['local_time']}")
        return (row["expression"] == expected_expression
                and row["schedule_timezone"] == request["timezone"]
                and json.loads(grant["scope_json"]) == scope
                and json.loads(grant["notification_scope_json"]) ==
                {"version": 1, "channels": ["wecom"]}
                and self.valid_grant(grant_id, "goal-review", now,
                                     notification=notification))

    def due_schedules(self, now: datetime):
        return self.db.execute(
            "SELECT * FROM schedules WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at",
            (utc_text(now),),
        ).fetchall()

    def active_run(self, schedule_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM workflow_runs WHERE schedule_id=? AND status IN ('queued','validating','running') LIMIT 1",
            (schedule_id,),
        ).fetchone() is not None

    def defer_schedule(self, schedule_id: str, next_at: datetime, now: datetime) -> bool:
        """Move a stale recurring schedule to its next not-yet-due occurrence."""
        with transaction(self.db):
            row = self.one("schedules", "schedule_id", schedule_id)
            if not row or not row["enabled"] or row["next_run_at"] > utc_text(now):
                return False
            return self.db.execute(
                "UPDATE schedules SET next_run_at=?,updated_at=? WHERE schedule_id=? AND enabled=1",
                (utc_text(next_at), utc_text(now), schedule_id)).rowcount == 1

    def enqueue_due(self, schedule_id: str, logical_date: str, next_at: datetime, now: datetime) -> str | None:
        stamp = utc_text(now)
        event_id = str(uuid4())
        dedup = f"{schedule_id}:{logical_date}"
        with transaction(self.db):
            schedule = self.one("schedules", "schedule_id", schedule_id)
            if not schedule or not schedule["enabled"] or schedule["next_run_at"] > stamp:
                return None
            one_shot = (schedule["workflow_id"] == "daily-personal-briefing"
                        and schedule["expression"] == "once")
            review = (self.db.execute(
                "SELECT goal_id FROM goal_review_authorizations WHERE schedule_id=?",
                (schedule_id,)).fetchone() if schedule["workflow_id"] == "goal-review" else None)
            if schedule["workflow_id"] == "goal-review":
                authorized = bool(review and self.valid_goal_review(
                    schedule_id, schedule["automation_grant_id"], review["goal_id"], now))
            else:
                authorized = self.valid_grant(
                    schedule["automation_grant_id"], schedule["workflow_id"], now)
            if not authorized:
                if one_shot:
                    self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                                    (stamp, schedule_id))
                return None
            if self.active_run(schedule_id) and schedule["workflow_id"] != "goal-review":
                self.db.execute("UPDATE schedules SET next_run_at=?,enabled=?,updated_at=? WHERE schedule_id=?",
                                (utc_text(next_at), int(not one_shot), stamp, schedule_id))
                return None
            if schedule["last_logical_date"] == logical_date:
                self.db.execute("UPDATE schedules SET next_run_at=?,enabled=?,updated_at=? WHERE schedule_id=?",
                                (utc_text(next_at), int(not one_shot), stamp, schedule_id))
                return None
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO event_inbox
                (event_id,event_type,source,schedule_id,deduplication_key,occurred_at,received_at,
                 payload_ref,subject_ref,data_classification,processing_status)
                VALUES (?,'schedule.due','scheduler',?,?,?,?,?,?,'internal','pending')""",
                (event_id, schedule_id, dedup, schedule["next_run_at"], stamp, logical_date,
                 review["goal_id"] if review else None),
            )
            self.db.execute(
                "UPDATE schedules SET next_run_at=?,last_logical_date=?,enabled=?,updated_at=? WHERE schedule_id=?",
                (utc_text(next_at), logical_date, int(not one_shot), stamp, schedule_id),
            )
            return event_id if cursor.rowcount else None

    def valid_goal_task_event(self, event) -> bool:
        if event["event_type"] != "goal.task.completed":
            return True
        if event["source"] != "goal-task" or not event["source_event_ref"]:
            return False
        return self.db.execute(
            "SELECT 1 FROM personal_goal_tasks t JOIN personal_goals g "
            "ON g.goal_id=t.goal_id AND g.user_ref=t.user_ref "
            "WHERE t.task_id=? AND t.goal_id=? AND t.status='completed' "
            "AND EXISTS (SELECT 1 FROM goal_evidence e WHERE e.task_id=t.task_id "
            "AND e.user_ref=t.user_ref AND e.valid=1)",
            (event["source_event_ref"], event["subject_ref"])).fetchone() is not None

    def goal_task_allowed(self, task_id: str, now: datetime | None = None) -> bool:
        link = self.db.execute(
            "SELECT l.relation,g.status,g.deadline_note,c.confirmed_at FROM goal_personal_task_links l "
            "JOIN personal_goals g ON g.goal_id=l.goal_id AND g.user_ref=l.user_ref "
            "LEFT JOIN goal_completions c ON c.goal_id=g.goal_id "
            "WHERE l.task_id=?", (task_id,)).fetchone()
        return not link or link["relation"] == "reference" or (
            link["status"] == "confirmed" and not link["confirmed_at"]
            and deadline_state(link["deadline_note"], now or datetime.now(timezone.utc)) in {"future", "unlimited"})

    def enqueue_due_task(self, schedule_id: str, now: datetime) -> str | None:
        stamp = utc_text(now)
        event_id = str(uuid4())
        with transaction(self.db):
            schedule = self.one("schedules", "schedule_id", schedule_id)
            task = self.db.execute("SELECT * FROM personal_tasks WHERE task_id=?",
                                   (schedule_id.removeprefix("task:"),)).fetchone()
            if (not schedule or not schedule["enabled"] or schedule["next_run_at"] > stamp
                    or not task or task["status"] != "pending"
                    or task["grant_id"] != schedule["automation_grant_id"]
                    or not self.goal_task_allowed(task["task_id"], now)):
                return None
            if not self.valid_grant(task["grant_id"], "personal-task-reminder", now):
                self.db.execute("UPDATE personal_tasks SET status='expired' WHERE task_id=?",
                                (task["task_id"],))
                self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                                (stamp, schedule_id))
                return None
            cursor = self.db.execute("""INSERT OR IGNORE INTO event_inbox
                (event_id,event_type,source,schedule_id,deduplication_key,occurred_at,
                 received_at,payload_ref,data_classification,processing_status)
                VALUES (?,'schedule.due','scheduler',?,?,?,?,?,'internal','pending')""",
                (event_id, schedule_id, f"{schedule_id}:once:{schedule['next_run_at']}", schedule["next_run_at"],
                 stamp, task["task_id"]))
            self.db.execute("UPDATE schedules SET enabled=0,updated_at=? WHERE schedule_id=?",
                            (stamp, schedule_id))
            return event_id if cursor.rowcount else None

    def recover(self, now: datetime) -> None:
        """Return claimed events; the Runner reconciles each step with its effect receipt."""
        with transaction(self.db):
            controlled = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_review_leases'").fetchone()
            if controlled:
                self.db.execute("UPDATE event_inbox SET processing_status='pending',claimed_until_at=NULL "
                                "WHERE processing_status='claimed' AND (claimed_until_at IS NULL OR claimed_until_at<=? "
                                "OR schedule_id IN (SELECT schedule_id FROM schedules WHERE workflow_id!='goal-review'))",
                                (utc_text(now),))
                self.db.execute("UPDATE notification_deliveries SET status='unknown',updated_at=? WHERE status='sending' "
                                "AND NOT EXISTS (SELECT 1 FROM goal_review_leases l WHERE l.run_id=notification_deliveries.run_id "
                                "AND l.expires_at>?)", (utc_text(now), utc_text(now)))
            else:  # Historical migration validation still reads its original schema.
                self.db.execute("UPDATE event_inbox SET processing_status='pending',claimed_until_at=NULL WHERE processing_status='claimed'")
                self.db.execute("UPDATE notification_deliveries SET status='unknown',updated_at=? WHERE status='sending'", (utc_text(now),))

    def claim_event(self, now: datetime):
        with transaction(self.db):
            controlled = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_review_leases'").fetchone()
            condition = " AND (available_at IS NULL OR available_at<=?)" if controlled else ""
            row = self.db.execute("SELECT * FROM event_inbox WHERE processing_status='pending'" + condition +
                                  " ORDER BY received_at,event_id LIMIT 1", (utc_text(now),) if controlled else ()).fetchone()
            if row:
                self.db.execute(
                    "UPDATE event_inbox SET processing_status='claimed',attempt_count=attempt_count+1,claimed_until_at=? WHERE event_id=?",
                    (utc_text(now + timedelta(minutes=5)), row["event_id"]),
                )
            return row

    def dispatch_event(self, event_id: str) -> None:
        with transaction(self.db):
            self.db.execute("UPDATE event_inbox SET processing_status='dispatched',claimed_until_at=NULL WHERE event_id=?", (event_id,))

    def get_or_create_run(self, event, now: datetime):
        schedule = self.one("schedules", "schedule_id", event["schedule_id"])
        if not schedule:
            raise ValueError("schedule missing")
        stamp = utc_text(now)
        logical_date = (f"task:{event['source_event_ref']}"
                        if event["event_type"] == "goal.task.completed" else event["payload_ref"])
        if (schedule["workflow_id"] == "personal-task-reminder"
                and event["deduplication_key"] != f"{schedule['schedule_id']}:once"):
            logical_date = event["occurred_at"]
        with transaction(self.db):
            self.db.execute(
                """INSERT OR IGNORE INTO workflow_runs
                (run_id,workflow_id,workflow_version,trigger_event_id,schedule_id,automation_grant_id,
                 logical_date,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,'queued',?,?)""",
                (str(uuid4()), schedule["workflow_id"], schedule["workflow_version"], event["event_id"],
                 schedule["schedule_id"], schedule["automation_grant_id"], logical_date, stamp, stamp),
            )
            return self.db.execute("SELECT * FROM workflow_runs WHERE schedule_id=? AND logical_date=?",
                                   (schedule["schedule_id"], logical_date)).fetchone()

    def set_run(self, run_id: str, status: str, now: datetime, *, result_ref=None, failure_code=None) -> None:
        stamp = utc_text(now)
        finished = stamp if status in {"succeeded", "succeeded_silent", "blocked", "cancelled", "failed"} else None
        with transaction(self.db):
            self.db.execute(
                """UPDATE workflow_runs SET status=?,result_ref=COALESCE(?,result_ref),failure_code=?,
                 started_at=CASE WHEN ?='running' THEN COALESCE(started_at,?) ELSE started_at END,
                 finished_at=COALESCE(?,finished_at),updated_at=? WHERE run_id=?""",
                (status, result_ref, failure_code, status, stamp, finished, stamp, run_id),
            )

    def step(self, run_id: str, step_key: str):
        return self.db.execute("SELECT * FROM workflow_steps WHERE run_id=? AND step_key=?",
                               (run_id, step_key)).fetchone()

    def begin_step(self, run_id: str, step_key: str, now: datetime, idempotency_key: str | None = None) -> str:
        stamp = utc_text(now)
        step_id = str(uuid4())
        with transaction(self.db):
            self.db.execute(
                """INSERT OR IGNORE INTO workflow_steps
                (step_id,run_id,step_key,status,attempt_count,idempotency_key,created_at,updated_at)
                VALUES (?,? ,?,'running',1,?,?,?)""",
                (step_id, run_id, step_key, idempotency_key or f"{run_id}:{step_key}", stamp, stamp),
            )
            row = self.step(run_id, step_key)
            return row["step_id"]

    def finish_step(self, step_id: str, output_ref: str, now: datetime) -> None:
        with transaction(self.db):
            self.db.execute("UPDATE workflow_steps SET status='succeeded',output_ref=?,updated_at=? WHERE step_id=? AND status='running'",
                            (output_ref, utc_text(now), step_id))

    def save_agent_outcome(self, step_id: str, outcome: AgentOutcomeV1, now: datetime) -> None:
        outcome = AgentOutcomeV1.from_dict(outcome.to_dict())
        with transaction(self.db):
            step = self.db.execute("SELECT * FROM workflow_steps WHERE step_id=?", (step_id,)).fetchone()
            if (step is None or step["status"] != "running"
                    or outcome.invocation_id != step_id or outcome.workflow_run_id != step["run_id"]):
                raise ContractValidationError("Agent outcome checkpoint identity or state mismatch")
            self.db.execute(
                """INSERT INTO agent_outcomes
                (outcome_id,run_id,step_id,contract_version,status,meaningful,payload_json,created_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (step_id, step["run_id"], step_id, outcome.contract_version, outcome.status,
                 None if outcome.meaningful is None else int(outcome.meaningful),
                 outcome.to_json(), utc_text(now)),
            )
            self.db.execute(
                "UPDATE workflow_steps SET status='succeeded',output_ref=?,updated_at=? WHERE step_id=?",
                (f"outcome:{step_id}", utc_text(now), step_id),
            )

    def load_agent_outcome(self, step) -> AgentOutcomeV1:
        reference = step["output_ref"]
        if reference != f"outcome:{step['step_id']}":
            raise ContractValidationError("invalid Agent outcome reference")
        row = self.db.execute("SELECT * FROM agent_outcomes WHERE outcome_id=?", (step["step_id"],)).fetchone()
        if row is None or row["run_id"] != step["run_id"] or row["step_id"] != step["step_id"]:
            raise ContractValidationError("missing Agent outcome checkpoint")
        outcome = AgentOutcomeV1.from_json(row["payload_json"])
        if (outcome.invocation_id != step["step_id"] or outcome.workflow_run_id != step["run_id"]
                or outcome.contract_version != row["contract_version"]
                or outcome.status != row["status"]
                or (None if outcome.meaningful is None else int(outcome.meaningful)) != row["meaningful"]):
            raise ContractValidationError("Agent outcome checkpoint mismatch")
        return outcome

    def unknown_step(self, step_id: str, now: datetime) -> None:
        with transaction(self.db):
            self.db.execute("UPDATE workflow_steps SET status='unknown',updated_at=? WHERE step_id=?",
                            (utc_text(now), step_id))

    def reconcile_notification_step(self, step_id: str, run_id: str, now: datetime) -> bool:
        """Only a durable delivered receipt can turn an interrupted notification step into success."""
        with transaction(self.db):
            delivery = self.db.execute(
                "SELECT notification_id FROM notification_deliveries WHERE run_id=? AND status='delivered'",
                (run_id,),
            ).fetchone()
            if delivery is None:
                return False
            updated = self.db.execute(
                """UPDATE workflow_steps SET status='succeeded',output_ref=?,updated_at=?
                WHERE step_id=? AND run_id=? AND status IN ('running','unknown')""",
                (delivery["notification_id"], utc_text(now), step_id, run_id),
            )
            return updated.rowcount == 1

    def create_notification(self, run, title: str, now: datetime, *, notification_id: str | None = None,
                            priority: str = "normal", data_classification: str = "internal",
                            deduplication_key: str | None = None,
                            intent: NotificationIntentV1 | None = None):
        stamp = utc_text(now)
        with transaction(self.db):
            existing = self.one("notification_deliveries", "run_id", run["run_id"])
            if existing is not None:
                return existing
            if intent is not None:
                intent = NotificationIntentV1.from_dict(intent.to_dict())
                if (intent.notification_id != notification_id
                        or intent.source_workflow_run_id != run["run_id"]
                        or intent.automation_grant_id != run["automation_grant_id"]
                        or intent.deduplication_key != deduplication_key):
                    raise ContractValidationError("notification intent identity mismatch")
                self.db.execute(
                    """INSERT OR IGNORE INTO notification_intents
                    (notification_id,run_id,automation_grant_id,contract_version,
                     deduplication_key,payload_json,created_at) VALUES (?,?,?,?,?,?,?)""",
                    (intent.notification_id, run["run_id"], run["automation_grant_id"],
                     intent.contract_version, intent.deduplication_key, intent.to_json(), stamp),
                )
            self.db.execute(
                """INSERT OR IGNORE INTO notification_deliveries
                (notification_id,run_id,automation_grant_id,channel,recipient_ref,priority,
                 data_classification,title,deduplication_key,status,created_at,updated_at,intent_id)
                VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?,?)""",
                (notification_id or str(uuid4()), run["run_id"], run["automation_grant_id"],
                 "wecom" if intent and "wecom" in intent.preferred_channels else "mock",
                 intent.user_ref if intent and "wecom" in intent.preferred_channels else "local-demo",
                 priority, data_classification, title,
                 deduplication_key or f"{run['run_id']}:mock", stamp, stamp,
                 intent.notification_id if intent else None),
            )
            return self.one("notification_deliveries", "run_id", run["run_id"])

    def load_notification_intent(self, notification_id: str) -> NotificationIntentV1 | None:
        row = self.db.execute("SELECT * FROM notification_intents WHERE notification_id=?",
                              (notification_id,)).fetchone()
        if row is None:
            return None
        intent = NotificationIntentV1.from_json(row["payload_json"])
        if (intent.notification_id != row["notification_id"]
                or intent.source_workflow_run_id != row["run_id"]
                or intent.automation_grant_id != row["automation_grant_id"]
                or intent.deduplication_key != row["deduplication_key"]):
            raise ContractValidationError("notification intent checkpoint mismatch")
        return intent

    def save_delivery_receipt(self, receipt: DeliveryReceiptV1, now: datetime) -> None:
        receipt = DeliveryReceiptV1.from_dict(receipt.to_dict())
        stamp = utc_text(now)
        with transaction(self.db):
            delivery = self.db.execute("SELECT * FROM notification_deliveries WHERE notification_id=?",
                                       (receipt.notification_id,)).fetchone()
            if (delivery is None or delivery["status"] != "sending"
                    or receipt.channel != delivery["channel"]):
                raise ContractValidationError("delivery receipt identity or state mismatch")
            self.db.execute(
                """INSERT INTO delivery_receipts
                (notification_id,contract_version,status,effect_certainty,payload_json,created_at)
                VALUES (?,?,?,?,?,?)""",
                (receipt.notification_id, receipt.contract_version, receipt.status,
                 receipt.effect_certainty, receipt.to_json(), stamp),
            )
            status = "delivered" if receipt.status == "delivered" else "unknown"
            self.db.execute(
                """UPDATE notification_deliveries SET status=?,effect_certainty=?,
                 provider_receipt_ref=?,retry_after_at=?,
                 sent_at=CASE WHEN ?='delivered' THEN ? ELSE sent_at END,updated_at=?
                 WHERE notification_id=?""",
                (status, receipt.effect_certainty, receipt.provider_receipt_ref,
                 receipt.retry_after_at, status, stamp, stamp, receipt.notification_id),
            )

    def load_delivery_receipt(self, notification_id: str) -> DeliveryReceiptV1 | None:
        row = self.db.execute("SELECT * FROM delivery_receipts WHERE notification_id=?",
                              (notification_id,)).fetchone()
        if row is None:
            return None
        receipt = DeliveryReceiptV1.from_json(row["payload_json"])
        if (receipt.notification_id != row["notification_id"]
                or receipt.contract_version != row["contract_version"]
                or receipt.status != row["status"]
                or receipt.effect_certainty != row["effect_certainty"]):
            raise ContractValidationError("delivery receipt checkpoint mismatch")
        return receipt

    def mark_sending(self, notification_id: str, now: datetime) -> bool:
        with transaction(self.db):
            changed = self.db.execute(
                "UPDATE notification_deliveries SET status='sending',attempt_count=attempt_count+1,updated_at=? WHERE notification_id=? AND status='pending'",
                (utc_text(now), notification_id),
            )
        return changed.rowcount == 1

    def mark_delivered(self, notification_id: str, receipt: str, now: datetime) -> None:
        stamp = utc_text(now)
        with transaction(self.db):
            self.db.execute(
                "UPDATE notification_deliveries SET status='delivered',provider_receipt_ref=?,sent_at=?,updated_at=? WHERE notification_id=? AND status='sending'",
                (receipt, stamp, stamp, notification_id),
            )

    def mark_notification_unknown(self, notification_id: str, now: datetime) -> None:
        with transaction(self.db):
            self.db.execute("UPDATE notification_deliveries SET status='unknown',updated_at=? WHERE notification_id=?",
                            (utc_text(now), notification_id))


