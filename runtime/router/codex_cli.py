"""Explicit, one-shot local Codex execution for a confirmed project handoff."""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime.cli.__main__ import binding, windows_sid
from runtime.cli.state import control_revision
from runtime.database.connection import connect, require_schema
from runtime.database.repositories import transaction
from runtime.router.service import AgentRouter
from runtime.scope.store import ScopeStore


def _redirected(path):
    # resolve() also follows Windows junctions on supported Python versions.
    return path.is_symlink() or path.resolve() != path.absolute()


def _workspace(path):
    path = Path(path)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("absolute existing Git workspace required")
    resolved = path.resolve(strict=True)
    result = subprocess.run(["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, timeout=10, check=True)
    if Path(result.stdout.strip()).resolve(strict=True) != resolved:
        raise ValueError("workspace must be the Git repository root")
    return resolved


def _preview_base(path):
    status = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True, timeout=10, check=True)
    if status.stdout:
        raise ValueError("clean Git workspace required for Codex execution; review existing changes first")
    head = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
        capture_output=True, text=True, timeout=10, check=False)
    if head.returncode not in {0, 128}:
        raise ValueError("Git HEAD unavailable")
    return head.stdout.strip() if head.returncode == 0 else "unborn"


def _target(db, user_ref, handoff, workspace, executor='codex'):
    project = ScopeStore(db).current(user_ref)
    if project is None:
        raise ValueError("current project required")
    prepared = AgentRouter(db).ready_package(user_ref, project.project_id, handoff.lower(), executor)
    if prepared is None:
        raise ValueError("confirmed Codex handoff unavailable or Task changed")
    path = _workspace(workspace)
    return project, prepared[0], prepared[1], path


def _token(user_ref, project_id, handoff_id, path, state, base):
    data = json.dumps([user_ref, project_id, handoff_id, str(path), state, base],
                      ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def preview(db, user_ref, handoff, workspace):
    project, handoff_id, package, path = _target(db, user_ref, handoff, workspace)
    state = control_revision(db, user_ref)
    base = _preview_base(path)
    token = _token(user_ref, project.project_id, handoff_id, path, state, base)
    return (f"项目：{project.name}（{project.project_id}）｜Codex 交接：{handoff_id[:8]}\n"
            f"Git 根目录：{path}｜HEAD：{base}｜工作树干净\n{package}\n"
            "执行将允许 Codex 读取该 Git 工作目录并按自身 workspace-write 沙箱修改文件；请核对目录中的敏感资料。"
            "退出成功也只会进入待核验；失败或结果未知不会自动重试。\n"
            f"确认参数：--expect-state {state} --request-id <唯一ID> --confirm {token}")


def _handoff_active(db_file, user_ref, project_id, handoff_id, executor='codex'):
    db = connect(db_file)
    try:
        return AgentRouter(db).ready_package(user_ref, project_id, handoff_id[:8], executor) is not None
    finally:
        db.close()


def _windows_job():
    from runtime.router.windows_job import create_job
    return create_job()


def _job_popen(job, *args, **kwargs):
    from runtime.router.windows_job import JobPopen
    return JobPopen(job, *args, **kwargs)


def _stop_process(process, job=None):
    if process.poll() is None:
        try:
            if job is not None and job[0].TerminateJobObject(job[1], 1):
                pass
            elif os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False)
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def _run_monitored(argv, package, db_file, user_ref, project_id, handoff_id, *,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=1800, outcome=None, active=None, launch_observer=None,
                   process_observer=None, cwd=None, executor='codex'):
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    if cwd is not None:
        options['cwd'] = cwd
    job = _windows_job() if os.name == "nt" else None
    process = None
    try:
        env = os.environ.copy()
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        if launch_observer is not None:
            launch_observer(argv, env)
        if active is not None and (not _handoff_active(db_file,user_ref,project_id,handoff_id,executor) or not active()):
            if outcome is not None: outcome['reason'] = 'cancelled_or_revoked'
            return None
        launch = (lambda *args, **kwargs: _job_popen(job, *args, **kwargs)) if job else subprocess.Popen
        process = launch(argv, stdin=subprocess.PIPE, stdout=stdout,
                                   stderr=stderr, text=True, encoding="utf-8",
                                   env=env, **options)
        if process_observer is not None:
            process_observer(process)
        deadline = time.monotonic() + timeout
        pending_input = package
        while True:
            if (not _handoff_active(db_file, user_ref, project_id, handoff_id, executor)
                    or (active is not None and not active())):
                if outcome is not None: outcome['reason'] = 'cancelled_or_revoked'
                _stop_process(process, job)
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if outcome is not None: outcome['reason'] = 'timeout'
                _stop_process(process, job)
                return None
            try:
                process.communicate(input=pending_input, timeout=min(0.5, remaining))
                if (_handoff_active(db_file, user_ref, project_id, handoff_id, executor)
                        and (active is None or active())):
                    return process.returncode
                if outcome is not None: outcome['reason'] = 'cancelled_or_revoked'
                return None
            except subprocess.TimeoutExpired:
                pending_input = None
    finally:
        try:
            if process is not None and process.poll() is None:
                _stop_process(process, job)
        finally:
            if job is not None:
                job[0].TerminateJobObject(job[1], 1)
                job[0].CloseHandle(job[1])


