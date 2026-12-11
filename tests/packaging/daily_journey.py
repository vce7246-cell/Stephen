"""Drive the installed daily TUI twice, replacing only external service boundaries."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

# The offline kit keeps the shared test fixtures beside this script. A source
# checkout keeps them in the sibling tests/runtime directory.
fixture_root = Path(__file__).resolve().parent
if not (fixture_root / "runtime").is_dir():
    fixture_root = fixture_root.parent
tests = ModuleType("tests")
tests.__path__ = [str(fixture_root)]
sys.modules["tests"] = tests
from tests.runtime import test_proxy_cli_standalone as proxy
from tests.runtime import test_subscription_cli as funding
from tests.runtime.test_codex_orchestration import ControlledExecutor
from runtime.cli import tui_project, tui_session
from runtime.credentials import local_proxy
from runtime.database.connection import connect, init_db
from runtime.goals.store import GoalStore
from runtime.scope.store import ScopeStore
from stephen_tui import cli
from stephen_tui.app import StephenApp
from stephen_tui.messages import AssistantMessage
from stephen_tui.prompt_input import PromptInput


REQUEST = "请基于当前源码制定开发计划，让 app.py 的 VALUE 等于 1。"


def child(mode):
    import urllib.request
    work = Path.cwd().parent
    metadata = json.loads((work / "route.json").read_text(encoding="utf-8"))
    stages = []

    class Store:
        def __init__(self, directory):
            assert mode == "submit" and directory == work / "approved-store"

        def has(self, ref, revision):
            return (ref, revision) == ("synthetic-ref", 1)

        def access_token(self, ref, revision):
            assert self.has(ref, revision)
            return "SYNTHETIC_ONLY"

    def wire(_, request, *args, **kwargs):
        assert request.full_url == proxy.ENDPOINT and request.get_header("Authorization") == "Bearer SYNTHETIC_ONLY"
        body = json.loads(request.data)
        assert body["model"] == metadata["model"]
        schema = body["response_format"]["json_schema"]["name"]
        stages.append(schema)
        sections = {key: "核对 VALUE 变更和独立测试。" for key in
                    ("需求与目标", "项目背景", "实施步骤", "测试方案", "风险", "回滚方案", "验收标准", "待确认")}
        sections.update({"分析范围": {"app.py": "读取当前常量。"}, "拟修改文件": {"app.py": "修改常量。"}})
        answer = (dict(goal="按需求修改常量", user_intent=REQUEST, candidate_capability="CODEX")
                  if schema == "harness_plan" else dict(response=json.dumps(sections, ensure_ascii=False)))
        return io.BytesIO(json.dumps(dict(model=metadata["model"], choices=[dict(message=dict(content=json.dumps(answer)))],
                                          usage=dict(prompt_tokens=12, completion_tokens=4, total_tokens=16))).encode())

    executing = mode in ("expired", "test_failure")
    executor = ControlledExecutor(mode="test_failure" if mode == "test_failure" else "success", hold=executing)

    async def drive(session):
        app = StephenApp(session)
        assert app.model == ("—" if mode == "resume" else metadata["model"]), app.model
        async with app.run_test(size=(100, 40)) as pilot:
            async def turn(text):
                before = list(app.query(AssistantMessage))
                prompt = app.query_one(PromptInput)
                prompt.set_value(text)
                await pilot.press("enter")
                async with asyncio.timeout(20):
                    while list(app.query(AssistantMessage)) == before or prompt.running:
                        await pilot.pause(0.02)
                return list(app.query(AssistantMessage))[-1].message_text

            if mode == "submit":
                plan = await turn(REQUEST)
                assert "待审批" in plan and "app.py" in plan and "回复“批准计划”" in plan, plan
                approved = await turn("批准计划")
                assert "创建任务并预览执行" in approved, approved
                assert not executor.calls
            else:
                # Drive the two existing /resume pickers with the default local-only choice.
                from stephen_tui.model_picker import ModelPicker
                app.query_one(PromptInput).set_value("/resume")
                await pilot.press("enter")
                for title in ("历史会话", "仅本地恢复"):
                    await pilot.pause()
                    assert isinstance(app.focused, ModelPicker) and title in app.focused.render().plain
                    if title == "历史会话" and mode == "resume":
                        assert REQUEST in app.focused.render().plain
                    await pilot.press("enter")
                await pilot.pause()
                if executing:
                    assert "已批准" in await turn("查看当前计划")
                    assert "创建任务并预览执行" in await turn("批准计划")
                    config = work / "route.json"
                    config.write_text(json.dumps(dict(metadata, model="other-model")), encoding="utf-8")
                    try:
                        assert "确认执行 " not in await turn("创建任务并预览执行")
                    finally:
                        config.write_text(json.dumps(metadata), encoding="utf-8")
                    preview = await turn("创建任务并预览执行")
                    assert "test_app" in preview and not executor.calls, preview
                    code = re.search(r"确认执行 ([a-f0-9]{8})", preview)[1]
                    try:
                        status = await turn("确认执行 " + code)
                        assert "执行状态" in status, status
                        await turn("确认执行 " + code)
                        await pilot.press("d", "r", "a", "f", "t")
                        before = len(app.query(AssistantMessage))
                    finally:
                        executor.release.set()
                    # Wait for a delivered chat message, without asking for status or results.
                    async with asyncio.timeout(25):
                        while len(app.query(AssistantMessage)) == before:
                            await pilot.pause(.05)
                    summary = list(app.query(AssistantMessage))[before].message_text
                    outcome = "执行失败" if mode == "test_failure" else "执行成功"
                    test_summary = ("test_app 失败（退出码 1）" if mode == "test_failure"
                                    else "test_app 通过（运行 1 项）")
                    assert all(word in summary for word in (outcome, "app.py", test_summary, "查看执行结果")), summary
                    await pilot.pause()
                    assert outcome in "\n".join(row.text for row in app.screen._compositor.render_strips())
                    prompt = app.query_one(PromptInput)
                    assert app.focused is prompt and prompt.text == "draft" and not prompt.running
                    assert "先在当前会话查看" in await turn("确认验收当前任务")
                    notices = [m for m in list(app.query(AssistantMessage))[before:] if outcome in m.message_text]
                    assert len(notices) == 1
                    assert len(executor.calls) == 1
                    return
                status = await turn("查看执行状态")
                assert "已返回" in status, status
                result = await turn("查看执行结果")
                assert "+VALUE = 1" in result and "test_app" in result and "退出码 0" in result, result
                accepted = await turn("确认验收当前任务")
                assert "已签收" in accepted, accepted
                assert not executor.calls

    class ExpiredWindow(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(metadata["expires_at"]) + timedelta(seconds=1)

    with (patch.object(tui_project, "datetime", ExpiredWindow if executing else datetime),
          patch.object(local_proxy, "utc_now", ExpiredWindow.now if executing else local_proxy.utc_now),
          patch.object(tui_session, "windows_sid", return_value=funding.SID),
          patch.object(local_proxy, "WindowsDPAPISecretStore", Store),
          patch.object(urllib.request.OpenerDirector, "open", wire),
          patch.object(tui_project, "CodexProcessExecutor", return_value=executor),
          patch.object(cli, "run_app", side_effect=lambda session, **kw: asyncio.run(drive(session)) or 0)):
        assert cli.main([]) == 0
    assert stages == (["harness_plan", "harness_response"] if mode == "submit" else []), stages


class InstalledDailyJourney(unittest.TestCase):
    grant = funding.SubscriptionCliTests.grant

    def test_new_task_then_resume_and_accept_in_a_new_process(self):
        self.run_journey(("submit", "expired", "resume"), expected_task_status="completed")

    def test_independent_test_failure_is_announced_in_the_original_conversation(self):
        self.run_journey(("submit", "test_failure"), expected_task_status="planned")

    def run_journey(self, modes, *, expected_task_status):
        with tempfile.TemporaryDirectory() as directory:
            self.root = Path(directory)
            self.user, self.now = "synthetic-owner", datetime.now(timezone.utc)
            self.starts, self.expires = self.now - timedelta(minutes=1), self.now + timedelta(minutes=10)
            self.path = self.root / "fixture.sqlite"
            with closing(connect(self.path)) as self.db:
                init_db(self.db)
                self.scope = ScopeStore(self.db)
                self.project = self.scope.create(self.user, "演练项目").project_id
                self.scope.select(self.user, self.project)
                proxy.StandaloneProxyCliTests.prepare(self)
                self.config.write_text(json.dumps(self.settings), encoding="utf-8")
                binding = self.root / "binding.json"
                binding.write_text(json.dumps(dict(windows_sid=funding.SID, user_ref=self.user)))
                goals = GoalStore(self.db, self.project)
                goal = goals.create(self.user, "核对单任务交付")
                for key, value in (("success_criteria", "独立测试通过"), ("deadline_note", "无期限"), ("review_rhythm", "手动")):
                    goals.set_field(self.user, goal.goal_id[:8], key, value)
                goals.confirm(self.user, goal.goal_id[:8])
                repo = self.root / "project"
                repo.mkdir()
                env = {key: os.environ[key] for key in
                       ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP") if key in os.environ}
                env.update(HOME=directory, USERPROFILE=directory, APPDATA=directory, LOCALAPPDATA=directory,
                           GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           STEPHEN_PROJECT_ROOTS=json.dumps({self.project: str(repo)}))
                (repo / "app.py").write_text("VALUE = 0\n")
                (repo / "test_app.py").write_text("import unittest\nfrom app import VALUE\n"
                    "class Check(unittest.TestCase):\n    def test_value(self): self.assertEqual(1, VALUE)\n")
                def git(*args):
                    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args],
                        cwd=repo, env=env, text=True).strip()
                git("init", "-q")
                git("add", ".")
                git("commit", "-qm", "fixture")
                profile = self.root / ".stephen"
                profile.mkdir()
                values = dict(database=str(self.path), binding=str(binding), proxy_config=str(self.config),
                              proxy_batch_id=self.batch, proxy_secret_store=str(self.store))
                scope = dict(goal_id=goal.goal_id, project_id=self.project, base=git("rev-parse", "HEAD"),
                             files=["app.py"], tests=["test_app"], timeout=30)
                (profile / "config.toml").write_text("\n".join(
                    f"[{table}]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k,v in data.items())
                    for table,data in (("task",values),("task.scope",scope))), encoding="utf-8")
                import runtime
                origin = str(Path(runtime.__file__).resolve().parents[1])
                bootstrap = "import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); runpy.run_path(sys.argv[1],run_name='__journey__')"
                for mode in modes:
                    if mode == "resume":
                        # Local status and acceptance survive loss of the planning route.
                        self.assertTrue(self.scope.disable_model_access(self.user, self.project))
                        self.store.rename(self.root / "offline-store")
                    process = subprocess.run([sys.executable, "-B", "-I", "-X", "utf8", "-c", bootstrap, origin,
                        str(Path(__file__).resolve()), mode], env=env, cwd=repo, capture_output=True, timeout=100)
                    self.assertEqual(0, process.returncode, process.stderr.decode("utf-8", errors="replace"))
                self.assertEqual([expected_task_status], [r[0] for r in self.db.execute("SELECT status FROM personal_goal_tasks")])
                self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])
                self.assertEqual("VALUE = 0\n", (repo / "app.py").read_text())


if __name__ == "__journey__":
    child(sys.argv[-1])
elif __name__ == "__main__":
    unittest.main()
