"""Project handoff, receipt and artifact command handlers."""

import re
from dataclasses import replace

from runtime.conversation.control_approval import ControlApproval
from runtime.router import AgentRouter


def preview_cancel(store, session_id, user_ref, execution, result):
    current = store.current(user_ref)
    preview = ControlApproval(store.db).preview(
        session_id, user_ref, execution.execution_context['command'],
        current.project_id if current else None, canonical=True)
    if preview:
        return result(
            '拟取消当前任务委派。这不会替代实际进程停止核查，也不会完成任务或目标。'
            '请核对后在本会话回复“确认操作 ' + preview[0] + '”，也可回复“取消”。', waiting=True)
    return result('当前委派或状态已变化，未取消；请先核查。', waiting=True)


def available_handoff_ids(store, user_ref, project):
    rows = store.db.execute(
        "SELECT handoff_id FROM agent_handoffs WHERE user_ref=? AND project_id=? "
        "AND status IN ('ready','needs_verification')",
        (user_ref, project.project_id)).fetchall()
    return [rows[0][0][:8]] if len(rows) == 1 else []


def open_handoff_detail(session_id, user_ref, command, ids, interactive):
    detail = ("核验委派回执 " if re.search(r"回执", command) and
              re.search(r"核对|核验|校验|完整|匹配|SHA", command, re.I)
              else "委派详情 ")
    return interactive(session_id, user_ref, detail + ids[0].lower(),
                       _resolved_read=True)


def execution_status(store, user_ref, project, execution_ids, result):
    if project is None:
        return result("请先进入对应项目核对交接；本次未启动 Codex。", waiting=True)
    router = AgentRouter(store.db)
    rows = (store.db.execute(
        "SELECT handoff_id FROM agent_handoffs WHERE user_ref=? AND project_id=? "
        "AND executor='codex' AND status IN ('ready','needs_verification')",
        (user_ref, project.project_id)).fetchall()
        if not execution_ids else ())
    code = execution_ids[0].lower() if execution_ids else (
        rows[0]["handoff_id"][:8] if len(rows) == 1 else None)
    handoff = router.detail(user_ref, project.project_id, code) if code else None
    if handoff and handoff["executor"] == "codex":
        execution = store.db.execute(
            "SELECT status FROM codex_executions WHERE handoff_id=? AND user_ref=? "
            "AND project_id=?", (handoff["handoff_id"], user_ref, project.project_id)).fetchone()
        if execution:
            return result(
                f"交接 {handoff['handoff_id'][:8]} 已有一次 Codex 执行（{execution['status']}），"
                f"当前{'待核验' if handoff['status'] == 'needs_verification' else handoff['status']}；"
                "不会重复启动。请查看委派详情 "
                f"{handoff['handoff_id'][:8]}，核对回执、Git 改动、测试与 Task 证据。",
                waiting=True)
    if not handoff or handoff["executor"] != "codex" or handoff["status"] != "ready":
        return result("当前项目没有唯一可执行的已确认 Codex 交接；"
                      "请先查看委派详情，本次未启动。", waiting=True)
    return result(
        f"交接 {handoff['handoff_id'][:8]} 已确认。此会话不会启动本机 Codex 子进程；"
        "请在绑定的本机 CLI 对 Git 工作树生成执行预览，核对目录和状态后单独确认执行。"
        "本次未启动，也未记录执行结果。", waiting=True)


def propose_codex_task(store, codex, session_id, user_ref, command, decision):
    from runtime.conversation.task_dialogue import TaskDialogue
    from runtime.router.task_execution import PREFIX
    pending = store.db.execute(
        "SELECT command FROM natural_control_approvals WHERE session_id=? "
        "AND user_ref=? AND status='pending'", (session_id, user_ref)).fetchone()
    if pending and pending[0].startswith(PREFIX) and TaskDialogue._request(command):
        return codex.resolve(session_id, user_ref, command, decided=True)
    task_proposal = TaskDialogue(store).resolve(session_id, user_ref, command)
    if task_proposal is not None:
        return task_proposal
    proposal = codex.resolve(session_id, user_ref, command, decided=True)
    text = '处理方式：需要编程执行。' + decision['reason'] + '\n' + proposal.text
    if len(text.encode('utf-8')) > 2048:
        return replace(
            proposal, text='完整执行说明过长，不能确认截断预览。请先取消待确认计划，再缩小范围重新预览；本次未启动。',
            execution_context=dict(proposal.execution_context or {}, kind='invalid'))
    return replace(proposal, text=text)


