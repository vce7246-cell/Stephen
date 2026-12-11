"""Authenticated local control entrance for the existing scope and goal gateways."""

import argparse
import csv
import ctypes
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime.conversation.control import control_gateway
from runtime.conversation.control_commands import command_kind, preview_control
from runtime.conversation.adapter import LocalMockAdapter
from runtime.conversation.contracts import ConversationResponse
from runtime.cli.state import control_revision
from runtime.database.connection import connect, require_schema
from runtime.database.repositories import transaction
from runtime.scope.gateway import ScopeGateway
from runtime.scope.store import ScopeStore
from runtime.conversation.scope_intent import confirmation_intent, scope_command


_SID = re.compile(r"S-1-\d+(?:-\d+)+\Z")


def windows_sid():
    if os.name != "nt":
        raise RuntimeError("CLI requires Windows account authentication")
    # The OS utility reads the process token. Never take an identity from CLI arguments.
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise RuntimeError("cannot locate Windows system directory")
    executable = Path(buffer.value) / "whoami.exe"
    output = subprocess.run([str(executable), "/user", "/fo", "csv", "/nh"],
                            capture_output=True, check=True, text=True, errors="replace").stdout
    rows = list(csv.reader(output.splitlines()))
    if len(rows) != 1 or len(rows[0]) != 2 or not _SID.fullmatch(rows[0][1]):
        raise RuntimeError("cannot verify Windows account SID")
    return rows[0][1]


def binding(path, sid):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or set(data) != {"windows_sid", "user_ref"}
            or data["windows_sid"] != sid or not _SID.fullmatch(sid)
            or not isinstance(data["user_ref"], str)
            or not data["user_ref"].strip() or data["user_ref"] != data["user_ref"].strip()
            or len(data["user_ref"]) > 256
            or any(ord(char) < 32 for char in data["user_ref"])):
        raise ValueError("CLI account binding unavailable")
    return data["user_ref"]


def execute(db, user_ref, sender_ref, command, request_id, confirmed, *, channel="cli", expected_mode=None, expected_state=None, planner_model=None, planner_fallback=None, response_model=None, presentation=False,
            codex_executor=None, codex_plans=None):
    if not command.strip() or len(command) > 16000:
        raise ValueError("unsupported CLI control command")
    if (codex_executor is not None and presentation and confirmed is None and expected_mode is None
            and expected_state is None and (command_kind(command) in (None,'read') or confirmation_intent(command) or scope_command(command))):
        if request_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}",request_id):
            raise ValueError('invalid request ID')
        # The execution service commits its own claim before a process can start.
        # Never wrap a long execution in the CLI's control writer transaction.
        return _receive(db,user_ref,sender_ref,command,request_id,channel,None,None,
                        planner_model,planner_fallback,response_model,presentation,natural_control=True,
                        codex_executor=codex_executor,codex_plans=codex_plans)
    if (presentation and request_id is None and confirmed is None and expected_mode is None
            and expected_state is None and (confirmation_intent(command) or scope_command(command))):
        # Natural user input must still enter the session-bound ControlApproval path.
        with transaction(db):
            return _receive(db, user_ref, sender_ref, command, None, channel, None, None,
                            planner_model, planner_fallback, response_model, presentation, natural_control=True)
    kind = command_kind(command)
    if kind is None and not confirmed:
        kind = "natural"  # Interpretation never executes writes without a separate approval.
    if kind is None:
        raise ValueError("unsupported CLI control command")
    if kind == "write" and (not request_id or confirmed != command):
        raise ValueError("write requires --request-id and --confirm matching the exact command")
    if request_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
        raise ValueError("invalid request ID")
    if command == "状态版本":
        project = ScopeStore(db).current(user_ref)
        mode = f"项目｜{project.name}（{project.project_id}）" if project else "个人"
        return ConversationResponse("local-control", "状态版本：" + control_revision(db, user_ref),
                                    "completed", None, None), mode
    if kind == "write" and not command.startswith("执行项目任务 "):
        # The check, message claim, gateway transitions and result commit share a writer lock.
        with transaction(db):
            return _receive(db, user_ref, sender_ref, command, request_id, channel,
                            expected_mode, expected_state, planner_model, planner_fallback, response_model, presentation)
    return _receive(db, user_ref, sender_ref, command, request_id, channel, expected_mode, expected_state,
                    planner_model, planner_fallback, response_model, presentation)


