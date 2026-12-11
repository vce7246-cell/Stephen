"""Trusted instruction snapshots and existing model/entry boundaries, synthetic only."""

import hashlib
import importlib
import importlib.util
import json
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

CHAPTERS = ("Agent Identity", "Working Principles", "Communication Style",
            "Goal Handling Principles", "Proactive Behavior", "Uncertainty and User Handoff")
TEXT = "\n".join("## " + name + "\nSynthetic rule " + str(i) + "." for i, name in enumerate(CHAPTERS)) + "\n"


class AssistantLoaderTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("runtime.harness.assistant_instructions"),
                             "trusted ASSISTANT loader is missing")
        return importlib.import_module("runtime.harness.assistant_instructions")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / "ASSISTANT.md"
        self.file.write_bytes(TEXT.encode("utf-8"))

    def load(self):
        return self.module().load_snapshot(str(self.root))

    def invalid(self):
        m = self.module()
        with self.assertRaises(m.AssistantInstructionError):
            m.load_snapshot(str(self.root))

    def test_valid_utf8_hash_and_version(self):
        snapshot = self.load()
        self.assertEqual(TEXT, snapshot.text)
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(), snapshot.sha256)
        self.assertEqual("sha256:" + snapshot.sha256, snapshot.version)
        self.assertEqual("READY", snapshot.status)

    def test_snapshot_is_immutable(self):
        snapshot = self.load()
        with self.assertRaises(FrozenInstanceError):
            snapshot.text = "changed"

    def test_file_changes_do_not_mutate_loaded_snapshot(self):
        snapshot = self.load()
        self.file.write_text(TEXT.replace("Synthetic", "New"), encoding="utf-8")
        self.assertEqual(TEXT, snapshot.text)
        self.assertNotEqual(snapshot.sha256, self.load().sha256)

    def test_missing_file(self):
        self.file.unlink()
        self.invalid()

    def test_invalid_utf8(self):
        self.file.write_bytes(b"\xff\xfe")
        self.invalid()

    def test_utf8_bom_is_rejected(self):
        self.file.write_bytes(b"\xef\xbb\xbf" + TEXT.encode())
        self.invalid()

    def test_missing_chapter(self):
        self.file.write_text(TEXT.replace("## Proactive Behavior", "### Proactive Behavior"), encoding="utf-8")
        self.invalid()

    def test_duplicate_chapter(self):
        self.file.write_text(TEXT + "## Agent Identity\nAgain", encoding="utf-8")
        self.invalid()

    def test_extra_top_level_chapter(self):
        self.file.write_text(TEXT + "# Extra\nRule", encoding="utf-8")
        self.invalid()

    def test_empty_chapter(self):
        self.file.write_text(TEXT.replace("Synthetic rule 0.", ""), encoding="utf-8")
        self.invalid()

    def test_file_size_limit(self):
        self.file.write_bytes(TEXT.encode() + b"x" * 6144)
        self.invalid()

    def test_conservative_injection_budget(self):
        self.file.write_text(TEXT + "x" * 1501, encoding="utf-8")
        self.invalid()

    def test_relative_root_not_implicitly_trusted(self):
        m = self.module()
        with self.assertRaises(m.AssistantInstructionError):
            m.load_snapshot(".")

    def test_root_must_be_directory(self):
        m = self.module()
        with self.assertRaises(m.AssistantInstructionError):
            m.load_snapshot(str(self.file))

    def test_resolved_file_outside_root_is_rejected(self):
        m = self.module()
        original = Path.resolve
        outside = self.root.parent / "outside-ASSISTANT.md"
        def resolve(path, *args, **kwargs):
            return outside if path == self.file else original(path, *args, **kwargs)
        with patch.object(Path, "resolve", resolve):
            self.invalid()

    def test_process_freezes_ready_snapshot_and_root(self):
        m = self.module()
        with patch.object(m, "_snapshot", None):
            first = m.get_process_snapshot({"STEPHEN_ASSISTANT_ROOT": str(self.root)})
            self.file.unlink()
            self.assertIs(first, m.get_process_snapshot({"STEPHEN_ASSISTANT_ROOT": "untrusted"}))
            self.assertEqual("READY", first.status)

    def test_missing_config_is_blocked_and_does_not_reload(self):
        m = self.module()
        with patch.object(m, "_snapshot", None):
            first = m.get_process_snapshot({})
            self.assertEqual("BLOCKED", first.status)
            self.assertIs(first, m.get_process_snapshot({"STEPHEN_ASSISTANT_ROOT": str(self.root)}))
            with self.assertRaises(m.AssistantInstructionError):
                first.require_ready()

    def test_fenced_headings_cannot_supply_required_sections(self):
        self.file.write_bytes(("```markdown\n" + TEXT + "```\n").encode())
        self.invalid()

    def test_changed_file_identity_during_read_is_rejected(self):
        m = self.module()
        original = os.fstat
        count = [0]
        def changed(fd):
            value = original(fd)
            count[0] += 1
            if count[0] == 2:
                from types import SimpleNamespace
                return SimpleNamespace(st_dev=value.st_dev, st_ino=value.st_ino,
                    st_size=value.st_size + 1, st_mtime_ns=value.st_mtime_ns)
            return value
        with patch("os.fstat", changed):
            self.invalid()

    def test_h1_chapters_are_accepted_and_new_process_gets_new_version(self):
        m = self.module()
        first = self.load()
        self.file.write_bytes(TEXT.replace("## ", "# ").encode())
        with patch.object(m, "_snapshot", None):
            after_restart = m.get_process_snapshot({"STEPHEN_ASSISTANT_ROOT": str(self.root)})
        self.assertEqual("READY", after_restart.status)
        self.assertNotEqual(first.sha256, after_restart.sha256)

    def test_invalid_configuration_retains_no_partial_instructions(self):
        m = self.module()
        self.file.write_bytes(TEXT.encode() + b"\xff")
        with patch.object(m, "_snapshot", None):
            snapshot = m.get_process_snapshot({"STEPHEN_ASSISTANT_ROOT": str(self.root)})
        self.assertEqual("BLOCKED", snapshot.status)
        self.assertEqual("", snapshot.text)
        self.assertEqual("UNKNOWN", snapshot.version)

    def test_explicit_settings_key_is_accepted(self):
        self.module()
        from runtime.conversation.model_settings import load_model_settings
        config = self.root / "models.env"
        config.write_text("STEPHEN_ASSISTANT_ROOT=" + str(self.root), encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(str(self.root), load_model_settings(config)["STEPHEN_ASSISTANT_ROOT"])


class AssistantProviderTests(unittest.TestCase):
    setUp = AssistantLoaderTests.setUp
    module = AssistantLoaderTests.module
    load = AssistantLoaderTests.load
    def provider(self, snapshot=None, **kwargs):
        from runtime.harness.llm_client import OpenAICompatibleProvider
        return OpenAICompatibleProvider("https://synthetic.invalid/v1/chat/completions", "mock", "synthetic",
                                        assistant_snapshot=snapshot or self.load(), **kwargs)

    def capture(self, provider, schema, prompt=None):
        from runtime.harness.llm_client import request
        response = BytesIO(json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode())
        with patch.object(request, "urlopen", return_value=response) as send:
            from runtime.harness import llm_client as lc
            names = ((lc.PLAN_SCHEMA, "complete_plan"), (lc.RESPONSE_SCHEMA, "complete_response"),
                     (lc.PROJECT_RESPONSE_SCHEMA, "complete_project_response"),
                     (lc.CONTROL_INTENT_SCHEMA, "complete_control_intent"),
                     (lc.RESEARCH_SCHEMA, "complete_research"),
                     (lc.RESEARCH_SELECTION_SCHEMA, "complete_research_selection"),
                     (lc.RESEARCH_CHUNK_SCHEMA, "complete_research_chunk"),
                     (lc.RESEARCH_OVERVIEW_SCHEMA, "complete_research_overview"),
                     (lc.BRIEFING_SCHEMA, "complete_briefing"))
            method = next(name for candidate, name in names if candidate is schema)
            getattr(lc.LLMClient(provider), method)(prompt or {})
        return json.loads(send.call_args.args[0].data)

    def check_path(self, name):
        from runtime.harness import llm_client as lc
        provider = self.provider()
        schema = getattr(lc, name)
        body = self.capture(provider, schema, {"private_context": "synthetic project data"})
        system = body["messages"][0]["content"]
        self.assertIn(TEXT, system)
        self.assertIn(provider.assistant_snapshot.sha256, system)
        self.assertIn("Task-specific instructions take precedence", system)
        self.assertNotIn("synthetic project data", system)
        self.assertEqual(schema, body["response_format"]["json_schema"]["schema"])
        return system

    def test_planner_injection(self):
        self.assertIn("tool", self.check_path("PLAN_SCHEMA"))

    def test_ordinary_response_injection(self):
        self.assertIn("response", self.check_path("RESPONSE_SCHEMA"))

    def test_project_response_injection(self):
        self.assertIn("source_refs", self.check_path("PROJECT_RESPONSE_SCHEMA"))

    def test_control_intent_injection(self):
        self.assertIn("intent, reference, value and criteria", self.check_path("CONTROL_INTENT_SCHEMA"))

    def test_research_explanation_injection(self):
        self.check_path("RESEARCH_SCHEMA")

    def test_research_selection_injection(self):
        self.check_path("RESEARCH_SELECTION_SCHEMA")

    def test_research_chunk_injection(self):
        self.check_path("RESEARCH_CHUNK_SCHEMA")

    def test_research_overview_injection(self):
        self.check_path("RESEARCH_OVERVIEW_SCHEMA")

    def test_briefing_injection(self):
        self.assertIn("verified", self.check_path("BRIEFING_SCHEMA"))

    def test_deepseek_modes_keep_schema_and_snapshot(self):
        from runtime.harness.llm_client import PLAN_SCHEMA, RESPONSE_SCHEMA, PROJECT_RESPONSE_SCHEMA
        provider = self.provider(json_object_planning=True, json_object_response=True, json_object_project=True)
        for schema in (PLAN_SCHEMA, RESPONSE_SCHEMA, PROJECT_RESPONSE_SCHEMA):
            body = self.capture(provider, schema)
            self.assertEqual({"type": "json_object"}, body["response_format"])
            self.assertIn(TEXT, body["messages"][0]["content"])

    def test_invalid_snapshot_blocks_before_transport_or_budget_reservation(self):
        from runtime.harness.llm_client import LLMClient
        m = self.module()
        with patch.object(m, "_snapshot", None):
            blocked = m.get_process_snapshot({})
        provider = self.provider(blocked)
        control = Mock()
        with patch("runtime.goals.execution.current_execution", return_value=(control, {}, "token", lambda: None)), \
             patch("runtime.harness.llm_client.request.urlopen") as send:
            with self.assertRaises(m.AssistantInstructionError):
                LLMClient(provider).complete_response({})
            send.assert_not_called()
            control.reserve_model.assert_not_called()

    def test_every_client_path_blocks_invalid_snapshot_without_transport(self):
        from runtime.harness.llm_client import LLMClient
        m = self.module()
        with patch.object(m, "_snapshot", None):
            blocked = m.get_process_snapshot({})
        client = LLMClient(self.provider(blocked))
        names = ("plan", "response", "project_response", "control_intent", "research",
                 "research_selection", "research_chunk", "research_overview", "briefing")
        with patch("runtime.harness.llm_client.request.urlopen") as send:
            for name in names:
                with self.subTest(path=name), self.assertRaises(m.AssistantInstructionError):
                    getattr(client, "complete_" + name)({})
            send.assert_not_called()

    def test_provider_keeps_snapshot_after_file_change(self):
        from runtime.harness.llm_client import RESPONSE_SCHEMA
        provider = self.provider()
        first = self.capture(provider, RESPONSE_SCHEMA)
        self.file.write_bytes(TEXT.replace("Synthetic", "Edited").encode())
        self.assertEqual(first["messages"][0], self.capture(provider, RESPONSE_SCHEMA)["messages"][0])

    def test_primary_and_independent_provider_share_one_snapshot(self):
        from runtime.conversation.wecom_dev import model_client, planner_fallback_client
        m = self.module()
        settings = {"STEPHEN_ASSISTANT_ROOT": str(self.root),
                    "STEPHEN_PRIMARY_ENDPOINT": "http://localhost:8317/v1/chat/completions",
                    "STEPHEN_PRIMARY_API_KEY": "synthetic",
                    "STEPHEN_FALLBACK_PROVIDER_ID": "synthetic", "STEPHEN_FALLBACK_MODEL": "test",
                    "STEPHEN_FALLBACK_ENDPOINT": "https://synthetic.invalid/v1/chat/completions",
                    "STEPHEN_FALLBACK_API_KEY": "synthetic", "STEPHEN_FALLBACK_APPROVAL": "personal-context"}
        with patch.object(m, "_snapshot", None):
            primary = model_client("mock", settings=settings)
            self.file.unlink()
            alternate = planner_fallback_client(primary, settings=settings)
            self.assertIs(primary.provider.assistant_snapshot, alternate.provider.assistant_snapshot)
            self.assertEqual("READY", alternate.provider.assistant_snapshot.status)

    def test_instruction_failure_cannot_fall_back_to_uninstructed_response(self):
        from runtime.harness.llm_client import LLMClient
        from runtime.harness.planner import LLMPlanner
        from runtime.harness.service import HarnessContext
        m = self.module()
        with patch.object(m, "_snapshot", None):
            blocked = m.get_process_snapshot({})
        alternate = Mock()
        planner = LLMPlanner(LLMClient(self.provider(blocked)), independent_response_model=alternate,
                             response_fallback_allowed=lambda context: True)
        with self.assertRaises(m.AssistantInstructionError):
            planner.respond(HarnessContext("synthetic question", (), (), ()))
        alternate.complete_response.assert_not_called()


class AssistantContextTests(unittest.TestCase):
    def setUp(self):
        from tests.runtime.test_goal_dual_entry import GoalDualEntryTests
        self.f = GoalDualEntryTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db = self.f.db

    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("runtime.harness.assistant_instructions"),
                             "trusted ASSISTANT loader is missing")
        return importlib.import_module("runtime.harness.assistant_instructions")

    def test_both_entries_query_same_snapshot_without_model_access(self):
        m = self.module()
        with patch.object(m, "_snapshot", None), patch.object(m, "load_model_settings", return_value={}):
            phone = self.f.phone("指令状态")
            cli = self.f.cli("指令状态")
            self.assertIn("BLOCKED", phone.text)
            self.assertEqual(phone.text, cli.text)
            self.assertIn("UNKNOWN", phone.text)

    def test_both_entries_query_ready_version_and_summary(self):
        m = self.module()
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "ASSISTANT.md").write_text(TEXT, encoding="utf-8")
            snapshot = m.load_snapshot(temp)
        with patch.object(m, "_snapshot", snapshot):
            for result in (self.f.cli("指令状态"), self.f.phone("指令状态")):
                self.assertIn(snapshot.sha256, result.text)
                self.assertIn("READY", result.text)
                self.assertIn("Agent Identity", result.text)
                self.assertNotIn("Synthetic rule", result.text)

    def test_a_b_a_project_context_isolation_with_nonempty_private_goals(self):
        self.module()
        from runtime.scope.store import ScopeStore
        from runtime.goals.store import GoalStore
        store = ScopeStore(self.db)
        a, b = store.create(self.f.user, "A"), store.create(self.f.user, "B")
        GoalStore(self.db, a.project_id).create(self.f.user, "A-private")
        GoalStore(self.db, b.project_id).create(self.f.user, "B-private")
        for project, own, other in ((a, "A-private", "B-private"), (b, "B-private", "A-private"), (a, "A-private", "B-private")):
            store.select(self.f.user, project.project_id)
            for result in (self.f.cli("当前项目上下文"), self.f.phone("当前项目上下文")):
                self.assertIn(own, result.text)
                self.assertNotIn(other, result.text)
                self.assertIn(project.project_id, result.text)

    def test_model_project_response_uses_same_instruction_and_only_selected_context(self):
        m = self.module()
        from runtime.harness.llm_client import LLMClient, OpenAICompatibleProvider
        from runtime.scope.store import ScopeStore
        from runtime.scope.responder import ProjectResponder, project_model_identity
        from runtime.goals.store import GoalStore
        with tempfile.TemporaryDirectory() as temp:
            Path(temp, "ASSISTANT.md").write_bytes(TEXT.encode())
            snapshot = m.load_snapshot(temp)
        client = LLMClient(OpenAICompatibleProvider("https://synthetic.invalid/completions", "mock", "key",
                                                    assistant_snapshot=snapshot), model_id="mock")
        store = ScopeStore(self.db)
        a, b = store.create(self.f.user, "A"), store.create(self.f.user, "B")
        goals = {p.project_id: GoalStore(self.db, p.project_id).create(self.f.user, p.name + "-private") for p in (a, b)}
        systems = []
        for project, other in ((a, b), (b, a), (a, b)):
            store.select(self.f.user, project.project_id)
            code = store.preview_model_access(self.f.user, project.project_id, project_model_identity(client))
            self.assertTrue(store.confirm_model_access(self.f.user, project.project_id, project_model_identity(client), code))
            content = json.dumps({"response": "合成答复", "source_refs": [goals[project.project_id].goal_id]})
            response = BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
            with patch("runtime.harness.llm_client.request.urlopen", return_value=response) as send:
                result = ProjectResponder(store, client).answer(self.f.user, project.project_id, "")
            self.assertIn("合成答复", result)
            body = json.loads(send.call_args.args[0].data)
            systems.append(body["messages"][0]["content"])
            payload = body["messages"][1]["content"]
            self.assertIn(project.name + "-private", payload)
            self.assertNotIn(other.name + "-private", payload)
            self.assertNotIn(self.f.user, payload)
        self.assertEqual(systems[0], systems[1])
        self.assertEqual(systems[0], systems[2])

    def test_missing_instructions_preserve_query_and_confirmed_pause(self):
        m = self.module()
        with patch.object(m, "_snapshot", None), patch.object(m, "load_model_settings", return_value={}):
            self.assertIn("BLOCKED", self.f.phone("指令状态").text)
            self.assertIn(self.f.title, self.f.phone("目标详情 " + self.f.gid).text)
            preview = self.f.phone("暂停目标 " + self.f.gid)
            code = self.f.code(preview)
            self.assertIn("已暂停", self.f.phone("确认操作 " + code).text)

    def test_diagnostic_does_not_accept_alternate_root_from_chat(self):
        self.module()
        with tempfile.TemporaryDirectory() as temp:
            untrusted = Path(temp) / "ASSISTANT.md"
            untrusted.write_text(TEXT, encoding="utf-8")
            response = self.f.phone(f"指令状态 {untrusted}")
        self.assertNotIn("READY", response.text)

    def test_unauthenticated_diagnostic_cannot_read_project(self):
        self.module()
        from runtime.conversation.control import control_gateway
        from runtime.conversation.adapter import LocalMockAdapter
        gateway = control_gateway(self.db, (LocalMockAdapter({"phone": self.f.user}, channel="wecom"),))
        with self.assertRaisesRegex(ValueError, "unknown channel sender"):
            gateway.receive("wecom", dict(message_id="bad-sender", sender_ref="unknown",
                conversation_ref="test", text="当前项目上下文", received_at="2026-11-13T00:00:00+00:00"))
