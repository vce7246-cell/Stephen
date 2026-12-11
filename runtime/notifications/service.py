"""Notification gateway policy and persistence around registered channels."""

import json
import logging
from datetime import datetime, timedelta, timezone
from time import monotonic

from runtime.conversation.wecom_api import WeComDeliveryError
from runtime.core.clock import utc_text
from runtime.core.contracts_v1 import (
    ApprovedDeliveryV1, DeliveryReceiptV1, NotificationIntentV1, VERSION,
)
from runtime.database.repositories import Repository
from runtime.notifications.channels.registry import ChannelRegistry, ChannelRegistryError


_logger = logging.getLogger("runtime.notifications.sender")
_logger.addHandler(logging.NullHandler())


class NotificationService:
    def __init__(self, repository: Repository, channels: ChannelRegistry):
        self.repository = repository
        self.channels = channels

    @staticmethod
    def _receipt(notification_id: str, channel: str, status: str, now: datetime,
                 *, reference=None) -> DeliveryReceiptV1:
        return DeliveryReceiptV1(
            contract_version=VERSION, notification_id=notification_id, channel=channel,
            status=status, observed_at=utc_text(now),
            effect_certainty="observed" if status == "delivered" else
                             "unknown" if status == "unknown" else "no_effect",
            provider_receipt_ref=reference,
        )

    def deliver(self, intent: NotificationIntentV1, now: datetime) -> DeliveryReceiptV1:
        intent = NotificationIntentV1.from_dict(intent.to_dict())
        # Retain the Runner's logical UTC clock while accounting for elapsed work.
        from runtime.goals.execution import current_execution
        execution = current_execution()
        started, initial_now = monotonic(), now
        clock = (execution[3] if execution and execution[1]["run_id"] == intent.source_workflow_run_id
                 else lambda: initial_now + timedelta(seconds=monotonic() - started))
        now = clock()
        requested_channel = intent.preferred_channels[0]
        try:
            resolution = self.channels.resolve(
                intent.preferred_channels, message_type="plain_text",
                data_classification=intent.data_classification, title_length=len(intent.title),
                has_body_ref=intent.body_ref is not None,
                has_action_refs=bool(intent.action_refs),
            )
        except ChannelRegistryError:
            return self._receipt(intent.notification_id, requested_channel, "failed", now)
        channel = resolution.capabilities.channel_id
        run = self.repository.one("workflow_runs", "run_id", intent.source_workflow_run_id)
        grant = self.repository.one("automation_grants", "grant_id", intent.automation_grant_id)
        stamp = utc_text(now)
        grant_channels = (json.loads(grant["notification_scope_json"]).get("channels", [])
                          if grant is not None else [])
        if (run is None or grant is None or run["automation_grant_id"] != intent.automation_grant_id
                or grant["user_ref"] != intent.user_ref or grant["workflow_id"] != run["workflow_id"]
                or grant["status"] != "active" or not grant["confirmed_at"]
                or not (grant["valid_from_at"] <= stamp < grant["expires_at"])
                or channel not in grant_channels or intent.requires_acknowledgement
                or (intent.expires_at is not None and intent.expires_at <= stamp)
                or (intent.deliver_after_at is not None and intent.deliver_after_at > stamp)):
            return self._receipt(intent.notification_id, channel, "failed", now)
        if run["workflow_id"] == "personal-task-reminder":
            event = self.repository.one("event_inbox", "event_id", run["trigger_event_id"])
            if not event or not self.repository.goal_task_allowed(event["payload_ref"], now):
                return self._receipt(intent.notification_id, channel, "failed", now)
        if run["workflow_id"] == "goal-review":
            event = self.repository.one("event_inbox", "event_id", run["trigger_event_id"])
            if (not event or not event["subject_ref"] or not self.repository.valid_goal_review(
                    run["schedule_id"], grant["grant_id"], event["subject_ref"], now,
                    notification=True)):
                return self._receipt(intent.notification_id, channel, "failed", now)
        notification = self.repository.create_notification(
            run, intent.title, now, notification_id=intent.notification_id,
            priority=intent.priority, data_classification=intent.data_classification,
            deduplication_key=intent.deduplication_key, intent=intent,
        )
        if (notification["notification_id"] != intent.notification_id
                or notification["deduplication_key"] != intent.deduplication_key
                or notification["title"] != intent.title
                or notification["priority"] != intent.priority
                or notification["data_classification"] != intent.data_classification
                or notification["automation_grant_id"] != intent.automation_grant_id
                or notification["channel"] != channel):
            return self._receipt(intent.notification_id, channel, "failed", now)
        if notification["status"] == "delivered":
            return self.repository.load_delivery_receipt(intent.notification_id) or self._receipt(
                intent.notification_id, channel, "delivered", now,
                reference=notification["provider_receipt_ref"])
        if notification["status"] != "pending":
            return self.repository.load_delivery_receipt(intent.notification_id) or self._receipt(
                intent.notification_id, channel, "unknown", now)
        approved = ApprovedDeliveryV1(
            contract_version=VERSION, notification_id=intent.notification_id,
            channel=channel, bound_recipient_ref=notification["recipient_ref"],
            safe_title=intent.title, content_classification=intent.data_classification,
            idempotency_key=intent.deduplication_key, expires_at=intent.expires_at,
        )
        if not self.repository.mark_sending(intent.notification_id, now):
            return self.repository.load_delivery_receipt(intent.notification_id) or self._receipt(
                intent.notification_id, channel, "unknown", now)
        # Claiming delivery may itself take time: all final gates use a fresh instant.
        now = clock()
        stamp = utc_text(now)
        if ((intent.expires_at is not None and intent.expires_at <= stamp)
                or (intent.deliver_after_at is not None and intent.deliver_after_at > stamp)):
            receipt = self._receipt(intent.notification_id, channel, "failed", now)
            self.repository.save_delivery_receipt(receipt, now)
            return receipt
        current_grant = self.repository.one("automation_grants", "grant_id", intent.automation_grant_id)
        if (not current_grant or current_grant["status"] != "active"
                or current_grant["user_ref"] != intent.user_ref
                or current_grant["workflow_id"] != run["workflow_id"]
                or not current_grant["confirmed_at"]
                or not (current_grant["valid_from_at"] <= stamp < current_grant["expires_at"])
                or channel not in json.loads(current_grant["notification_scope_json"]).get("channels", [])):
            receipt = self._receipt(intent.notification_id, channel, "failed", now)
            self.repository.save_delivery_receipt(receipt, now)
            return receipt
        if run["workflow_id"] == "personal-task-reminder" and not self.repository.goal_task_allowed(
                event["payload_ref"], now):
            receipt = self._receipt(intent.notification_id, channel, "failed", now)
            self.repository.save_delivery_receipt(receipt, now)
            return receipt
        if run["workflow_id"] == "goal-review" and not self.repository.valid_goal_review(
                run["schedule_id"], grant["grant_id"], event["subject_ref"], now,
                notification=True):
            receipt = self._receipt(intent.notification_id, channel, "failed", now)
            self.repository.save_delivery_receipt(receipt, now)
            return receipt
        if run["workflow_id"] == "goal-review":
            from runtime.goals.notifications import GoalNotificationClaims
            from runtime.goals.execution import GoalExecutionControl, current_execution
            execution = current_execution()
            if execution and not execution[0].owns(run["run_id"], execution[2], execution[3]()):
                receipt = self._receipt(intent.notification_id, channel, "failed", now)
                self.repository.save_delivery_receipt(receipt, now)
                return receipt
            policy = GoalExecutionControl(self.repository.db).policy(event["subject_ref"])
            slot = self.repository.db.execute("SELECT run_id FROM goal_notice_slots WHERE goal_id=?",
                                               (event["subject_ref"],)).fetchone()
            if policy and policy["notification_interval_seconds"] and (not slot or slot[0] != run["run_id"]):
                receipt = self._receipt(intent.notification_id, channel, "failed", now)
                self.repository.save_delivery_receipt(receipt, now)
                return receipt
            if not GoalNotificationClaims(self.repository.db).progress_available(run["run_id"], now):
                receipt = self._receipt(intent.notification_id, channel, "failed", now)
                self.repository.save_delivery_receipt(receipt, now)
                return receipt
        attempt_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        stage = "send"
        try:
            response = resolution.adapter.send(approved)
            stage = "receipt"
            if not isinstance(response, DeliveryReceiptV1):
                raise ValueError("invalid delivery receipt")
            receipt = DeliveryReceiptV1.from_dict(response.to_dict())
            if (receipt.notification_id != intent.notification_id or receipt.channel != channel
                    or receipt.status != "delivered"):
                raise ValueError("unconfirmed delivery")
        except Exception as exc:
            if isinstance(exc, WeComDeliveryError):
                stage = exc.stage if exc.stage in {"gettoken", "send"} else "other"
                category = exc.category if exc.category in {
                    "transport", "rejected", "invalid_response"} else "other"
                code = exc.code if type(exc.code) is int and 0 <= exc.code <= 999999 else None
                status = (exc.http_status if type(exc.http_status) is int
                          and 100 <= exc.http_status <= 599 else None)
                request_at = (exc.request_at.astimezone(timezone.utc).isoformat(timespec="milliseconds")
                              if isinstance(exc.request_at, datetime) and exc.request_at.tzinfo
                              else "unavailable")
            else:
                category, code, status, request_at = type(exc).__name__, None, None, "unavailable"
            _logger.error(
                "notification_id=%s run_id=%s stage=%s attempt_at=%s request_at=%s "
                "observed_at=%s category=%s http_status=%s errcode=%s",
                intent.notification_id, intent.source_workflow_run_id, stage, attempt_at,
                request_at, datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                category, status if status is not None else "unavailable",
                code if code is not None else "unavailable")
            receipt = self._receipt(intent.notification_id, channel, "unknown", now)
        self.repository.save_delivery_receipt(receipt, now)
        return receipt
