"""Local review and owner acceptance of one session-bound Codex delivery."""

import hashlib
import json
from pathlib import Path
import re

from runtime.database.repositories import transaction
from runtime.goals.progress import GoalProgressStore
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.router import codex_cli
from runtime.router.artifacts import AgentArtifactStore
from runtime.router.service import AgentRouter
from runtime.router.task_execution import _check_filters, _git
from runtime.scope.files import ProjectFileService
from runtime.scope.store import ScopeStore


_DIFF_LIMIT = 12000


def _delivery(db, user, session, service, execution_id):
    execution, record = service._bound(db, user, session, execution_id)
    data = record["data"]
    if service.plan_bound:
        root, _ = ProjectFileService(ScopeStore(db))._root(user, execution["project_id"])
        if root != Path(data["repo"]):
            raise ValueError("当前项目的授权目录已变化。")
    state = service.get_status(user, session, execution_id)
    result = service.collect_result(user, session, execution_id)
    if result is None:
        raise ValueError("任务仍在运行，请稍后查看结果。")
    evidence = db.execute(
        "SELECT source_ref FROM goal_progress_evidence WHERE evidence_id=? AND user_ref=? AND goal_id=? "
        "AND goal_revision=? AND evidence_type='pending_verification'",
        (result["evidence_id"], user, data["goal_id"], data["goal_revision"]),
    ).fetchone()
    source = json.loads(evidence[0]) if evidence else {}
    if (source.get("result") != result or source.get("handoff_id") != execution["handoff_id"]
            or source.get("execution_id") != execution_id or source.get("task_id") != data["task_id"]):
        raise ValueError("无法核实本次执行的原始交付证据。")
    return execution, data, state, result, source["result_sha256"]


def _diff(result, allowed_files):
    names = {item["path"] for item in result["files"]}
    if names - set(allowed_files):
        raise ValueError("交付含有授权范围外的文件，已暂停展示与签收。")
    path = Path(result["diff_path"])
    expected = result["file_hashes"].get(str(path))
    if not expected:
        if not names:
            return ""
        raise ValueError("没有可核验的差异文件。")
    if codex_cli._redirected(path) or codex_cli._redirected(path.parent):
        raise ValueError("交付差异路径已变化。")
    with path.open("rb") as stream:
        preview = stream.read(_DIFF_LIMIT + 1)
        digest = hashlib.sha256(preview)
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError("差异内容已变化，请重新核查交付。")
    raw = preview[:_DIFF_LIMIT].decode("utf-8", errors="replace")
    text = "".join(ch if ch in "\n\t" or ch.isprintable() else " " for ch in raw)
    if len(preview) > _DIFF_LIMIT:
        text += f"\n（界面只显示前 {_DIFF_LIMIT} 字节，完整差异已保存在 {path}）"
    return text


