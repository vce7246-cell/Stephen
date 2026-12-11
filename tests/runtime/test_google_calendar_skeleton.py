import json
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from runtime.calendar import CalendarReadContext, CalendarReadSkill
from runtime.credentials import MockCredentialBroker
from runtime.tool_adapters import AdapterDescriptor, ExternalToolExecutor, GrantDecision, ToolAdapterRegistry
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE
from runtime.tool_adapters.google_calendar import (
    FIELDS, GOOGLE_BINDING, EventsListReply, GoogleCalendarProvider,
    GoogleCalendarReadSemanticAdapter, build_events_list_request,
)


ZONE = ZoneInfo("Asia/Shanghai")
START = datetime(2026, 9, 23, tzinfo=ZONE)
END = START + timedelta(days=1)


def event(event_id="e1", **extra):
    return {"id": event_id, "summary": "Meeting",
            "start": {"dateTime": "2026-09-23T01:00:00+00:00"},
            "end": {"dateTime": "2026-09-23T02:00:00+00:00"}, **extra}


class FakeTransport:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def list_events(self, request, lease):
        self.calls.append((request, lease))
        return self.replies.pop(0)


class FakeGrant:
    def __init__(self, credential_ref):
        self.credential_ref = credential_ref
        self.active = True

    def active_for(self, grant, user, account, resource):
        return self.active and (grant, user, account, resource) == (
            "grant-1", "user-1", "account-1", "calendar-1")

    def check(self, invocation, binding):
        return GrantDecision(self.active, binding.binding_id if self.active else None,
                             self.credential_ref if self.active else None)


class GoogleCalendarSkeletonTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 23, tzinfo=timezone.utc)
        self.grant = FakeGrant(None)
        self.broker = MockCredentialBroker(self.grant.active_for, clock=lambda: self.now)
        credential = self.broker.bind_mock(
            provider="google", local_user_ref="user-1", account_ref="account-1",
            client_binding_ref="mock-client", provider_binding_ref=GOOGLE_BINDING,
            granted_scopes=(CALENDAR_READ_SCOPE,),
            access_expires_at=self.now + timedelta(hours=1),
        )
        self.grant.credential_ref = credential.credential_ref
        self.context = CalendarReadContext("account-1", "calendar-1", "user-1", "grant-1",
                                           "run-1", "agent-1", "read-1", "call-1")
        self.transport = FakeTransport(EventsListReply(200, {"accessRole": "owner", "items": [event()]}))
        self.provider = GoogleCalendarProvider(
            self.broker, self.transport, {("account-1", "calendar-1"): "bound-id"},
            user_ref="user-1", grant_ref="grant-1", client_binding_ref="mock-client",
        )
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor("calendar.read", "calendar-read", ("1.0",),
                                            GOOGLE_BINDING, "1.0", ("read-external",), True),
                          GoogleCalendarReadSemanticAdapter(), self.provider)
        self.skill = CalendarReadSkill(ExternalToolExecutor(registry, self.grant))

    def read(self):
        return self.skill.read("Check my calendar", START, END, "Asia/Shanghai", self.context)

    def test_request_generation_and_field_whitelist(self):
        answer = self.read()
        self.assertEqual("events", answer.status)
        model, lease = self.transport.calls[0]
        self.assertEqual("bound-id", model.calendar_id)
        self.assertEqual({"timeMin", "timeMax", "timeZone", "maxResults", "singleEvents",
                          "orderBy", "showDeleted", "fields"}, set(model.params))
        self.assertEqual(START.isoformat(), model.params["timeMin"])
        self.assertEqual(END.isoformat(), model.params["timeMax"])
        self.assertEqual("Asia/Shanghai", model.params["timeZone"])
        self.assertEqual((100, True, "startTime"),
                         (model.params["maxResults"], model.params["singleEvents"],
                          model.params["orderBy"]))
        self.assertEqual(FIELDS, model.params["fields"])
        self.assertNotIn("description", model.params["fields"])
        self.assertEqual(GOOGLE_BINDING, lease.allowed_binding_ref)
        self.assertEqual("2026-09-23T09:00:00+08:00", answer.events[0]["start"]["dateTime"])
        serialized = json.dumps(answer.outcome.result.to_dict())
        self.assertNotIn(self.grant.credential_ref, serialized)
        self.assertNotIn(lease.lease_ref, serialized)

    def test_pagination_preserves_parameters_and_empty_page_with_token(self):
        self.transport.replies = [
            EventsListReply(200, {"accessRole": "owner", "items": [], "nextPageToken": "next"}),
            EventsListReply(200, {"accessRole": "owner", "items": [event()]}),
        ]
        answer = self.read()
        self.assertTrue(answer.complete)
        self.assertEqual(1, len(answer.events))
        first = self.transport.calls[0][0].params
        second = self.transport.calls[1][0].params
        self.assertEqual({**first, "pageToken": "next"}, second)
        self.assertEqual(self.transport.calls[0][1], self.transport.calls[1][1])

    def test_incomplete_page_limit_is_not_free_time(self):
        self.transport.replies = [
            EventsListReply(200, {"accessRole": "owner", "items": [],
                                  "nextPageToken": str(i)}) for i in range(5)
        ]
        answer = self.read()
        self.assertEqual("incomplete", answer.status)
        self.assertEqual("partial", answer.outcome.result.status)
        self.assertEqual("page_limit", answer.outcome.result.data["incomplete_reason"])
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual(5, len(self.transport.calls))

    def test_empty_complete_and_private_event_redaction(self):
        self.transport.replies = [EventsListReply(200, {"accessRole": "owner", "items": []})]
        empty = self.read()
        self.assertEqual("empty", empty.status)
        self.assertTrue(empty.free_in_calendar)

        self.transport.replies = [EventsListReply(200, {"accessRole": "owner", "items": [
            event(visibility="private", summary="Private detail", transparency="opaque")
        ]})]
        private = self.read()
        self.assertEqual("events", private.status)
        self.assertEqual("sensitive", private.events[0]["data_classification"])
        self.assertNotIn("title", private.events[0])
        self.assertNotIn("Private detail", json.dumps(private.outcome.result.to_dict()))

    def test_later_page_failure_retains_only_whitelisted_partial_data(self):
        self.transport.replies = [
            EventsListReply(200, {"accessRole": "owner", "items": [event()],
                                  "nextPageToken": "next"}),
            EventsListReply(503, {"error": {"message": "sensitive raw error"}}),
        ]
        answer = self.read()
        self.assertEqual("incomplete", answer.status)
        self.assertEqual("provider_unavailable", answer.outcome.result.data["incomplete_reason"])
        self.assertIsNone(answer.free_in_calendar)
        self.assertNotIn("sensitive raw error", json.dumps(answer.outcome.result.to_dict()))

    def test_credential_lease_rejection_before_read(self):
        self.broker.revoke(self.grant.credential_ref, "user-1", "disconnect")
        answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertEqual([], self.transport.calls)

    def test_revoked_grant_during_transport_discards_events(self):
        original = self.transport.list_events

        def revoke_during_read(request, lease):
            reply = original(request, lease)
            self.grant.active = False
            return reply

        self.transport.list_events = revoke_during_read
        answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertIsNone(answer.free_in_calendar)
        self.assertIsNone(answer.outcome.result.data)
        self.assertEqual(["read-external"], answer.outcome.result.observed_effects)

    def test_binding_revision_change_during_transport_discards_events(self):
        original = self.transport.list_events

        def rotate_during_read(request, lease):
            reply = original(request, lease)
            self.broker.rotate_mock_binding(self.grant.credential_ref, "user-1")
            return reply

        self.transport.list_events = rotate_during_read
        answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertEqual("binding_revision_mismatch", answer.outcome.result.error["code"])
        self.assertIsNone(answer.outcome.result.data)
        self.assertEqual(["read-external"], answer.outcome.result.observed_effects)

    def test_error_normalization(self):
        for status, reason, expected_status, code in (
            (401, "authError", "denied", "reauth_required"),
            (403, "insufficientPermissions", "denied", "insufficient_scope"),
            (403, "rateLimitExceeded", "error", "provider_quota"),
            (429, "", "error", "provider_quota"),
            (503, "backendError", "error", "provider_unavailable"),
        ):
            with self.subTest(status=status, reason=reason):
                self.transport.replies = [EventsListReply(status, {"error": {
                    "message": "do not leak", "errors": [{"reason": reason}]}})]
                self.transport.calls.clear()
                answer = self.read()
                self.assertEqual(expected_status, answer.status)
                self.assertEqual(code, answer.outcome.result.error["code"])
                self.assertIsNone(answer.free_in_calendar)
                self.assertNotIn("do not leak", json.dumps(answer.outcome.result.to_dict()))

    def test_unexpected_event_fields_fail_closed(self):
        self.transport.replies = [EventsListReply(200, {"accessRole": "owner", "items": [
            event(description="must not leak")
        ]})]
        answer = self.read()
        self.assertEqual("error", answer.status)
        self.assertEqual("provider_unverified", answer.outcome.result.error["code"])
        self.assertNotIn("must not leak", json.dumps(answer.outcome.result.to_dict()))

    def test_malformed_event_boundary_records_attempted_read(self):
        malformed = event()
        malformed["start"] = {"dateTime": "2026-09-23T09:00:00"}
        self.transport.replies = [EventsListReply(200, {"accessRole": "owner", "items": [
            malformed
        ]})]
        answer = self.read()
        self.assertEqual("error", answer.status)
        self.assertEqual("provider_unverified", answer.outcome.result.error["code"])
        self.assertEqual(["read-external"], answer.outcome.result.observed_effects)
        self.assertIsNone(answer.outcome.result.data)


if __name__ == "__main__":
    unittest.main()
