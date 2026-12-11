"""One-shot Codex handoff in an isolated Git project; no real Codex invocation."""

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runtime.cli.state import control_revision
from runtime.database.connection import connect, init_db
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router.codex_cli import _run_monitored, _workspace, execute, main, preview, verify_receipt
from runtime.router.service import AgentRouter
from runtime.router.artifacts import AgentArtifactStore
from runtime.scope.store import ScopeStore


class CodexCLITests(unittest.TestCase):
    handoff_executor = "Codex"

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db_path = Path(self.folder.name) / "v11.db"
        self.db = connect(self.db_path)
        init_db(self.db)
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(self.db.close)
        self.workspace = Path(self.folder.name) / "repo"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        self.user = "stephen"
        self.project = ScopeStore(self.db).create(self.user, "交付")
        ScopeStore(self.db).select(self.user, self.project.project_id)
        goals = GoalStore(self.db, self.project.project_id)
        goal = goals.create(self.user, "发布")
        for field, value in (("success_criteria", "测试通过"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        self.task = GoalTaskStore(self.db, goals).create(
            self.user, goal.goal_id[:8], "修复缺陷", "核对测试")
        handoff_id, code, *_ = AgentRouter(self.db).preview(
            self.user, self.project.project_id, self.task.task_id[:8], self.handoff_executor)
        self.assertIsNotNone(AgentRouter(self.db).confirm(self.user, self.project.project_id, code))
        self.handoff = handoff_id[:8]

    def credentials(self):
        text = preview(self.db, self.user, self.handoff, self.workspace)
        state = control_revision(self.db, self.user)
        return state, text.rsplit("--confirm ", 1)[1]

    def test_direct_connector_import_works_in_fresh_process(self):
        process = subprocess.run(
            [sys.executable, "-c", "from runtime.router.codex_cli import _workspace; print('ready')"],
            cwd=Path(__file__).resolve().parents[2], capture_output=True,
            text=True, check=False, timeout=10)
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertEqual("ready", process.stdout.strip())

    def test_sensitive_project_revokes_ready_codex_execution(self):
        state, token = self.credentials()
        self.assertTrue(ScopeStore(self.db).set_sensitivity(
            self.user, self.project.project_id, "sensitive"))
        self.assertNotEqual(state, control_revision(self.db, self.user))
        self.assertIsNone(AgentRouter(self.db).ready_package(
            self.user, self.project.project_id, self.handoff))
        with self.assertRaisesRegex(ValueError, "handoff|current project|ready"):
            preview(self.db, self.user, self.handoff, self.workspace)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])

    def test_preview_binds_git_root_scope_and_has_no_effect(self):
        state, token = self.credentials()
        self.assertEqual(64, len(token))
        self.assertIn(str(self.workspace), preview(self.db, self.user, self.handoff, self.workspace))
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])
        nested = self.workspace / "src"
        nested.mkdir()
        with self.assertRaisesRegex(ValueError, "Git repository root"):
            _workspace(nested)
        ScopeStore(self.db).select(self.user, None)
        with self.assertRaisesRegex(ValueError, "current project"):
            preview(self.db, self.user, self.handoff, self.workspace)
        self.assertNotEqual(state, control_revision(self.db, self.user))

    def test_preview_rejects_dirty_workspace_and_stale_git_state(self):
        state, token = self.credentials()
        untracked = self.workspace / "untracked.txt"
        untracked.write_text("preexisting change", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "clean Git workspace"):
            preview(self.db, self.user, self.handoff, self.workspace)
        with self.assertRaisesRegex(ValueError, "clean Git workspace"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-dirty-001", state, token,
                    runner=lambda *a, **k: self.fail("must not launch"))
        untracked.unlink()
        subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "--allow-empty",
                        "-qm", "change HEAD"], check=True)
        with self.assertRaisesRegex(ValueError, "preview again"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-stale-001", state, token,
                    runner=lambda *a, **k: self.fail("must not launch"))
        new_state, new_token = self.credentials()
        self.assertEqual(state, new_state)
        self.assertNotEqual(token, new_token)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM codex_executions").fetchone()[0])

    def test_success_is_at_most_once_and_only_waits_for_verification(self):
        state, token = self.credentials()
        calls = []
        def fake_runner(argv, **kwargs):
            calls.append((argv, kwargs))
            self.assertIn("--sandbox", argv)
            self.assertIn("workspace-write", argv)
            self.assertIn("修复缺陷", kwargs["input"])
            self.assertIn(f"本次执行工作树：{self.workspace.resolve()}", kwargs["input"])
            self.assertIn("不要转去修改其他目录", kwargs["input"])
            self.assertNotIn("项目记忆", kwargs["input"])
            report = Path(argv[argv.index("--output-last-message") + 1])
            report.write_text("Codex reports tests passed; verify in workspace.", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which",
                   side_effect=lambda name: {"codex.exe": "packaged-codex.exe",
                                             "codex": "old-npm-shim.CMD"}.get(name)):
            result = execute(self.db, self.user, self.handoff, self.workspace,
                             "codex-run-001", state, token, runner=fake_runner)
            repeated = execute(self.db, self.user, self.handoff, self.workspace,
                               "codex-run-001", state, token, runner=fake_runner)
        self.assertEqual(("returned", "returned"), (result, repeated))
        self.assertEqual("packaged-codex.exe" if sys.platform == "win32" else "old-npm-shim.CMD",
                         calls[0][0][0])
        self.assertEqual(1, len(calls))
        self.assertEqual("returned", self.db.execute(
            "SELECT status FROM codex_executions").fetchone()[0])
        self.assertEqual("ready", AgentRouter(self.db).detail(
            self.user, self.project.project_id, self.handoff)["status"])
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).get(
                self.user, self.task.task_id[:8]).status)
        self.assertEqual("needs_verification", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).progress_status(
                self.user, self.task.task_id[:8]))
        advice = AgentRouter(self.db).advise(
            self.user, self.project.project_id, self.task.task_id[:8])
        self.assertIn("Codex 已返回回执，交付待核验", advice)
        self.assertIn("未发现 Git 改动", advice)
        from runtime.goals.gateway import GoalGateway
        detail = GoalGateway(SimpleNamespace(harness=None),
                             GoalStore(self.db, self.project.project_id))._handle_task(
                                 self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
        self.assertIn("未发现 Git 改动", detail)
        with self.assertRaisesRegex(ValueError, "reused"):
            execute(self.db, self.user, "deadbeef", self.workspace,
                    "codex-run-001", state, token, runner=fake_runner)

    def test_symlinked_receipt_directory_never_launches_codex(self):
        outside = Path(self.folder.name) / "outside"
        outside.mkdir()
        try:
            (self.db_path.parent / "codex-artifacts").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"directory symlinks unavailable: {exc}")
        state, token = self.credentials()
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("unknown", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-symlink-001", state, token,
                runner=lambda *a, **k: self.fail("must not launch outside artifact root")))
        self.assertEqual([], list(outside.iterdir()))
        self.assertEqual("unknown", self.db.execute(
            "SELECT status FROM codex_executions").fetchone()[0])

    @unittest.skipUnless(sys.platform == "win32", "Windows directory junction check")
    def test_junctioned_receipt_directory_never_launches_codex(self):
        outside = Path(self.folder.name) / "outside"
        outside.mkdir()
        link = self.db_path.parent / "codex-artifacts"
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                capture_output=True, text=True)
        if result.returncode:
            self.skipTest("directory junctions unavailable")
        try:
            self.assertTrue(link.is_junction())
            self.assertFalse(link.is_symlink())
            state, token = self.credentials()
            with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
                self.assertEqual("unknown", execute(
                    self.db, self.user, self.handoff, self.workspace,
                    "codex-junction-001", state, token,
                    runner=lambda *a, **k: self.fail("must not launch into junction")))
            self.assertEqual([], list(outside.iterdir()))
        finally:
            link.rmdir()

    @unittest.skipUnless(sys.platform == "win32", "Windows directory junction check")
    def test_junctioned_receipt_is_not_verified(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("report")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-junction-verify-001", state, token, runner=fake_runner))
        link = self.db_path.parent / "codex-artifacts"
        outside = self.db_path.parent / "outside"
        link.rename(outside)
        try:
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                    capture_output=True, text=True)
            if result.returncode:
                self.skipTest("directory junctions unavailable")
            self.assertEqual("mismatch", verify_receipt(
                self.db, self.user, self.handoff, self.workspace))
        finally:
            if link.is_junction():
                link.rmdir()
            outside.rename(link)

    def test_detected_receipt_directory_link_never_launches_codex(self):
        state, token = self.credentials()
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"), \
                patch("runtime.router.codex_cli.Path.is_symlink",
                      autospec=True, side_effect=lambda path: path.name == "codex-artifacts"):
            self.assertEqual("unknown", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-link-check-001", state, token,
                runner=lambda *a, **k: self.fail("must not launch into linked directory")))
        self.assertEqual("unknown", self.db.execute(
            "SELECT status FROM codex_executions").fetchone()[0])
    def test_receipt_integrity_is_checked_without_trusting_claimed_completion(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                "unverified report", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-receipt-001", state, token, runner=fake_runner))
        stored = self.db.execute("SELECT * FROM codex_executions").fetchone()
        expected = self.db_path.parent / "codex-artifacts" / f"{stored['execution_id']}.txt"
        self.assertEqual(str(expected), stored["report_path"])
        self.assertFalse(expected.parent.is_symlink())
        self.assertFalse(expected.is_symlink())
        self.assertEqual(stored["report_sha256"], __import__("hashlib").sha256(
            expected.read_bytes()).hexdigest())
        self.assertEqual("verified", verify_receipt(
            self.db, self.user, self.handoff, self.workspace))
        from runtime.conversation.adapter import LocalMockAdapter
        from runtime.conversation.control import control_gateway
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {"owner": self.user, "other": "other-user"}, channel="cli"),))
        detail = gateway.receive("cli", {
            "message_id": "read-codex-receipt-owner", "sender_ref": "owner",
            "conversation_ref": "test", "text": f"委派详情 {self.handoff}",
            "received_at": "2026-10-16T00:00:00+00:00"})
        self.assertIn(str(expected), detail.text)
        self.assertIn(stored["report_sha256"], detail.text)
        self.assertIn("回执记录不代表文件完整性或任务完成", detail.text)
        self.assertIn("未发现 Git 改动", detail.text)
        other = gateway.receive("cli", {
            "message_id": "read-codex-receipt-other", "sender_ref": "other",
            "conversation_ref": "test", "text": f"委派详情 {self.handoff}",
            "received_at": "2026-10-16T00:00:01+00:00"})
        self.assertNotIn(str(expected), other.text)
        self.assertNotIn(stored["report_sha256"], other.text)
        from runtime.cli.__main__ import command_kind
        command = f"核验委派回执 {self.handoff}"
        self.assertEqual("read", command_kind(command))
        checked = gateway.receive("cli", {
            "message_id": "verify-codex-receipt-owner", "sender_ref": "owner",
            "conversation_ref": "test", "text": command,
            "received_at": "2026-10-16T00:00:02+00:00"})
        self.assertIn("本地回执完整性：verified", checked.text)
        self.assertIn("未发现 Git 改动", checked.text)
        denied = gateway.receive("cli", {
            "message_id": "verify-codex-receipt-other", "sender_ref": "other",
            "conversation_ref": "test", "text": command,
            "received_at": "2026-10-16T00:00:03+00:00"})
        self.assertNotIn("verified", denied.text)
        binding_path = Path(self.folder.name) / "binding.json"
        sid = "S-1-5-21-123-456-789-1001"
        binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": self.user}),
                                encoding="utf-8")
        args = ["--db", str(self.db_path), "--binding", str(binding_path),
                "--workspace", str(self.workspace), "--handoff", self.handoff,
                "--verify-receipt"]
        with patch("runtime.router.codex_cli.windows_sid", return_value=sid), \
                redirect_stdout(StringIO()) as output:
            self.assertEqual(0, main(args))
        self.assertIn("verified", output.getvalue())
        row = self.db.execute("SELECT report_path FROM codex_executions").fetchone()
        Path(row["report_path"]).write_text("modified report", encoding="utf-8")
        self.assertEqual("mismatch", verify_receipt(
            self.db, self.user, self.handoff, self.workspace))
        tampered = gateway.receive("cli", {
            "message_id": "verify-codex-receipt-tampered", "sender_ref": "owner",
            "conversation_ref": "test", "text": command,
            "received_at": "2026-10-16T00:00:04+00:00"})
        self.assertIn("本地回执完整性：mismatch", tampered.text)
        Path(row["report_path"]).unlink()
        self.assertEqual("missing", verify_receipt(
            self.db, self.user, self.handoff, self.workspace))
        ScopeStore(self.db).select(self.user, None)
        with self.assertRaisesRegex(ValueError, "current project"):
            verify_receipt(self.db, self.user, self.handoff, self.workspace)

    def test_receipt_metadata_repair_restores_early_development_rows(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                "report", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-repair-001", state, token, runner=fake_runner)
        self.db.execute("""UPDATE codex_executions SET report_path=started_at,
            started_at=report_path""")
        from runtime.database.connection import MIGRATIONS
        self.db.executescript((MIGRATIONS / "0032_codex_receipt_metadata_repair.sql").read_text())
        self.assertEqual("verified", verify_receipt(
            self.db, self.user, self.handoff, self.workspace))

    def test_stale_preview_and_failure_never_start_twice(self):
        state, token = self.credentials()
        ScopeStore(self.db).save_memory(
            self.user, self.project.project_id, "Decision", "验收", "重新检查")
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-run-002", state, token)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])
        state, token = self.credentials()
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            failed = execute(self.db, self.user, self.handoff, self.workspace,
                             "codex-run-002", state, token,
                             runner=lambda *a, **k: SimpleNamespace(returncode=2))
            repeated = execute(self.db, self.user, self.handoff, self.workspace,
                               "codex-run-002", state, token,
                               runner=lambda *a, **k: self.fail("must not launch twice"))
        self.assertEqual(("failed", "failed"), (failed, repeated))
        self.assertEqual("blocked", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).progress_status(
                self.user, self.task.task_id[:8]))
        self.assertIn("执行失败或效果未知", AgentRouter(self.db).advise(
            self.user, self.project.project_id, self.task.task_id[:8]))
        next_state, next_token = self.credentials()
        with self.assertRaisesRegex(ValueError, "already has an execution"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-run-003", next_state, next_token)
        self.assertEqual("ready", AgentRouter(self.db).detail(
            self.user, self.project.project_id, self.handoff)["status"])
        with self.assertRaisesRegex(ValueError, "current project"):
            execute(self.db, "stranger", self.handoff, self.workspace,
                    "codex-run-003", state, token)


    def test_unknown_result_stays_claimed_and_visible_in_shared_detail(self):
        from runtime.conversation.adapter import LocalMockAdapter
        from runtime.conversation.control import control_gateway

        state, token = self.credentials()
        def interrupted(*args, **kwargs):
            raise subprocess.TimeoutExpired("codex", 1800)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("unknown", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-run-004", state, token, runner=interrupted))
        response = control_gateway(self.db, (LocalMockAdapter(
            {"S-1-5-21-1-2-3-1001": self.user}, channel="cli"),)).receive("cli", {
                "message_id": "read-codex-detail", "sender_ref": "S-1-5-21-1-2-3-1001",
                "conversation_ref": "test", "text": f"委派详情 {self.handoff}",
                "received_at": "2026-10-16T00:00:00+00:00"})
        self.assertIn("Codex 执行回执：unknown", response.text)
        self.assertEqual("needs_verification", GoalTaskStore(
            self.db, GoalStore(self.db, self.project.project_id)).progress_status(
                self.user, self.task.task_id[:8]))
        self.assertIn("执行失败或效果未知", AgentRouter(self.db).advise(
            self.user, self.project.project_id, self.task.task_id[:8]))
        self.assertEqual("ready", AgentRouter(self.db).detail(
            self.user, self.project.project_id, self.handoff)["status"])
        self.assertEqual("unknown", execute(self.db, self.user, self.handoff,
                         self.workspace, "codex-run-004", state, token,
                         runner=lambda *a, **k: self.fail("must not retry unknown")))

    def test_cancelled_handoff_cannot_be_marked_returned(self):
        state, token = self.credentials()
        def cancelled_runner(argv, **kwargs):
            report = Path(argv[argv.index("--output-last-message") + 1])
            report.write_text("unverified result", encoding="utf-8")
            self.assertTrue(AgentRouter(self.db).cancel(
                self.user, self.project.project_id, self.handoff))
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("unknown", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-cancelled-001", state, token, runner=cancelled_runner))
        row = self.db.execute("SELECT status,report_sha256 FROM codex_executions").fetchone()
        self.assertEqual("unknown", row["status"])
        self.assertIsNone(row["report_sha256"])
        advice = AgentRouter(self.db).advise(self.user, self.project.project_id, self.task.task_id[:8])
        self.assertIn("取消的 Codex 执行结果未知", advice)
        self.assertIn(self.handoff, advice)

    def test_monitored_process_can_complete_while_handoff_remains_ready(self):
        command = [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(0)"]
        self.assertEqual(0, _run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff))

    def test_monitored_process_can_find_stephen_python(self):
        command = [sys.executable, "-c", (
            "import os, pathlib, shutil, sys; sys.stdin.read(); "
            "expected = pathlib.Path(sys.executable).parent; "
            "actual = shutil.which('python'); "
            "sys.exit(0 if actual and pathlib.Path(actual).parent == expected else 3)")]
        self.assertEqual(0, _run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff))

    def test_monitored_process_receives_chinese_handoff_as_utf8(self):
        package = "中文交接"
        expected = package.encode("utf-8")
        command = [sys.executable, "-c", (
            f"import sys; sys.exit(0 if sys.stdin.buffer.read() == {expected!r} else 3)")]
        self.assertEqual(0, _run_monitored(
            command, package, str(self.db_path), self.user,
            self.project.project_id, self.handoff))

    def test_running_process_stops_when_handoff_is_cancelled(self):
        result = []
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        thread = threading.Thread(target=lambda: result.append(_run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff)))
        thread.start()
        try:
            time.sleep(0.8)
            self.assertTrue(AgentRouter(self.db).cancel(
                self.user, self.project.project_id, self.handoff))
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive(), "cancelled process must stop promptly")
            self.assertEqual([None], result)
        finally:
            if thread.is_alive():
                thread.join(timeout=35)

    def test_running_process_stops_when_project_is_archived(self):
        result = []
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        thread = threading.Thread(target=lambda: result.append(_run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff)))
        thread.start()
        try:
            time.sleep(0.8)
            self.assertTrue(ScopeStore(self.db).archive(self.user, self.project.project_id))
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive(), "archived project must stop running Codex")
            self.assertEqual([None], result)
            self.assertEqual("cancelled", self.db.execute(
                "SELECT status FROM agent_handoffs WHERE substr(handoff_id,1,8)=?",
                (self.handoff,)).fetchone()[0])
        finally:
            if thread.is_alive():
                thread.join(timeout=35)

    def test_running_process_stops_when_project_becomes_sensitive(self):
        result = []
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        thread = threading.Thread(target=lambda: result.append(_run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff)))
        thread.start()
        try:
            time.sleep(0.8)
            self.assertTrue(ScopeStore(self.db).set_sensitivity(
                self.user, self.project.project_id, "sensitive"))
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive(), "sensitive project must stop running Codex")
            self.assertEqual([None], result)
            self.assertEqual("cancelled", AgentRouter(self.db).detail(
                self.user, self.project.project_id, self.handoff)["status"])
        finally:
            if thread.is_alive():
                thread.join(timeout=35)

    @unittest.skipUnless(sys.platform == "win32", "Windows process tree check")
    def test_cancel_stops_spawned_child_process(self):
        marker = Path(self.folder.name) / "child.pid"
        survivor = Path(self.folder.name) / "child-survived.txt"
        child_code = ("import time; from pathlib import Path; time.sleep(2); "
                      f"Path({str(survivor)!r}).write_text('survived'); time.sleep(30)")
        parent_code = ("import subprocess,sys,time; from pathlib import Path; "
                       f"p=subprocess.Popen([sys.executable,'-c',{child_code!r}]); "
                       f"Path({str(marker)!r}).write_text(str(p.pid)); time.sleep(30)")
        result = []
        thread = threading.Thread(target=lambda: result.append(_run_monitored(
            [sys.executable, "-c", parent_code], "prompt", str(self.db_path),
            self.user, self.project.project_id, self.handoff)))
        thread.start()
        child_pid = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    child_pid = int(marker.read_text())
                    break
                except (FileNotFoundError, ValueError):
                    time.sleep(0.05)
            self.assertIsNotNone(child_pid, "parent must spawn a child")
            with patch("runtime.router.codex_cli.subprocess.run",
                       side_effect=PermissionError("taskkill denied")) as fallback:
                self.assertTrue(AgentRouter(self.db).cancel(
                    self.user, self.project.project_id, self.handoff))
                thread.join(timeout=8)
                self.assertFalse(thread.is_alive())
                self.assertEqual([None], result)
                fallback.assert_not_called()
            time.sleep(2.5)
            self.assertFalse(survivor.exists(), "child must not outlive cancellation")
        finally:
            if child_pid is not None:
                subprocess.run(["taskkill", "/PID", str(child_pid), "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               check=False)
            if thread.is_alive():
                thread.join(timeout=35)

    def test_running_process_stops_when_goal_is_paused(self):
        result = []
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        thread = threading.Thread(target=lambda: result.append(_run_monitored(
            command, "prompt", str(self.db_path), self.user,
            self.project.project_id, self.handoff)))
        thread.start()
        try:
            time.sleep(0.8)
            goal = GoalStore(self.db, self.project.project_id).list(self.user)[0]
            self.assertIsNotNone(GoalStore(self.db, self.project.project_id).pause(
                self.user, goal.goal_id[:8]))
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive(), "paused Goal must stop Codex promptly")
            self.assertEqual([None], result)
        finally:
            if thread.is_alive():
                thread.join(timeout=35)

    def test_command_line_preview_checks_windows_binding(self):
        binding_path = Path(self.folder.name) / "binding.json"
        sid = "S-1-5-21-123-456-789-1001"
        binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": self.user}),
                                encoding="utf-8")
        args = ["--db", str(self.db_path), "--binding", str(binding_path),
                "--workspace", str(self.workspace), "--handoff", self.handoff, "--preview"]
        output = StringIO()
        with patch("runtime.router.codex_cli.windows_sid", return_value=sid), \
                redirect_stdout(output):
            self.assertEqual(0, main(args))
        self.assertIn("--confirm", output.getvalue())
        with patch("runtime.router.codex_cli.windows_sid", return_value="S-1-5-21-123-456-789-1002"), \
                redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                main(args)
        self.assertEqual(2, error.exception.code)

    def test_task_detail_states_when_handoff_has_no_registered_delivery(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("no delivery", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(self.db, self.user, self.handoff, self.workspace,
                                                  "codex-no-delivery", state, token, runner=fake_runner))
        self.assertTrue(AgentRouter(self.db).record_return(
            self.user, self.project.project_id, self.handoff, "未生成文件"))
        from runtime.goals.gateway import GoalGateway
        detail = GoalGateway(SimpleNamespace(harness=None),
                             GoalStore(self.db, self.project.project_id))._handle_task(
                                 self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
        self.assertIn("委派产物：尚无登记的可访问交付", detail)
        self.assertIn("回执不代表交付", detail)

    def test_artifact_requires_source_integrity_and_separate_user_evidence(self):
        (self.workspace / "unchanged.txt").write_text("existing file", encoding="utf-8")
        (self.workspace / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "unchanged.txt", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit",
                        "-qm", "baseline"], check=True)
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("exit report", encoding="utf-8")
            (self.workspace / "delivery.txt").write_text("verified delivery", encoding="utf-8")
            (self.workspace / "ignored.txt").write_text("ignored delivery", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(self.db, self.user, self.handoff, self.workspace,
                                                  "codex-artifact-001", state, token, runner=fake_runner))
        router = AgentRouter(self.db)
        store = AgentArtifactStore(self.db)
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        self.assertTrue(router.record_return(self.user, self.project.project_id, self.handoff, "待核对交付"))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "../delivery.txt"))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, (self.workspace / "delivery.txt").as_posix()))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, ".GIT/config"))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "unchanged.txt"))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "ignored.txt"))
        outside = self.db_path.parent / "outside.txt"
        outside.write_text("external", encoding="utf-8")
        try:
            (self.workspace / "redirect.txt").symlink_to(outside)
        except (OSError, NotImplementedError):
            pass
        else:
            self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "redirect.txt"))
        baseline = self.db.execute(
            "SELECT base_revision FROM codex_execution_baselines").fetchone()[0]
        self.assertEqual(40, len(baseline))
        self.db.execute("DELETE FROM codex_execution_baselines")
        from runtime.router.codex_cli import git_change_status
        self.assertIn("历史执行未记录 Git 起点", git_change_status(
            self.db, self.user, self.project.project_id,
            router.detail(self.user, self.project.project_id, self.handoff)["handoff_id"]))
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "delivery.txt"))
        execution_id = self.db.execute("SELECT execution_id FROM codex_executions").fetchone()[0]
        self.db.execute("INSERT INTO codex_execution_baselines VALUES (?,?)",
                        (execution_id, baseline))
        artifact = store.register(self.user, self.project.project_id, self.handoff, "delivery.txt")
        self.assertIsNotNone(artifact)
        from runtime.conversation.adapter import LocalMockAdapter
        from runtime.conversation.control import control_gateway
        gateway = control_gateway(self.db, (LocalMockAdapter({"device": self.user}, channel="wecom"),))
        linked = gateway.receive("wecom", {
            "message_id": "artifact-source-wording", "sender_ref": "device",
            "conversation_ref": "test", "text": f"登记委派产物 {self.handoff}：delivery.txt",
            "received_at": "2026-10-30T00:00:00+00:00"})
        self.assertEqual("completed", linked.status)
        self.assertIn("文件作者、代码与测试仍待独立核验", linked.text)
        self.assertNotIn("来源与回执已核对", linked.text)
        from runtime.cli.__main__ import preview_control
        register_preview = preview_control(
            self.db, self.user, f"登记委派产物 {self.handoff}：delivery.txt")
        self.assertIn("文件作者、代码与测试仍需独立核验", register_preview[3])
        preview_text = preview_control(
            self.db, self.user, f"核验委派产物 {artifact}：已核对代码与测试")
        self.assertIn(self.task.task_id[:8], preview_text[3])
        self.assertIn("delivery.txt", preview_text[3])
        from runtime.goals.gateway import GoalGateway
        from runtime.web.__main__ import WebControlApp
        detail = GoalGateway(SimpleNamespace(harness=None),
                             GoalStore(self.db, self.project.project_id))._handle_task(
                                 self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
        self.assertIn(f"委派产物 {artifact}", detail)
        self.assertIn("回执完整性：verified", detail)
        recorded_hash = self.db.execute(
            "SELECT sha256 FROM agent_artifacts WHERE substr(artifact_id,1,8)=?",
            (artifact,)).fetchone()[0]
        self.assertIn(f"SHA-256：{recorded_hash}", detail)
        config = {"user_ref": self.user, "password_salt": "11" * 16,
                  "password_hash": "22" * 32, "session_key": "33" * 32}
        web = WebControlApp(self.db_path, config)
        statuses = []
        page = b"".join(web({"PATH_INFO": "/", "REQUEST_METHOD": "GET",
                             "HTTP_COOKIE": web._cookie().split(";", 1)[0]},
                            lambda status, headers: statuses.append(status))).decode("utf-8")
        self.assertEqual(["200 OK"], statuses)
        self.assertIn(f"产物 {artifact}", page)
        self.assertIn("回执 verified", page)
        self.assertIn(recorded_hash[:12], page)
        from runtime.scope.context import ProjectContextBuilder
        context = ProjectContextBuilder(ScopeStore(self.db)).build(
            self.user, self.project.project_id, self.task.title)
        linked = context["goals"][0]["tasks"][0]["artifacts"]
        self.assertEqual(artifact, linked[0]["artifact_id"][:8])
        self.assertEqual("待人工核验代码/测试", linked[0]["status"])
        self.assertNotIn("verified delivery", str(context))
        compact = ProjectContextBuilder(ScopeStore(self.db), max_chars=700).build(
            self.user, self.project.project_id, self.task.title)
        self.assertLessEqual(len(json.dumps(compact, ensure_ascii=False)), 700)
        self.assertTrue(compact["truncated"])
        self.assertEqual(artifact, store.register(self.user, self.project.project_id, self.handoff, "delivery.txt"))
        self.assertFalse(store.review("other-user", self.project.project_id, artifact, "核对代码测试"))
        second = ScopeStore(self.db).create(self.user, "Other")
        ScopeStore(self.db).select(self.user, second.project_id)
        from runtime.scope.context import ProjectContextBuilder
        with self.assertRaisesRegex(ValueError, "current project"):
            ProjectContextBuilder(ScopeStore(self.db)).build(
                self.user, self.project.project_id, self.task.title)
        other_context = ProjectContextBuilder(ScopeStore(self.db)).build(
            self.user, second.project_id, self.task.title)
        self.assertEqual([], other_context["goals"])
        self.assertNotIn(artifact, str(other_context))
        self.assertFalse(store.review(self.user, self.project.project_id, artifact, "核对代码测试"))
        ScopeStore(self.db).select(self.user, self.project.project_id)
        self.assertTrue(tasks.start(self.user, self.task.task_id[:8]))
        evidence = tasks.add_user_evidence(self.user, self.task.task_id[:8], "人工核对交付")
        self.assertFalse(router.review_return(self.user, self.project.project_id,
                                              self.handoff, True, "通过", evidence.evidence_id[:8]))
        self.assertTrue(store.review(self.user, self.project.project_id, artifact, "已核对代码与测试"))
        (self.workspace / "delivery.txt").write_text("modified", encoding="utf-8")
        self.assertEqual("已失效：产物已变化", store.for_task(self.user, self.project.project_id,
                                                        self.task.task_id[:8])[0][1])
        changed_detail = GoalGateway(SimpleNamespace(harness=None),
                                     GoalStore(self.db, self.project.project_id))._handle_task(
                                         self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
        self.assertIn("人工代码/测试核验：历史已记录，当前失效", changed_detail)
        changed_page = b"".join(web({"PATH_INFO": "/", "REQUEST_METHOD": "GET",
                                     "HTTP_COOKIE": web._cookie().split(";", 1)[0]},
                                    lambda status, headers: None)).decode("utf-8")
        self.assertIn("人工核验：历史已记录，当前失效", changed_page)
        self.assertFalse(router.review_return(self.user, self.project.project_id,
                                              self.handoff, True, "通过", evidence.evidence_id[:8]))
        (self.workspace / "delivery.txt").write_text("verified delivery", encoding="utf-8")
        self.assertEqual("已失效：产物已变化", store.for_task(
            self.user, self.project.project_id, self.task.task_id[:8])[0][1])
        invalidation = self.db.execute(
            "SELECT invalid_reason,invalidated_at FROM agent_artifacts WHERE artifact_id LIKE ?",
            (artifact + "%",)).fetchone()
        self.assertEqual("产物已变化", invalidation["invalid_reason"])
        self.assertIsNotNone(invalidation["invalidated_at"])
        self.assertIsNone(store.register(self.user, self.project.project_id,
                                         self.handoff, "delivery.txt"))
        self.assertFalse(router.review_return(self.user, self.project.project_id,
                                              self.handoff, True, "通过", evidence.evidence_id[:8]))
        (self.workspace / "delivery.txt").write_text("verified delivery v2", encoding="utf-8")
        replacement_after_change = store.register(
            self.user, self.project.project_id, self.handoff, "delivery.txt")
        self.assertIsNotNone(replacement_after_change)
        self.assertNotEqual(artifact, replacement_after_change)
        self.assertTrue(store.review(self.user, self.project.project_id,
                                     replacement_after_change, "核对新内容和测试"))
        artifact = replacement_after_change
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             self.handoff, True, "通过", evidence.evidence_id[:8]))
        self.assertTrue(tasks.complete(self.user, self.task.task_id[:8])[0])
        self.assertIsNone(tasks.start(self.user, self.task.task_id[:8]))
        dependent = tasks.create(self.user, self.task.goal_id[:8], "后续任务", "核对前置")
        self.assertTrue(tasks.add_dependency(self.user, dependent.task_id[:8], self.task.task_id[:8]))
        self.assertTrue(store.retract(self.user, self.project.project_id, artifact, "撤销旧产物"))
        history = self.db.execute(
            "SELECT review_note FROM agent_artifacts WHERE substr(artifact_id,1,8)=?",
            (artifact,)).fetchone()[0]
        self.assertIn("核对新内容和测试", history)
        self.assertIn("撤回：撤销旧产物", history)
        self.assertEqual("needs_verification", tasks.progress_status(self.user, self.task.task_id[:8]))
        self.assertIn("当前交接产物或证据待核验", router.advise(
            self.user, self.project.project_id, self.task.task_id[:8]))
        self.assertIsNone(tasks.start(self.user, dependent.task_id[:8]))
        context = ProjectContextBuilder(ScopeStore(self.db)).build(
            self.user, self.project.project_id, self.task.title)
        self.assertIn("已撤回", [item["status"] for item in
                                  context["goals"][0]["tasks"][0]["artifacts"]])
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "delivery.txt"))
        self.assertEqual("needs_verification", router.detail(
            self.user, self.project.project_id, self.handoff)["status"])
        (self.workspace / "delivery.txt").write_text("revised delivery", encoding="utf-8")
        replacement = store.register(self.user, self.project.project_id,
                                     self.handoff, "delivery.txt")
        self.assertIsNotNone(replacement)
        self.assertNotEqual(artifact, replacement)
        self.assertTrue(store.review(self.user, self.project.project_id,
                                     replacement, "重新核对代码测试"))
        self.assertFalse(router.review_return(
            self.user, self.project.project_id, self.handoff, True,
            "旧用户证据不能复用", evidence.evidence_id[:8]))
        newer = tasks.add_user_evidence(self.user, self.task.task_id[:8],
                                        "我已重新核对修订产物")
        self.assertIsNotNone(newer)
        self.assertTrue(router.review_return(
            self.user, self.project.project_id, self.handoff, True,
            "新产物与业务证据均已重新核对", newer.evidence_id[:8]))
        self.assertEqual("completed", tasks.progress_status(self.user, self.task.task_id[:8]))
        self.assertIsNotNone(tasks.start(self.user, dependent.task_id[:8]))
        self.assertTrue(store.retract(self.user, self.project.project_id,
                                      replacement, "后续又撤回修订产物"))
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             self.handoff, False, "最终驳回交付"))
        rejected = router.detail(self.user, self.project.project_id, self.handoff)
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual(newer.evidence_id, rejected["verification_evidence_id"])
        self.assertIn("新产物与业务证据均已重新核对", rejected["verification_note"])
        self.assertIn("最终驳回交付", rejected["verification_note"])
        self.assertEqual("needs_verification", tasks.progress_status(
            self.user, self.task.task_id[:8]))
        restart_command = f"开始目标任务 {self.task.task_id[:8]}"
        detail = GoalGateway(SimpleNamespace(harness=None),
                             GoalStore(self.db, self.project.project_id))._handle_task(
                                 self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
        self.assertIn(restart_command, detail)
        self.assertIn(restart_command, router.advise(
            self.user, self.project.project_id, self.task.task_id[:8]))
        page = b"".join(web({"PATH_INFO": "/", "REQUEST_METHOD": "GET",
                             "HTTP_COOKIE": web._cookie().split(";", 1)[0]},
                            lambda status, headers: None)).decode("utf-8")
        self.assertIn(restart_command, page)
        with patch.object(GoalStore, "is_completed", return_value=True):
            self.assertIsNone(tasks.start(self.user, self.task.task_id[:8]))
            terminal_detail = GoalGateway(SimpleNamespace(harness=None),
                                          GoalStore(self.db, self.project.project_id))._handle_task(
                                              self.user, f"目标任务详情 {self.task.task_id[:8]}")[1]
            self.assertNotIn(restart_command, terminal_detail)
            terminal_page = b"".join(web({"PATH_INFO": "/", "REQUEST_METHOD": "GET",
                                           "HTTP_COOKIE": web._cookie().split(";", 1)[0]},
                                          lambda status, headers: None)).decode("utf-8")
            self.assertNotIn(restart_command, terminal_page)
        self.assertIsNotNone(tasks.start(self.user, self.task.task_id[:8]))
        subprocess.run(["git", "-C", str(self.workspace), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "old-delivery"],
                       check=True)
        next_handoff, code, *_ = router.preview(
            self.user, self.project.project_id, self.task.task_id[:8], "Codex")
        self.assertIsNotNone(router.confirm(self.user, self.project.project_id, code))
        next_short = next_handoff[:8]
        state = control_revision(self.db, self.user)
        token = preview(self.db, self.user, next_short, self.workspace).rsplit("--confirm ", 1)[1]

        def replacement_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                "replacement delivered", encoding="utf-8")
            (self.workspace / "rescue.txt").write_text("new delivery", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(self.db, self.user, next_short,
                                                  self.workspace, "codex-recovery-001",
                                                  state, token, runner=replacement_runner))
        self.assertTrue(router.record_return(self.user, self.project.project_id,
                                             next_short, "新交付待核验"))
        rescue = store.register(self.user, self.project.project_id, next_short, "rescue.txt")
        self.assertIsNotNone(rescue)
        self.assertTrue(store.review(self.user, self.project.project_id, rescue, "核对新代码和测试"))
        fresh = tasks.add_user_evidence(self.user, self.task.task_id[:8], "新交付已独立核对")
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             next_short, True, "新交付通过", fresh.evidence_id[:8]))
        self.assertIsNotNone(tasks.complete(self.user, self.task.task_id[:8])[0])
        self.assertEqual("completed", tasks.progress_status(self.user, self.task.task_id[:8]))
        self.assertIsNone(tasks.start(self.user, self.task.task_id[:8]))
        self.assertTrue(ScopeStore(self.db).archive(self.user, self.project.project_id))
        from runtime.conversation.control import ControlAgent
        from runtime.scope.gateway import ScopeGateway
        agent = ControlAgent(self.db)
        gateway = ScopeGateway(GoalGateway(agent, GoalStore(self.db)), ScopeStore(self.db))
        session = gateway.create_session(self.user)
        archived = gateway.interactive(
            session, self.user,
            f"查看归档项目任务详情 {self.project.project_id[:8]} {self.task.task_id[:8]}")
        self.assertEqual("completed", archived.state)
        self.assertIn(f"产物 {artifact}", archived.text)
        self.assertIn(f"SHA-256：{recorded_hash}", archived.text)
        self.assertIn("当前文件与回执未重新核验", archived.text)
        other_session = gateway.create_session("other-user")
        denied = gateway.interactive(
            other_session, "other-user",
            f"查看归档项目任务详情 {self.project.project_id[:8]} {self.task.task_id[:8]}")
        self.assertEqual("waiting_input", denied.state)
        self.assertNotIn(recorded_hash, denied.text)

    def test_changed_accepted_artifact_reopens_existing_pending_reference(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                "two deliverables", encoding="utf-8")
            (self.workspace / "first.txt").write_text("first", encoding="utf-8")
            (self.workspace / "second.txt").write_text("second", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(self.db, self.user, self.handoff,
                                                  self.workspace, "codex-change-001",
                                                  state, token, runner=fake_runner))
        router = AgentRouter(self.db)
        store = AgentArtifactStore(self.db)
        tasks = GoalTaskStore(self.db, GoalStore(self.db, self.project.project_id))
        self.assertTrue(router.record_return(self.user, self.project.project_id,
                                             self.handoff, "两份产物待核验"))
        first = store.register(self.user, self.project.project_id, self.handoff, "first.txt")
        second = store.register(self.user, self.project.project_id, self.handoff, "second.txt")
        self.assertTrue(store.review(self.user, self.project.project_id, first, "核对第一份"))
        self.assertIsNotNone(tasks.start(self.user, self.task.task_id[:8]))
        old = tasks.add_user_evidence(self.user, self.task.task_id[:8], "我核对第一份产物")
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             self.handoff, True, "通过", old.evidence_id[:8]))
        self.assertIsNotNone(tasks.complete(self.user, self.task.task_id[:8])[0])
        (self.workspace / "first.txt").write_text("first changed later", encoding="utf-8")
        self.assertEqual("needs_verification", tasks.progress_status(
            self.user, self.task.task_id[:8]))
        self.assertEqual(second, store.register(
            self.user, self.project.project_id, self.handoff, "second.txt"))
        self.assertEqual("needs_verification", router.detail(
            self.user, self.project.project_id, self.handoff)["status"])
        self.assertTrue(store.review(self.user, self.project.project_id, second,
                                     "重新核对第二份"))
        self.assertFalse(router.review_return(self.user, self.project.project_id,
                                              self.handoff, True, "旧证据不能复用", old.evidence_id[:8]))
        fresh = tasks.add_user_evidence(self.user, self.task.task_id[:8],
                                        "我重新核对第二份产物")
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             self.handoff, True, "复核通过", fresh.evidence_id[:8]))
        self.assertEqual("completed", tasks.progress_status(self.user, self.task.task_id[:8]))

    def test_artifact_rejects_git_index_query_error(self):
        (self.workspace / "new.txt").write_text("delivery", encoding="utf-8")
        real_run = subprocess.run

        def git_with_broken_index(argv, **kwargs):
            if "ls-files" in argv:
                return subprocess.CompletedProcess(argv, 128, b"", b"index unavailable")
            return real_run(argv, **kwargs)

        with patch("runtime.router.artifacts.subprocess.run", side_effect=git_with_broken_index):
            self.assertFalse(AgentArtifactStore._changed_since_baseline(
                self.workspace, "new.txt", "unborn"))

    def test_artifact_accepts_committed_change_since_execution_baseline(self):
        tracked = self.workspace / "work.txt"
        tracked.write_text("before", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "work.txt"], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"], check=True)
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text(
                "completed commit", encoding="utf-8")
            tracked.write_text("after", encoding="utf-8")
            subprocess.run(["git", "-C", str(self.workspace), "add", "work.txt"], check=True)
            subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit",
                            "-qm", "delivery"], check=True)
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(
                self.db, self.user, self.handoff, self.workspace,
                "codex-committed-001", state, token, runner=fake_runner))
        router = AgentRouter(self.db)
        self.assertTrue(router.record_return(self.user, self.project.project_id,
                                             self.handoff, "提交已回传"))
        from runtime.router.codex_cli import git_change_status
        self.assertIn("有 Git 改动", git_change_status(
            self.db, self.user, self.project.project_id,
            router.detail(self.user, self.project.project_id, self.handoff)["handoff_id"]))
        store = AgentArtifactStore(self.db)
        artifact = store.register(self.user, self.project.project_id, self.handoff, "work.txt")
        self.assertIsNotNone(artifact)
        self.assertEqual("待人工核验代码/测试", store.for_task(
            self.user, self.project.project_id, self.task.task_id[:8])[0][1])

    def test_natural_artifact_review_and_retraction_share_confirmation(self):
        from runtime.cli.__main__ import execute as control_execute
        from runtime.conversation.adapter import LocalMockAdapter
        from runtime.conversation.control import control_gateway
        from runtime.scope.responder import project_model_identity

        (self.workspace / "base.txt").write_text("baseline", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(self.workspace), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"], check=True)
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("report", encoding="utf-8")
            (self.workspace / "delivery.txt").write_text("change", encoding="utf-8")
            (self.workspace / "other.txt").write_text("other change", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            self.assertEqual("returned", execute(self.db, self.user, self.handoff, self.workspace,
                                                  "codex-natural-artifact", state, token, runner=fake_runner))
        self.assertTrue(AgentRouter(self.db).record_return(
            self.user, self.project.project_id, self.handoff, "待核对交付"))
        store = AgentArtifactStore(self.db)
        artifact = store.register(self.user, self.project.project_id, self.handoff, "delivery.txt")
        self.assertIsNotNone(artifact)
        self.assertIsNotNone(store.register(
            self.user, self.project.project_id, self.handoff, "other.txt"))

        class Model:
            model_id = "intent-test"
            provider_id = "local-proxy"
            provider = SimpleNamespace(endpoint="http://127.0.0.1:8317/v1/chat/completions",
                                       api_key="test", model="intent-test")
            intent, value = "artifact_review", "我已检查代码和测试，结果符合标准"
            def complete_control_intent(self, data):
                return json.dumps({"intent": self.intent, "reference": artifact,
                                   "value": self.value, "criteria": ""})
        model = Model()
        scopes = ScopeStore(self.db)
        code = scopes.preview_model_access(self.user, self.project.project_id,
                                           project_model_identity(model))
        scopes.confirm_model_access(self.user, self.project.project_id,
                                    project_model_identity(model), code)
        phrase = f"产物 {artifact} 我已检查代码和测试，结果符合标准，请记录核验"
        cli, _ = control_execute(self.db, self.user, "device", phrase, None, None,
                                 response_model=model)
        self.assertIn("拟记录人工代码/测试核验", cli.text)
        self.assertIn(store._artifact(self.user, self.project.project_id, artifact)["sha256"], cli.text)
        self.assertEqual("pending", store._artifact(self.user, self.project.project_id, artifact)["status"])
        gateway = control_gateway(self.db, (LocalMockAdapter(
            {"device": self.user}, channel="wecom"),), response_model=model)
        def send(text, key):
            return gateway.receive("wecom", {"message_id": key, "sender_ref": "device",
                "conversation_ref": "artifact-review", "text": text,
                "received_at": "2026-10-30T00:00:00+00:00"})
        self.assertIn("拟记录人工代码/测试核验", send(phrase, "natural-review").text)
        self.assertIn("已记录独立的人工代码/测试核验", send("确认", "review-confirm").text)
        self.assertEqual("checked", store._artifact(self.user, self.project.project_id, artifact)["status"])
        model.intent, model.value = "artifact_retract", "这份交付不再适用"
        unclear = send("请撤回这份交付，这份交付不再适用", "retract-unclear")
        self.assertNotIn("拟撤回", unclear.text)
        withdrawn = send("请撤回 delivery.txt，这份交付不再适用", "retract-preview")
        self.assertIn("拟撤回", withdrawn.text)
        self.assertEqual("checked", store._artifact(self.user, self.project.project_id, artifact)["status"])
        self.assertIn("产物已撤回", send("确认", "retract-confirm").text)
        self.assertEqual("retracted", store._artifact(self.user, self.project.project_id, artifact)["status"])
        self.assertNotIn("产物已撤回", send("确认", "retract-repeat").text)

    def test_artifact_receipt_mismatch_and_rejected_handoff(self):
        state, token = self.credentials()
        def fake_runner(argv, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("initial report", encoding="utf-8")
            (self.workspace / "output.txt").write_text("content", encoding="utf-8")
            return SimpleNamespace(returncode=0)
        with patch("runtime.router.codex_cli.shutil.which", return_value="codex-test"):
            execute(self.db, self.user, self.handoff, self.workspace,
                    "codex-artifact-002", state, token, runner=fake_runner)
        router = AgentRouter(self.db)
        store = AgentArtifactStore(self.db)
        self.assertTrue(router.record_return(self.user, self.project.project_id, self.handoff, "需核验"))
        execution = self.db.execute("SELECT report_path FROM codex_executions WHERE handoff_id LIKE ?",
                                    (self.handoff + "%",)).fetchone()
        report = Path(execution["report_path"])
        report.write_text("tampered report", encoding="utf-8")
        self.assertIsNone(store.register(self.user, self.project.project_id, self.handoff, "output.txt"))
        report.write_text("initial report", encoding="utf-8")
        artifact = store.register(self.user, self.project.project_id, self.handoff, "output.txt")
        self.assertIsNotNone(artifact)
        self.assertTrue(router.review_return(self.user, self.project.project_id,
                                             self.handoff, False, "无效交付"))
        self.assertFalse(store.review(self.user, self.project.project_id, artifact, "核验"))
        self.assertEqual("来源已撤销", store.for_task(self.user, self.project.project_id,
                                                    self.task.task_id[:8])[0][1])

if __name__ == "__main__":
    unittest.main()





