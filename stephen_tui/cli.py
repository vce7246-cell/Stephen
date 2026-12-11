"""Interactive and plain-text entry points for the Stephen TUI."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import subprocess
import sys
import tomllib
from .agent import AgentSession, MockAgentSession
from .app import run_app
from .theme import ColorLevel, detect_color_level
from . import __version__


BANNER_SETTINGS = ("auto", "full", "compact", "minimal", "off")


def _git_branch(cwd: Path) -> str | None:
    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=2)
        return result.stdout.decode("utf-8").rstrip("\r\n")

    try:
        branch = git("branch", "--show-current")
        return branch or f"detached@{git('rev-parse', '--short', 'HEAD')}"
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        return None


def _configured_banner() -> str:
    for directory in (Path.cwd(), Path.home()):
        path = directory / ".stephen" / "config.toml"
        try:
            with path.open("rb") as file:
                config = tomllib.load(file)
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
        ui = config.get("ui", {})
        if not isinstance(ui, dict):
            raise ValueError(f"{path}: expected a TOML table for [ui]")
        if "banner" in ui:
            if ui["banner"] not in BANNER_SETTINGS:
                raise ValueError(f"{path}: ui.banner must be one of {', '.join(BANNER_SETTINGS)}")
            return ui["banner"]
    return "auto"


def _task_settings() -> dict:
    path = Path.home() / ".stephen" / "config.toml"
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError:
        return {}
    if "task" not in config:
        return {}
    from runtime.scope.files import _no_redirect
    _no_redirect(path)
    values = config["task"]
    required = ("proxy_config", "proxy_batch_id", "proxy_secret_store")
    if not isinstance(values, dict) or any(not isinstance(values.get(key), str) or not values[key].strip()
                                           for key in required):
        raise ValueError(f"{path}: [task] requires proxy_config, proxy_batch_id and proxy_secret_store")
    deepseek = ("deepseek_config", "deepseek_batch_id", "deepseek_secret_store", "deepseek_tokenizer_file")
    if any(key in values for key in deepseek) and not all(
            isinstance(values.get(key), str) and values[key].strip() for key in deepseek):
        raise ValueError(f"{path}: a DeepSeek route requires {', '.join(deepseek)}")
    for key in ("database", "binding", "proxy_config", "proxy_secret_store",
                "deepseek_config", "deepseek_secret_store", "deepseek_tokenizer_file"):
        if key in values and (not isinstance(values[key], str) or not Path(values[key]).is_absolute()):
            raise ValueError(f"{path}: task.{key} requires an absolute path")
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stephen", description="Start Stephen. Use /model to choose a reply model and reasoning effort.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--banner", choices=BANNER_SETTINGS)
    parser.add_argument("-p", "--print", dest="prompt", help="run a non-interactive plain-text prompt")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--mock", action="store_true", help="use the fixture-backed MockAgentSession")
    modes.add_argument("--real", action="store_true", help=argparse.SUPPRESS)
    modes.add_argument("--cliproxy", dest="real", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=Path, help="existing Harness database")
    parser.add_argument("--binding", type=Path, help="Windows account binding")
    parser.add_argument("--models-env", type=Path, help="model settings file for the configured session")
    args = parser.parse_args(argv)
    if args.prompt is not None and not args.mock:
        from runtime.cli.tui_project import is_project_control
        from runtime.cli.model_switch import requested_model
        if is_project_control(args.prompt) or requested_model(args.prompt):
            print("项目操作需要在同一交互会话内核对并确认。请启动 stephen。", file=sys.stderr)
            return 1
    banner = args.banner or "auto"
    if args.prompt is None and args.banner is None and detect_color_level() != ColorLevel.NONE:
        try:
            banner = _configured_banner()
        except ValueError as exc:
            parser.error(str(exc))
    with ExitStack() as resources:
        try:
            task = {} if args.mock else _task_settings()
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if task:
            args.db = args.db or (Path(task["database"]) if "database" in task else None)
            args.binding = args.binding or (Path(task["binding"]) if "binding" in task else None)
            if args.db is None or args.binding is None:
                parser.error("set task.database and task.binding or supply --db and --binding")
        configured = args.real or args.db is not None or args.binding is not None
        if configured:
            if args.mock:
                parser.error("--mock cannot use a Harness database or account binding")
            if args.db is None or args.binding is None:
                parser.error("the configured session requires --db and --binding")
            from runtime.cli.tui_session import open_real_session
            try:
                session = resources.enter_context(open_real_session(args.db, args.binding, args.models_env,
                                                                    task if args.prompt is None else None))
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                parser.error(str(exc))
        else:
            if args.models_env:
                parser.error("--models-env requires a configured session")
            if not args.mock and args.prompt is None and sys.stdin.isatty() and sys.stdout.isatty():
                print("当前为 Mock 演示。日常会话请配置用户 ~/.stephen/config.toml 的 [task]，"
                      "或使用已绑定的 --db 和 --binding。", file=sys.stderr)
            session = MockAgentSession(Path(__file__).resolve().parents[1] / "fixtures" / "basic.json")
        if args.prompt is not None:
            return asyncio.run(_print_prompt(session, args.prompt, report_errors=configured))
        cwd = Path.cwd()
        return run_app(session, cwd=cwd, banner_setting=banner,
                       branch=_git_branch(cwd))


async def _print_prompt(session: AgentSession, prompt: str, *, report_errors: bool = False) -> int:
    chunks = []
    async for event in session.send(prompt):
        if event["type"] == "text_delta":
            chunks.append(event["text"])
        elif event["type"] == "error" and report_errors and not chunks:
            print(event["message"], file=sys.stderr)
            return 1
    print("".join(chunks))
    return 0

