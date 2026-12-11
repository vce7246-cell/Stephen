"""Natural Goal/Task reads share the CLI and WeCom control gateway."""

import json
import re
import unittest
from pathlib import PureWindowsPath

from runtime.cli.__main__ import execute, preview_control
from runtime.cli.state import control_revision
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.control import control_gateway
from runtime.database.connection import connect, init_db
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.memory.store import MemoryStore
from types import SimpleNamespace


PPT_PROJECT = f"PPT ({PureWindowsPath('X:', '/slides')})"


class IntentModel:
    model_id = "intent-test"
    provider_id = "local-proxy"
    provider = SimpleNamespace(endpoint="http://127.0.0.1:8317/v1/chat/completions",
                               api_key="test", model="intent-test")

    def __init__(self):
        self.calls = []
        self.intent = "task_detail"
        self.reference = None
        self.on_call = None
        self.value = ""
        self.criteria = ""

    def complete_control_intent(self, data):
        self.calls.append(data)
        if self.on_call:
            self.on_call()
        ref = self.reference
        if ref is None:
            ref = next((item["id"] for item in data["candidates"]
                        if item["type"] == ("task" if self.intent == "task_detail" else "goal")), "")
        return json.dumps({"intent": self.intent, "reference": ref,
                           "value": self.value, "criteria": self.criteria})


class NaturalControlTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        init_db(self.db)
        self.user, self.sender = "stephen", "device"
        self.scopes = ScopeStore(self.db)
        self.project = self.scopes.create(self.user, "Stephen")
        self.scopes.select(self.user, self.project.project_id)
        goals = GoalStore(self.db, self.project.project_id)
        self.goal = goals.create(self.user, "发布验收")
        for field, value in (("success_criteria", "人工审查"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, self.goal.goal_id[:8], field, value)
        goals.confirm(self.user, self.goal.goal_id[:8])
        self.task = GoalTaskStore(self.db, goals).create(
            self.user, self.goal.goal_id[:8], "专用 Agent 产物核验", "登记有效证据")
        self.model = IntentModel()
        code = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(self.model), code)

    def tearDown(self):
        self.db.close()

    def test_explanation_uses_project_answer_with_source_instead_of_goal_detail(self):
        self.model.intent, self.model.reference = "goal_detail", self.goal.goal_id[:8]
        snapshots = []
        def answer(snapshot):
            snapshots.append(snapshot)
            return json.dumps({"response": "人工核对用于确认实际交付与完成标准一致。",
                               "source_refs": [self.goal.goal_id]})
        self.model.complete_project_response = answer
        reply, _ = execute(self.db, self.user, self.sender,
                           "发布验收为何需要人工核对来源？", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("人工核对用于确认", reply.text)
        self.assertIn(self.goal.goal_id[:8], reply.text)
        self.assertEqual(1, len(snapshots))
        self.assertEqual(self.goal.goal_id, snapshots[0]["goals"][0]["goal_id"])
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        mobile = wecom.receive("wecom", {
            "message_id": "explain-project-wecom", "sender_ref": self.sender,
            "conversation_ref": "explain-project", "text": "发布验收为何需要人工核对来源？",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", mobile.status)
        self.assertIn("人工核对用于确认", mobile.text)
        self.assertEqual(2, len(snapshots))
        self.scopes.disable_model_access(self.user, self.project.project_id)
        denied, _ = execute(self.db, self.user, self.sender,
                            "发布验收为何需要人工核对来源？", None, None,
                            response_model=self.model)
        self.assertEqual("waiting_input", denied.status)
        self.assertEqual(2, len(snapshots))

    def test_task_id_explanation_uses_current_project_source(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        preview = router.preview(self.user, self.project.project_id,
                                 self.task.task_id[:8], "Codex")
        self.assertIsNotNone(preview)
        self.assertIsNotNone(router.confirm(self.user, self.project.project_id, preview[1]))
        handoff_id = preview[0]
        self.model.intent, self.model.reference = "task_detail", self.task.task_id[:8]
        snapshots = []
        def answer(snapshot):
            snapshots.append(snapshot)
            return json.dumps({"response": "交接已建立，但尚无用户核验的交付证据。",
                               "source_refs": [self.task.task_id, handoff_id]})
        self.model.complete_project_response = answer
        reply, _ = execute(self.db, self.user, self.sender,
                           f"任务 {self.task.task_id[:8]} 为什么还没有结束？", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("尚无用户核验", reply.text)
        self.assertIn(handoff_id[:8], reply.text)
        self.assertEqual(handoff_id,
                         snapshots[0]["goals"][0]["tasks"][0]["handoff"]["handoff_id"])
        self.assertEqual(self.task.task_id,
                         snapshots[0]["goals"][0]["tasks"][0]["task_id"])
        self.model.complete_project_response = lambda snapshot: json.dumps({
            "response": "伪造来源", "source_refs": ["f" * 32]})
        rejected, _ = execute(self.db, self.user, self.sender,
                              f"任务 {self.task.task_id[:8]} 为什么还没有结束？",
                              None, None, response_model=self.model)
        self.assertEqual("waiting_input", rejected.status)

    def test_colloquial_pause_reaches_project_intent_without_fixed_keywords(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        preview = wecom.receive("wecom", {
            "message_id": "colloquial-pause", "sender_ref": self.sender,
            "conversation_ref": "colloquial-pause", "text": "先停一下发布验收",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", preview.status)
        self.assertIn(f"暂停目标 {self.goal.goal_id[:8]}", preview.text)
        self.assertEqual("confirmed", GoalStore(
            self.db, self.project.project_id).get(self.user, self.goal.goal_id[:8]).status)
        routes = self.db.execute("SELECT purpose,status FROM project_model_routes "
                                 "WHERE user_ref=? AND project_id=?",
                                 (self.user, self.project.project_id)).fetchall()
        self.assertEqual([("intent", "completed")], [tuple(row) for row in routes])
        self.assertIn("意图识别", wecom.receive("wecom", {
            "message_id": "intent-route-read", "sender_ref": self.sender,
            "conversation_ref": "colloquial-pause", "text": "最近模型路由",
            "received_at": "2026-10-28T00:01:00+00:00"}).text)

    def test_wecom_pause_without_goal_label_previews_then_cli_reads_same_goal(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(mid, text):
            return wecom.receive("wecom", {
                "message_id": mid, "sender_ref": self.sender,
                "conversation_ref": "natural-pause", "text": text,
                "received_at": "2026-10-28T00:00:00+00:00"})
        preview = send("pause-without-label", "我想先暂停发布验收，稍后再继续")
        self.assertEqual("waiting_input", preview.status)
        self.assertIn(f"暂停目标 {self.goal.goal_id[:8]}", preview.text)
        self.assertEqual("confirmed", GoalStore(
            self.db, self.project.project_id).get(self.user, self.goal.goal_id[:8]).status)
        confirmed = send("pause-without-label-confirm", "确认")
        self.assertEqual("completed", confirmed.status)
        detail, _ = execute(self.db, self.user, self.sender,
                            f"目标详情 {self.goal.goal_id[:8]}", None, None)
        self.assertIn("已暂停", detail.text)

    def test_natural_project_model_revoke_previews_then_blocks_new_calls(self):
        self.model.intent, self.model.reference = "project_model_revoke", ""
        phrase = "把当前项目的模型问答授权撤掉"
        cli, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                         response_model=self.model)
        self.assertEqual("waiting_input", cli.status)
        self.assertIn("拟停用项目问答授权", cli.text)
        self.assertTrue(self.scopes.model_access_active(
            self.user, self.project.project_id, project_model_identity(self.model)))
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, key):
            return wecom.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                "conversation_ref": "model-revoke", "text": text,
                "received_at": "2026-10-30T00:00:00+00:00"})
        preview = send(phrase, "model-revoke-preview")
        self.assertIn("拟停用项目问答授权", preview.text)
        self.assertTrue(self.scopes.model_access_active(
            self.user, self.project.project_id, project_model_identity(self.model)))
        confirmed = send("确认", "model-revoke-confirm")
        self.assertIn("已停用当前项目问答授权", confirmed.text)
        self.assertFalse(self.scopes.model_access_active(
            self.user, self.project.project_id, project_model_identity(self.model)))
        calls = len(self.model.calls)
        denied = send(phrase, "model-revoke-repeat")
        self.assertNotIn("拟停用项目问答授权", denied.text)
        self.assertEqual(calls, len(self.model.calls))

    def test_project_intent_fallback_requires_its_own_grant_and_still_previews(self):
        from runtime.model_errors import LLMClientError
        alternate = IntentModel()
        alternate.provider_id, alternate.model_id = "independent-provider", "independent-intent"
        alternate.provider = SimpleNamespace(endpoint="https://other.example/chat/completions",
                                             api_key="synthetic", model=alternate.model_id)
        alternate.intent, alternate.reference = "goal_pause", self.goal.goal_id[:8]
        def unavailable():
            raise LLMClientError("unavailable")
        self.model.on_call = unavailable
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),),
            response_model=self.model, planner_fallback=alternate)
        def send(key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                "conversation_ref": "intent-fallback", "text": "先把发布验收目标暂停一下",
                "received_at": "2026-10-29T00:00:00+00:00"})
        denied = send("intent-fallback-denied")
        self.assertIn("提供方不可用", denied.text)
        self.assertEqual([], alternate.calls)
        code = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), "alternate")
        self.assertTrue(self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), code, "alternate"))
        preview = send("intent-fallback-approved")
        self.assertIn("已按项目备用授权回落至 independent-provider/independent-intent", preview.text)
        self.assertIn(f"暂停目标 {self.goal.goal_id[:8]}", preview.text)
        self.assertEqual("confirmed", GoalStore(
            self.db, self.project.project_id).get(self.user, self.goal.goal_id[:8]).status)
        self.assertEqual(1, len(alternate.calls))
        routes = self.db.execute(
            "SELECT provider_id,status,reason_code,purpose FROM project_model_routes "
            "WHERE project_id=? ORDER BY rowid DESC LIMIT 2", (self.project.project_id,)).fetchall()
        self.assertEqual([("independent-provider", "completed", None, "intent"),
                          ("local-proxy", "failed", "provider_unavailable", "intent")],
                         [tuple(row) for row in routes])
        from runtime.model_errors import LLMInputError
        self.model.on_call = lambda: (_ for _ in ()).throw(LLMInputError("local budget"))
        limited = send("intent-fallback-input-limit")
        self.assertIn("输入超过模型限制", limited.text)
        self.assertEqual(1, len(alternate.calls))
        self.assertEqual(("intent", "input_limit"), tuple(self.db.execute(
            "SELECT purpose,reason_code FROM project_model_routes "
            "WHERE project_id=? ORDER BY rowid DESC LIMIT 1",
            (self.project.project_id,)).fetchone()))

    def test_http_429_intent_fallback_requires_project_grant(self):
        from urllib.error import HTTPError
        from runtime.harness.llm_client import LLMClient
        from runtime.model_errors import LLMClientError

        class RateLimitedProvider:
            endpoint = "http://127.0.0.1:8317/v1/chat/completions"
            model = "rate-limited-intent"
            api_key = "synthetic"
            calls = 0

            def complete(self, prompt, schema, *, timeout, max_output_tokens):
                self.calls += 1
                raise HTTPError(self.endpoint, 429, "Too Many Requests", None, None)

        # The transport's actual HTTP failure is normalized by the LLM client.
        upstream = RateLimitedProvider()
        with self.assertRaises(LLMClientError) as caught:
            LLMClient(upstream, model_id=upstream.model, provider_id="local-proxy").complete_control_intent({})
        self.assertEqual(429, caught.exception.__cause__.code)
        self.assertEqual(1, upstream.calls)

        provider = RateLimitedProvider()
        primary = LLMClient(provider, model_id=provider.model, provider_id="local-proxy")
        alternate_provider = RateLimitedProvider()
        alternate_provider.endpoint = "https://other.example/chat/completions"
        alternate_provider.model = "independent-intent"
        alternate = LLMClient(alternate_provider, model_id=alternate_provider.model,
                              provider_id="independent-provider")
        code = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(primary))
        self.assertTrue(self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(primary), code))
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),),
            response_model=primary, planner_fallback=alternate)

        def send(message_id):
            return gateway.receive("wecom", {
                "message_id": message_id, "sender_ref": self.sender,
                "conversation_ref": "rate-limit-intent", "text": "先把发布验收目标暂停一下",
                "received_at": "2026-10-29T00:00:00+00:00"})

        denied = send("429-intent-denied")
        self.assertIn("提供方不可用", denied.text)
        self.assertEqual(0, provider.calls)
        self.assertEqual(0, alternate_provider.calls)
        code = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), "alternate")
        self.assertTrue(self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), code, "alternate"))
        # Neither project grant binds a real budget to either client.
        denied = send("429-intent-approved")
        self.assertIn("提供方不可用", denied.text)
        self.assertEqual(0, provider.calls)
        self.assertEqual(0, alternate_provider.calls)
        self.assertEqual("confirmed", GoalStore(
            self.db, self.project.project_id).get(self.user, self.goal.goal_id[:8]).status)
        self.assertEqual([("local-proxy", "failed", "provider_unavailable", "intent"),
                          ("independent-provider", "failed", "provider_unavailable", "intent")],
                         [tuple(row) for row in self.db.execute(
                             "SELECT provider_id,status,reason_code,purpose FROM project_model_routes "
                             "WHERE project_id=? ORDER BY rowid DESC LIMIT 2",
                             (self.project.project_id,))][::-1])

    def test_project_model_grant_status_paraphrases_are_local_read_only(self):
        alternate = IntentModel()
        alternate.provider_id, alternate.model_id = "independent-provider", "independent-intent"
        alternate.provider = SimpleNamespace(endpoint="https://other.example/chat/completions",
                                             api_key="synthetic", model=alternate.model_id)
        code = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), "alternate")
        self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(alternate), code, "alternate")
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),),
            response_model=self.model, planner_fallback=alternate)
        for i, text in enumerate(("这个项目可用哪些问答模型？", "当前项目的备用提供方授权是什么状态？")):
            reply = gateway.receive("wecom", {"message_id": f"model-status-{i}",
                "sender_ref": self.sender, "conversation_ref": "model-status", "text": text,
                "received_at": "2026-10-29T00:00:00+00:00"})
            self.assertIn("local-proxy/intent-test", reply.text)
            self.assertIn("independent-provider/independent-intent", reply.text)
            self.assertEqual("completed", reply.status)
        self.assertEqual([], self.model.calls)
        self.assertEqual([], alternate.calls)
        cli, _ = execute(self.db, self.user, self.sender,
                         "这个项目可用哪些问答模型？", None, None)
        self.assertIn(project_model_identity(self.model), cli.text)
        self.assertIn("此入口未加载对应模型配置", cli.text)
        disabled = gateway.receive("wecom", {"message_id": "model-status-disable",
            "sender_ref": self.sender, "conversation_ref": "model-status",
            "text": "停用项目问答", "received_at": "2026-10-29T00:00:00+00:00"})
        self.assertIn("已停用", disabled.text)
        self.assertEqual(2, self.db.execute(
            "SELECT count(*) FROM project_model_access WHERE project_id=? AND status='disabled'",
            (self.project.project_id,)).fetchone()[0])
        self.scopes.select(self.user, None)
        personal = gateway.receive("wecom", {"message_id": "model-status-personal",
            "sender_ref": self.sender, "conversation_ref": "model-status",
            "text": "这个项目可用哪些问答模型？", "received_at": "2026-10-29T00:00:00+00:00"})
        self.assertIn("请先进入项目", personal.text)
        self.assertNotIn("independent-intent", personal.text)

    def test_wecom_project_model_route_read_is_scoped_without_model_call(self):
        self.db.execute("INSERT INTO project_model_routes "
                        "(route_id,user_ref,project_id,provider_id,model_id,status,reason_code,at_utc,purpose) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        ("r" * 32, self.user, self.project.project_id, "local-proxy",
                         "intent-test", "failed", "provider_unavailable",
                         "2026-10-29T00:00:00+00:00", "answer"))
        self.scopes.disable_model_access(self.user, self.project.project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),))
        def send(mid):
            return gateway.receive("wecom", {
                "message_id": mid, "sender_ref": self.sender,
                "conversation_ref": "route-read", "text": "最近这个项目用了哪个模型？",
                "received_at": "2026-10-29T00:00:00+00:00"})
        reply = send("route-a")
        self.assertEqual("completed", reply.status)
        self.assertIn("local-proxy/intent-test", reply.text)
        self.assertIn("提供方不可用", reply.text)
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        self.assertNotIn("intent-test", send("route-b").text)
        self.scopes.select(self.user, None)
        personal = send("route-c")
        self.assertEqual("waiting_input", personal.status)
        self.assertIn("请先进入项目", personal.text)
        self.assertNotIn("intent-test", personal.text)
        self.assertEqual([], self.model.calls)

    def test_mode_question_is_local_without_project_model_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        for text in ("我现在在哪个项目？", "我在哪个项目？",
                     "当前是什么模式？", "请告诉我现在是什么模式？", "目前的项目是哪个？"):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None)
            self.assertEqual("completed", reply.status)
            self.assertIn("Stephen", reply.text)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        reply = gateway.receive("wecom", {"message_id": "mode-local",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "我在哪个项目？",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", reply.status)
        self.assertIn("Stephen", reply.text)
        self.assertEqual([], self.model.calls)
        self.scopes.select(self.user, None)
        personal, _ = execute(self.db, self.user, self.sender,
                              "我现在是什么模式？", None, None, response_model=self.model)
        self.assertEqual("completed", personal.status)
        self.assertIn("个人", personal.text)
        self.assertEqual([], self.model.calls)

    def test_polite_project_switch_paraphrases_preview_without_model(self):
        other = self.scopes.create(self.user, "PPT")
        self.scopes.disable_model_access(self.user, self.project.project_id)
        preview, _ = execute(self.db, self.user, self.sender,
                             "请帮我切到 PPT 项目", None, None)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn(other.project_id[:8], preview.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        for phrase in ("请切换至 PPT 项目", "帮我切至 PPT", "切换成 PPT 项目"):
            alias, _ = execute(self.db, self.user, self.sender, phrase, None, None)
            self.assertEqual("waiting_input", alias.status, phrase)
            self.assertIn(other.project_id[:8], alias.text, phrase)
            self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)

        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),))
        mobile = gateway.receive("wecom", {"message_id": "polite-switch",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "帮我切到 PPT", "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", mobile.status)
        self.assertIn(other.project_id[:8], mobile.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        mobile_alias = gateway.receive("wecom", {"message_id": "switch-verb-alias",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "请切换至 PPT 项目", "received_at": "2026-10-28T00:00:30+00:00"})
        self.assertEqual("waiting_input", mobile_alias.status)
        self.assertIn(other.project_id[:8], mobile_alias.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        confirmed = gateway.receive("wecom", {"message_id": "polite-confirm",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "确认", "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertEqual("completed", confirmed.status)
        self.assertEqual(other.project_id, self.scopes.current(self.user).project_id)
        exit_preview = gateway.receive("wecom", {"message_id": "polite-exit",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "请帮我回到个人模式", "received_at": "2026-10-28T00:02:00+00:00"})
        self.assertEqual("waiting_input", exit_preview.status)
        self.assertIn("拟切换至个人模式", exit_preview.text)
        self.assertEqual(other.project_id, self.scopes.current(self.user).project_id)
        exited = gateway.receive("wecom", {"message_id": "polite-exit-confirm",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "确认", "received_at": "2026-10-28T00:03:00+00:00"})
        self.assertEqual("completed", exited.status)
        self.assertIsNone(self.scopes.current(self.user))
        id_preview = gateway.receive("wecom", {"message_id": "polite-id",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": f"请帮我进入项目 {other.project_id[:8]}",
            "received_at": "2026-10-28T00:04:00+00:00"})
        self.assertEqual("waiting_input", id_preview.status)
        self.assertIn("拟切换至项目 PPT", id_preview.text)
        self.assertIsNone(self.scopes.current(self.user))

    def test_natural_project_visit_and_return_keep_confirmation_boundary(self):
        ppt = self.scopes.create(self.user, PPT_PROJECT)
        self.scopes.disable_model_access(self.user, self.project.project_id)
        for i, text in enumerate(("我想去 PPT 项目看看", "先转到 PPT 项目")):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None)
            self.assertEqual("waiting_input", reply.status, text)
            self.assertIn(ppt.project_id[:8], reply.text, text)
            self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        for text in ("回复我 PPT 项目进展", "去年 PPT 项目怎么样"):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None)
            self.assertNotIn("拟切换", reply.text, text)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),))
        def send(text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                "conversation_ref": "visit-project", "text": text,
                "received_at": "2026-10-29T00:00:00+00:00"})
        preview = send("我想去 PPT 项目看看", "visit-preview")
        self.assertEqual("waiting_input", preview.status)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        self.assertEqual("completed", send("确认", "visit-confirm").status)
        self.assertEqual(ppt.project_id, self.scopes.current(self.user).project_id)
        back = send("回 Stephen 项目继续", "return-preview")
        self.assertEqual("waiting_input", back.status)
        self.assertIn(self.project.project_id[:8], back.text)
        self.assertEqual(ppt.project_id, self.scopes.current(self.user).project_id)
        self.assertEqual("completed", send("确认", "return-confirm").status)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)

    def test_switch_uses_unique_project_label_without_path_suffix(self):
        ppt = self.scopes.create(self.user, PPT_PROJECT)
        self.scopes.disable_model_access(self.user, self.project.project_id)
        preview, _ = execute(self.db, self.user, self.sender,
                             "请帮我切到 PPT 项目", None, None)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("拟切换", preview.text)
        self.assertIn(ppt.project_id[:8], preview.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)

        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),))
        mobile = gateway.receive("wecom", {"message_id": "path-label-preview",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "切换至 PPT 项目",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", mobile.status)
        self.assertIn(ppt.project_id[:8], mobile.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        confirmed = gateway.receive("wecom", {"message_id": "path-label-confirm",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "确认", "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertEqual("completed", confirmed.status)
        self.assertEqual(ppt.project_id, self.scopes.current(self.user).project_id)
        current, _ = execute(self.db, self.user, self.sender, "切到 PPT 项目", None, None)
        self.assertEqual("completed", current.status)
        self.assertIn("当前已在项目", current.text)
        second_name = f"PPT ({PureWindowsPath('Y:', '/slides')})"
        second = self.scopes.create(self.user, second_name)
        ambiguous, _ = execute(self.db, self.user, self.sender,
                               "切到 PPT 项目", None, None)
        self.assertEqual("waiting_input", ambiguous.status)
        self.assertIn("项目指向尚未确认", ambiguous.text)
        self.assertEqual(ppt.project_id, self.scopes.current(self.user).project_id)
        exact, _ = execute(self.db, self.user, self.sender,
                           f"切到 {second_name} 项目", None, None)
        self.assertEqual("waiting_input", exact.status)
        self.assertIn(second.project_id[:8], exact.text)
        self.assertNotIn("项目指向尚未确认", exact.text)
        self.assertEqual(ppt.project_id, self.scopes.current(self.user).project_id)

    def test_selecting_current_project_acknowledges_mode_without_model(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        for phrase in ("切到 Stephen 项目", "请切换至 Stephen 项目"):
            reply, _ = execute(self.db, self.user, self.sender, phrase, None, None)
            self.assertEqual("completed", reply.status, phrase)
            self.assertIn("Stephen", reply.text, phrase)
            self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),))
        mobile = gateway.receive("wecom", {"message_id": "already-here",
            "sender_ref": self.sender, "conversation_ref": "mode",
            "text": "帮我切到 Stephen 项目",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", mobile.status)
        self.assertIn(self.project.project_id[:8], mobile.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
        task_request, _ = execute(self.db, self.user, self.sender,
                                  "在 Stephen 项目继续整理任务", None, None)
        self.assertNotIn("当前已在项目", task_request.text)
        self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)

    def test_personal_switch_variants_preview_without_model(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        for phrase in ("切到个人模式", "请切换至个人模式", "帮我切换成个人模式"):
            preview, _ = execute(self.db, self.user, self.sender, phrase, None, None)
            self.assertEqual("waiting_input", preview.status, phrase)
            self.assertIn("拟切换至个人模式", preview.text, phrase)
            self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)

    def test_current_scope_task_overview_without_task_id(self):
        self.model.intent, self.model.reference = "scope_task_list", ""
        for text in ("这个项目有哪些任务？", "列一下当前项目的任务进展"):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn(self.task.task_id[:8], reply.text)
            self.assertIn(self.goal.title, reply.text)
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        elsewhere, _ = execute(self.db, self.user, self.sender,
                               "列出当前任务", None, None)
        self.assertEqual("completed", elsewhere.status)
        self.assertNotIn(self.task.task_id[:8], elsewhere.text)

    def test_current_scope_task_list_paraphrases_without_model_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        for index, text in enumerate(("这个项目有哪些任务？", "列一下当前项目的任务进展",
                                      "我现在有哪些待办？")):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn(self.task.task_id[:8], reply.text, text)
            mobile = gateway.receive("wecom", {"message_id": f"task-list-{index}",
                "sender_ref": self.sender, "conversation_ref": "task-list",
                "text": text, "received_at": "2026-10-30T00:00:00+00:00"})
            self.assertEqual("completed", mobile.status, text)
            self.assertIn(self.task.task_id[:8], mobile.text, text)
        self.assertEqual([], self.model.calls)
        other = self.scopes.create(self.user, "PPT")
        elsewhere, _ = execute(self.db, self.user, self.sender,
                               "PPT 项目有哪些任务？", None, None,
                               response_model=self.model)
        self.assertNotIn(self.task.task_id[:8], elsewhere.text)
        ambiguous, _ = execute(self.db, self.user, self.sender,
                               "别的项目有哪些任务？", None, None,
                               response_model=self.model)
        self.assertNotIn(self.task.task_id[:8], ambiguous.text)
        self.scopes.select(self.user, other.project_id)
        isolated, _ = execute(self.db, self.user, self.sender,
                              "这个项目有哪些任务？", None, None,
                              response_model=self.model)
        self.assertNotIn(self.task.task_id[:8], isolated.text)

    def test_current_project_progress_paraphrases_without_model_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        for index, text in enumerate(("这个项目现在进展如何？", "项目整体状态和下一步是什么？")):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn(self.task.task_id[:8], reply.text, text)
            self.assertIn("下一步", reply.text, text)
            mobile = gateway.receive("wecom", {"message_id": f"progress-local-{index}",
                "sender_ref": self.sender, "conversation_ref": "progress-local",
                "text": text, "received_at": "2026-10-30T00:00:00+00:00"})
            self.assertEqual("completed", mobile.status, text)
            self.assertIn(self.task.task_id[:8], mobile.text, text)
        self.assertEqual([], self.model.calls)

    def test_project_progress_reports_current_goals_tasks_and_next_step(self):
        self.model.intent, self.model.reference = "project_progress", ""
        for text in ("这个项目现在进展如何？", "项目整体状态和下一步是什么？"):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn(self.goal.title, reply.text)
            self.assertIn(self.task.task_id[:8], reply.text)
            self.assertIn("下一步", reply.text)
            self.assertIn("下一步责任：用户", reply.text)
            self.assertNotIn("当前模式：", reply.text)
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        elsewhere, _ = execute(self.db, self.user, self.sender, "项目进展", None, None)
        self.assertEqual("completed", elsewhere.status)
        self.assertIn("没有 Goal 或 Task", elsewhere.text)
        self.assertNotIn(self.task.task_id[:8], elsewhere.text)

    def test_project_progress_prioritizes_handoff_needing_verification(self):
        from runtime.router.service import AgentRouter
        task = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id)).create(
            self.user, self.goal.goal_id[:8], "交付待核验", "检查代码测试和证据")
        router = AgentRouter(self.db)
        handoff, code, *_ = router.preview(
            self.user, self.project.project_id, task.task_id[:8], "Codex")
        self.assertIsNotNone(router.confirm(self.user, self.project.project_id, code))
        self.assertTrue(router.record_return(
            self.user, self.project.project_id, handoff[:8], "等待核对交付"))
        self.model.intent, self.model.reference = "project_progress", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个项目目前还差什么？", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn(f"下一步：先查看 Task {task.task_id[:8]} 的交接结果；有可访问交付再独立核验，没有则需取得新交付", reply.text)
        self.assertIn("下一步责任：用户", reply.text)
        self.assertNotIn(f"下一步：由用户核对 Task {self.task.task_id[:8]}", reply.text)

    def test_project_progress_evidence_count_tracks_invalidation(self):
        store = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        store.start(self.user, self.task.task_id[:8])
        item = store.add_user_evidence(self.user, self.task.task_id[:8], "用户检查过产物")
        active, _ = execute(self.db, self.user, self.sender, "项目进展", None, None)
        self.assertIn("有效用户证据 1 项", active.text)
        self.assertTrue(store.invalidate_evidence(self.user, item.evidence_id[:8], "产物已撤回"))
        invalid, _ = execute(self.db, self.user, self.sender, "项目进展", None, None)
        self.assertIn("有效用户证据 0 项", invalid.text)

    def test_explicit_task_id_paraphrase_reads_locally_without_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        text = f"任务 {self.task.task_id[:8]} 现在的状态怎么样？"
        reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("登记有效证据", reply.text)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        received = gateway.receive("wecom", {"message_id": "explicit-id-local",
            "sender_ref": self.sender, "conversation_ref": "task-read",
            "text": f"看看任务 {self.task.task_id[:8]} 的证据",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", received.status)
        self.assertIn("登记有效证据", received.text)
        self.assertEqual([], self.model.calls)
        goal_reply, _ = execute(self.db, self.user, self.sender,
                                f"目标 {self.goal.goal_id[:8]} 进度如何？", None, None,
                                response_model=self.model)
        self.assertEqual("completed", goal_reply.status)
        self.assertIn("发布验收", goal_reply.text)
        mixed, _ = execute(self.db, self.user, self.sender,
                           f"目标 {self.goal.goal_id[:8]} 与任务 {self.task.task_id[:8]} 状态如何？",
                           None, None, response_model=self.model)
        self.assertNotIn("登记有效证据", mixed.text)
        self.scopes.select(self.user, None)
        denied, _ = execute(self.db, self.user, self.sender, text, None, None,
                            response_model=self.model)
        self.assertNotIn("登记有效证据", denied.text)

    def test_explicit_id_read_confirmation_and_progress_paraphrases_without_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        for index, text in enumerate((
                f"帮我确认一下任务 {self.task.task_id[:8]} 的状态",
                f"任务 {self.task.task_id[:8]} 有什么进展？",
                f"核对下任务 {self.task.task_id[:8]} 的情况")):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn("登记有效证据", reply.text, text)
            mobile = gateway.receive("wecom", {"message_id": f"paraphrase-{index}",
                "sender_ref": self.sender, "conversation_ref": "task-read",
                "text": text, "received_at": "2026-10-28T00:00:00+00:00"})
            self.assertEqual("completed", mobile.status, text)
            self.assertIn("登记有效证据", mobile.text, text)
        self.assertEqual([], self.model.calls)

    def test_explicit_task_deliverable_paraphrases_read_without_model_grant(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        for index, text in enumerate((
                f"任务 {self.task.task_id[:8]} 有可访问的交付吗？",
                f"看看任务 {self.task.task_id[:8]} 的产物在哪里",
                f"任务 {self.task.task_id[:8]} 交付物核验了吗？")):
            reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                               response_model=self.model)
            self.assertEqual("completed", reply.status, text)
            self.assertIn("登记有效证据", reply.text, text)
            mobile = gateway.receive("wecom", {"message_id": f"deliverable-read-{index}",
                "sender_ref": self.sender, "conversation_ref": "task-read",
                "text": text, "received_at": "2026-10-30T00:00:00+00:00"})
            self.assertEqual("completed", mobile.status, text)
            self.assertIn("登记有效证据", mobile.text, text)
        self.assertEqual([], self.model.calls)
        for text in (f"登记任务 {self.task.task_id[:8]} 的交付物",
                     f"提交任务 {self.task.task_id[:8]} 的产物"):
            result, _ = execute(self.db, self.user, self.sender, text, None, None,
                                response_model=self.model)
            self.assertEqual("waiting_input", result.status)
            self.assertNotIn("登记有效证据", result.text)
        self.scopes.select(self.user, None)
        isolated, _ = execute(self.db, self.user, self.sender,
                              f"任务 {self.task.task_id[:8]} 有交付吗？", None, None,
                              response_model=self.model)
        self.assertNotIn("登记有效证据", isolated.text)

    def test_explicit_id_mutation_is_not_a_read(self):
        self.scopes.disable_model_access(self.user, self.project.project_id)
        reply, _ = execute(self.db, self.user, self.sender,
                           f"把任务 {self.task.task_id[:8]} 状态改为完成", None, None,
                           response_model=self.model)
        self.assertNotIn("登记有效证据", reply.text)
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)
        with self.assertRaisesRegex(ValueError, "write requires"):
            execute(self.db, self.user, self.sender,
                    f"复查目标 {self.goal.goal_id[:8]}：状态：进展正常；总结：测试；下一步：人工核对",
                    None, None, response_model=self.model)

    def test_cli_paraphrase_reads_task_without_executing_mutation(self):
        text = "看看那个专用 Agent 的任务现在怎样，完成标准是什么？"
        reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn(self.task.task_id[:8], reply.text)
        self.assertIn("登记有效证据", reply.text)
        self.assertEqual(text, self.model.calls[0]["request"])
        self.model.intent, self.model.reference = "mutation", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "帮我把这个任务完成", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)

    def test_large_project_natural_task_evidence_read_uses_only_named_candidate(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        for index in range(40):
            tasks.create(self.user, self.goal.goal_id[:8],
                         f"其他验收项 {index}", "逐项检查")
        self.model.intent, self.model.reference = "task_detail", self.task.task_id[:8]
        text = f"这个 Task {self.task.task_id[:8]} 的证据和下一步是什么？"
        reply, _ = execute(self.db, self.user, self.sender, text, None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("完成标准", reply.text)
        self.assertIn(self.task.task_id[:8], reply.text)
        self.assertEqual([{"id": self.task.task_id[:8], "type": "task",
                           "title": self.task.title}], self.model.calls[-1]["candidates"])
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        mobile = gateway.receive("wecom", {"message_id": "large-project-read",
            "sender_ref": self.sender, "conversation_ref": "test", "text": text,
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", mobile.status)
        self.assertIn(self.task.task_id[:8], mobile.text)
        reply, _ = execute(self.db, self.user, self.sender,
                           "专用 Agent 产物核验的证据和下一步是什么？", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertEqual([self.task.task_id[:8]],
                         [item["id"] for item in self.model.calls[-1]["candidates"]])
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个任务的证据和下一步是什么？", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual([], self.model.calls[-1]["candidates"])

    def test_wecom_paraphrase_and_cross_project_reference(self):
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def receive(text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                                             "conversation_ref": "test", "text": text,
                                             "received_at": "2026-10-27T00:00:00+00:00"})
        self.assertIn(self.task.task_id[:8], receive(
            f"{self.task.task_id[:8]} 的进度和完成标准是什么", "one").text)
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        self.assertNotIn(self.task.task_id[:8], receive(
            f"{self.task.task_id[:8]} 的进度和完成标准是什么", "two").text)
        self.assertEqual(1, len(self.model.calls))

    def test_revoked_project_grant_during_model_call_blocks_read(self):
        self.model.on_call = lambda: self.scopes.disable_model_access(
            self.user, self.project.project_id)
        reply, _ = execute(self.db, self.user, self.sender,
                           "那个任务的进度？", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("登记有效证据", reply.text)

    def test_natural_blocked_task_previews_reason_before_state_change(self):
        self.model.intent, self.model.reference = "task_block", self.task.task_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        reason = "产物核验任务因为缺少测试结果受阻，请记录原因"
        preview = gateway.receive("wecom", {"message_id": "block-preview",
            "sender_ref": self.sender, "conversation_ref": "test", "text": reason,
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", preview.status)
        self.assertIn(reason, preview.text)
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        self.assertEqual("planned", tasks.get(self.user, self.task.task_id[:8]).status)
        confirmed = gateway.receive("wecom", {"message_id": "block-confirm",
            "sender_ref": self.sender, "conversation_ref": "test", "text": "确认",
            "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertEqual("completed", confirmed.status)
        task = tasks.get(self.user, self.task.task_id[:8])
        self.assertEqual("blocked", task.status)
        self.assertEqual(reason, task.block_reason)

    def test_natural_blocked_task_cli_confirmation_and_stale_state(self):
        self.model.intent, self.model.reference = "task_block", self.task.task_id[:8]
        request = "任务因为依赖未完成卡住了，记录受阻"
        preview, _ = execute(self.db, self.user, self.sender, request,
                             None, None, response_model=self.model)
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("阻塞目标任务", target)
        GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id)).start(
            self.user, self.task.task_id[:8])
        rejected, _ = execute(self.db, self.user, self.sender, command,
                              "block-stale-01", command, expected_mode=scope,
                              expected_state=control_revision(self.db, self.user))
        self.assertEqual("waiting_input", rejected.status)
        self.assertEqual("in_progress", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)

    def test_natural_task_evidence_requires_confirmation_and_stays_user_claim(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        tasks.start(self.user, self.task.task_id[:8])
        self.model.intent, self.model.reference = "task_evidence", self.task.task_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        preview = gateway.receive("wecom", {"message_id": "evidence-preview",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": "我已核对专用 Agent 产物核验任务的测试结果，请记作证据",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("用户陈述", preview.text)
        self.assertEqual((), tasks.evidence(self.user, self.task.task_id[:8]))
        confirmed = gateway.receive("wecom", {"message_id": "evidence-confirm",
            "sender_ref": self.sender, "conversation_ref": "test", "text": "确认",
            "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertEqual("completed", confirmed.status)
        self.assertIn("不代表系统已独立核验", confirmed.text)
        evidence = tasks.evidence(self.user, self.task.task_id[:8])
        self.assertEqual(1, len(evidence))
        self.assertEqual("user_confirmation", evidence[0].evidence_type)
        self.assertEqual("in_progress", tasks.get(self.user, self.task.task_id[:8]).status)

    def test_natural_task_evidence_preview_rejects_planned_or_cross_project_task(self):
        self.model.intent, self.model.reference = "task_evidence", self.task.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "我确认测试通过，请记在这个任务的证据里", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("确认操作", reply.text)
        self.assertEqual((), GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).evidence(
                self.user, self.task.task_id[:8]))
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        grant = self.scopes.preview_model_access(
            self.user, other.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, other.project_id, project_model_identity(self.model), grant)
        reply, _ = execute(self.db, self.user, self.sender,
                           "给先前任务记一条测试通过的证据", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("确认操作", reply.text)

    def test_natural_evidence_rechecks_grant_and_task_before_write(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        tasks.start(self.user, self.task.task_id[:8])
        self.model.intent, self.model.reference = "task_evidence", self.task.task_id[:8]
        self.model.on_call = lambda: self.scopes.disable_model_access(
            self.user, self.project.project_id)
        denied, _ = execute(self.db, self.user, self.sender,
                            "我确认发布验收测试通过，请记为证据", None, None,
                            response_model=self.model)
        self.assertEqual("waiting_input", denied.status)
        self.assertNotIn("确认操作", denied.text)
        self.assertEqual((), tasks.evidence(self.user, self.task.task_id[:8]))
        grant = self.scopes.preview_model_access(
            self.user, self.project.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, self.project.project_id, project_model_identity(self.model), grant)
        self.model.on_call = None
        preview, _ = execute(self.db, self.user, self.sender,
                             "我确认发布验收测试通过，请记为证据", None, None,
                             response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        tasks.cancel(self.user, self.task.task_id[:8])
        command = f"确认操作 {code}"
        rejected, _ = execute(self.db, self.user, self.sender, command,
                              "evidence-stale-01", command,
                              expected_mode=self.project.project_id,
                              expected_state=control_revision(self.db, self.user))
        self.assertEqual("waiting_input", rejected.status)
        self.assertEqual((), tasks.evidence(self.user, self.task.task_id[:8]))

    def test_cli_natural_evidence_preview_then_versioned_confirmation(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        tasks.start(self.user, self.task.task_id[:8])
        self.model.intent, self.model.reference = "task_evidence", self.task.task_id[:8]
        preview, _ = execute(self.db, self.user, self.sender,
                             "已人工确认测试通过，帮我记到这个任务的证据",
                             None, None, response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        command = f"确认操作 {code}"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("记录任务证据", target)
        with self.assertRaisesRegex(ValueError, "write requires"):
            execute(self.db, self.user, self.sender, command, None, None)
        reply, _ = execute(self.db, self.user, self.sender, command,
                           "evidence-confirm-01", command,
                           expected_mode=scope, expected_state=state)
        self.assertEqual("completed", reply.status)
        self.assertEqual(1, len(tasks.evidence(self.user, self.task.task_id[:8])))

    def test_natural_goal_edit_previews_impact_and_requires_confirmation(self):
        self.model.intent, self.model.reference = "goal_set_deadline", self.goal.goal_id[:8]
        self.model.value = "2026年12月前"
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        preview = gateway.receive("wecom", {"message_id": "goal-edit-preview",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": "把发布验收目标的期限改到2026年12月前",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("重新确认 Goal", preview.text)
        goals = GoalStore(self.db, self.project.project_id)
        before = goals.get(self.user, self.goal.goal_id[:8])
        self.assertEqual("无期限", before.deadline_note)
        confirmed = gateway.receive("wecom", {"message_id": "goal-edit-confirm",
            "sender_ref": self.sender, "conversation_ref": "test", "text": "确认",
            "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertEqual("completed", confirmed.status)
        changed = goals.get(self.user, self.goal.goal_id[:8])
        self.assertEqual("2026年12月前", changed.deadline_note)
        self.assertEqual("draft", changed.status)
        self.assertEqual(before.revision + 1, changed.revision)

    def test_natural_task_creation_previews_criteria_without_execution(self):
        self.model.intent, self.model.reference = "task_create", self.goal.goal_id[:8]
        self.model.value, self.model.criteria = "核对交付产物", "代码审查和测试通过"
        request = "给发布验收目标加个任务：核对交付产物，完成标准是代码审查和测试通过"
        preview, _ = execute(self.db, self.user, self.sender, request,
                             None, None, response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("核对交付产物", preview.text)
        self.assertIn("代码审查和测试通过", preview.text)
        self.assertIn("新 Task 默认必要", preview.text)
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        self.assertEqual(1, len(tasks.list_for_goal(self.user, self.goal.goal_id[:8])))
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("只创建待办 Task", target)
        created, _ = execute(self.db, self.user, self.sender, command,
                             "task-create-01", command,
                             expected_mode=scope, expected_state=state)
        self.assertEqual("completed", created.status)
        listed = tasks.list_for_goal(self.user, self.goal.goal_id[:8])
        self.assertEqual(2, len(listed))
        self.assertEqual("核对交付产物", listed[-1].title)
        self.assertEqual("代码审查和测试通过", listed[-1].success_criteria)
        self.assertEqual("planned", listed[-1].status)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])

    def test_natural_goal_edit_and_task_creation_reject_invented_values(self):
        self.model.intent, self.model.reference = "goal_set_criteria", self.goal.goal_id[:8]
        self.model.value = "模型编造的标准"
        reply, _ = execute(self.db, self.user, self.sender,
                           "调整发布验收的完成标准", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("确认操作", reply.text)
        self.model.intent = "task_create"
        self.model.value, self.model.criteria = "核对交付产物", "模型编造的标准"
        reply, _ = execute(self.db, self.user, self.sender,
                           "给发布验收目标加个核对交付产物的任务", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("确认操作", reply.text)
        self.assertEqual(1, len(GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).list_for_goal(
                self.user, self.goal.goal_id[:8])))

    def test_personal_goal_natural_field_change_uses_same_confirmation(self):
        self.scopes.select(self.user, None)
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "阅读计划")
        self.model.intent, self.model.reference = "goal_set_rhythm", goal.goal_id[:8]
        self.model.value, self.model.criteria = "手动复查", ""
        code = PersonalPrimaryAccess(self.db).preview(self.user, route_key(self.model))
        PersonalPrimaryAccess(self.db).confirm(self.user, route_key(self.model), code)
        preview, _ = execute(self.db, self.user, self.sender,
                             "阅读计划目标的复查节奏设为手动复查", None, None,
                             response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        self.assertIsNone(goals.get(self.user, goal.goal_id[:8]).review_rhythm)
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertEqual("personal", scope)
        self.assertIn("新 Goal 修订", target)
        result, _ = execute(self.db, self.user, self.sender, command,
                            "goal-rhythm-01", command,
                            expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", result.status)
        self.assertEqual("手动复查", goals.get(self.user, goal.goal_id[:8]).review_rhythm)

    def test_natural_goal_confirmation_previews_then_confirms(self):
        goals = GoalStore(self.db, self.project.project_id)
        goal = goals.create(self.user, "发布总结")
        for field, value in (("success_criteria", "已人工核对"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        self.model.intent, self.model.reference = "goal_confirm", goal.goal_id[:8]
        preview, _ = execute(self.db, self.user, self.sender,
                             "把发布总结目标确认下来", None, None,
                             response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("不自动授权复查或通知", preview.text)
        self.assertEqual("draft", goals.get(self.user, goal.goal_id[:8]).status)
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn("确认目标", target)
        result, _ = execute(self.db, self.user, self.sender, command,
                             "goal-confirm-01", command,
                             expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", result.status)
        self.assertEqual("confirmed", goals.get(self.user, goal.goal_id[:8]).status)

    def test_wecom_natural_goal_confirmation_uses_same_preview(self):
        goals = GoalStore(self.db, self.project.project_id)
        goal = goals.create(self.user, "发布总结")
        for field, value in (("success_criteria", "已人工核对"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        self.model.intent, self.model.reference = "goal_confirm", goal.goal_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                       "conversation_ref": "goal-confirm", "text": text,
                       "received_at": "2026-10-28T00:00:00+00:00"})
        preview = send("发布总结的目标可以确认了", "preview")
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("确认操作", preview.text)
        self.assertEqual("draft", goals.get(self.user, goal.goal_id[:8]).status)
        result = send("确认", "confirm")
        self.assertEqual("completed", result.status)
        self.assertEqual("confirmed", goals.get(self.user, goal.goal_id[:8]).status)

    def test_natural_goal_confirmation_requires_fields_and_scope(self):
        self.scopes.select(self.user, None)
        goal = GoalStore(self.db).create(self.user, "阅读计划")
        self.model.intent, self.model.reference = "goal_confirm", goal.goal_id[:8]
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        denied, _ = execute(self.db, self.user, self.sender,
                            "把阅读计划定为正式目标", None, None,
                            response_model=self.model)
        self.assertEqual("waiting_input", denied.status)
        self.assertNotIn("确认操作", denied.text)
        self.assertIn("完成标准、期限、复查节奏", denied.text)
        self.assertEqual("draft", GoalStore(self.db).get(self.user, goal.goal_id[:8]).status)
        self.scopes.select(self.user, self.project.project_id)
        denied, _ = execute(self.db, self.user, self.sender,
                            "把阅读计划定为正式目标", None, None,
                            response_model=self.model)
        self.assertEqual("waiting_input", denied.status)
        self.assertNotIn("确认操作", denied.text)

    def test_natural_task_create_cannot_cross_project(self):
        self.model.intent, self.model.reference = "task_create", self.goal.goal_id[:8]
        self.model.value, self.model.criteria = "核对交付产物", "测试通过"
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        grant = self.scopes.preview_model_access(
            self.user, other.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, other.project_id, project_model_identity(self.model), grant)
        reply, _ = execute(self.db, self.user, self.sender,
                           "给发布验收加任务核对交付产物，以测试通过为标准",
                           None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("确认操作", reply.text)
        self.assertEqual((), GoalTaskStore(
            self.db, GoalStore(self.db, other.project_id)).list_for_goal(
                self.user, self.goal.goal_id[:8]) or ())

    def test_natural_task_dependency_previews_direction_and_confirms(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        prior = tasks.create(self.user, self.goal.goal_id[:8], "测试验收", "测试记录通过")
        self.model.intent, self.model.reference = "task_dependency_add", self.task.task_id[:8]
        self.model.value = prior.task_id[:8]
        preview, _ = execute(self.db, self.user, self.sender,
                             "先完成测试验收，再开始专用 Agent 产物核验", None, None,
                             response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("添加前置任务：测试验收", preview.text)
        self.assertEqual((), tasks.dependencies(self.user, self.task.task_id[:8]))
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn("前置任务：测试验收", target)
        result, _ = execute(self.db, self.user, self.sender, command,
                             "dependency-add-01", command,
                             expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", result.status)
        self.assertEqual((prior.task_id,), tuple(item.task_id for item in
                         tasks.dependencies(self.user, self.task.task_id[:8])))
        self.model.intent = "task_dependency_remove"
        preview, _ = execute(self.db, self.user, self.sender,
                             "专用 Agent 产物核验不再依赖测试验收", None, None,
                             response_model=self.model)
        self.assertIn("移除前置任务：测试验收", preview.text)
        command = f"确认操作 {re.search(r'确认操作 ([0-9a-f]{8})', preview.text)[1]}"
        _, scope, revision, _ = preview_control(self.db, self.user, command)
        result, _ = execute(self.db, self.user, self.sender, command,
                             "dependency-remove-01", command,
                             expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", result.status)
        self.assertEqual((), tasks.dependencies(self.user, self.task.task_id[:8]))

    def test_natural_dependency_rejects_unmentioned_or_other_goal_task(self):
        goals = GoalStore(self.db, self.project.project_id)
        tasks = GoalTaskStore(self.db, goals)
        prior = tasks.create(self.user, self.goal.goal_id[:8], "测试验收", "测试通过")
        self.model.intent, self.model.reference = "task_dependency_add", self.task.task_id[:8]
        self.model.value = prior.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "让专用 Agent 产物核验先等一等", None, None,
                           response_model=self.model)
        self.assertNotIn("确认操作", reply.text)
        other_goal = goals.create(self.user, "另一目标")
        for field, value in (("success_criteria", "有结果"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, other_goal.goal_id[:8], field, value)
        goals.confirm(self.user, other_goal.goal_id[:8])
        foreign = tasks.create(self.user, other_goal.goal_id[:8], "外部核查", "有记录")
        self.model.value = foreign.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "先完成外部核查，再做专用 Agent 产物核验", None, None,
                           response_model=self.model)
        self.assertNotIn("确认操作", reply.text)
        self.assertEqual((), tasks.dependencies(self.user, self.task.task_id[:8]))

    def test_large_project_dependency_sends_only_two_named_tasks(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        prior = tasks.create(self.user, self.goal.goal_id[:8], "测试验收", "测试通过")
        for index in range(40):
            tasks.create(self.user, self.goal.goal_id[:8], f"其他工作 {index}", "结果可查")
        self.model.intent, self.model.reference = "task_dependency_add", self.task.task_id[:8]
        self.model.value = prior.task_id[:8]
        preview, _ = execute(self.db, self.user, self.sender,
                             "先完成测试验收，再做专用 Agent 产物核验", None, None,
                             response_model=self.model)
        self.assertIn("添加前置任务：测试验收", preview.text)
        self.assertEqual({self.task.task_id[:8], prior.task_id[:8]},
                         {item["id"] for item in self.model.calls[-1]["candidates"]})

    def test_wecom_natural_dependency_confirmation(self):
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        prior = tasks.create(self.user, self.goal.goal_id[:8], "测试验收", "测试通过")
        self.model.intent, self.model.reference = "task_dependency_add", self.task.task_id[:8]
        self.model.value = prior.task_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                       "conversation_ref": "dependency", "text": text,
                       "received_at": "2026-10-28T00:00:00+00:00"})
        preview = send("测试验收完成后才能开始专用 Agent 产物核验", "preview")
        self.assertIn("添加前置任务：测试验收", preview.text)
        self.assertEqual((), tasks.dependencies(self.user, self.task.task_id[:8]))
        result = send("确认", "confirm")
        self.assertEqual("completed", result.status)
        self.assertEqual((prior.task_id,), tuple(item.task_id for item in
                         tasks.dependencies(self.user, self.task.task_id[:8])))

    def test_natural_coding_agent_request_returns_router_advice_only(self):
        self.model.intent, self.model.reference = "route_advice", self.task.task_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        reply = gateway.receive("wecom", {"message_id": "coding-advice-1",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": "让编码工具处理这个已确认的改动",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", reply.status)
        self.assertIn("Codex", reply.text)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])

    def test_natural_explicit_executor_previews_only_and_requires_confirmation(self):
        self.model.intent, self.model.reference = "handoff_preview_codex", self.task.task_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        reply = gateway.receive("wecom", {"message_id": "coding-preview-1",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": "请把这个已确认的任务交给 Codex 做",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("waiting_input", reply.status)
        self.assertIn("确认任务委派", reply.text)
        self.assertEqual("pending", self.db.execute(
            "SELECT status FROM agent_handoffs").fetchone()[0])
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM codex_executions").fetchone()[0])
        code = re.search(r"确认任务委派 ([0-9a-f]{8})", reply.text)[1]
        confirmed = gateway.receive("wecom", {"message_id": "coding-preview-2",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": f"确认任务委派 {code}",
            "received_at": "2026-10-28T00:01:00+00:00"})
        self.assertIn("交接", confirmed.text)
        self.assertEqual("ready", self.db.execute(
            "SELECT status FROM agent_handoffs").fetchone()[0])
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM codex_executions").fetchone()[0])

    def test_natural_artifact_registration_previews_without_claiming_delivery(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(
            self.user, self.project.project_id, self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        self.assertTrue(router.record_return(
            self.user, self.project.project_id, handoff_id[:8], "待核对交付"))
        self.model.intent, self.model.reference = "artifact_register", handoff_id[:8]
        self.model.value = "deliverables/summary.md"
        phrase = f"把交接 {handoff_id[:8]} 的 deliverables/summary.md 登记为产物"
        cli, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                         response_model=self.model)
        self.assertEqual("waiting_input", cli.status)
        self.assertIn("拟登记工作树相对文件：deliverables/summary.md", cli.text)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM agent_artifacts").fetchone()[0])
        self.model.value = "invented.md"
        invented, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                              response_model=self.model)
        self.assertNotIn("拟登记", invented.text)
        self.model.value = "deliverables/summary.md"
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, key):
            return wecom.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                "conversation_ref": "artifact-natural", "text": text,
                "received_at": "2026-10-30T00:00:00+00:00"})
        preview = send(phrase, "artifact-natural-preview")
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("文件作者、代码和测试另行核验", preview.text)
        result = send("确认", "artifact-natural-confirm")
        self.assertIn("产物未登记", result.text)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM agent_artifacts").fetchone()[0])
        other_task = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id)).create(
            self.user, self.goal.goal_id[:8], "核验其他任务", "确认独立交付")
        second, code, *_ = router.preview(
            self.user, self.project.project_id, other_task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        ambiguous, _ = execute(self.db, self.user, self.sender,
            "把 deliverables/summary.md 登记为这次交接的产物", None, None,
            response_model=self.model)
        self.assertNotIn("拟登记", ambiguous.text)
        self.assertNotEqual(second[:8], handoff_id[:8])

    def test_natural_handoff_rejection_previews_then_confirms_in_wecom(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(self.user, self.project.project_id,
                                               self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        self.assertTrue(router.record_return(
            self.user, self.project.project_id, handoff_id[:8], "没有可登记产物"))
        self.model.intent, self.model.reference = "handoff_reject", handoff_id[:8]
        self.model.value = "没有代码改动"
        phrase = f"这次交接 {handoff_id[:8]} 没有代码改动，请驳回并记录原因"
        cli, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                         response_model=self.model)
        self.assertEqual("waiting_input", cli.status)
        self.assertIn("拟驳回，原因：没有代码改动", cli.text)
        self.assertEqual("needs_verification", router.detail(
            self.user, self.project.project_id, handoff_id[:8])["status"])
        self.model.value = "没有交付文件，我不接受这次结果"
        alternate, _ = execute(self.db, self.user, self.sender,
            f"{handoff_id[:8]} 没有交付文件，我不接受这次结果，退回吧", None, None,
            response_model=self.model)
        self.assertIn("拟驳回，原因：没有交付文件", alternate.text)
        self.model.value = "没有代码改动"
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, key):
            return wecom.receive("wecom", {"message_id": key, "sender_ref": self.sender,
                "conversation_ref": "reject", "text": text,
                "received_at": "2026-10-29T00:00:00+00:00"})
        preview = send(f"不接受 {handoff_id[:8]}，没有代码改动，退回这次交付",
                       "reject-preview")
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("拟驳回", preview.text)
        self.assertEqual("needs_verification", router.detail(
            self.user, self.project.project_id, handoff_id[:8])["status"])
        result = send("确认", "reject-confirm")
        self.assertEqual("completed", result.status)
        self.assertIn("已驳回", result.text)
        self.assertEqual("rejected", router.detail(
            self.user, self.project.project_id, handoff_id[:8])["status"])
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)
        repeat = send("确认", "reject-repeat")
        self.assertNotIn("已驳回", repeat.text)
        other = self.scopes.create(self.user, "Other")
        self.scopes.select(self.user, other.project_id)
        isolated, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                              response_model=self.model)
        self.assertNotIn("拟驳回", isolated.text)

    def test_receipt_integrity_paraphrases_use_read_only_check_in_both_entrances(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(self.user, self.project.project_id,
                                               self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        self.model.intent, self.model.reference = "handoff_receipt", handoff_id[:8]
        cli, _ = execute(self.db, self.user, self.sender,
                         f"帮我核对交接 {handoff_id[:8]} 的 Codex 回执是否完整", None, None,
                         response_model=self.model)
        self.assertEqual("waiting_input", cli.status)
        self.assertIn("没有可核验的 Codex 执行回执", cli.text)
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        mobile = wecom.receive("wecom", {
            "message_id": "receipt-natural-wecom", "sender_ref": self.sender,
            "conversation_ref": "receipt", "text": f"查一下 {handoff_id[:8]} 的回执 SHA 是否匹配",
            "received_at": "2026-10-29T00:00:00+00:00"})
        self.assertEqual("waiting_input", mobile.status)
        self.assertIn("没有可核验的 Codex 执行回执", mobile.text)
        self.assertEqual("ready", router.detail(
            self.user, self.project.project_id, handoff_id[:8])["status"])
        other = self.scopes.create(self.user, "Other")
        self.scopes.select(self.user, other.project_id)
        isolated, _ = execute(self.db, self.user, self.sender,
                              f"核对 {handoff_id[:8]} 的回执", None, None,
                              response_model=self.model)
        self.assertNotIn("没有可核验的 Codex 执行回执", isolated.text)
        self.assertNotIn(handoff_id[:8], isolated.text)

    def test_receipt_integrity_natural_question_reaches_intent_model(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(self.user, self.project.project_id,
                                               self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        self.model.intent, self.model.reference = "handoff_receipt", handoff_id[:8]
        phrase = "这次交接的回执有没有损坏？"
        cli, _ = execute(self.db, self.user, self.sender, phrase, None, None,
                         response_model=self.model)
        self.assertIn("没有可核验的 Codex 执行回执", cli.text)
        self.assertEqual("waiting_input", cli.status)
        self.assertEqual(1, len(self.model.calls))
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        mobile = wecom.receive("wecom", {
            "message_id": "receipt-damage-question", "sender_ref": self.sender,
            "conversation_ref": "receipt-damage", "text": phrase,
            "received_at": "2026-10-29T00:00:00+00:00"})
        self.assertIn("没有可核验的 Codex 执行回执", mobile.text)
        self.assertEqual(2, len(self.model.calls))
        self.assertEqual("ready", router.detail(
            self.user, self.project.project_id, handoff_id[:8])["status"])

    def test_explicit_old_handoff_id_limits_natural_candidates(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(self.user, self.project.project_id,
                                               self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        router.cancel(self.user, self.project.project_id, handoff_id[:8])
        for index in range(41):
            self.db.execute(
                "INSERT INTO agent_handoffs "
                "SELECT ?,user_ref,project_id,goal_id,goal_revision,task_id,task_updated_at,"
                "task_status,executor,'cancelled',approval_code,goal_title,goal_criteria,goal_deadline,"
                "task_title,task_criteria,return_summary,?,updated_at,return_evidence_rowid,"
                "verification_evidence_id,verification_note FROM agent_handoffs WHERE handoff_id=?",
                (f"{index + 1:032x}", f"2026-11-01T00:{index:02d}:00+00:00", handoff_id))
        self.model.intent, self.model.reference = "handoff_receipt", handoff_id[:8]
        text = f"核对旧交接 {handoff_id[:8]} 的回执有没有损坏？"
        cli, _ = execute(self.db, self.user, self.sender, text, None, None,
                         response_model=self.model)
        self.assertIn("没有可核验的 Codex 执行回执", cli.text)
        self.assertEqual([handoff_id[:8]], [item["id"] for item in
                         self.model.calls[-1]["candidates"] if item["type"] == "handoff"])
        wecom = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        mobile = wecom.receive("wecom", {
            "message_id": "old-handoff-nature", "sender_ref": self.sender,
            "conversation_ref": "old-handoff", "text": text,
            "received_at": "2026-10-29T00:00:00+00:00"})
        self.assertIn("没有可核验的 Codex 执行回执", mobile.text)
        self.assertEqual([handoff_id[:8]], [item["id"] for item in
                         self.model.calls[-1]["candidates"] if item["type"] == "handoff"])
        other = self.scopes.create(self.user, "Other")
        self.scopes.select(self.user, other.project_id)
        code = self.scopes.preview_model_access(
            self.user, other.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, other.project_id, project_model_identity(self.model), code)
        isolated, _ = execute(self.db, self.user, self.sender, text, None, None,
                              response_model=self.model)
        self.assertNotIn(handoff_id[:8], isolated.text)
        self.assertFalse(any(item["type"] == "handoff" for item in
                             self.model.calls[-1]["candidates"]))

    def test_wecom_codex_execution_request_explains_local_boundary(self):
        from runtime.router.service import AgentRouter
        router = AgentRouter(self.db)
        handoff_id, code, *_ = router.preview(self.user, self.project.project_id,
                                               self.task.task_id[:8], "Codex")
        router.confirm(self.user, self.project.project_id, code)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        def send(text, message_id):
            return gateway.receive("wecom", {"message_id": message_id,
                "sender_ref": self.sender, "conversation_ref": "execute",
                "text": text, "received_at": "2026-10-28T00:00:00+00:00"})
        self.model.intent, self.model.reference = "handoff_detail", handoff_id[:8]
        delivery = send(f"这份交付 {handoff_id[:8]} 的结果如何？", "delivery-status")
        self.assertEqual("completed", delivery.status)
        self.assertIn(f"交接 {handoff_id[:8]}", delivery.text)
        self.assertIn("ready", delivery.text)
        for i, phrase in enumerate((f"确认执行 Codex 交接 {handoff_id[:8]}",
                                    "请启动这次 Codex 交接",
                                    "请帮我执行 Codex 交接",
                                    "让 Codex 开始这次交接")):
            reply = send(phrase, f"execute-{i}")
            self.assertEqual("waiting_input", reply.status)
            self.assertIn(handoff_id[:8], reply.text)
            self.assertIn("本机 CLI", reply.text)
            self.assertIn("本次未启动", reply.text)
        self.model.intent, self.model.reference = "mutation", ""
        paraphrase = send("帮我让 Codex 开始这个交接", "execute-paraphrase")
        self.assertIn("本机 CLI", paraphrase.text)
        self.assertIn("本次未启动", paraphrase.text)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])
        self.db.execute("UPDATE agent_handoffs SET status='needs_verification' WHERE handoff_id=?",
                        (handoff_id,))
        self.db.execute("INSERT INTO codex_executions VALUES (?,?,?,?,?,?,'returned',0,?,?,?,?)",
                        ("x" * 32, handoff_id, self.user, self.project.project_id,
                         "fixture/worktree", "codex-run-once", "fixture/receipt.txt", "a" * 64,
                         "2026-10-28T00:00:00+00:00", "2026-10-28T00:01:00+00:00"))
        repeated = send(f"确认执行 Codex 交接 {handoff_id[:8]}", "execute-again")
        self.assertIn("已有一次 Codex 执行", repeated.text)
        self.assertIn("待核验", repeated.text)
        self.assertIn("不会重复启动", repeated.text)
        cli, _ = execute(self.db, self.user, self.sender,
                         f"确认执行 Codex 交接 {handoff_id[:8]}", None, None)
        self.assertIn("已有一次 Codex 执行", cli.text)
        self.assertIn("不会重复启动", cli.text)
        implicit = send("再执行一下这次 Codex 交接", "execute-again-implicit")
        self.assertIn(handoff_id[:8], implicit.text)
        self.assertIn("不会重复启动", implicit.text)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        elsewhere = send(f"确认执行 Codex 交接 {handoff_id[:8]}", "execute-other")
        self.assertNotIn(handoff_id[:8], elsewhere.text)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])

    def test_cli_natural_claude_preview_and_lowercase_codex_routing(self):
        self.model.intent, self.model.reference = "handoff_preview_claude", self.task.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "ask Claude Code to handle the accepted task", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertIn("ClaudeCode", reply.text)
        self.assertEqual("pending", self.db.execute(
            "SELECT status FROM agent_handoffs").fetchone()[0])
        self.model.intent = "handoff_preview_codex"
        reply, _ = execute(self.db, self.user, self.sender,
                           "ask codex to handle the accepted task", None, None,
                           response_model=self.model)
        self.assertIn("确认任务委派", reply.text)
        self.assertEqual(1, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs WHERE status='pending'").fetchone()[0])

    def test_executor_preview_rejects_unspoken_executor_and_wrong_project(self):
        self.model.intent, self.model.reference = "handoff_preview_codex", self.task.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "找个工具处理这个改动", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])
        reply, _ = execute(self.db, self.user, self.sender,
                           "请让 Codex 或 Claude Code 处理这个任务", None, None,
                           response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])
        other = self.scopes.create(self.user, "PPT")
        self.scopes.select(self.user, other.project_id)
        grant = self.scopes.preview_model_access(
            self.user, other.project_id, project_model_identity(self.model))
        self.scopes.confirm_model_access(
            self.user, other.project_id, project_model_identity(self.model), grant)
        reply, _ = execute(self.db, self.user, self.sender,
                           "请让 Codex 处理此前的任务", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])

    def test_wecom_natural_project_memory_withdrawal_needs_no_model_data(self):
        record = self.scopes.save_memory(
            self.user, self.project.project_id, "Decision", "发布条件", "人工复核")
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user}, channel="wecom"),), response_model=self.model)
        reply = gateway.receive("wecom", {"message_id": "memory-withdraw-1",
            "sender_ref": self.sender, "conversation_ref": "test",
            "text": "忘掉项目里关于发布条件的决策",
            "received_at": "2026-10-28T00:00:00+00:00"})
        self.assertEqual("completed", reply.status)
        self.assertEqual((), self.scopes.memories(self.user, self.project.project_id))
        self.assertEqual([], self.model.calls)

    def test_mode_and_route_advice_paraphrases_remain_read_only(self):
        self.model.intent, self.model.reference = "mode_status", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "我现在在哪个项目？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("Stephen", reply.text)
        self.model.intent, self.model.reference = "route_advice", self.task.task_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个专用 Agent 任务该由谁来做？", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("Codex", reply.text)
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)

    def test_natural_project_switch_without_model_and_return_to_personal(self):
        other = self.scopes.create(self.user, "PPT")
        codes = []
        for expression in ("切到PPT项目", "切换到PPT", "换到PPT项目"):
            preview, _ = execute(self.db, self.user, self.sender,
                                 expression, None, None)
            self.assertEqual("waiting_input", preview.status)
            self.assertEqual(self.project.project_id, self.scopes.current(self.user).project_id)
            codes.append(re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1])
        self.assertEqual([], self.model.calls)
        code = codes[-1]
        command = f"确认操作 {code}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn("PPT", target)
        changed, _ = execute(self.db, self.user, self.sender, command,
                             "switchproject01", command,
                             expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", changed.status)
        self.assertEqual(other.project_id, self.scopes.current(self.user).project_id)
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {"wecom-device": self.user}, channel="wecom"),))
        def receive(text, key):
            return gateway.receive("wecom", {"message_id": key,
                "sender_ref": "wecom-device", "conversation_ref": "wecom-device",
                "text": text, "received_at": "2026-10-27T00:00:00+00:00"})
        self.assertEqual("waiting_input", receive("切回个人模式", "back-1").status)
        self.assertEqual(other.project_id, self.scopes.current(self.user).project_id)
        self.assertEqual("completed", receive("确认", "back-2").status)
        self.assertIsNone(self.scopes.current(self.user))

    def test_natural_cli_action_requires_preview_and_exact_confirmation(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "先把发布验收目标暂停一下", None, None, response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", reply.text)[1]
        command = f"确认操作 {code}"
        mode, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn(f"暂停目标 {self.goal.goal_id[:8]}", target)
        self.assertEqual(self.project.project_id, scope)
        with self.assertRaisesRegex(ValueError, "write requires"):
            execute(self.db, self.user, self.sender, command, None, None)
        confirmed, _ = execute(
            self.db, self.user, self.sender, command, "naturalconfirm01", command,
            expected_mode=scope, expected_state=revision)
        self.assertEqual("completed", confirmed.status)
        self.assertEqual("paused", GoalStore(self.db, self.project.project_id).get(
            self.user, self.goal.goal_id[:8]).status)
        replay, _ = execute(
            self.db, self.user, self.sender, command, "naturalconfirm02", command,
            expected_mode=scope, expected_state=control_revision(self.db, self.user))
        self.assertEqual("waiting_input", replay.status)

    def test_changed_goal_or_expired_approval_requires_new_preview(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        first, _ = execute(self.db, self.user, self.sender,
                           "先把发布验收目标暂停一下", None, None, response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", first.text)[1]
        GoalStore(self.db, self.project.project_id).set_field(
            self.user, self.goal.goal_id[:8], "success_criteria", "新人工标准")
        command = f"确认操作 {code}"
        stale, _ = execute(self.db, self.user, self.sender, command,
                           "naturalstale01", command,
                           expected_mode=self.project.project_id,
                           expected_state=control_revision(self.db, self.user))
        self.assertEqual("waiting_input", stale.status)
        self.assertEqual("draft", GoalStore(self.db, self.project.project_id).get(
            self.user, self.goal.goal_id[:8]).status)
        second, _ = execute(self.db, self.user, self.sender,
                            "先把发布验收目标暂停一下", None, None, response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", second.text)[1]
        self.db.execute("UPDATE natural_control_approvals SET expires_at=?",
                        ("2020-01-01T00:00:00+00:00",))
        command = f"确认操作 {code}"
        expired, _ = execute(self.db, self.user, self.sender, command,
                             "naturalexpire01", command,
                             expected_mode=self.project.project_id,
                             expected_state=control_revision(self.db, self.user))
        self.assertEqual("waiting_input", expired.status)
        self.assertEqual("draft", GoalStore(self.db, self.project.project_id).get(
            self.user, self.goal.goal_id[:8]).status)

    def test_wecom_confirmation_is_bound_to_session_and_current_state(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {self.sender: self.user, "other-device": self.user}, channel="wecom"),),
            response_model=self.model)
        def receive(sender, text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": sender,
                "conversation_ref": sender, "text": text,
                "received_at": "2026-10-27T00:00:00+00:00"})
        preview = receive(self.sender, "暂停一下发布验收目标", "action-1")
        self.assertIn("确认操作", preview.text)
        self.assertEqual("waiting_input", receive("other-device", "确认", "action-2").status)
        self.assertEqual("confirmed", GoalStore(self.db, self.project.project_id).get(
            self.user, self.goal.goal_id[:8]).status)
        self.assertEqual("completed", receive(self.sender, "确认", "action-3").status)
        self.assertEqual("paused", GoalStore(self.db, self.project.project_id).get(
            self.user, self.goal.goal_id[:8]).status)
        self.assertEqual("waiting_input", receive(self.sender, "确认", "action-4").status)

    def test_natural_state_change_returns_specific_proposal_without_mutation(self):
        self.model.intent, self.model.reference = "goal_pause", self.goal.goal_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "先把发布验收目标暂停一下", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertIn(f"暂停目标 {self.goal.goal_id[:8]}", reply.text)
        self.assertEqual("confirmed", GoalStore(
            self.db, self.project.project_id).get(self.user, self.goal.goal_id[:8]).status)

    def test_explicit_id_cannot_be_overridden_by_model(self):
        self.model.reference = self.goal.goal_id[:8]
        self.model.intent = "goal_detail"
        reply, _ = execute(self.db, self.user, self.sender,
                           "看 deadbeef 的目标进度", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("发布验收", reply.text)

    def test_personal_intent_input_limit_does_not_become_a_control_command(self):
        from runtime.model_errors import LLMInputError
        self.scopes.select(self.user, None)
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "学习新技能")
        for field, value in (("success_criteria", "掌握并展示"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.model.on_call = lambda: (_ for _ in ()).throw(LLMInputError("local budget"))
        reply, _ = execute(self.db, self.user, self.sender,
                           "先暂停学习新技能目标", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertIn("输入超过模型限制", reply.text)
        self.assertEqual("confirmed", goals.get(self.user, goal.goal_id[:8]).status)

    def test_personal_natural_pause_uses_same_confirmation(self):
        self.scopes.select(self.user, None)
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "学习新技能")
        for field, value in (("success_criteria", "掌握并展示"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.model.intent, self.model.reference = "goal_pause", goal.goal_id[:8]
        preview, _ = execute(self.db, self.user, self.sender,
                             "先暂停学习新技能目标", None, None, response_model=self.model)
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        command = f"确认操作 {code}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn("学习新技能", preview.text)
        self.assertIn(f"暂停目标 {goal.goal_id[:8]}", target)
        confirmed, _ = execute(self.db, self.user, self.sender, command,
                               "personalpause01", command, expected_mode=scope,
                               expected_state=revision)
        self.assertEqual("completed", confirmed.status)
        self.assertEqual("paused", goals.get(self.user, goal.goal_id[:8]).status)

    def test_prd_goal_phrase_works_without_model_and_question_does_not_create(self):
        self.scopes.select(self.user, None)
        expression = "未来两周持续整理 AI Agent 动态，每周回顾"
        preview, _ = execute(self.db, self.user, self.sender, expression, None, None)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("Goal 草稿", preview.text)
        self.assertEqual([], self.model.calls)
        self.assertEqual((), GoalStore(self.db).list(self.user))
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        command = f"确认操作 {code}"
        _, scope, revision, _ = preview_control(self.db, self.user, command)
        result, _ = execute(self.db, self.user, self.sender, command,
                            "localgoal01", command, expected_mode=scope,
                            expected_state=revision)
        self.assertEqual("completed", result.status)
        self.assertEqual("draft", GoalStore(self.db).list(self.user)[0].status)
        question, _ = execute(self.db, self.user, self.sender,
                              "未来两周 AI Agent 有什么新动态？", None, None)
        self.assertEqual("waiting_input", question.status)
        self.assertEqual(1, len(GoalStore(self.db).list(self.user)))

    def test_long_term_intent_creates_only_confirmed_draft(self):
        self.scopes.select(self.user, None)
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.model.intent, self.model.reference = "goal_create", ""
        expression = "未来两周持续整理 AI Agent 动态，每周回顾"
        preview, _ = execute(self.db, self.user, self.sender,
                             expression, None, None, response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("本次未创建", preview.text)
        self.assertEqual((), GoalStore(self.db).list(self.user))
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        command = f"确认操作 {code}"
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn(expression, target)
        reply, _ = execute(self.db, self.user, self.sender, command,
                           "goalintent01", command, expected_mode=scope,
                           expected_state=revision)
        self.assertEqual("completed", reply.status)
        goals = GoalStore(self.db).list(self.user)
        self.assertEqual(1, len(goals))
        self.assertEqual("draft", goals[0].status)
        self.assertIsNone(goals[0].success_criteria)
        self.assertIsNone(goals[0].deadline_note)
        self.assertIsNone(goals[0].review_rhythm)

    def test_project_long_term_intent_stays_in_project(self):
        self.model.intent, self.model.reference = "goal_create", ""
        preview, _ = execute(self.db, self.user, self.sender,
                             "计划每周整理发布记录", None, None, response_model=self.model)
        self.assertEqual("waiting_input", preview.status)
        code = re.search(r"确认操作 ([0-9a-f]{8})", preview.text)[1]
        command = f"确认操作 {code}"
        _, scope, revision, _ = preview_control(self.db, self.user, command)
        reply, _ = execute(self.db, self.user, self.sender, command,
                           "projectgoal01", command, expected_mode=scope,
                           expected_state=revision)
        self.assertEqual("completed", reply.status)
        self.assertEqual(2, len(GoalStore(self.db, self.project.project_id).list(self.user)))
        self.assertEqual((), GoalStore(self.db).list(self.user))

    def test_personal_preference_paraphrase_returns_scoped_memory(self):
        self.scopes.select(self.user, None)
        MemoryStore(self.db).save(self.user, "Preference", "回答风格", "简洁")
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.model.intent, self.model.reference = "preference_list", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "你目前记得我哪些偏好？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("简洁", reply.text)

    def test_large_scope_still_allows_memory_list_without_object_selection(self):
        self.scopes.select(self.user, None)
        for number in range(41):
            GoalStore(self.db).create(self.user, f"草稿 {number}")
        MemoryStore(self.db).save(self.user, "Preference", "语言", "中文")
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        self.model.intent, self.model.reference = "memory_list", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "你都记住了哪些事？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("中文", reply.text)
        self.assertEqual([], self.model.calls[0]["candidates"])

    def test_project_memory_and_context_paraphrases_use_current_scope(self):
        self.scopes.save_memory(self.user, self.project.project_id,
                                "Decision", "验收原则", "先核对证据")
        self.model.intent, self.model.reference = "project_memory_list", ""
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个项目里你记得哪些决定？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("验收原则", reply.text)
        self.model.intent = "context_basis"
        reply, _ = execute(self.db, self.user, self.sender,
                           "你现在依据什么判断发布验收？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("当前依据", reply.text)
        self.assertIn(self.project.project_id[:8], reply.text)

    def test_personal_goal_paraphrase_uses_personal_grant(self):
        self.scopes.select(self.user, None)
        goal = GoalStore(self.db).create(self.user, "学习新技能")
        self.model.intent, self.model.reference = "goal_detail", goal.goal_id[:8]
        reply, _ = execute(self.db, self.user, self.sender,
                           "学习新技能目标现在进展如何？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)  # Local named reads do not send data to a model.
        self.assertIn("学习新技能", reply.text)
        self.assertEqual([], self.model.calls)
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        code = access.preview(self.user, key)
        self.assertTrue(access.confirm(self.user, key, code))
        reply, _ = execute(self.db, self.user, self.sender,
                           "学习新技能目标现在进展如何？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertIn("学习新技能", reply.text)
        self.assertEqual(1, len(self.model.calls))

    def test_personal_control_intent_sends_only_named_candidates(self):
        self.scopes.select(self.user, None)
        goals = GoalStore(self.db)
        named = goals.create(self.user, "学习新技能")
        goals.create(self.user, "私人旅行计划")
        self.model.intent, self.model.reference = "goal_detail", named.goal_id[:8]
        access = PersonalPrimaryAccess(self.db)
        key = route_key(self.model)
        self.assertTrue(access.confirm(self.user, key, access.preview(self.user, key)))
        reply, _ = execute(self.db, self.user, self.sender,
                           "学习新技能目标如何？", None, None, response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertEqual([{"id": named.goal_id[:8], "type": "goal", "title": "学习新技能"}],
                         self.model.calls[-1]["candidates"])
        reply, _ = execute(self.db, self.user, self.sender,
                           f"查看 {named.goal_id[:8]} 目标", None, None,
                           response_model=self.model)
        self.assertEqual("completed", reply.status)
        self.assertEqual([{"id": named.goal_id[:8], "type": "goal", "title": ""}],
                         self.model.calls[-1]["candidates"])
        reply, _ = execute(self.db, self.user, self.sender,
                           "那个目标如何？", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual([], self.model.calls[-1]["candidates"])

    def test_invalid_reference_and_no_grant_do_not_expose_other_scope(self):
        self.model.reference = "deadbeef"
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个任务进度如何？", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertNotIn("登记有效证据", reply.text)
        self.scopes.disable_model_access(self.user, self.project.project_id)
        count = len(self.model.calls)
        reply, _ = execute(self.db, self.user, self.sender,
                           "这个任务进度如何？", None, None, response_model=self.model)
        self.assertEqual("waiting_input", reply.status)
        self.assertEqual(count, len(self.model.calls))


if __name__ == "__main__":
    unittest.main()