def _receive(db, user_ref, sender_ref, command, request_id, channel,
             expected_mode, expected_state, planner_model, planner_fallback, response_model, presentation=False,
             natural_control=False,codex_executor=None,codex_plans=None):
    if not natural_control and (expected_mode is not None or command_kind(command) == "write"):
        mode = ScopeStore(db).current(user_ref)
        current_id = mode.project_id if mode else "personal"
        prior = db.execute("SELECT 1 FROM conversation_messages WHERE channel=? "
                           "AND sender_ref=? AND message_id=?",
                           (channel, sender_ref, request_id)).fetchone()
        if prior is None and expected_mode != current_id:
            raise ValueError("mode changed or --expect-mode missing; inspect 当前模式 again")
        if prior is None and expected_state != control_revision(db, user_ref):
            raise ValueError("control state changed or --expect-state missing; inspect 状态版本 again")
    gateway = control_gateway(db, (LocalMockAdapter({sender_ref: user_ref}, channel=channel),),
                              planner_model=planner_model, planner_fallback=planner_fallback,
                              response_model=response_model, natural_only=command_kind(command) is None,
                              confirmed_command=command if command_kind(command) == "write" and not natural_control else None,
                              user_ref=user_ref,humanize=presentation,
                              codex_executor=codex_executor,codex_plans=codex_plans)
    response = gateway.receive(channel, {
        "message_id": request_id or str(uuid4()), "sender_ref": sender_ref,
        "conversation_ref": "local-control", "text": command,
        "received_at": datetime.now(timezone.utc).isoformat(),
    })
    mode = ScopeStore(db).current(user_ref)
    return response, f"项目｜{mode.name}（{mode.project_id}）" if mode else "个人"

