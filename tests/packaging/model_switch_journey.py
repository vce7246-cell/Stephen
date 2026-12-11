"""Offline acceptance of the installed Windows stephen entry, using two sealed provider replies."""

import asyncio
from contextlib import chdir
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch
from urllib import request
from urllib.error import HTTPError

# The self-contained ZIP places test fixtures beside this script.
fixture_root = Path(__file__).resolve().parent
if not (fixture_root / "runtime").is_dir():
    fixture_root = fixture_root.parent
tests = ModuleType("tests")
tests.__path__ = [str(fixture_root)]
sys.modules["tests"] = tests

from tests.runtime import test_cli_model_switch as switches
from tests.runtime import test_proxy_cli_standalone as proxy
from tests.runtime import test_subscription_cli as funding
from runtime.cli import deepseek_tokenizer, tui_session
from runtime.credentials import deepseek, local_proxy
from runtime.harness import deepseek_pricing
from stephen_tui import cli
from stephen_tui.app import StephenApp
from stephen_tui.messages import AssistantMessage
from stephen_tui.prompt_input import PromptInput
from stephen_tui.status import StatusBar


@unittest.skipUnless(os.name == "nt", "Windows DPAPI required for the synthetic account")
class DailyModelSwitchJourney(unittest.TestCase):
    grant = funding.SubscriptionCliTests.grant
    calls = funding.SubscriptionCliTests.calls
    enroll_deepseek = switches.CliModelSwitchTests.enroll_deepseek

    def setUp(self):
        # Use only synthetic profiles, secrets, project contents and grants.
        temp = self.enterContext(tempfile.TemporaryDirectory())
        env = {key: os.environ[key] for key in (
            "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP") if key in os.environ}
        env.update(HOME=temp, USERPROFILE=temp, LOCALAPPDATA=temp, APPDATA=temp, STEPHEN_TEST_TEMP=temp,
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        self.enterContext(patch.dict(os.environ, env, clear=True))
        funding.SubscriptionCliTests.setUp(self)
        self.enterContext(chdir(self.project_root))
        os.environ.update(funding.SubscriptionCliTests.project_env(self))
        settings, self.deepseek_batch = switches.CliModelSwitchTests.fund_standalone_routes(self)
        self.sent = self.now.replace(minute=30, second=15, microsecond=0)
        switches.CliModelSwitchTests.flash_settings(self, settings, self.sent, day_type="ordinary")
        settings["CANARY_TOKENIZER_VERSION"] = deepseek_tokenizer.VERSION
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")
        deepseek_config = self.root / "deepseek.json"
        deepseek_config.write_text(json.dumps(settings), encoding="utf-8")

        # Exercise the normal file-based tokenizer constructor and wire counting
        # without distributing an upstream tokenizer or authorizing its replacement.
        from tokenizers import Tokenizer, models
        tokenizer = self.root / "synthetic-tokenizer.json"
        Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]")).save(str(tokenizer))
        self.enterContext(patch.object(deepseek_tokenizer, "TOKENIZER_SHA256", sha256(tokenizer.read_bytes()).hexdigest()))
        profile = Path(temp) / ".stephen"
        profile.mkdir()
        config = dict(database=self.path, binding=self.binding, proxy_config=self.config, proxy_batch_id=self.batch,
                      proxy_secret_store=self.store, deepseek_config=deepseek_config,
                      deepseek_batch_id=self.deepseek_batch, deepseek_secret_store=self.deepseek_store,
                      deepseek_tokenizer_file=tokenizer)
        (profile / "config.toml").write_text("[task]\n" + "".join(
            f"{key} = {json.dumps(str(value))}\n" for key, value in config.items()), encoding="utf-8")
        self.posts = []

    def test_round_trip_same_session_without_dispatching_switches(self):
        self.drive("round_trip")

    def test_original_title_plan_after_switching_back_to_cliproxy(self):
        self.project_bytes["title.py"] = b"def normalize_title(text):\n    return text.strip()\n"
        (self.project_root / "title.py").write_bytes(self.project_bytes["title.py"])
        self.drive("title_plan")

    def test_closed_budget_sends_nothing(self):
        self.drive("closed_batch")

    def test_revoked_grant_sends_nothing(self):
        self.drive("revoked_grant")

    def test_expired_target_does_not_send_the_question_to_the_previous_model(self):
        self.db.execute("UPDATE automation_grants SET expires_at=? WHERE grant_id=?",
                        ((self.now - timedelta(seconds=1)).isoformat(), self.deepseek_grant))
        self.drive("expired_grant")

    def test_unverified_usage_preserves_unknown_without_retry_or_fallback(self):
        self.drive("missing_usage")

    def test_upstream_failure_never_falls_back(self):
        self.drive("upstream_failure")

    def drive(self, case):
        real_store = local_proxy.WindowsDPAPISecretStore
        test = self

        class ProxyStore:
            def has(self, ref, rev):
                return (ref, rev) == ("synthetic-ref", 1)

            def access_token(self, ref, rev):
                test.assertTrue(self.has(ref, rev))
                return "SYNTHETIC_ONLY"

        def store(directory):
            if directory == self.store:
                return ProxyStore()
            self.assertEqual(directory, self.deepseek_store)
            return real_store(directory)

        def wire(opener, outgoing, *args, **kwargs):
            del opener
            payload = json.loads(outgoing.data)
            if outgoing.full_url == deepseek.ENDPOINT:
                model, token = deepseek.MODEL, "SYNTHETIC_DEEPSEEK"
                planner = "candidate_capability" in payload["messages"][0]["content"]
                usage = dict(prompt_tokens=21, completion_tokens=9, total_tokens=30,
                             prompt_cache_hit_tokens=5, prompt_cache_miss_tokens=16)
            else:
                self.assertEqual(outgoing.full_url, proxy.ENDPOINT)
                model, token = proxy.MODEL, "SYNTHETIC_ONLY"
                planner = payload["response_format"]["json_schema"]["name"] == "harness_plan"
                usage = dict(prompt_tokens=12, completion_tokens=6, total_tokens=18)
            self.assertEqual(outgoing.get_method(), "POST")
            self.assertEqual(outgoing.get_header("Authorization"), "Bearer " + token)
            self.assertEqual(payload["model"], model)
            self.posts.append((model, "planner" if planner else "answer", payload["messages"]))
            if case == "upstream_failure":
                raise HTTPError(outgoing.full_url, 429, "synthetic failure", {}, io.BytesIO())
            answer = (dict(goal="回答问题", user_intent="独立问答", candidate_capability="DIRECT") if planner
                      else dict(response="Synthetic reply from " + model))
            if case == "title_plan" and model == proxy.MODEL:
                if planner:
                    answer = dict(goal="清理标题", user_intent="制定标题清理计划", candidate_capability="CODEX")
                else:
                    sections = {key: "核对空白及大小写。" for key in
                                ("需求与目标", "项目背景", "实施步骤", "测试方案", "风险", "回滚方案", "验收标准", "待确认")}
                    sections.update({"分析范围": {"title.py": "读取函数。"}, "拟修改文件": {"title.py": "调整空白。"}})
                    answer = dict(response=json.dumps(sections, ensure_ascii=False))
            response = dict(model=model, created=int((self.sent - timedelta(seconds=1)).timestamp()),
                            choices=[dict(message=dict(content=json.dumps(answer)))])
            if case != "missing_usage" or planner:
                response["usage"] = usage
            return io.BytesIO(json.dumps(response).encode())

        with asyncio.Runner() as runner:
            runner.get_loop()  # Allocate the event loop's internal socket pair before sealing network access.
            with (patch.object(tui_session, "windows_sid", return_value=funding.SID),
                  patch.object(local_proxy, "WindowsDPAPISecretStore", side_effect=store),
                  patch.object(deepseek_pricing, "utc_now", return_value=self.sent),
                  patch.object(request.OpenerDirector, "open", new=wire),
                  patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network connection")),
                  patch.object(cli, "run_app", side_effect=lambda session, **kw: runner.run(self.chat(session, case)) or 0)):
                self.assertEqual(cli.main([]), 0)
                if case == "round_trip":
                    with patch.object(cli, "run_app", side_effect=self.check_reopened_history):
                        self.assertEqual(cli.main([]), 0)

    def check_reopened_history(self, session, **kwargs):
        prior = self.original_session
        self.assertIn(prior, session.history.sessions())
        _restored, transcript = session.history.restore(prior, False)
        self.assertEqual([text for role, text in transcript if role == "user"],
                         ["What does ordinary arithmetic mean?", "Describe a binary relation."])
        answers = [text for role, text in transcript if role == "assistant"]
        self.assertIn("Synthetic reply from " + deepseek.MODEL, answers[0])
        self.assertIn("Synthetic reply from " + proxy.MODEL, answers[1])
        from runtime.cli.tui_history import TuiHistoryStore
        history = TuiHistoryStore(self.db, self.user)
        self.assertEqual(history.turns(prior, recent=True), ())
        self.scope.select(self.user, None)
        self.assertEqual(history.turns(prior, local_project=True), ())
        self.assertEqual(len(self.posts), 4)
        return 0

    async def chat(self, session, case):
        self.original_session = session.session_id
        app = StephenApp(session)
        async with app.run_test(size=(110, 38)) as pilot:
            async def turn(text):
                before = len(app.query(AssistantMessage))
                prompt = app.query_one(PromptInput)
                prompt.set_value(text)
                await pilot.press("enter")
                async with asyncio.timeout(15):
                    while len(app.query(AssistantMessage)) == before or prompt.running:
                        await pilot.pause(.02)
                return "\n".join(m.message_text for m in list(app.query(AssistantMessage))[before:])

            selection = await turn("切到 DeepSeek")
            if case == "expired_grant":
                self.assertNotIn("当前渠道：DeepSeek /", selection)
                await turn("What does ordinary arithmetic mean?")
                self.assertEqual((self.posts, self.calls()), ([], []))
                return
            self.assertIn("当前渠道：DeepSeek / " + deepseek.MODEL, selection)
            self.assertEqual(app.model, "DeepSeek / " + deepseek.MODEL)
            self.assertEqual((self.posts, self.calls()), ([], []))
            if case == "closed_batch":
                self.db.execute("UPDATE conversation_canary_batches SET status='closed' WHERE batch_id=?",
                                (self.deepseek_batch,))
            elif case == "revoked_grant":
                self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (self.deepseek_grant,))

            response = await turn("What does ordinary arithmetic mean?")
            rows = self.calls()
            if case in ("closed_batch", "revoked_grant"):
                self.assertTrue(response.strip())
                self.assertNotIn("Synthetic reply", response)
                self.assertEqual(self.posts, [])
                for row in rows:
                    self.assertIsNone(row["dispatched_at"])
                    self.assertIsNone(row["actual_cost"])
                    self.assertNotIn(row["status"], ("reserved", "unknown"))
                return
            if case in ("missing_usage", "upstream_failure"):
                stages = ["planner", "answer"] if case == "missing_usage" else ["planner"]
                self.assertEqual([(m, s) for m, s, _ in self.posts], [(deepseek.MODEL, s) for s in stages])
                self.assertIn("不可核验", response)
                self.assertNotIn("Synthetic reply", response)
                self.assertIn("UNKNOWN", app.query_one(StatusBar).render().plain)
                usage = app.query_one(StatusBar).usage_summary()
                self.assertIn("不可核验", usage)
                self.assertNotIn("0 tokens", usage)
                self.assertEqual("unknown", rows[-1]["status"])
                self.assertIsNone(rows[-1]["normalized_usage"])
                self.assertIsNone(rows[-1]["actual_cost"])
                await turn("Please try another calculation.")
                self.assertEqual(rows, self.calls())
                self.assertEqual(len(stages), len(self.posts))
                return

            self.assertIn("Synthetic reply from " + deepseek.MODEL, response)
            self.assertIn("输入 42 · 输出 18 · 共 60 Token", response)
            self.assertEqual((app.query_one(StatusBar).input_tokens, app.query_one(StatusBar).output_tokens), (42, 18))
            charge = sum(Decimal(r["actual_cost"]) for r in rows)
            self.assertLess(Decimal(0), charge)
            self.assertLess(charge, Decimal("0.01"))
            rendered_charge = app.query_one(StatusBar).render().plain.rsplit("$", 1)[-1]
            self.assertEqual(Decimal(rendered_charge), charge)
            self.assertIn("当前渠道：CLIProxyAPI / " + proxy.MODEL, await turn("请切回 CLIProxyAPI。"))
            self.assertEqual(app.model, "CLIProxyAPI / " + proxy.MODEL)
            self.assertEqual((len(self.posts), self.calls()), (2, rows))
            if case == "title_plan":
                response = await turn("请基于当前代码制定开发计划，只修改 title.py，让 normalize_title 折叠空白并保留大小写。")
                self.assertIn("待审批", response)
                for section in ("需求与目标", "项目背景", "分析范围", "拟修改文件", "实施步骤", "测试方案",
                                "风险", "回滚方案", "验收标准", "待确认"):
                    self.assertIn(section + "：", response)
                self.assertIn("title.py", response)
                self.assertIn("return text.strip()", json.dumps(self.posts[-1][2]))
            else:
                response = await turn("Describe a binary relation.")
                self.assertIn("Synthetic reply from " + proxy.MODEL, response)
            self.assertIn("输入 24 · 输出 12 · 共 36 Token", response)
            self.assertIn("UNKNOWN", app.query_one(StatusBar).render().plain)
            self.assertEqual([(m, s) for m, s, _ in self.posts],
                             [(m, s) for m in (deepseek.MODEL, proxy.MODEL) for s in ("planner", "answer")])
            for _, _, messages in self.posts[:2]:
                self.assertNotIn("return text.strip()", json.dumps(messages))
                self.assertNotIn("Synthetic project.", json.dumps(messages))
            for _, _, messages in self.posts[2:]:
                self.assertNotIn("ordinary arithmetic", json.dumps(messages))
                self.assertNotIn("Synthetic reply from " + deepseek.MODEL, json.dumps(messages))
            rows = self.calls()
            self.assertEqual(1, len({r["session_id"] for r in rows}))
            self.assertEqual(2, len({r["turn_id"] for r in rows}))
            self.assertEqual([r["canary_batch_id"] for r in rows], [self.deepseek_batch]*2 + [self.batch]*2)
            for index, row in enumerate(rows):
                self.assertEqual(("known", "completed"), (row["status"], row["outcome"]))
                usage = json.loads(row["normalized_usage"])
                self.assertEqual((usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]),
                                 (21, 9, 30) if index < 2 else (12, 6, 18))
                if index < 2:
                    self.assertGreater(Decimal(row["actual_cost"]), 0)
                else:
                    self.assertIsNone(row["actual_cost"])


if __name__ == "__main__":
    unittest.main()
