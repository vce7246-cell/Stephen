import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from runtime.calendar import CalendarReadContext, CalendarReadSkill, MockCalendarGrantChecker
from runtime.credentials import MockCredentialBroker
from runtime.tool_adapters import (
    ExternalToolExecutor, MockCalendarReadProvider, calendar_read_mock_registry,
)
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE


ROOT = Path(__file__).resolve().parents[2]
ZONE = ZoneInfo("Asia/Shanghai")
START = datetime(2026, 9, 23, 0, tzinfo=ZONE)
END = datetime(2026, 9, 24, 0, tzinfo=ZONE)


def timed_event(event_id="event-1", *, transparency="opaque"):
    return {
        "id": event_id, "summary": "Project meeting",
        "start": {"dateTime": "2026-09-23T01:00:00+00:00"},
        "end": {"dateTime": "2026-09-23T02:00:00+00:00"},
        "status": "confirmed", "transparency": transparency,
    }


class CalendarReadMockTests(unittest.TestCase):
    def setUp(self):
        self.provider = MockCalendarReadProvider([timed_event()])
        self.grant = MockCalendarGrantChecker(
            user_ref="user-1", grant_id="grant-1", account_ref="account-1",
            calendar_ref="calendar-1", window_start=datetime(2026, 9, 1, tzinfo=ZONE),
            window_end=datetime(2026, 12, 1, tzinfo=ZONE),
        )
        self.now = datetime(2026, 9, 23, tzinfo=timezone.utc)
        self.broker = MockCredentialBroker(self.grant.active_for, clock=lambda: self.now)
        credential = self.broker.bind_mock(
            provider="google", local_user_ref="user-1", account_ref="account-1",
            client_binding_ref="mock-client", provider_binding_ref="calendar-read-mock-v1",
            granted_scopes=(CALENDAR_READ_SCOPE,),
            access_expires_at=self.now + timedelta(days=1),
        )
        self.grant.bind_mock_credential(credential.credential_ref)
        self.credential_ref = credential.credential_ref
        self.skill = CalendarReadSkill(ExternalToolExecutor(
            calendar_read_mock_registry(self.provider, self.broker,
                                        user_ref="user-1", grant_ref="grant-1"), self.grant,
        ))
        self.context = CalendarReadContext(
            account_ref="account-1", calendar_ref="calendar-1",
            user_ref="user-1", grant_id="grant-1", workflow_run_id="run-1",
            agent_invocation_id="agent-1", workflow_step_key="calendar-read", call_id="call-1",
        )

    def query(self, start=START, end=END, timezone="Asia/Shanghai"):
        return self.skill.read("今天的日程是什么？", start, end, timezone, self.context)

    def test_normal_query_uses_candidate_tool_and_fake_provider(self):
        answer = self.query()
        self.assertEqual("events", answer.status)
        self.assertTrue(answer.complete)
        self.assertFalse(answer.free_in_calendar)
        self.assertEqual("success", answer.outcome.result.status)
        self.assertEqual("calendar.read", answer.outcome.result.tool_id)
        self.assertEqual(["read-external"], answer.outcome.result.observed_effects)
        self.assertEqual("no_effect", answer.outcome.effect_certainty)
        self.assertEqual("mock-calendar:calendar-1:event-1", answer.events[0]["event_ref"])
        self.assertEqual("2026-09-23T09:00:00+08:00", answer.events[0]["start"]["dateTime"])
        self.assertEqual("Asia/Shanghai", answer.events[0]["start"]["timeZone"])
        self.assertEqual("2026-09-23T00:00:00+08:00", self.provider.calls[0].arguments["time_min"])
        self.assertEqual(("account-1", "calendar-1"), self.provider.calls[0].resources)
        self.assertEqual("fake_calendar.read", self.provider.calls[0].arguments["operation"])
        self.assertIsNone(self.provider.calls[0].credential_ref)
        serialized = json.dumps(answer.outcome.result.to_dict())
        self.assertNotIn(self.credential_ref, serialized)
        self.assertNotIn("lease_ref", serialized)
        self.assertNotIn("access_token", serialized)
        self.assertEqual(1, self.grant.calls)

    def test_empty_calendar_is_only_empty_in_queried_window(self):
        self.provider.events = []
        answer = self.query()
        self.assertEqual("empty", answer.status)
        self.assertEqual((), answer.events)
        self.assertTrue(answer.complete)
        self.assertTrue(answer.free_in_calendar)
        self.assertIn("queried calendar and window", answer.summary)

    def test_partial_result_never_implies_free_time(self):
        self.provider.events = [timed_event(transparency="transparent")]
        self.provider.complete = False
        answer = self.query()
        self.assertEqual("partial", answer.outcome.result.status)
        self.assertEqual("incomplete", answer.status)
        self.assertFalse(answer.complete)
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual("page_limit", answer.outcome.result.data["incomplete_reason"])
        self.assertEqual("requires_review", answer.outcome.retry_disposition)

        self.provider.events = []
        empty_partial = self.query()
        self.assertIsNone(empty_partial.free_in_calendar)
        self.assertNotIn("No events found", empty_partial.summary)

    def test_timezone_and_all_day_dates_are_preserved(self):
        self.provider.events = [
            {"id": "all-day", "summary": "Day off", "start": {"date": "2026-11-01"},
             "end": {"date": "2026-11-02"}},
            {"id": "after-fallback", "summary": "Late meeting",
             "start": {"dateTime": "2026-11-01T06:30:00+00:00"},
             "end": {"dateTime": "2026-11-01T07:00:00+00:00"}},
        ]
        eastern = ZoneInfo("America/New_York")
        answer = self.query(datetime(2026, 11, 1, 0, tzinfo=eastern),
                            datetime(2026, 11, 2, 0, tzinfo=eastern), "America/New_York")
        self.assertEqual(2, len(answer.events))
        self.assertEqual({"date": "2026-11-01"}, answer.events[0]["start"])
        self.assertEqual({"date": "2026-11-02"}, answer.events[0]["end"])
        self.assertTrue(answer.events[0]["all_day"])
        self.assertEqual("2026-11-01T01:30:00-05:00", answer.events[1]["start"]["dateTime"])

    def test_permission_denied_does_not_call_provider(self):
        self.grant.active = False
        answer = self.query()
        self.assertEqual("denied", answer.status)
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual("grant_denied", answer.outcome.result.error["code"])
        self.assertEqual([], self.provider.calls)

    def test_revoked_credential_does_not_call_provider(self):
        self.broker.revoke(self.credential_ref, "user-1", "disconnect")
        answer = self.query()
        self.assertEqual("denied", answer.status)
        self.assertEqual("credential_inactive", answer.outcome.result.error["code"])
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual([], self.provider.calls)

    def test_grant_revoked_during_read_discards_response(self):
        original_execute = self.provider.execute

        def execute_then_revoke(request):
            response = original_execute(request)
            self.grant.active = False
            return response

        self.provider.execute = execute_then_revoke
        answer = self.query()
        self.assertEqual("denied", answer.status)
        self.assertEqual("grant_denied", answer.outcome.result.error["code"])
        self.assertEqual(["read-external"], answer.outcome.result.observed_effects)
        self.assertIsNone(answer.outcome.result.data)
        self.assertEqual((), answer.events)
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual(1, len(self.provider.calls))

    def test_window_outside_mock_grant_is_denied(self):
        answer = self.query(datetime(2026, 12, 2, tzinfo=ZONE),
                            datetime(2026, 12, 3, tzinfo=ZONE))
        self.assertEqual("denied", answer.status)
        self.assertIsNone(answer.free_in_calendar)
        self.assertEqual([], self.provider.calls)

    def test_mock_filters_window_and_redacts_private_title(self):
        private = timed_event("private")
        private["visibility"] = "private"
        private["summary"] = "Hidden appointment"
        future = timed_event("future")
        future["start"] = {"dateTime": "2026-09-26T01:00:00+00:00"}
        future["end"] = {"dateTime": "2026-09-26T02:00:00+00:00"}
        self.provider.events = [private, future]
        answer = self.query()
        self.assertEqual(1, len(answer.events))
        self.assertNotIn("title", answer.events[0])
        self.assertEqual("sensitive", answer.events[0]["data_classification"])
        self.assertEqual(["mock-calendar:calendar-1:private"], answer.outcome.result.provenance)

    def test_intent_and_window_validation_precede_execution(self):
        self.assertFalse(self.skill.matches_intent("Please write a project plan"))
        self.assertTrue(self.skill.matches_intent("Check my calendar"))
        with self.assertRaises(ValueError):
            self.skill.read("Write a plan", START, END, "Asia/Shanghai", self.context)
        with self.assertRaises(ValueError):
            self.query(START.replace(tzinfo=None), END)
        with self.assertRaises(ValueError):
            self.query(timezone="Not/AZone")
        self.assertEqual([], self.provider.calls)

    def test_candidate_overlay_is_separate_from_frozen_registry(self):
        tool = json.loads((ROOT / "tools/registry-v1.1-candidate.json").read_text(encoding="utf-8"))
        skill = json.loads((ROOT / "skills/registry-v1.1-candidate.json").read_text(encoding="utf-8"))
        mapping = json.loads((ROOT / "tools/skill-tool-map-v1.1-candidate.json").read_text(encoding="utf-8"))
        frozen = json.loads((ROOT / "tools/registry.json").read_text(encoding="utf-8"))
        self.assertEqual("mock-only", tool["status"])
        self.assertEqual(["calendar-read"], tool["tools"][0]["capabilities"])
        self.assertEqual(["calendar-read"], skill["skills"][0]["capability_requirements"])
        self.assertEqual(["calendar.read"], mapping["mappings"][0]["tool_candidates"])
        self.assertNotIn("calendar.read", [entry["id"] for entry in frozen["tools"]])


if __name__ == "__main__":
    unittest.main()