def execute(db, user_ref, handoff, workspace, request_id, expected_state, confirm,
            *, runner=subprocess.run, executable=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id or ""):
        raise ValueError("stable --request-id required")
    prior = db.execute("SELECT * FROM codex_executions WHERE user_ref=? AND request_id=?",
                       (user_ref, request_id)).fetchone()
    if prior:
        if (prior["handoff_id"][:8] != handoff.lower() or
                prior["workspace"].casefold() != str(Path(workspace).resolve()).casefold()):
            raise ValueError("request ID reused for another handoff or workspace")
        return prior["status"]
    project, handoff_id, package, path = _target(db, user_ref, handoff, workspace)
    base = _preview_base(path)
    with transaction(db):
        prior = db.execute("SELECT * FROM codex_executions WHERE user_ref=? AND request_id=?",
                           (user_ref, request_id)).fetchone()
        if prior:
            if prior["handoff_id"] != handoff_id or prior["workspace"] != str(path):
                raise ValueError("request ID reused for another handoff or workspace")
            return prior["status"]
        state = control_revision(db, user_ref)
        if expected_state != state or confirm != _token(
                user_ref, project.project_id, handoff_id, path, state, base):
            raise ValueError("handoff, workspace or control state changed; preview again")
        if db.execute("SELECT 1 FROM codex_executions WHERE handoff_id=?",
                      (handoff_id,)).fetchone():
            raise ValueError("handoff already has an execution; never start twice")
        if AgentRouter(db).ready_package(user_ref, project.project_id, handoff_id[:8]) is None:
            raise ValueError("handoff changed; preview again")
        db_file = db.execute("PRAGMA database_list").fetchone()["file"]
        if not db_file:
            raise ValueError("file-backed v1.1 database required for Codex artifacts")
        execution = _reserve_execution(db, user_ref, project.project_id, handoff_id,
                                       path, request_id, base)
    return _execute_reserved(db, user_ref, execution['execution_id'], runner=runner,
                             executable=executable)


def _reserve_execution(db, user_ref, project_id, handoff_id, path, request_id, base, executor='codex'):
    """Called inside the same writer transaction as the original approval claim."""
    if not db.in_transaction or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', request_id or ''):
        raise ValueError('atomic, approved execution reservation required')
    if AgentRouter(db).ready_package(user_ref, project_id, handoff_id[:8], executor) is None:
        raise ValueError('confirmed handoff unavailable')
    if db.execute('SELECT 1 FROM codex_executions WHERE handoff_id=?', (handoff_id,)).fetchone():
        raise ValueError('handoff already reserved; never start twice')
    db_file = db.execute('PRAGMA database_list').fetchone()['file']
    if not db_file:
        raise ValueError('durable database required')
    execution_id = uuid4().hex
    report_path = Path(db_file).parent / 'codex-artifacts' / f'{execution_id}.txt'
    db.execute("INSERT INTO codex_executions VALUES (?,?,?,?,?,?,'running',NULL,?,NULL,?,NULL)",
               (execution_id, handoff_id, user_ref, project_id, str(path), request_id,
                str(report_path), datetime.now(timezone.utc).isoformat()))
    db.execute('INSERT INTO codex_execution_baselines VALUES (?,?)', (execution_id, base))
    return db.execute('SELECT * FROM codex_executions WHERE execution_id=?', (execution_id,)).fetchone()


