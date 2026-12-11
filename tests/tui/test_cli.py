import asyncio
from contextlib import closing
from pathlib import Path
import subprocess
import sys

import pytest

from stephen_tui import cli
from stephen_tui.agent import MockAgentSession
from stephen_tui.app import StephenApp
from stephen_tui.banner import WelcomeBanner
from stephen_tui.cli import main
from stephen_tui.prompt_input import PromptInput
from stephen_tui.status import StatusBar


@pytest.fixture
def banner_files(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = tmp_path / "project"
    for directory in (home, project):
        (directory / ".stephen").mkdir(parents=True)
    monkeypatch.chdir(project)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    return [directory / ".stephen" / "config.toml" for directory in (home, project)]


def test_status_branch_on_each_mock_startup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    rows = []

    def run(app, **kwargs):
        async def inspect():
            assert isinstance(app.session, MockAgentSession)
            async with app.run_test(size=(100, 40)):
                rows.append(app.query_one(StatusBar).render_line(0).text.rstrip())
        asyncio.run(inspect())

    monkeypatch.setattr(StephenApp, "run", run)
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    assert main(["--mock", "--banner", "off"]) == 0
    git("init", "-q", "-b", "alpha")
    git("-c", "user.name=TUI", "-c", "user.email=tui@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "initial", "--allow-empty")
    subdir = tmp_path / "project"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert main(["--mock", "--banner", "off"]) == 0
    git("switch", "-qc", "feature/status")
    assert main(["--mock", "--banner", "off"]) == 0
    git("switch", "-q", "--detach")
    short = git("rev-parse", "--short", "HEAD")
    assert main(["--mock", "--banner", "off"]) == 0
    assert rows == [f"default (shift+tab)      {prefix}ctx — · $0.00" for prefix in
                    ("", "alpha · ", "feature/status · ", f"detached@{short} · ")]


def test_status_context_and_cost_from_usage_at_entry(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    reports = [
        {"inputTokens": 100, "outputTokens": 8, "cost": 0.04, "contextPercent": 23},
        {"inputTokens": 200, "outputTokens": 5, "cost": 0.12},
        {"inputTokens": 99, "outputTokens": 1, "cost": None, "contextPercent": 0},
    ]

    class UsageMock(MockAgentSession):
        def send(self, msg):
            return MockAgentSession([{"type": "usage", **reports[int(msg)]}, {"type": "done"}]).send(msg)

    monkeypatch.setattr(cli, "MockAgentSession", UsageMock)

    def run(app, **kwargs):
        async def inspect():
            async with app.run_test(size=(100, 40)) as pilot:
                bar = app.query_one(StatusBar)
                prompt = app.query_one(PromptInput)
                assert "ctx —" in bar.render_line(0).text
                for i, (ctx, cost) in enumerate([("23%", "$0.04"), ("—", "$0.12"), ("0%", "UNKNOWN")]):
                    prompt.set_value(str(i))
                    await pilot.press("enter")
                    assert f"ctx {ctx} · {cost}" in bar.render_line(0).text
                    prompt.set_value("/cost")
                    await pilot.press("enter")
                    report = reports[i]
                    summary = (f"输入 {report['inputTokens']} tokens · 输出 {report['outputTokens']} "
                               f"tokens · 费用 {cost}")

                    async def wait_for_summary():
                        while summary not in "\n".join(row.text for row in app.screen._compositor.render_strips()):
                            await pilot.pause()

                    await asyncio.wait_for(wait_for_summary(), timeout=3)
        asyncio.run(inspect())

    monkeypatch.setattr(StephenApp, "run", run)
    assert main(["--mock", "--banner", "off"]) == 0


@pytest.mark.parametrize(("user", "project", "args", "terminal", "expected"), [
    (None, None, [], "color", "full"),
    ("compact", None, [], "color", "compact"),
    ("compact", "[ui]", [], "color", "compact"),
    ("minimal", "off", [], "color", "off"),
    ("invalid", "auto", [], "color", "full"),
    ("minimal", "compact", ["--banner", "minimal"], "color", "minimal"),
    ("minimal", "invalid", ["--banner", "auto"], "color", "full"),
    ("off", "minimal", [], "NO_COLOR", "plain"),
    ("compact", "off", ["--banner", "full"], "dumb", "plain"),
])
def test_banner_config_at_entry(user, project, args, terminal, expected, banner_files, monkeypatch):
    for path, value in zip(banner_files, (user, project)):
        if value is not None:
            path.write_text("[ui]" if value == "[ui]" else f'[ui]\nbanner = "{value}"', encoding="utf-8")
    if terminal == "NO_COLOR":
        monkeypatch.setenv("NO_COLOR", "1")
    if terminal == "dumb":
        monkeypatch.setenv("TERM", "dumb")

    def run(app, **kwargs):
        async def inspect():
            assert isinstance(app.session, MockAgentSession)
            async with app.run_test(size=(100, 40)):
                banner = app.query_one(WelcomeBanner)
                assert banner.variant == expected
                assert banner.display == (expected != "off")
                lines = [strip.text.rstrip() for strip in app.screen._compositor.render_strips()]
                if expected == "plain":
                    assert "Stephen v0.1.0" in lines
                elif expected == "minimal":
                    assert ">_ Stephen v0.1.0" in lines
                else:
                    assert any("Tips:" in line for line in lines) == (expected == "full")
                    assert any("████████" in line for line in lines) == (expected != "off")
        asyncio.run(inspect())

    monkeypatch.setattr(StephenApp, "run", run)
    assert main(["--mock", *args]) == 0


@pytest.mark.parametrize(("layer", "contents", "problem"), [
    (0, "[ui", "Expected"),
    (1, '[ui]\nbanner = "plain"', "ui.banner"),
    (1, "[ui]\nbanner = 7", "ui.banner"),
])
def test_invalid_banner_config_names_file(layer, contents, problem, banner_files, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    path = banner_files[layer]
    path.write_text(contents, encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(["--mock"])
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert str(path) in captured.err and problem in captured.err
    assert captured.out == ""


def test_unused_invalid_banner_config_for_plain_and_print(banner_files, monkeypatch, capsys):
    banner_files[1].write_text("[ui", encoding="utf-8")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert main(["--mock"]) == 0
    assert capsys.readouterr().out == "Stephen v0.1.0\n"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert main(["--mock", "-p", "hello"]) == 0
    assert capsys.readouterr().out == "我先检查相关文件。\n"


@pytest.mark.parametrize("argv", [[], ["--mock"]])
def test_standalone_interactive_uses_mock(argv, monkeypatch):
    def run_app(session, **kwargs):
        assert isinstance(session, MockAgentSession)
        return 0

    monkeypatch.setattr(cli, "run_app", run_app)
    assert main(argv) == 0


def test_print_mode_outputs_plain_text(capsys):
    assert main(["-p", "hello"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "我先检查相关文件。\n"
    assert "\x1b[" not in captured.out


@pytest.mark.parametrize("print_mode", [False, True])
def test_real_entry_uses_persistent_session(tmp_path, monkeypatch, capsys, print_mode):
    from runtime.cli import tui_session
    from runtime.cli.agent_session import RealAgentSession
    from runtime.database.connection import connect, init_db

    database = tmp_path / "stephen.db"
    with closing(connect(database)) as db:
        init_db(db)
    binding = tmp_path / "account.json"
    binding.write_text('{"windows_sid":"S-1-5-21","user_ref":"local"}', encoding="utf-8")
    monkeypatch.setattr(tui_session, "windows_sid", lambda: "S-1-5-21")
    settings = tmp_path / "models.env"
    settings.write_text("PLANNER_MODEL=test\nRESPONSE_MODEL=test\n"
                        "STEPHEN_PRIMARY_ENDPOINT=http://127.0.0.1:1\n"
                        "STEPHEN_PRIMARY_API_KEY=test\n", encoding="utf-8")
    argv = ["--real", "--db", str(database), "--binding", str(binding), "--models-env", str(settings)]

    def run_app(session, **kwargs):
        assert isinstance(session, RealAgentSession)
        assert session.user_ref == "local"
        return 0

    monkeypatch.setattr(cli, "run_app", run_app)
    if print_mode:
        argv.extend(["-p", "hello"])
    assert main(argv) == 0
    with closing(connect(database)) as db:
        assert db.execute("SELECT user_ref FROM harness_sessions").fetchone()[0] == "local"
        if print_mode:
            assert db.execute("SELECT state FROM harness_tasks").fetchone()[0] == "blocked"
            assert capsys.readouterr().out == "当前问题没有有效的首选普通问答授权或超出允许范围。\n"


@pytest.mark.parametrize("argv", [["--mock", "--real"], ["--real"], ["--db", "unused"]])
def test_invalid_mode_configuration(argv):
    with pytest.raises(SystemExit) as error:
        main(argv)
    assert error.value.code == 2