def _check_return(execution, data, state, result):
    if (state["phase"] != "returned" or state["stop_requested"] or execution["status"] != "returned"
            or result["status"] != "returned" or execution["exit_code"] != 0 or result["exit_code"] != 0):
        raise ValueError("执行未核实成功，不能签收。")
    tests = result["tests"]
    if (not tests or len(tests) != len(data["tests"]) or
            any(test["source"] != "runtime" or test["exit_code"] != 0
                or test["command"][1:] != ["-B", "-m", "unittest", selector]
                or result["file_hashes"].get(test["log"]) != test["sha256"]
                for selector, test in zip(data["tests"], tests))):
        raise ValueError("未取得与授权范围一致的独立测试通过记录。")
    runs = {}
    for test in tests:
        # unittest can exit 0 even for an empty or entirely skipped suite.
        with Path(test["log"]).open("rb") as log:
            log.seek(max(0, log.seek(0, 2) - 4096))
            tail = log.read().decode("utf-8", errors="replace")
        summary = re.search(r"(?m)^Ran (\d+) tests? in [^\r\n]+\r?\n\s*OK(?: \(([^\r\n]*)\))?\s*\Z", tail)
        exclusions = dict(re.findall(r"(skipped|expected failures)=(\d+)", summary[2] or "")) if summary else {}
        if not summary or int(summary[1]) <= sum(int(n) for n in exclusions.values()):
            raise ValueError("独立测试没有实际通过的用例，不能签收。")
        runs[test["log"]] = (int(summary[1]), exclusions)
    # The stored result validates recorded files. Also detect later edits to new
    # files, Git modes or the worktree HEAD that were absent from that result.
    workspace = Path(data["worktree"])
    _check_filters(workspace)
    if _git(workspace, "rev-parse", "HEAD").decode().strip() != data["base"]:
        raise ValueError("交付后工作树基线已变化。")
    changed = _git(workspace, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", data["base"])
    new = _git(workspace, "ls-files", "--others", "-z")
    names = {item.decode() for item in (changed + new).split(b"\0") if item}
    if not names or names != {item["path"] for item in result["files"]} or names - set(data["files"]):
        raise ValueError("工作树的实际文件清单与原交付不一致。")
    live_diff = hashlib.sha256(_git(workspace, "diff", "--no-ext-diff", "--no-textconv", "--binary", data["base"]))
    for name in sorted(item.decode() for item in new.split(b"\0") if item):
        live_diff.update(_git(workspace, "diff", "--no-index", "--no-ext-diff", "--no-textconv", "--binary",
                              "--", "/dev/null", name, ok=(0, 1)))
    if live_diff.hexdigest() != result["file_hashes"].get(result["diff_path"]):
        raise ValueError("当前工作树差异与已记录交付不一致。")
    return runs


def completion_summary(db, user, session, service, execution_id):
    """Read the terminal delivery without marking its diff as reviewed."""
    execution, data, state, result, _ = _delivery(db, user, session, service, execution_id)
    labels = {"returned": "执行成功", "failed": "执行失败", "timeout": "执行超时",
              "cancelled": "执行已停止", "unknown": "执行状态待核验"}
    runs = {}
    if state["phase"] == "returned":
        runs = _check_return(execution, data, state, result)
        if codex_cli.verify_receipt(db, user, execution["handoff_id"][:8], execution["workspace"]) != "verified":
            raise ValueError("执行回执与原交付不一致。")
    files = [item["path"] for item in result["files"]]
    if set(files) - set(data["files"]):
        raise ValueError("交付含有授权范围外的文件。")
    tests = []
    for test in result["tests"]:
        selector = test["command"][-1]
        if (test["source"] != "runtime" or selector not in data["tests"]
                or test["command"][1:] != ["-B", "-m", "unittest", selector]
                or result["file_hashes"].get(test["log"]) != test["sha256"]):
            raise ValueError("独立测试记录无法核实。")
        if test["log"] in runs:
            count, exclusions = runs[test["log"]]
            details = [f"运行 {count} 项"]
            if "skipped" in exclusions:
                details.append(f"跳过 {exclusions['skipped']} 项")
            if "expected failures" in exclusions:
                details.append(f"预期失败 {exclusions['expected failures']} 项")
            tests.append(f"{selector} 通过（{'，'.join(details)}）")
        else:
            status = "失败" if test["exit_code"] else ""
            tests.append(f"{selector} {status}（退出码 {test['exit_code']}）")
    lines = [labels[state["phase"]] + "。变更文件：" + ("、".join(files) or "无") + "。",
             "独立测试：" + "、".join(tests) + "。" if tests else "未取得独立测试结果。",
             "输入“查看执行结果”可核对差异和日志。"]
    return "\n".join(lines)


def render_result(db, user, session, service, execution_id):
    execution, data, state, result, fingerprint = _delivery(db, user, session, service, execution_id)
    diff = _diff(result, data["files"])
    lines = [f"执行状态：{state['phase']}，执行退出码：{result['exit_code']}。",
             "变更文件：" + ("、".join(item["path"] for item in result["files"]) or "无")]
    for test in result["tests"]:
        lines.append(f"独立测试 {' '.join(test['command'][1:])}｜退出码 {test['exit_code']}")
    if not result["tests"]:
        lines.append("未取得独立测试结果。")
    if diff:
        # Indented Markdown code safely contains arbitrary fences from a patch.
        lines.extend(["", *["    " + line for line in diff.splitlines()], ""])
    lines.append(f"执行日志：{result['stdout_path']}、{result['stderr_path']}")
    if state["phase"] == "returned":
        _check_return(execution, data, state, result)
        if codex_cli.verify_receipt(db, user, execution["handoff_id"][:8], execution["workspace"]) != "verified":
            raise ValueError("执行回执与原交付不一致。")
        # A reopened terminal must display the current result before acceptance.
        service.daily_review_shown = (user, session, execution_id, fingerprint)
        lines.append("核对完成后可回复“确认验收当前任务”。")
    return "\n".join(lines)


def accept_result(db, user, session, service, execution_id):
    with transaction(db):
        execution, data, state, result, fingerprint = _delivery(db, user, session, service, execution_id)
        if getattr(service, "daily_review_shown", None) != (user, session, execution_id, fingerprint):
            raise ValueError("请先在当前会话查看这次执行结果和独立测试。")
        _check_return(execution, data, state, result)
        project, handoff = execution["project_id"], execution["handoff_id"]
        if codex_cli.verify_receipt(db, user, handoff[:8], execution["workspace"]) != "verified":
            raise ValueError("执行回执与原交付不一致。")
        tasks = GoalTaskStore(db, GoalStore(db, project))
        short_task = data["task_id"][:8]
        task = tasks.get(user, short_task)
        if not task or task.task_id != data["task_id"] or task.goal_id != data["goal_id"]:
            raise ValueError("任务身份已变化。")
        router = AgentRouter(db)
        record = router.detail(user, project, handoff[:8])
        if not record or record["handoff_id"] != handoff or record["task_id"] != task.task_id:
            raise ValueError("交接记录无法核实。")
        evidence_note = f"用户核对工作树差异和独立测试并签收本次执行 {execution_id}，原始交付证据 {result['evidence_id']}。"
        if task.status == "completed" and record["status"] == "user_verified":
            confirmed = db.execute(
                "SELECT 1 FROM goal_evidence WHERE evidence_id=? AND user_ref=? AND task_id=? AND valid=1",
                (record["verification_evidence_id"], user, task.task_id),
            ).fetchone()
            if confirmed and tasks.progress_status(user, short_task) == "completed":
                return "这项任务已签收。"
            raise ValueError("原签收证据已变化。")
        if record["status"] != "needs_verification":
            raise ValueError("当前交接不处于待核验状态。")
        store = AgentArtifactStore(db)
        artifacts = db.execute(
            "SELECT * FROM agent_artifacts WHERE execution_id=? AND handoff_id=? AND task_id=? "
            "AND user_ref=? AND project_id=?", (execution_id, handoff, task.task_id, user, project),
        ).fetchall()
        expected = {(f["path"], f["sha256"]) for f in result["files"] if not f["deleted"]}
        if not artifacts or {(r["relative_path"], r["sha256"]) for r in artifacts} != expected:
            raise ValueError("本次交付缺少与文件清单匹配的可核验产物。")
        for row in artifacts:
            if row["status"] == "checked":
                checked = store._artifact(user, project, row["artifact_id"][:8])
                if checked and store._integrity(checked) == "人工代码/测试已核对":
                    continue
            if not store.review(user, project, row["artifact_id"][:8], evidence_note):
                raise ValueError("交付产物核验未通过。")
        if task.status == "planned" and not tasks.start(user, short_task):
            raise ValueError("当前任务条件不允许签收。")
        evidence = tasks.add_user_evidence(user, short_task, evidence_note)
        if not evidence or not router.review_return(
                user, project, handoff[:8], True, evidence_note, evidence.evidence_id[:8]):
            raise ValueError("本次交接未能关联用户确认证据。")
        if not GoalProgressStore(db, tasks.goals).acknowledge_pending(user, result["evidence_id"][:8], evidence_note):
            raise ValueError("原始待核验证据已变化，未签收任务。")
        completed, reason = tasks.complete(user, short_task)
        if not completed:
            raise ValueError(reason or "任务签收失败。")
    return "已签收本次改动和独立测试，任务已完成。"