def _execute_reserved(db, user_ref, execution_id, *, runner=subprocess.run, executable=None, failure=None, executor='codex'):
    """Run an existing reservation once, without treating admission as a replay."""
    if db.in_transaction:
        raise ValueError('commit execution reservation before launching')
    execution = db.execute('SELECT * FROM codex_executions WHERE execution_id=? AND user_ref=?',
                           (execution_id, user_ref)).fetchone()
    if not execution:
        raise ValueError('owned reservation required')
    if execution['status'] != 'running':
        return execution['status']
    handoff_id, project_id = execution['handoff_id'], execution['project_id']
    base = db.execute('SELECT base_revision FROM codex_execution_baselines WHERE execution_id=?',
                      (execution_id,)).fetchone()[0]
    request_id, report_path = execution['request_id'], Path(execution['report_path'])
    db_file = db.execute('PRAGMA database_list').fetchone()['file']
    status, exit_code, digest = "unknown", None, None
    owns_launch = False
    try:
        if _redirected(report_path.parent):
            raise OSError("Codex receipt directory must not be redirected")
        report_path.parent.mkdir(exist_ok=True)
        # Exclusive persistent launch marker: uncertainty never permits a second launch.
        try:
            marker = report_path.with_suffix('.launch').open('x', encoding='utf-8')
        except FileExistsError:
            return db.execute('SELECT status FROM codex_executions WHERE execution_id=?',
                              (execution_id,)).fetchone()[0]
        owns_launch = True
        with marker:
            json.dump({'execution_id': execution_id, 'request_id': request_id}, marker)
        if (_redirected(report_path.parent)
                or report_path.exists() or _redirected(report_path)):
            raise OSError("Codex receipt path is not a new local file")
        project, _, package, path = _target(db, user_ref, handoff_id[:8], execution['workspace'], executor)
        if _preview_base(path) != base:
            raise ValueError('reserved workspace baseline changed')
        executable = executable or (shutil.which("codex.exe") if os.name == "nt" else None) or shutil.which("codex")
        if executable is None:
            status = "failed"
        else:
            argv = [executable, "exec", "--ephemeral", "--sandbox", "workspace-write",
                    "--cd", str(path), "--output-last-message", str(report_path), "-"]
            prompt = (package.replace("；Stephen 尚未启动外部 Agent。", "。")
                      + f"\n本次执行工作树：{path}\n"
                      "仅在上述 Git 根目录检查、修改和测试。交接中的项目名称是作用域标识；"
                      "若项目路径与本次工作树不同，不要转去修改其他目录。")
            if runner is subprocess.run:
                exit_code = _run_monitored(argv, prompt, db_file, user_ref,
                                           project.project_id, handoff_id)
            else:
                result = runner(argv, input=prompt, text=True, encoding="utf-8",
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=1800, check=False)
                exit_code = result.returncode
            if exit_code is None:
                return "unknown"
            status = "failed" if exit_code else "unknown"
            if (exit_code == 0 and _handoff_active(db_file, user_ref, project.project_id,
                                                   handoff_id, executor) and report_path.is_file()):
                report = report_path.read_bytes()
                if 0 < len(report) <= 65536:
                    digest = hashlib.sha256(report).hexdigest()
                    status = "returned"
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        status = "unknown"
        if failure is not None:
            failure.update(type=type(exc).__name__, message=str(exc), traceback=traceback.format_exc())
    finally:
        if owns_launch or not report_path.with_suffix('.launch').exists():
            with transaction(db):
                if status == "returned" and AgentRouter(db).ready_package(
                        user_ref, project_id, handoff_id[:8], executor) is None:
                    status, digest = "unknown", None
                db.execute("UPDATE codex_executions SET status=?,exit_code=?,report_sha256=?,finished_at=? "
                           "WHERE user_ref=? AND request_id=? AND status='running'",
                           (status, exit_code, digest, datetime.now(timezone.utc).isoformat(),
                            user_ref, request_id))
    return status


