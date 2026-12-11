"""Isolated managed-state and Runner readiness tests; no production process is started."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from runtime.release.managed_state import atomic_json
from runtime.workflows import personal_briefing_dev


class ManagedStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "managed.json"

    def test_failed_replace_preserves_old_record_and_cleans_temporary_file(self):
        old = {"listener": {"Id": 5, "StartTicks": 50},
               "runner": {"Id": 7, "StartTicks": 70}}
        atomic_json(self.path, old)
        with patch("runtime.release.managed_state.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                atomic_json(self.path, {**old, "runner": {"Id": 9, "StartTicks": 90}})
        self.assertEqual(old, json.loads(self.path.read_text(encoding="utf-8")))
        self.assertEqual([], list(self.path.parent.glob(".managed.json-*")))

    def test_stale_record_can_be_replaced_after_safe_recovery(self):
        stale = {"listener": {"Id": 5, "StartTicks": 50},
                 "runner": {"Id": 7, "StartTicks": 70}}
        atomic_json(self.path, stale)
        replacement = {**stale, "runner": {"Id": 9, "StartTicks": 90}}
        process = subprocess.run(
            [sys.executable, "-m", "runtime.release.managed_state", "--path", str(self.path)],
            input=json.dumps(replacement), text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertEqual(replacement, json.loads(self.path.read_text(encoding="utf-8")))

    def test_invalid_input_does_not_replace_managed_record(self):
        atomic_json(self.path, {"runner": {"Id": 7, "StartTicks": 70}})
        process = subprocess.run(
            [sys.executable, "-m", "runtime.release.managed_state", "--path", str(self.path)],
            input="not json", text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(1, process.returncode)
        self.assertEqual("managed_state_write_failed", process.stderr.strip())
        self.assertEqual(7, json.loads(self.path.read_text(encoding="utf-8"))["runner"]["Id"])

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell required")
    def test_powershell_pipeline_writes_only_isolated_managed_state(self):
        script = ("$state=@{runner=@{Id=9;StartTicks=90};listener=@{Id=5;StartTicks=50}}; "
                  f"$state | ConvertTo-Json -Depth 4 | & '{sys.executable}' "
                  f"-m runtime.release.managed_state --path '{self.path}'; exit $LASTEXITCODE")
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(0, process.returncode, process.stderr)
        self.assertEqual(9, json.loads(self.path.read_text(encoding="utf-8"))["runner"]["Id"])


class RunnerStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.status = Path(self.temp.name) / "startup.json"
        self.args = ["runner", "--db", str(Path(self.temp.name) / "fake.sqlite3"),
                     "--workflow-grant-id", "fake-grant", "--startup-status-file", str(self.status)]

    def test_preflight_failure_reports_stage_without_starting_scheduler(self):
        with patch.object(sys, "argv", self.args), patch(
                "runtime.release.runner_startup.load_environment"), patch(
                "runtime.release.preflight.inspect", return_value={"ready": False}), patch.object(
                personal_briefing_dev, "tick") as tick:
            with self.assertRaises(RuntimeError):
                personal_briefing_dev.main()
        self.assertEqual("failed", json.loads(self.status.read_text())["state"])
        self.assertEqual("preflight", json.loads(self.status.read_text())["stage"])
        tick.assert_not_called()

    def _run_mocked_first_tick(self, *, fail=False, status_write_fails=False):
        config = SimpleNamespace(sender_users={"sender": "user"})
        database = Mock()
        repository = Mock()
        repository.one.return_value = {"timezone": "Asia/Shanghai"}
        with patch.object(sys, "argv", self.args), patch(
                "runtime.release.runner_startup.load_environment"), patch(
                "runtime.release.preflight.inspect", return_value={"ready": True}), patch.object(
                personal_briefing_dev.WeComConfig, "from_environment", return_value=config), patch.object(
                personal_briefing_dev, "model_client", return_value=object()), patch.object(
                personal_briefing_dev, "WeComAPI", return_value=object()), patch.object(
                personal_briefing_dev, "single_instance", return_value=nullcontext()), patch.object(
                personal_briefing_dev, "connect", return_value=database), patch(
                "runtime.database.connection.require_schema"), patch.object(
                personal_briefing_dev, "_schedule"), patch.object(
                personal_briefing_dev, "wecom_channel_registry", return_value=object()), patch.object(
                personal_briefing_dev, "Repository", return_value=repository), patch.object(
                personal_briefing_dev, "_active_capabilities", return_value=(None, None, None)), patch.object(
                personal_briefing_dev, "PersonalBriefingGateway", return_value=object()), patch.object(
                personal_briefing_dev, "HarnessStore", return_value=object()), patch.object(
                personal_briefing_dev, "tick", side_effect=RuntimeError("mock early exit") if fail else None
                ) as tick, patch("runtime.release.managed_state.atomic_json",
                                 side_effect=OSError("fake status write failure")
                                 if status_write_fails else atomic_json), patch.object(
                personal_briefing_dev.time, "sleep",
                                       side_effect=KeyboardInterrupt):
            if fail or status_write_fails:
                with self.assertRaises(OSError if status_write_fails else RuntimeError):
                    personal_briefing_dev.main()
            else:
                personal_briefing_dev.main()
        tick.assert_called_once()

    def test_runner_exits_before_ready_without_false_success(self):
        self._run_mocked_first_tick(fail=True)
        self.assertEqual({"state": "failed", "pid": os.getpid(), "stage": "tick"},
                         json.loads(self.status.read_text()))

    def test_ready_is_written_after_first_tick_only(self):
        self._run_mocked_first_tick()
        self.assertEqual("ready", json.loads(self.status.read_text())["state"])

    def test_status_write_failure_never_signals_ready(self):
        self._run_mocked_first_tick(status_write_fails=True)
        self.assertFalse(self.status.exists())


if __name__ == "__main__":
    unittest.main()