def _run_foreground(args, user_ref, sid, channel_runtime, proxy_settings, proxy_client,
                    deepseek_credential_session, deepseek_tokenizer, read_line, write, update, show_reply=None):
    db = connect(args.db)
    try:
        require_schema(db)
        if args.task_execution:
            model = '无（Task 控制）'
        elif proxy_settings is not None:
            mode = 'CLIProxyAPI LOCAL MOCK' if args.proxy_local_mock else 'CLIProxyAPI'
            model = mode
        else:
            model = 'LOCAL MOCK' if channel_runtime is None else '由已装配的会话提供'

        def update_status(state=None):
            if update is not None:
                project = ScopeStore(db).current(user_ref)
                update(project.name if project else None, model, state)

        def select_model(label, state):
            nonlocal model
            model = label
            update_status(state)

        def read_command():
            update_status()
            return read_line()

        if args.task_execution:
            from runtime.cli.task_session import run_task_session
            run_task_session(args.db, db, user_ref, sid, mock=args.mock, executor_name=args.task_executor, read_line=read_command,
                             write=write, report=update_status)
            return
        routes = None
        if proxy_settings is not None:
            if proxy_client is None:
                from runtime.cli.proxy_runtime import create_standalone_proxy_client
                try:
                    store = None if args.proxy_local_mock else args.proxy_secret_store.resolve(strict=True)
                    proxy_client = create_standalone_proxy_client(
                        proxy_settings, user_ref, db, args.db, store, local_mock=args.proxy_local_mock)
                except (ValueError, RuntimeError, OSError, sqlite3.Error):
                    raise ValueError('invalid CLIProxyAPI route, Broker metadata or trusted ASSISTANT.md') from None
            deepseek_client = None
            if args.deepseek_config is not None:
                from runtime.cli.model_switch import (
                    DeepSeekTokenizerRequired, create_deepseek_client, create_standalone_deepseek_client,
                )
                try:
                    deepseek_settings = json.loads(args.deepseek_config.read_text(encoding='utf-8'))
                    if args.deepseek_secret_store is not None:
                        deepseek_client = create_standalone_deepseek_client(
                            deepseek_settings, user_ref, db, args.db, args.deepseek_secret_store,
                            deepseek_tokenizer, proxy_settings['assistant_root'],
                            tokenizer_path=args.deepseek_tokenizer_file)
                    else:
                        deepseek_client = create_deepseek_client(
                            deepseek_settings, user_ref, deepseek_credential_session, deepseek_tokenizer,
                            proxy_settings['assistant_root'])
                except DeepSeekTokenizerRequired:
                    raise
                except (ValueError, KeyError, RuntimeError, OSError, sqlite3.Error):
                    raise ValueError('invalid DeepSeek route, Broker metadata or approved tokenizer') from None
            model = f'{mode} / {proxy_client.model_id}'
            from runtime.cli.mock_runtime import LocalMockExecutor, create_plan_only_runtime
            channel_runtime = create_plan_only_runtime(args.db, user_ref, LocalMockExecutor(),
                                                       proxy_client, args.proxy_batch_id)
            deepseek_runtime = (create_plan_only_runtime(args.db, user_ref, LocalMockExecutor(),
                                                         deepseek_client, args.deepseek_batch_id)
                                if deepseek_client is not None else None)
            deepseek_label = (f'DeepSeek / {deepseek_client.model_id}' if deepseek_client is not None
                              else 'DeepSeek / 未配置模型')
            routes = {'CLIProxyAPI': (model, channel_runtime), 'DeepSeek': (deepseek_label, deepseek_runtime)}
            write(f'Stephen | {model} | plan preview only; no Codex execution.')
        elif channel_runtime is None:
            from runtime.cli.mock_runtime import LocalMockExecutor, create_local_mock_runtime
            channel_runtime = create_local_mock_runtime(args.db, user_ref, LocalMockExecutor(),
                                                        batch_id=args.mock_batch_id,
                                                        subscription=args.mock_subscription)
            write('Stephen | LOCAL MOCK | 只读项目规划；批准只记录计划。')
        from runtime.cli.session import run_session
        run_session(channel_runtime, db, user_ref, sid, read_line=read_command,
                    write=write, report=update_status, model_routes=routes, select_model=select_model,
                    show_reply=show_reply)
    finally:
        db.close()