def git_change_status(db, user_ref, project_id, handoff_id):
    row = db.execute(
        "SELECT x.status,x.workspace,b.base_revision FROM codex_executions x "
        "LEFT JOIN codex_execution_baselines b ON b.execution_id=x.execution_id "
        "WHERE x.user_ref=? AND x.project_id=? AND x.handoff_id=?",
        (user_ref, project_id, handoff_id)).fetchone()
    if not row or row["status"] != "returned":
        return None
    if not row["base_revision"]:
        return "历史执行未记录 Git 起点，无法自动判断改动"
    try:
        path = _workspace(row["workspace"])
        args = ["git", "-C", str(path)]
        status = subprocess.run(args + ["status", "--porcelain=v1", "--untracked-files=all"],
                                capture_output=True, timeout=10, check=True)
        if row["base_revision"] == "unborn":
            tracked = subprocess.run(args + ["ls-files"], capture_output=True,
                                     timeout=10, check=True)
            changed = bool(status.stdout or tracked.stdout)
        else:
            diff = subprocess.run(args + ["diff", "--quiet", row["base_revision"]],
                                  capture_output=True, timeout=10, check=False)
            if diff.returncode not in {0, 1}:
                raise ValueError("Git baseline unavailable")
            changed = bool(status.stdout or diff.returncode == 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "Git 工作树或起点不可访问，改动待人工核对"
    return ("当前相对交接起点有 Git 改动；仍需核对作者、文件和测试" if changed
            else "当前相对交接起点未发现 Git 改动；回执不代表交付")


def verify_receipt(db, user_ref, handoff, workspace):
    project = ScopeStore(db).current(user_ref)
    row = (AgentRouter(db).detail(user_ref, project.project_id, handoff.lower())
           if project else None)
    if row is None or row["executor"] not in {"codex", "claude_code"}:
        raise ValueError("current project execution handoff required")
    execution = db.execute("""SELECT * FROM codex_executions
        WHERE user_ref=? AND project_id=? AND handoff_id=?""",
        (user_ref, project.project_id, row["handoff_id"])).fetchone()
    if execution is None or execution["workspace"] != str(_workspace(workspace)):
        raise ValueError("execution unavailable for this Git workspace")
    if execution["status"] != "returned" or not execution["report_sha256"]:
        return "not_returned"
    db_file = db.execute("PRAGMA database_list").fetchone()["file"]
    expected = Path(db_file).parent / "codex-artifacts" / f"{execution['execution_id']}.txt"
    report = Path(execution["report_path"])
    if (report != expected or _redirected(expected.parent)
            or _redirected(report)):
        return "mismatch"
    try:
        content = report.read_bytes()
    except OSError:
        return "missing"
    if not 0 < len(content) <= 65536:
        return "mismatch"
    return ("verified" if hashlib.sha256(content).hexdigest() == execution["report_sha256"]
            else "mismatch")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Stephen confirmed Codex handoff")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--handoff", required=True, help="confirmed eight-character handoff ID")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--verify-receipt", action="store_true")
    parser.add_argument("--expect-state")
    parser.add_argument("--request-id")
    parser.add_argument("--confirm", help="token from preview")
    args = parser.parse_args(argv)
    try:
        user_ref = binding(args.binding, windows_sid())
        db = connect(args.db)
        try:
            require_schema(db)
            if args.preview and args.verify_receipt:
                raise ValueError("choose one read-only operation")
            if args.preview:
                print(preview(db, user_ref, args.handoff, args.workspace))
                return 0
            if args.verify_receipt:
                result = verify_receipt(db, user_ref, args.handoff, args.workspace)
                print(f"Codex 回执完整性：{result}。verified 仅表示本地回执与记录摘要一致；请另行核验仓库改动和测试。")
                return 0 if result == "verified" else 1
            status = execute(db, user_ref, args.handoff, args.workspace,
                             args.request_id, args.expect_state, args.confirm)
        finally:
            db.close()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError,
            json.JSONDecodeError) as exc:
        parser.exit(2, f"Codex 交接未执行：{exc}\n")
    print(f"Codex 交接状态：{status}。returned 仅表示命令退出；请核对工作目录和回执文件，再登记委派回传与证据。failed/unknown 不自动重试。")
    if status == "returned":
        row = connect(args.db)
        try:
            report = row.execute("SELECT report_path FROM codex_executions WHERE user_ref=? AND request_id=?",
                                 (user_ref, args.request_id)).fetchone()
            print(f"Codex 回执（未经核验）：{report[0]}")
        finally:
            row.close()
    return 0 if status == "returned" else 1


if __name__ == "__main__":
    sys.exit(main())




