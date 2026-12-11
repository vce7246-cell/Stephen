"""R4-MVP-2: sourced project facts, confirmed maintenance and scoped answers."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from runtime.scope.store import ScopeStore
from runtime.scope.context import ProjectContextBuilder
from runtime.scope.responder import ProjectResponder
from runtime.cli.__main__ import execute, preview_control
from tests.runtime.test_goal_dual_entry import GoalDualEntryTests


class ProjectContextManagementTests(unittest.TestCase):
    def setUp(self):
        self.f = GoalDualEntryTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db, self.user = self.f.db, self.f.user
        self.store = ScopeStore(self.db)
        self.a = self.store.create(self.user, "Project A")
        self.b = self.store.create(self.user, "Project B")
        self.store.select(self.user, self.a.project_id)

    def proposal(self, value="A-only positioning", field="定位", **extra):
        return {"field": field, "value": value, "source": "用户确认", **extra}

    def command(self, **extra):
        return "更新项目上下文：" + json.dumps(self.proposal(**extra), ensure_ascii=False)

    def save(self, **extra):
        return self.store.save_context(self.user, self.a.project_id, self.proposal(**extra))

    def profile(self):
        return self.store.project_profile(self.user, self.a.project_id)

    def view(self, entry="phone"):
        return json.loads(getattr(self.f, entry)("当前项目上下文").text)

    def model(self, ref):
        model = Mock(model_id="synthetic-context-model", provider=None, provider_id="")
        model.complete_project_response.return_value = json.dumps(
            {"response": "synthetic answer", "source_refs": [ref]})
        code = self.store.preview_model_access(self.user, self.a.project_id, model.model_id)
        self.assertTrue(self.store.confirm_model_access(self.user, self.a.project_id, model.model_id, code))
        return model

    def test_missing_fields_are_unknown_and_name_has_source(self):
        profile = self.profile()
        self.assertEqual("available", profile["项目名称"]["status"])
        self.assertEqual("projects", profile["项目名称"]["entries"][0]["source"])
        for field in ("定位", "核心目标", "主要语言", "框架", "数据库", "开发规范", "当前阶段", "主要阻碍"):
            self.assertEqual("UNKNOWN", profile[field]["status"])

    def test_records_have_stable_source_time_and_validity(self):
        ref = self.save()
        item = self.profile()["定位"]["entries"][0]
        self.assertEqual(ref, item["entry_id"])
        self.assertEqual("用户确认", item["source"])
        self.assertEqual("user_confirmed", item["verification"])
        self.assertTrue(datetime.fromisoformat(item["updated_at"]).tzinfo)
        self.assertEqual("UNKNOWN", item["valid_until"])
        self.assertEqual("available", item["validity"])

    def test_arbitrary_source_label_is_not_verified(self):
        self.save(source="file:///not-read/PRD.md")
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])
        self.assertEqual("unverified", self.profile()["定位"]["entries"][0]["verification"])

    def test_explicit_expiry_is_visible(self):
        self.save(valid_until=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        self.assertEqual("expired", self.profile()["定位"]["status"])

    def test_naive_expiry_is_rejected(self):
        with self.assertRaises(ValueError):
            self.save(valid_until="2026-11-10T12:00:00")

    def test_conflicting_values_preserved_and_flagged(self):
        self.save(value="first")
        self.save(value="second")
        field = self.profile()["定位"]
        self.assertEqual("conflict", field["status"])
        self.assertEqual({"first", "second"}, {x["value"] for x in field["entries"]})

    def test_explicit_replacement_retains_history(self):
        old = self.save(value="old")
        self.save(value="new", replace=True)
        self.assertEqual("available", self.profile()["定位"]["status"])
        self.assertEqual("new", self.profile()["定位"]["entries"][0]["value"])
        history = self.store.context_history(self.user, self.a.project_id)
        self.assertEqual("superseded", next(x for x in history if x["entry_id"] == old)["status"])

    def test_update_requires_preview_and_phone_confirmation(self):
        preview = self.f.phone(self.command())
        self.f.code(preview)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("来源", preview.text)
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])
        self.assertEqual("completed", self.f.phone("确认").status)
        self.assertEqual("available", self.profile()["定位"]["status"])

    def test_cancel_does_not_write_context(self):
        self.f.phone(self.command())
        self.f.phone("取消项目上下文更新")
        self.assertEqual("waiting_input", self.f.phone("确认").status)
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])

    def test_cli_explicit_preview_confirm_updates_shared_phone_view(self):
        cmd = self.command()
        mode, scope, state, impact = preview_control(self.db, self.user, cmd)
        self.assertIn("来源", impact)
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])
        result = execute(self.db, self.user, self.f.sender, cmd, "context-update-01", cmd,
                         expected_mode=scope, expected_state=state)[0]
        self.assertEqual("completed", result.status)
        self.assertIn("A-only positioning", self.f.phone("当前项目上下文").text)

    def test_cli_phone_share_complete_profile_and_sources(self):
        self.save()
        self.assertEqual(self.view("cli")["project_profile"], self.view()["project_profile"])

    def test_query_contains_all_records_and_history(self):
        refs = [self.save(value="claim-" + str(i)) for i in range(12)]
        raw = self.f.phone("当前项目上下文").text
        for ref in refs:
            self.assertIn(ref, raw)
        self.assertIn("context_history", json.loads(raw))

    def test_a_b_a_profile_isolation(self):
        self.save()
        self.store.select(self.user, self.b.project_id)
        self.store.save_context(self.user, self.b.project_id, self.proposal(value="B-private"))
        for project, own, other in ((self.a, "A-only", "B-private"), (self.b, "B-private", "A-only"), (self.a, "A-only", "B-private")):
            self.store.select(self.user, project.project_id)
            for entry in (self.f.cli, self.f.phone):
                text = entry("当前项目上下文").text
                self.assertIn(own, text)
                self.assertNotIn(other, text)

    def test_noncurrent_and_foreign_user_cannot_read_or_update(self):
        with self.assertRaises(ValueError):
            self.store.save_context(self.user, self.b.project_id, self.proposal())
        with self.assertRaises(ValueError):
            self.store.project_profile("other-user", self.a.project_id)

    def test_stale_preview_rejected_after_another_update(self):
        self.f.phone(self.command())
        self.save(value="concurrent")
        self.assertEqual("waiting_input", self.f.phone("确认").status)
        self.assertEqual("concurrent", self.profile()["定位"]["entries"][0]["value"])

    def test_switch_away_and_back_expires_pending_confirmation(self):
        self.f.phone(self.command())
        self.store.select(self.user, self.b.project_id)
        self.store.select(self.user, self.a.project_id)
        self.assertEqual("waiting_input", self.f.phone("确认").status)
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])

    def test_cross_session_confirmation_is_rejected(self):
        code = self.f.code(self.f.phone(self.command()))
        self.assertEqual("waiting_input", self.f.phone("确认操作 " + code, room="other").status)
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])

    def test_withdrawal_confirmed_and_retains_history(self):
        ref = self.save()
        self.f.code(self.f.phone("撤回项目上下文 " + ref))
        self.assertEqual("available", self.profile()["定位"]["status"])
        self.f.phone("确认")
        self.assertEqual("UNKNOWN", self.profile()["定位"]["status"])
        self.assertEqual("withdrawn", self.store.context_history(self.user, self.a.project_id)[0]["status"])

    def test_invalid_fields_unknown_keys_and_sensitive_values_rejected(self):
        for proposal in (self.proposal(field="unknown"), self.proposal(grant=True),
                         self.proposal(value="x" * 1001), self.proposal(replace="yes")):
            with self.subTest(proposal=proposal), self.assertRaises(ValueError):
                self.store.save_context(self.user, self.a.project_id, proposal)

    def test_goal_and_task_progress_sources_come_from_owned_records(self):
        from runtime.goals.store import GoalStore
        goal = GoalStore(self.db, self.a.project_id).create(self.user, "actual goal")
        data = self.view()
        row = next(x for x in data["project_progress"] if x["source_ref"] == goal.goal_id)
        self.assertEqual("draft", row["status"])
        self.assertEqual("personal_goals", row["source"])
        self.assertTrue(row["updated_at"])

    def test_model_can_answer_from_profile_without_goals_or_memories(self):
        ref = self.save()
        model = self.model(ref)
        result = ProjectResponder(self.store, model).answer(self.user, self.a.project_id, "")
        self.assertIn("synthetic answer", result)
        model.complete_project_response.assert_called_once()
        payload = model.complete_project_response.call_args.args[0]
        self.assertIn("A-only positioning", json.dumps(payload))

    def test_model_only_receives_current_project_facts(self):
        self.store.select(self.user, self.b.project_id)
        self.store.save_context(self.user, self.b.project_id, self.proposal(value="B-private"))
        self.store.select(self.user, self.a.project_id)
        ref = self.save()
        model = self.model(ref)
        ProjectResponder(self.store, model).answer(self.user, self.a.project_id, "")
        self.assertNotIn("B-private", json.dumps(model.complete_project_response.call_args.args[0]))

    def test_unusable_profile_cannot_be_cited_as_valid_fact(self):
        for extra in ({"valid_until": "2000-01-01T00:00:00Z"}, {"source": "unread-document"}):
            with self.subTest(extra=extra):
                ref = self.save(replace=True, **extra)
                model = self.model(ref)
                with self.assertRaises(ValueError):
                    ProjectResponder(self.store, model).answer(self.user, self.a.project_id, "")

    def test_context_change_during_model_call_is_rejected(self):
        ref = self.save()
        model = self.model(ref)
        def answer(snapshot):
            self.save(value="changed", replace=True)
            return json.dumps({"response": "outdated", "source_refs": [ref]})
        model.complete_project_response.side_effect = answer
        with self.assertRaises(ValueError):
            ProjectResponder(self.store, model).answer(self.user, self.a.project_id, "")

    def test_bounded_model_snapshot_marks_omission(self):
        for i in range(12):
            self.save(value="record " + str(i) + ":" + "x" * 200)
        data = ProjectContextBuilder(self.store, max_chars=4000).build(self.user, self.a.project_id)
        self.assertLessEqual(len(json.dumps(data, ensure_ascii=False)), 4000)
        self.assertTrue(data["truncated"])
        self.assertTrue(data["critical_omission"])

    def test_personal_mode_query_remains_available(self):
        self.store.select(self.user, None)
        self.assertIn("未选择项目", self.f.phone("当前项目上下文").text)

    def test_progress_uses_goal_completion_service_not_raw_status(self):
        from tests.runtime.test_project_scope import historical_goal
        goal = historical_goal(self.db, self.user, "historically accepted", self.a.project_id)
        self.db.execute("INSERT INTO goal_completions "
                        "(goal_id,user_ref,goal_revision,requested_at,confirmed_at) VALUES (?,?,1,?,?)",
                        (goal.goal_id, self.user, "2026-11-12T00:00:00+00:00", "2026-11-12T00:01:00+00:00"))
        row = next(x for x in self.view()["project_progress"] if x["source_ref"] == goal.goal_id)
        self.assertEqual("completed", row["status"])

    def test_existing_basis_query_displays_fact_source_and_status(self):
        self.save()
        result = self.f.phone("查看当前依据").text
        for fragment in ("A-only positioning", "用户确认", "available", "更新"):
            self.assertIn(fragment, result)

    def test_narrow_query_can_select_one_field_without_silent_omission(self):
        self.save(value="project positioning")
        for field in ("主要语言", "框架", "数据库", "关键技术", "开发规范", "技术限制"):
            self.save(field=field, value="x" * 900)
        result = ProjectContextBuilder(self.store).build(self.user, self.a.project_id, "项目定位")
        self.assertIn("定位", result["project_profile"])
        self.assertNotIn("数据库", result["project_profile"])
        self.assertFalse(result["critical_omission"])

    def test_migration_is_idempotent_and_preserves_existing_data(self):
        from runtime.database.connection import init_db, require_schema
        ref = self.save()
        before = [tuple(row) for row in self.db.execute("SELECT * FROM personal_goals ORDER BY goal_id")]
        init_db(self.db)
        init_db(self.db)
        require_schema(self.db)
        self.assertEqual(ref, self.store.context_history(self.user, self.a.project_id)[0]["entry_id"])
        self.assertEqual(before, [tuple(row) for row in self.db.execute("SELECT * FROM personal_goals ORDER BY goal_id")])
        self.assertEqual("ok", self.db.execute("PRAGMA quick_check").fetchone()[0])
        self.assertEqual([], self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_real_provider_transport_keeps_fixed_assistant_and_scoped_profile(self):
        from io import BytesIO
        from unittest.mock import patch
        from runtime.harness.llm_client import LLMClient, OpenAICompatibleProvider
        from runtime.harness.assistant_instructions import get_process_snapshot
        from runtime.scope.responder import project_model_identity
        snapshot = get_process_snapshot()
        self.assertEqual("READY", snapshot.status)
        client = LLMClient(OpenAICompatibleProvider("https://synthetic.invalid/completions", "mock", "key",
                           assistant_snapshot=snapshot), model_id="mock")
        refs = {}
        for project, value in ((self.a, "private-A-stack"), (self.b, "private-B-stack")):
            self.store.select(self.user, project.project_id)
            refs[project.project_id] = self.store.save_context(self.user, project.project_id, self.proposal(value=value))
            identity = project_model_identity(client)
            code = self.store.preview_model_access(self.user, project.project_id, identity)
            self.assertTrue(self.store.confirm_model_access(self.user, project.project_id, identity, code))
        systems = []
        for project, own, other in ((self.a, "private-A-stack", "private-B-stack"),
                                    (self.b, "private-B-stack", "private-A-stack"),
                                    (self.a, "private-A-stack", "private-B-stack")):
            self.store.select(self.user, project.project_id)
            content = json.dumps({"response": "mock scoped answer", "source_refs": [refs[project.project_id]]})
            response = BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
            with patch("runtime.harness.llm_client.request.urlopen", return_value=response) as send:
                ProjectResponder(self.store, client).answer(self.user, project.project_id, "")
            body = json.loads(send.call_args.args[0].data)
            systems.append(body["messages"][0]["content"])
            self.assertIn(own, body["messages"][1]["content"])
            self.assertNotIn(other, body["messages"][1]["content"])
            self.assertNotIn(self.user, body["messages"][1]["content"])
        self.assertEqual(systems[0], systems[1])
        self.assertEqual(systems[0], systems[2])

    def test_profile_change_or_expiry_after_model_request_rejects_old_answer(self):
        from unittest.mock import patch
        ref = self.save(valid_until="2099-01-01T00:00:00+00:00")
        model = self.model(ref)
        real_datetime = datetime
        class ExpiredClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime(2100, 1, 1, tzinfo=timezone.utc)
        clock = patch("runtime.scope.project_context.datetime", ExpiredClock)
        self.addCleanup(clock.stop)
        def answer(snapshot):
            clock.start()
            return json.dumps({"response": "stale", "source_refs": [ref]})
        model.complete_project_response.side_effect = answer
        with self.assertRaises(ValueError):
            ProjectResponder(self.store, model).answer(self.user, self.a.project_id, "")