def main(argv=None, *, channel_runtime=None, credential_session=None,
         deepseek_credential_session=None, deepseek_tokenizer=None):
    parser = argparse.ArgumentParser(description="Stephen local control CLI")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--models-env", type=Path,
                        help="explicit model settings for route preview and approval")
    parser.add_argument("--request-id", help="stable retry key for a write")
    parser.add_argument("--preview", action="store_true", help="show write scope and target without executing")
    parser.add_argument("--confirm", help="repeat the exact write command to confirm")
    parser.add_argument("--expect-mode", help="personal or the full current project ID for a write")
    parser.add_argument("--expect-state", help="opaque 状态版本 for a write")
    parser.add_argument('--interactive',action='store_true',help='foreground shared conversation session')
    parser.add_argument('--tui', action='store_true', help='full-screen frontend for --interactive')
    parser.add_argument('--task-executor', choices=('codex', 'claude-code'), help='single Task executor (default: codex)')
    parser.add_argument('--task-execution', action='store_true',
                        help='open an existing CLI session for one approved Task, with no model calls')
    parser.add_argument('--mock',action='store_true',help='assemble the local Mock Agent runtime; no real provider or Codex')
    parser.add_argument('--mock-batch-id', help='existing local Mock conversation budget batch')
    parser.add_argument('--mock-subscription', action='store_true', help='Fake CLIProxyAPI subscription batch only')
    parser.add_argument('--proxy-local-mock', action='store_true', help='dedicated synthetic CLIProxyAPI on 8318')
    parser.add_argument('--proxy-config', type=Path, help='nonsecret CLIProxyAPI route and Broker metadata')
    parser.add_argument('--proxy-batch-id', help='existing CLIProxyAPI call-count batch')
    parser.add_argument('--proxy-secret-store', type=Path, help='existing approved CLIProxyAPI client DPAPI directory')
    parser.add_argument('--deepseek-config', type=Path, help='nonsecret DeepSeek CANARY_* metadata JSON')
    parser.add_argument('--deepseek-batch-id', help='existing DeepSeek monetary budget batch')
    parser.add_argument('--deepseek-secret-store', type=Path, help='existing approved DeepSeek DPAPI directory')
    parser.add_argument('--deepseek-tokenizer-file', type=Path, help='pinned official DeepSeek V4 tokenizer.json')
    parser.add_argument("command", nargs='?', help="existing Stephen control command, quoted as one argument")
    args = parser.parse_args(argv)
    if args.tui and not (args.interactive and sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error('--tui requires --interactive in a Windows terminal (TTY)')
    if args.mock_subscription and not (args.interactive and args.mock and args.mock_batch_id and channel_runtime is None):
        parser.error('--mock-subscription requires standalone --interactive --mock and --mock-batch-id')
    proxy_mode = args.proxy_local_mock or any(value is not None for value in
                     (args.proxy_config, args.proxy_batch_id, args.proxy_secret_store))
    deepseek_options = (args.deepseek_config, args.deepseek_batch_id, args.deepseek_secret_store,
                        args.deepseek_tokenizer_file, deepseek_credential_session, deepseek_tokenizer)
    if any(value is not None for value in deepseek_options):
        standalone = (args.deepseek_secret_store is not None and deepseek_credential_session is None
                      and not args.proxy_local_mock)
        injected = (args.deepseek_secret_store is None and callable(deepseek_credential_session)
                    and deepseek_tokenizer is not None)
        if not (proxy_mode and args.deepseek_config and args.deepseek_batch_id and (standalone or injected)):
            parser.error('DeepSeek requires CLIProxyAPI mode, explicit config and batch, and exactly one Broker source')
    if args.deepseek_tokenizer_file is not None and (not standalone or deepseek_tokenizer is not None):
        parser.error('--deepseek-tokenizer-file requires the standalone DeepSeek Broker and no injected tokenizer')
    if args.task_executor and not args.task_execution:
        parser.error('--task-executor requires --task-execution')
    if args.task_execution and (proxy_mode or not args.interactive or channel_runtime is not None
            or credential_session is not None or args.mock_batch_id or args.mock_subscription):
        parser.error('--task-execution requires standalone --interactive without model settings')
    if proxy_mode:
        if not (args.interactive and args.proxy_config and args.proxy_batch_id and channel_runtime is None
                and not args.mock and not args.mock_batch_id and not args.mock_subscription):
            parser.error('CLIProxyAPI requires --interactive, --proxy-config and --proxy-batch-id alone')
        if args.proxy_local_mock:
            if credential_session is not None or args.proxy_secret_store is not None:
                parser.error('CLIProxyAPI LOCAL MOCK requires the built-in synthetic Broker source')
        elif (credential_session is None and args.proxy_secret_store is None or credential_session is not None
                and (not callable(credential_session) or args.proxy_secret_store is not None)):
            parser.error('CLIProxyAPI requires exactly one Broker source: --proxy-secret-store or an injected session')
    if args.interactive:
        if ((channel_runtime is None and not args.mock and not proxy_mode and not args.task_execution) or args.command is not None or args.models_env or args.preview
                or args.confirm or args.request_id or args.expect_mode or args.expect_state):
            parser.error('interactive mode requires explicit model assembly and no one-command options')
        if not (proxy_mode or args.task_execution) and (channel_runtime is None) != bool(args.mock_batch_id):
            parser.error('--mock-batch-id is required for standalone interactive Mock only')
    elif args.mock_batch_id is not None:
        parser.error('--mock-batch-id requires standalone interactive Mock')
    elif args.command is None:
        parser.error('command required')
    try:
        sid = windows_sid()
        user_ref = binding(args.binding, sid)
        if args.task_execution:
            from runtime.router.codex_cli import _redirected
            args.db = args.db.absolute()
            if not args.db.is_file() or _redirected(args.db):
                raise ValueError('existing nonredirected Task database required')
        if args.mock_batch_id or args.proxy_local_mock or (args.task_execution and args.mock):
            from tempfile import gettempdir
            path = args.db.resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(Path(gettempdir()).resolve()):
                raise ValueError("standalone Mock requires an existing temporary SQLite fixture")
            args.db = path
        if proxy_mode:
            from runtime.cli.proxy_runtime import create_proxy_client
            try:
                proxy_settings = json.loads(args.proxy_config.read_text(encoding='utf-8'))
                if not isinstance(proxy_settings, dict):
                    raise ValueError('invalid CLIProxyAPI route metadata')
                if credential_session is None or args.deepseek_secret_store is not None:
                    args.db = args.db.resolve(strict=True)
                    if not args.db.is_file():
                        raise ValueError('existing CLIProxyAPI database required')
                if credential_session is None:
                    if not args.proxy_local_mock and not args.proxy_secret_store.is_dir():
                        raise ValueError('existing CLIProxyAPI Broker store required')
                else:
                    proxy_client = create_proxy_client(proxy_settings, user_ref, credential_session)
            except (ValueError, RuntimeError, OSError):
                raise ValueError('invalid CLIProxyAPI route, Broker metadata or trusted ASSISTANT.md') from None
        if args.interactive:
            def foreground(read_line=input, write=print, update=None, show_reply=None):
                _run_foreground(args, user_ref, sid, channel_runtime,
                                proxy_settings if proxy_mode else None,
                                proxy_client if proxy_mode and credential_session is not None else None,
                                deepseek_credential_session, deepseek_tokenizer, read_line, write, update, show_reply)

            if args.tui:
                from runtime.cli.tui import run_tui
                return run_tui(foreground)
            foreground()
            return 0
        db = connect(args.db)
        try:
            require_schema(db)
            if args.preview:
                mode, scope, revision, target = preview_control(db, user_ref, args.command)
            else:
                primary = alternate = response = None
                if args.models_env is not None:
                    from runtime.conversation.model_settings import load_model_settings
                    from runtime.conversation.wecom_dev import model_client, planner_fallback_client
                    settings = load_model_settings(args.models_env)
                    primary = model_client(settings.get("PLANNER_MODEL"), settings=settings)
                    response = model_client(settings.get("RESPONSE_MODEL"), settings=settings)
                    alternate = planner_fallback_client(primary, settings=settings)
                response, mode = execute(db, user_ref, sid, args.command,
                                         args.request_id, args.confirm, expected_mode=args.expect_mode,
                                         expected_state=args.expect_state,
                                         planner_model=primary, planner_fallback=alternate, response_model=response,
                                         presentation=True)
        finally:
            db.close()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        parser.exit(2, f"CLI 请求未执行：{exc}\n")
    if args.preview:
        print(f"用户：{user_ref}｜模式：{mode}\n{target}\n指令：{args.command}\n"
              f"确认参数：--expect-mode {scope} --expect-state {revision} "
              "--request-id <唯一ID> --confirm <相同原指令> <相同原指令>")
        return 0
    if args.command.startswith('查看技术细节：'):
        print(f"用户：{user_ref}｜模式：{mode}｜状态：{response.status}\n{response.text}")
    else:
        label = re.sub(r'（[0-9a-f-]{36}）$', '', mode)
        state = {'completed':'已回复','waiting_input':'等你补充或确认','blocked':'暂未执行'}.get(
            response.status,'请查看下方结果')
        print(f"{label}｜{state}\n{response.text}")
    return 0 if response.status == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())















