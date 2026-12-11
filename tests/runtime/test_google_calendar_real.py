"""Brokered Calendar API reads with fake HTTP, no external network calls."""

import json
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from runtime.calendar import CalendarReadContext, CalendarReadSkill
from runtime.credentials import (
    CredentialMetadataRepository, CredentialMetadataV1, CredentialRejected, CredentialUseV1,
)
from runtime.credentials.calendar_transport import BrokerAuthorizedCalendarRead, _read_google
from runtime.credentials.google_oauth import GoogleOAuthBroker, CALENDAR_SCOPE, OIDC_SCOPE
from runtime.database.connection import connect, init_db
from runtime.tool_adapters import AdapterDescriptor, ExternalToolExecutor, GrantDecision, ToolAdapterRegistry
from runtime.tool_adapters.google_calendar import (
    GOOGLE_BINDING, GoogleCalendarHTTPTransport, GoogleCalendarProvider,
    GoogleCalendarReadSemanticAdapter, build_events_list_request,
)


NOW = datetime(2026, 9, 23, tzinfo=timezone.utc)


class FakeSecretStore:
    def __init__(self):
        self.records = {}

    def has(self, ref, revision):
        return (ref, revision) in self.records

    def access_token(self, ref, revision):
        return self.records[(ref, revision)]

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError("unknown credential")
        return "fake-refresh"

    def remove(self, ref):
        self.records = {key: value for key, value in self.records.items() if key[0] != ref}


class Grant:
    def __init__(self):
        self.active = True
        self.credential_ref = None

    def active_for(self, grant, user, account, resource):
        return self.active and (grant, user, account, resource) == (
            "grant-1", "user-1", "google-sub-1", "calendar-1")

    def check(self, invocation, binding):
        return GrantDecision(self.active, binding.binding_id if self.active else None,
                             self.credential_ref if self.active else None)


def event(event_id="event-1", **extra):
    return {"id": event_id, "summary": "Meeting",
            "start": {"dateTime": "2026-09-23T01:00:00+00:00"},
            "end": {"dateTime": "2026-09-23T02:00:00+00:00"}, **extra}


class GoogleCalendarRealTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "state.db")
        init_db(self.db)
        self.repo = CredentialMetadataRepository(self.db)
        self.store, self.grant = FakeSecretStore(), Grant()
        self.broker = GoogleOAuthBroker(
            self.repo, self.store, self.grant.active_for, None, None,
            "desktop-binding", clock=lambda: NOW)
        self.credential = "real-credential-ref"
        self.bind((CALENDAR_SCOPE, OIDC_SCOPE), NOW + timedelta(hours=1))
        self.gateway = BrokerAuthorizedCalendarRead(
            self.broker, self.store,
            {("google-sub-1", "calendar-1"): "owner@example.com"})
        self.provider = GoogleCalendarProvider(
            self.broker, GoogleCalendarHTTPTransport(self.gateway),
            {("google-sub-1", "calendar-1"): "owner@example.com"},
            user_ref="user-1", grant_ref="grant-1", client_binding_ref="desktop-binding")
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor("calendar.read", "calendar-read", ("1.0",),
                                            GOOGLE_BINDING, "1.0", ("read-external",), True),
                          GoogleCalendarReadSemanticAdapter(), self.provider)
        self.skill = CalendarReadSkill(ExternalToolExecutor(registry, self.grant))
        self.context = CalendarReadContext("google-sub-1", "calendar-1", "user-1", "grant-1",
                                           "run-1", "agent-1", "read-1", "call-1")

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def bind(self, scopes, expiry):
        self.repo.create(CredentialMetadataV1(
            self.credential, "google", "user-1", "google-sub-1", "desktop-binding",
            GOOGLE_BINDING, scopes, "active", expiry, None, 2, NOW, NOW))
        self.store.records[(self.credential, 2)] = "test-access-token"
        self.grant.credential_ref = self.credential

    def read(self):
        return self.skill.read("Check my calendar", NOW, NOW + timedelta(days=1),
                               "Asia/Shanghai", self.context)

    def test_normalization_from_google_reply_and_request_mapping(self):
        calls = []
        def fetch(url, access):
            calls.append((url, access))
            return 200, {"accessRole": "owner", "items": [event(visibility="private",
                                                               summary="Confidential title")]}
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            answer = self.read()
        self.assertEqual("events", answer.status)
        self.assertTrue(answer.complete)
        self.assertEqual("sensitive", answer.events[0]["data_classification"])
        self.assertNotIn("title", answer.events[0])
        self.assertNotIn("Confidential title", json.dumps(answer.outcome.result.to_dict()))
        parsed = urllib.parse.urlsplit(calls[0][0])
        self.assertEqual("www.googleapis.com", parsed.hostname)
        self.assertEqual("/calendar/v3/calendars/owner%40example.com/events", parsed.path)
        params = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(["100"], params["maxResults"])
        self.assertEqual(["Asia/Shanghai"], params["timeZone"])
        self.assertEqual(["true"], params["singleEvents"])
        self.assertEqual(["startTime"], params["orderBy"])
        self.assertIn("timeMin", params)
        self.assertIn("timeMax", params)
        self.assertEqual("test-access-token", calls[0][1])
        self.assertNotIn("test-access-token", json.dumps(answer.outcome.result.to_dict()))

    def test_pagination_and_partial_on_later_api_failure(self):
        urls = []
        replies = [(200, {"accessRole": "owner", "items": [event()],
                          "nextPageToken": "next-page"}),
                   (503, {"error": {"message": "do not leak"}})]
        def fetch(url, access):
            urls.append(url)
            return replies.pop(0)
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            answer = self.read()
        self.assertEqual("incomplete", answer.status)
        self.assertFalse(answer.complete)
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual("provider_unavailable", answer.outcome.result.data["incomplete_reason"])
        first = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)
        second = urllib.parse.parse_qs(urllib.parse.urlsplit(urls[1]).query)
        self.assertEqual({**first, "pageToken": ["next-page"]}, second)
        self.assertNotIn("do not leak", json.dumps(answer.outcome.result.to_dict()))

    def test_bounded_max_results_and_empty_complete(self):
        self.provider.max_results = 25
        urls = []
        def fetch(url, access):
            urls.append(url)
            return 200, {"accessRole": "owner", "items": []}
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            answer = self.read()
        self.assertEqual("empty", answer.status)
        self.assertTrue(answer.complete)
        self.assertEqual(["25"], urllib.parse.parse_qs(
            urllib.parse.urlsplit(urls[0]).query)["maxResults"])

    def test_expired_credential_refresh_failure_before_api(self):
        # Simulate time past the stored access expiration.
        self.broker._clock = lambda: NOW + timedelta(hours=2)
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            answer = self.read()
        self.assertEqual("error", answer.status)
        self.assertEqual("refresh_failed", answer.outcome.result.error["code"])
        fetch.assert_not_called()

    def test_revoked_credential_denied_before_api(self):
        self.broker.revoke(self.credential, "user-1", "disconnect")
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            answer = self.read()
        self.assertEqual("denied", answer.status)
        fetch.assert_not_called()

    def test_insufficient_scope_denied_before_api(self):
        self.repo.update_status(self.credential, 2, "disabled", NOW)
        self.credential = "limited-credential"
        self.bind((OIDC_SCOPE,), NOW + timedelta(hours=1))
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertEqual("insufficient_scope", answer.outcome.result.error["code"])
        fetch.assert_not_called()

    def test_api_unavailable_and_provider_scope_error(self):
        with patch("runtime.credentials.calendar_transport._read_google", side_effect=OSError("offline")):
            answer = self.read()
        self.assertEqual("error", answer.status)
        self.assertEqual("provider_unavailable", answer.outcome.result.error["code"])
        with patch("runtime.credentials.calendar_transport._read_google", return_value=(
                403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})):
            answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertEqual("insufficient_scope", answer.outcome.result.error["code"])

    def test_revocation_during_request_discards_data(self):
        def fetch(url, access):
            self.broker.revoke(self.credential, "user-1", "disconnect")
            return 200, {"accessRole": "owner", "items": [event()]}
        with patch("runtime.credentials.calendar_transport._read_google", fetch):
            answer = self.read()
        self.assertEqual("denied", answer.status)
        self.assertIsNone(answer.outcome.result.data)
        self.assertIsNone(answer.free_in_calendar)

    def test_broker_http_adds_auth_only_to_fixed_get(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, size): return b'{"accessRole":"owner","items":[]}'

        seen = []
        class Opener:
            def open(self, request, timeout):
                seen.append(request)
                return Response()

        with patch("runtime.credentials.calendar_transport.urllib.request.build_opener",
                   return_value=Opener()) as opener:
            status, body = _read_google(
                "https://www.googleapis.com/calendar/v3/calendars/id/events?maxResults=25",
                "test-access-token")
        self.assertEqual((200, []), (status, body["items"]))
        self.assertEqual("GET", seen[0].get_method())
        self.assertEqual("Bearer test-access-token", seen[0].get_header("Authorization"))
        self.assertEqual(1, len(opener.call_args.args))
        self.assertNotIn("test-access-token", seen[0].full_url)

    def test_lease_cannot_be_used_for_another_calendar_id(self):
        use = CredentialUseV1(
            self.credential, "user-1", "google-sub-1", "google", "desktop-binding",
            GOOGLE_BINDING, (CALENDAR_SCOPE,), "calendar-1", "call-1", "grant-1",
            NOW + timedelta(minutes=5))
        lease = self.broker.acquire(use)
        params = build_events_list_request("owner@example.com", {
            "account_ref": "google-sub-1", "calendar_ref": "calendar-1",
            "window_start": NOW.isoformat(),
            "window_end": (NOW + timedelta(days=1)).isoformat(),
            "display_timezone": "Asia/Shanghai",
        }).params
        with patch("runtime.credentials.calendar_transport._read_google") as fetch:
            with self.assertRaises(CredentialRejected):
                self.gateway.calendar_events_list(lease, "another@example.com", params)
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