def route_advice(router, user_ref, project, match, result):
    advice = router.advise(user_ref, project.project_id, match[1].lower())
    return result(advice if advice else "当前项目没有可路由的活跃任务。",
                  waiting=advice is None)


def preview_handoff(router, user_ref, project, match, result):
    preview = router.preview(user_ref, project.project_id,
                             match[1].lower(), match[2])
    if not preview:
        reason = ("敏感项目不可委派" if project.sensitivity == "sensitive" else
                  "任务不可委派、前置任务未完成、已有待核验交接或包含敏感字段")
        return result(f"{reason}；请求未执行。", waiting=True)
    (handoff_id, code, name, goal_title, revision, goal_criteria,
     deadline, title, criteria) = preview
    return result(
        f"路由建议：由用户确认后转交 {match[2]}；Codex 可经本地 CLI 开发态一次性执行，ClaudeCode 仍需人工转交。\n"
        f"拟共享项目：{name}｜Goal：{goal_title}（修订 {revision}）｜"
        f"Goal 完成标准：{goal_criteria}｜期限：{deadline}。\n"
        f"Task：{title}（{match[1]}）｜Task 完成标准：{criteria}。\n"
        "停止条件：完成 Task 标准、遇到阻碍或超出范围时停止并回传。"
        "不共享项目记忆、聊天历史或其他项目；不会自动发送给外部工具。"
        + router.unknown_execution_note(user_ref, project.project_id, match[1].lower())
        + f"十分钟内回复“确认任务委派 {code}”生成交接包。", waiting=True)


def confirm_handoff(router, user_ref, project, match, result):
    package = router.confirm(user_ref, project.project_id, match[1].lower())
    return result(
        package if package else "交接预览失效、过期或 Goal/Task 已改变；请重新预览。",
        waiting=package is None)


def record_return(router, user_ref, project, match, result):
    recorded = router.record_return(user_ref, project.project_id,
                                    match[1].lower(), match[2])
    return result(
        "已登记用户回传；委派结果待核验，Task 未自动完成。先开始 Task 并在核对交付物后记录任务证据，再用证据 ID 核验委派回传；若交付物不符合标准，请驳回。"
        if recorded else "交接不可回传、作用域或任务已变化，或摘要含敏感内容。",
        waiting=not recorded)


def verify_return(router, user_ref, project, match, result):
    reviewed = router.review_return(user_ref, project.project_id,
                                    match[1].lower(), True, match[3],
                                    match[2].lower())
    return result(
        "已记录用户对交付物的核对及 Task 证据关联；不代表 Stephen 独立核验，也未自动完成 Task。"
        if reviewed else "核验未保存：请核对当前项目、Goal/Task 完成标准，并引用回传后记录且当前有效的本 Task 用户确认证据。",
        waiting=not reviewed)


def reject_return(router, user_ref, project, match, result):
    reviewed = router.review_return(user_ref, project.project_id,
                                    match[1].lower(), False, match[2])
    return result(
        "已驳回本次交付物；Task 未完成，可修改任务进展或重新预览人工委派。"
        if reviewed else "驳回未保存：交接不在待核验状态、作用域或目标任务已改变，或说明无效。",
        waiting=not reviewed)


def register_artifact(artifacts, user_ref, project, match, result):
    artifact_id = artifacts.register(user_ref, project.project_id, match[1].lower(), match[2])
    return result(
        f"已关联本 Task 的委派产物 {artifact_id}；回执摘要匹配，文件相对 Git 起点有改动；文件作者、代码与测试仍待独立核验。"
        if artifact_id else "产物未登记：请核对当前项目、待核验交接、回执和工作树内文件。",
        waiting=not artifact_id)


