"""Execute reviewed WorkflowDefinitionV1 steps with durable checkpoints."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from runtime.core.contracts_v1 import (
    AgentGatewayV1, AgentInvocationV1, AgentOutcomeV1, ContractValidationError,
    DeliveryReceiptV1, NotificationGatewayV1, NotificationIntentV1, WorkflowDefinitionV1, VERSION,
)
from runtime.core.outcome_codec import decode_outcome
from runtime.core.clock import utc_text
from runtime.database.repositories import Repository
from runtime.goals.progress import GoalProgressStore
from runtime.goals.notifications import GoalNotificationClaims
from runtime.goals.execution import GoalExecutionControl, execution_scope
from runtime.workflows.definitions import DEFAULT_REGISTRY, WorkflowRegistry, GOAL_REVIEW_ID


@dataclass(frozen=True)
class StepExecutionContext:
    definition: WorkflowDefinitionV1
    step: dict
    event: object
    run: object
    now: datetime


class WorkflowRunner:
    def __init__(self, repository: Repository, agent: AgentGatewayV1,
                 notifications: NotificationGatewayV1, registry: WorkflowRegistry = DEFAULT_REGISTRY):
        self.repository = repository
        self.agent = agent
        self.notifications = notifications
        self.registry = registry

    def _invocation(self, context: StepExecutionContext, step_id: str) -> AgentInvocationV1:
        event, run, definition, spec = context.event, context.run, context.definition, context.step
        grant = self.repository.one("automation_grants", "grant_id", run["automation_grant_id"])
        grant_capabilities = json.loads(grant["scope_json"])["capabilities"]
        channels = json.loads(grant["notification_scope_json"])["channels"]
        input_refs = (spec["input_refs"] + [f"goal:{event['subject_ref']}"]
                      if definition.workflow_id == GOAL_REVIEW_ID else spec["input_refs"])
        return AgentInvocationV1(
            contract_version=VERSION,
            invocation_id=step_id,
            workflow_run_id=run["run_id"],
            workflow_id=run["workflow_id"],
            workflow_version=run["workflow_version"],
            trigger={"event_id": event["event_id"], "event_type": event["event_type"],
                     "occurred_at": event["occurred_at"],
                     "summary": f"{event['event_type']}:{event['schedule_id']}:{event['payload_ref']}",
                     "input_refs": input_refs},
            goal=self.registry.goal(definition),
            expected_result_schema=spec["output_schema"],
            memory_query_policy=definition.memory_query_policy,
            allowed_capabilities=definition.allowed_capabilities,
            authorization_context={"user_ref": grant["user_ref"],
                                   "grant_id": grant["grant_id"],
                                   "grant_capabilities": grant_capabilities,
                                   "workflow_capabilities": definition.allowed_capabilities},
            notification_context={"channel_candidates": [channel for channel in channels
                                                         if channel in definition.grant_requirements["channels"]],
                                  "content_limit": 1900 if "wecom" in definition.grant_requirements["channels"] else 120},
            correlation_id=event["correlation_id"] or event["event_id"],
        )

    @staticmethod
    def _checked_outcome(response, step_id: str, run_id: str) -> AgentOutcomeV1:
        if not isinstance(response, AgentOutcomeV1):
            raise ContractValidationError("Agent Gateway returned an unsupported outcome")
        outcome = AgentOutcomeV1.from_json(response.to_json())
        if outcome.invocation_id != step_id or outcome.workflow_run_id != run_id:
            raise ContractValidationError("Agent Gateway outcome identity mismatch")
        return outcome

    def _step_idempotency_key(self, context: StepExecutionContext) -> str:
        return context.step["idempotency_key_template"].format(
            run_id=context.run["run_id"], step_key=context.step["step_key"])

    def _agent_step(self, context: StepExecutionContext) -> AgentOutcomeV1 | None:
        run_id = context.run["run_id"]
        step = self.repository.step(run_id, context.step["step_key"])
        if step and step["status"] == "succeeded":
            try:
                if isinstance(step["output_ref"], str) and step["output_ref"].startswith("outcome:"):
                    return self.repository.load_agent_outcome(step)
                return decode_outcome(step["output_ref"], step["step_id"], run_id)
            except (ContractValidationError, TypeError):
                self.repository.set_run(run_id, "blocked", context.now,
                                        failure_code="INVALID_AGENT_CHECKPOINT")
                return None
        if step:
            self.repository.unknown_step(step["step_id"], context.now)
            self.repository.set_run(run_id, "blocked", context.now, failure_code="UNKNOWN_AGENT_EFFECT")
            return None
        step_id = self.repository.begin_step(run_id, context.step["step_key"], context.now,
                                             self._step_idempotency_key(context))
        try:
            request = self._invocation(context, step_id)
            response = self.agent.invoke(request)
            outcome = self._checked_outcome(response, step_id, run_id)
            self.repository.save_agent_outcome(step_id, outcome, context.now)
            return outcome
        except Exception:
            self.repository.unknown_step(step_id, context.now)
            self.repository.set_run(run_id, "blocked", context.now, failure_code="UNKNOWN_AGENT_EFFECT")
            return None

    def _notification_step(self, context: StepExecutionContext, outcome: AgentOutcomeV1,
                           *, proposal=None) -> bool:
        run_id = context.run["run_id"]
        step = self.repository.step(run_id, context.step["step_key"])
        if step and step["status"] == "succeeded":
            delivery = self.repository.one("notification_deliveries", "run_id", run_id)
            if delivery and delivery["status"] == "delivered" and step["output_ref"] == delivery["notification_id"]:
                return True
            self.repository.set_run(run_id, "blocked", context.now,
                                    failure_code="INVALID_NOTIFICATION_CHECKPOINT")
            return False
        if step:
            if self.repository.reconcile_notification_step(step["step_id"], run_id, context.now):
                return True
            self.repository.unknown_step(step["step_id"], context.now)
            self.repository.set_run(run_id, "blocked", context.now,
                                    failure_code="UNKNOWN_NOTIFICATION_EFFECT")
            return False
        proposal = proposal if proposal is not None else outcome.proposed_notification
        if not proposal or not proposal.safe_summary:
            self.repository.set_run(run_id, "blocked", context.now,
                                    failure_code="INVALID_NOTIFICATION_PROPOSAL")
            return False
        step_id = self.repository.begin_step(run_id, context.step["step_key"], context.now,
                                             self._step_idempotency_key(context))
        try:
            grant = self.repository.one("automation_grants", "grant_id", context.run["automation_grant_id"])
            existing = self.repository.one("notification_deliveries", "run_id", run_id)
            notification_id = (existing["notification_id"] if existing else str(uuid5(
                NAMESPACE_URL, f"personal-assistant:{run_id}:{context.step['step_key']}")))
            intent = NotificationIntentV1(
                contract_version=VERSION, notification_id=notification_id,
                source_workflow_run_id=run_id,
                automation_grant_id=context.run["automation_grant_id"], user_ref=grant["user_ref"],
                type=proposal.type, priority=proposal.suggested_priority,
                title=proposal.safe_summary, action_refs=[],
                data_classification=context.definition.grant_requirements["data_classes"][0],
                preferred_channels=context.definition.grant_requirements["channels"],
                deduplication_key=self._step_idempotency_key(context),
                requires_acknowledgement=False,
            )
            receipt = self.notifications.deliver(intent, context.now)
            if not isinstance(receipt, DeliveryReceiptV1):
                raise ContractValidationError("unsupported delivery receipt")
            receipt = DeliveryReceiptV1.from_dict(receipt.to_dict())
            if (receipt.notification_id != notification_id
                    or receipt.channel not in intent.preferred_channels):
                raise ContractValidationError("delivery receipt identity mismatch")
            if receipt.status == "delivered" and self.repository.reconcile_notification_step(
                    step_id, run_id, context.now):
                return True
            self.repository.unknown_step(step_id, context.now)
            self.repository.set_run(run_id, "blocked", context.now,
                                    failure_code="NOTIFICATION_" + receipt.status.upper())
            return False
        except Exception:
            self.repository.unknown_step(step_id, context.now)
            self.repository.set_run(run_id, "blocked", context.now,
                                    failure_code="UNKNOWN_NOTIFICATION_EFFECT")
            return False

    def _authorized(self, event, run, now: datetime, *, notification: bool = False) -> bool:
        if run["workflow_id"] == "personal-task-reminder":
            return bool(event["payload_ref"] and self.repository.goal_task_allowed(event["payload_ref"], now)
                        and self.repository.valid_grant(run["automation_grant_id"],
                                                        run["workflow_id"], now))
        if run["workflow_id"] == GOAL_REVIEW_ID:
            return bool(event["subject_ref"] and self.repository.valid_goal_task_event(event)
                        and self.repository.valid_goal_review(
                run["schedule_id"], run["automation_grant_id"], event["subject_ref"], now,
                notification=notification))
        return self.repository.valid_grant(
            run["automation_grant_id"], run["workflow_id"], now,
            notification=notification)

    def _goal_result(self, context, outcome):
        """Notification of a trusted blocker does not turn a blocked run into success."""
        event, run, now = context.event, context.run, context.now
        claims = GoalNotificationClaims(self.repository.db)
        failure = self.repository.one("workflow_runs", "run_id", run["run_id"])["failure_code"]
        feedback = claims.record(event["subject_ref"], run, outcome, now, failure)
        if outcome is None:
            self.repository.db.execute("UPDATE goal_review_feedback SET notice_decision='query_only' WHERE run_id=?",
                                       (run["run_id"],))
            self.repository.set_run(run["run_id"], "blocked", now, failure_code=failure or "UNKNOWN_AGENT_EFFECT")
            return "blocked"
        state = feedback["state"]
        failed = state in {"blocked", "unknown", "needs_confirmation"}
        failure = (failure or ("EVIDENCE_INSUFFICIENT" if feedback["reason_code"] == "EVIDENCE_INSUFFICIENT"
                              else "AGENT_" + outcome.status.upper() if outcome and outcome.status != "completed"
                              else feedback["reason_code"])) if failed else None
        decision = "query_only"
        spec = next(s for s in context.definition.steps if s["kind"] == "notification")
        notice_context = StepExecutionContext(context.definition, spec, event, run, now)
        if not self._authorized(event, run, now, notification=True):
            status, failure = "cancelled", "GOAL_OR_GRANT_INVALID"
        elif self.repository.step(run["run_id"], spec["step_key"]) is not None:
            decision = "reconciled"
            if (self._notification_step(notice_context, outcome, proposal=claims.proposal(feedback))
                    and claims.delivered(event["subject_ref"], run["run_id"], now)):
                status = "blocked" if failed else "succeeded"
            else:
                status = "blocked"
                failure = self.repository.one("workflow_runs", "run_id", run["run_id"])["failure_code"] or "GOAL_NOTICE_CHECKPOINT_MISSING"
        else:
            decision = claims.claim(event["subject_ref"], run["run_id"], outcome, now)
            status = "blocked" if failed else "succeeded_silent"
            if decision == "uncertain":
                status, failure = "blocked", "GOAL_NOTICE_EFFECT_UNCERTAIN"
            elif decision == "new":
                proposal = claims.proposal(feedback)
                if not proposal or not self._notification_step(notice_context, outcome, proposal=proposal):
                    status = "blocked"
                    failure = self.repository.one("workflow_runs", "run_id", run["run_id"])["failure_code"] or failure
                elif not claims.delivered(event["subject_ref"], run["run_id"], now):
                    status, failure = "blocked", "GOAL_NOTICE_CHECKPOINT_MISSING"
                else:
                    status = "blocked" if failed else "succeeded"
        self.repository.db.execute("UPDATE goal_review_feedback SET notice_decision=? WHERE run_id=?",
                                   (decision, run["run_id"]))
        self.repository.set_run(run["run_id"], status, now,
                                result_ref=outcome.result_ref if outcome else None, failure_code=failure)
        return status

    def run(self, event, now: datetime) -> str:
        schedule = self.repository.one("schedules", "schedule_id", event["schedule_id"])
        if not schedule or schedule["workflow_id"] != GOAL_REVIEW_ID:
            return self._run(event, now)
        run = self.repository.get_or_create_run(event, now)
        if run["status"] in {"succeeded", "succeeded_silent", "blocked", "cancelled", "failed"}:
            return run["status"]
        if not self._authorized(event, run, now):
            return self._run(event, now)
        control = GoalExecutionControl(self.repository.db)
        token = control.acquire(run, now)
        if token is None:
            last = self.repository.db.execute("SELECT reason FROM goal_control_decisions WHERE run_id=? ORDER BY decision_id DESC LIMIT 1",
                                              (run["run_id"],)).fetchone()
            if last and last[0] == "EXPIRED_EXECUTION_UNKNOWN":
                self.repository.set_run(run["run_id"],"blocked",now,failure_code="EXPIRED_EXECUTION_UNKNOWN")
                return "blocked"
            control.defer(event, run, "GOAL_BUSY_OR_UNKNOWN", now, now+timedelta(seconds=5))
            return "deferred"
        started = monotonic()
        clock = lambda: now + timedelta(seconds=monotonic()-started)
        try:
            linked = self.repository.db.execute("SELECT run_id FROM goal_review_event_links WHERE event_id=?",
                                                 (event["event_id"],)).fetchone()
            if linked and linked[0] != run["run_id"]:
                self.repository.set_run(run["run_id"],"succeeded_silent",now,result_ref="merged:"+linked[0])
                return "succeeded_silent"
            if control.event_gate(event, run, now):
                return "deferred"
            reason = control.review_limit(run, now)
            if reason:
                goal = control.goal(run)
                if reason == "REVIEW_INTERVAL":
                    last = self.repository.db.execute("SELECT MAX(started_at) FROM goal_review_meter WHERE goal_id=?",
                                                       (goal["goal_id"],)).fetchone()[0]
                    ready = datetime.fromisoformat(last)+timedelta(seconds=control.policy(goal["goal_id"])["review_interval_seconds"])
                else:
                    from zoneinfo import ZoneInfo
                    local = now.astimezone(ZoneInfo(goal["timezone"]))
                    ready = (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
                control.defer(event, run, reason, now, ready)
                return "deferred"
            control.merge_events(event, run, now)
            control.record_review(run, now)
            with execution_scope(control, run, token, clock):
                return self._run(event, now)
        finally:
            control.release(run["run_id"], token)

    def flush_goal_notices(self, now):
        """Revisit persisted suppressed feedback without invoking an Agent or a model."""
        db = self.repository.db
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_notice_queue'").fetchone():
            return  # Historical migration checks do not run new Goal features.
        due = db.execute("SELECT DISTINCT goal_id FROM goal_notice_queue WHERE status='pending' AND available_at<=?",
                         (utc_text(now),)).fetchall()
        for item in due:
            rows = db.execute("SELECT q.run_id FROM goal_notice_queue q JOIN goal_review_feedback f ON f.run_id=q.run_id "
                              "WHERE q.goal_id=? AND q.status='pending' ORDER BY f.rowid DESC", (item[0],)).fetchall()
            if not rows:
                continue
            run = self.repository.one("workflow_runs", "run_id", rows[0][0])
            event = self.repository.one("event_inbox", "event_id", run["trigger_event_id"])
            if not self._authorized(event,run,now,notification=True):
                for obsolete in rows:
                    db.execute("UPDATE goal_notice_queue SET status='cancelled' WHERE run_id=?",(obsolete[0],))
                    db.execute("UPDATE goal_review_feedback SET notice_decision='query_only' WHERE run_id=?",(obsolete[0],))
                continue
            control = GoalExecutionControl(db)
            token = control.acquire(run, now)
            if token is None:
                continue
            try:
                definition = self.registry.load(run["workflow_id"],run["workflow_version"],event["event_type"],event["source"])
                spec = next(s for s in definition.steps if s["kind"] == "agent")
                step = self.repository.step(run["run_id"],spec["step_key"])
                try:
                    outcome = self.repository.load_agent_outcome(step) if step else None
                except (ContractValidationError, TypeError):
                    outcome = None
                self._goal_result(StepExecutionContext(definition,spec,event,run,now),outcome)
                feedback = db.execute("SELECT notice_decision FROM goal_review_feedback WHERE run_id=?", (run["run_id"],)).fetchone()
                if feedback[0] != "rate_limited":
                    db.execute("UPDATE goal_notice_queue SET status='finished' WHERE run_id=?", (run["run_id"],))
                    for older in rows[1:]:
                        db.execute("UPDATE goal_notice_queue SET status='merged' WHERE run_id=?", (older[0],))
                        db.execute("UPDATE goal_review_feedback SET notice_decision='merged' WHERE run_id=?", (older[0],))
            finally:
                control.release(run["run_id"],token)

    def _run(self, event, now: datetime) -> str:
        schedule = self.repository.one("schedules", "schedule_id", event["schedule_id"])
        if schedule is None:
            raise RuntimeError("schedule missing")
        definition = self.registry.load(schedule["workflow_id"], schedule["workflow_version"],
                                        event["event_type"], event["source"])
        run = self.repository.get_or_create_run(event, now)
        if (run["workflow_id"], run["workflow_version"]) != (definition.workflow_id, definition.version):
            raise RuntimeError("workflow version mismatch")
        if run["status"] in {"succeeded", "succeeded_silent", "blocked", "cancelled", "failed"}:
            return run["status"]
        if not self._authorized(event, run, now):
            self.repository.set_run(run["run_id"], "cancelled", now, failure_code="GRANT_INVALID")
            return "cancelled"
        self.repository.set_run(run["run_id"], "running", now)
        outcomes: dict[str, AgentOutcomeV1] = {}
        completed: set[str] = set()
        last_outcome = None
        for spec in definition.steps:
            if not self._authorized(event, run, now, notification=(definition.workflow_id == GOAL_REVIEW_ID and spec["kind"] == "notification")):
                self.repository.set_run(run["run_id"], "cancelled", now,
                                        failure_code="GOAL_OR_GRANT_INVALID")
                return "cancelled"
            if not set(spec["depends_on"]) <= completed:
                self.repository.set_run(run["run_id"], "blocked", now,
                                        failure_code="UNMET_STEP_DEPENDENCY")
                return "blocked"
            context = StepExecutionContext(definition, spec, event, run, now)
            if spec["kind"] == "agent":
                outcome = self._agent_step(context)
                if definition.workflow_id == GOAL_REVIEW_ID:
                    from runtime.goals.execution import current_execution
                    execution = current_execution()
                    if execution and not execution[0].owns(run["run_id"], execution[2], execution[3]()):
                        self.repository.set_run(run["run_id"], "cancelled", now,
                                                failure_code="GOAL_OR_LEASE_INVALID")
                        return "cancelled"
                if outcome is None:
                    if definition.workflow_id == GOAL_REVIEW_ID:
                        return self._goal_result(context, None)
                    return "blocked"
                if definition.workflow_id == GOAL_REVIEW_ID:
                    GoalProgressStore(self.repository.db).record_automated(
                        run, event, outcome, now)
                    return self._goal_result(context, outcome)
                if outcome.status != "completed":
                    self.repository.set_run(run["run_id"], "blocked", now,
                                            failure_code=f"AGENT_{outcome.status.upper()}")
                    return "blocked"
                outcomes[spec["step_key"]] = outcome
                last_outcome = outcome
                if not outcome.meaningful:
                    self.repository.set_run(run["run_id"], "succeeded_silent", now,
                                            result_ref=outcome.result_ref)
                    return "succeeded_silent"
            elif spec["kind"] == "notification":
                source = next((outcomes[key] for key in reversed(spec["depends_on"])
                               if key in outcomes), None)
                if source is None or not self._notification_step(context, source):
                    if source is None:
                        self.repository.set_run(run["run_id"], "blocked", now,
                                                failure_code="MISSING_AGENT_OUTCOME")
                    return "blocked"
            elif spec["kind"] == "confirmation":
                self.repository.set_run(run["run_id"], "blocked", now,
                                        failure_code="CONFIRMATION_UNAVAILABLE")
                return "blocked"
            completed.add(spec["step_key"])
        self.repository.set_run(run["run_id"], "succeeded", now,
                                result_ref=last_outcome.result_ref if last_outcome else None)
        return "succeeded"

