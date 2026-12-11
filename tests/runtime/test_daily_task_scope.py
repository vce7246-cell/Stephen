import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.cli.task_scope import load_task_scope


class DailyTaskScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.repo = self.home / "project"
        self.repo.mkdir()
        (self.home / ".stephen").mkdir()
        (self.repo / "test_title.py").write_text("import unittest\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "test_title.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                        "commit", "-qm", "fixture"], cwd=self.repo, check=True)
        self.base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.project = "1" * 32
        self.config = dict(project_id=self.project, goal_id="2" * 32, base=self.base,
                           files=["title.py"], tests=["test_title"], timeout=30)
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)

    def write_config(self, path, **changes):
        fields = {**self.config, **changes}
        path.write_text("[task.scope]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in fields.items()),
                        encoding="utf-8")

    def test_uses_only_the_reviewed_project_and_commit(self):
        local = self.repo / ".stephen"
        local.mkdir()
        self.write_config(local / "config.toml")
        with self.assertRaises(ValueError):
            load_task_scope(self.project, self.repo)
        self.write_config(self.home / ".stephen" / "config.toml")
        self.assertEqual(("test_title",), load_task_scope(self.project, self.repo).tests)
        with self.assertRaises(ValueError):
            load_task_scope("3" * 32, self.repo)

    def test_changed_baseline_writable_tests_and_invalid_scopes_are_rejected(self):
        for changes in (dict(base="a" * 40), dict(files=["Test_Title.py"]), dict(tests=["absent"]),
                        dict(tests=["--help"]), dict(files=["../x.py"]), dict(timeout=0)):
            with self.subTest(changes=changes):
                self.write_config(self.home / ".stephen" / "config.toml", **changes)
                with self.assertRaises(ValueError):
                    load_task_scope(self.project, self.repo)