def review_artifact(artifacts, user_ref, project, match, result):
    checked = artifacts.review(user_ref, project.project_id, match[1].lower(), match[2])
    return result(
        "已记录独立的人工代码/测试核验；仍需另行确认 Task 证据与完成。"
        if checked else "产物未核验：来源、文件或回执可能失效，请重新核对。",
        waiting=not checked)


def retract_artifact(artifacts, user_ref, project, match, result):
    retracted = artifacts.retract(user_ref, project.project_id, match[1].lower(), match[2])
    return result("产物已撤回；历史与原因保留，不能继续作为核验依据。"
                  if retracted else "产物未撤回：请核对当前项目和产物 ID。",
                  waiting=not retracted)


def verify_handoff_receipt(store, router, user_ref, project, match, result):
    row = router.detail(user_ref, project.project_id, match[1].lower())
    execution = (store.db.execute(
        "SELECT workspace FROM codex_executions WHERE handoff_id=? "
        "AND user_ref=? AND project_id=?",
        (row["handoff_id"], user_ref, project.project_id)).fetchone()
        if row and row["executor"] == "codex" else None)
    if not execution:
        return result("当前项目没有可核验的 Codex 执行回执。", waiting=True)
    from subprocess import SubprocessError
    from runtime.router.codex_cli import git_change_status, verify_receipt
    try:
        integrity = verify_receipt(store.db, user_ref, match[1].lower(),
                                   execution["workspace"])
    except (ValueError, OSError, SubprocessError):
        return result("回执工作树不可访问，无法核验文件完整性。", waiting=True)
    change = git_change_status(store.db, user_ref, project.project_id,
                               row["handoff_id"])
    return result(
        f"交接 {match[1].lower()}｜本地回执完整性：{integrity}。"
        "verified 仅说明本地回执与记录的 SHA-256 相符；仍须核对仓库改动、测试及 Task 证据。"
        + ("Git 来源核对：" + change if change else ""))


def handoff_detail(store, router, user_ref, project, match, result):
    row = router.detail(user_ref, project.project_id, match[1].lower())
    execution = (store.db.execute(
        "SELECT status,report_path,report_sha256 FROM codex_executions "
        "WHERE handoff_id=? AND user_ref=? AND project_id=?",
        (row["handoff_id"], user_ref, project.project_id)).fetchone() if row else None)
    from runtime.router.codex_cli import git_change_status
    change = (git_change_status(store.db, user_ref, project.project_id,
                                row["handoff_id"]) if row else None)
    change_note = f"Git 来源核对：{change}｜" if change else ""
    receipt = (f"｜本地回执：{execution['report_path']}｜SHA-256 记录值：{execution['report_sha256']}"
               if execution and execution['status'] == 'returned' and execution['report_sha256']
               else "")
    return result(
        f"交接 {row['handoff_id'][:8]}｜{row['executor']}｜{row['status']}｜"
        f"Task {row['task_id'][:8]}｜回传：{row['return_summary'] or '暂无'}｜"
        f"核验：{row['verification_note'] or '暂无'}｜"
        f"Codex 执行回执：{execution['status'] if execution else '无'}{receipt}｜"
        f"{change_note}"
        f"用户证据：{row['verification_evidence_id'][:8] if row['verification_evidence_id'] else '暂无'}。"
        "回执记录不代表文件完整性或任务完成，请另行核验。"
        if row else "当前项目没有该交接记录。", waiting=row is None)


def cancel_handoff(router, user_ref, project, match, result):
    cancelled = router.cancel(user_ref, project.project_id, match[1].lower())
    return result(
        "已取消 Stephen 的交接；本地 CLI 执行器会检查并尝试停止运行中的 Codex。若外部工具由用户另行启动，仍须在外部停止。"
        if cancelled else "当前项目没有可取消的交接。", waiting=not cancelled)
