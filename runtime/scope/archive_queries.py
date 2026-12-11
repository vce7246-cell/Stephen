"""Read-only views of archived project records."""

import re


def list_memories(store, user_ref, command, find_project, result):
    match = re.fullmatch(r"查看归档项目记忆 ([0-9a-fA-F]{8})(?: 页 ([1-9][0-9]{0,3}))?", command)
    project = (find_project(user_ref, match[1].lower()) if match else
               find_project(user_ref, command[len("查看归档项目记忆 "):].strip()))
    if project is None or project.status != "archived":
        return result("请指定本人唯一已归档项目 ID，可加“页 <页码>”。", waiting=True)
    page = int(match[2] or 1) if match else 1
    total = store.db.execute(
        "SELECT COUNT(*) FROM project_memories WHERE user_ref=? AND project_id=? "
        "AND status='active'", (user_ref, project.project_id)).fetchone()[0]
    records = store.db.execute(
        "SELECT * FROM project_memories WHERE user_ref=? AND project_id=? "
        "AND status='active' ORDER BY updated_at DESC,memory_id LIMIT 10 OFFSET ?",
        (user_ref, project.project_id, (page - 1) * 10)).fetchall()
    if not records and page > 1:
        return result(f"该归档项目记忆共 {total} 条；第 {page} 页不存在。", waiting=True)
    return result(f"归档项目 {project.name} 的记忆｜第 {page} 页／共 {total} 条：\n" +
                  ("\n".join(f"{r['category']}｜{r['key']}：{r['value']}（ID：{r['memory_id']}）"
                             for r in records) if records else "无。"))


def decision_versions(store, user_ref, command, find_project, result):
    match = re.fullmatch(
        r"查看归档项目决策版本 ([0-9a-fA-F]{8}) ([0-9a-fA-F-]{36})(?: 页 ([1-9][0-9]{0,3}))?",
        command)
    archived = find_project(user_ref, match[1].lower()) if match else None
    if archived is None or archived.status != "archived":
        return result("请指定本人已归档项目 ID 和完整决策 ID。", waiting=True)
    current = store.db.execute(
        "SELECT * FROM project_memories WHERE user_ref=? AND project_id=? "
        "AND memory_id=? AND category='Decision'",
        (user_ref, archived.project_id, match[2].lower())).fetchone()
    if current is None:
        return result("该归档项目没有这条决策。", waiting=True)
    page = int(match[3] or 1)
    total = store.db.execute(
        "SELECT COUNT(*) FROM project_memory_revisions WHERE memory_id=?",
        (current["memory_id"],)).fetchone()[0]
    history = store.db.execute(
        "SELECT revision,value,source,recorded_at,replaced_at FROM project_memory_revisions "
        "WHERE memory_id=? ORDER BY revision DESC LIMIT 20 OFFSET ?",
        (current["memory_id"], (page - 1) * 20)).fetchall()
    if page > 1 and not history:
        return result(f"该归档项目决策共 {total} 个旧版本；第 {page} 页不存在。", waiting=True)
    lines = [f"归档项目 {archived.name}｜只读决策 {current['memory_id']}｜{current['key']}",
             f"当前：{current['value']}｜来源：{current['source']}｜更新：{current['updated_at']}",
             f"旧版本共 {total} 个｜第 {page} 页："]
    lines.extend(f"修订 {row['revision']}｜{row['value']}｜来源：{row['source']}｜"
                 f"形成：{row['recorded_at']}｜替换：{row['replaced_at']}" for row in history)
    if not history:
        lines.append("无")
    return result("\n".join(lines))


def list_goals(store, user_ref, command, find_project, result):
    match = re.fullmatch(r"查看归档项目目标 ([0-9a-fA-F]{8})(?: 页 ([1-9][0-9]{0,3}))?", command)
    archived = (find_project(user_ref, match[1].lower()) if match else
                find_project(user_ref, command[len("查看归档项目目标 "):].strip()))
    if archived is None or archived.status != "archived":
        return result("请指定本人唯一已归档项目 ID，可加“页 <页码>”。", waiting=True)
    page = int(match[2] or 1) if match else 1
    total = store.db.execute(
        "SELECT COUNT(*) FROM personal_goals WHERE user_ref=? AND project_id=?",
        (user_ref, archived.project_id)).fetchone()[0]
    rows = store.db.execute("""SELECT g.goal_id,g.title,g.status,
                c.confirmed_at FROM personal_goals g LEFT JOIN goal_completions c
                ON c.goal_id=g.goal_id WHERE g.user_ref=? AND g.project_id=?
                ORDER BY g.updated_at DESC,g.goal_id LIMIT 20 OFFSET ?""",
        (user_ref, archived.project_id, (page - 1) * 20)).fetchall()
    if not rows and page > 1:
        return result(f"该归档项目目标共 {total} 项；第 {page} 页不存在。", waiting=True)
    return result(f"归档项目 {archived.name} 的目标｜第 {page} 页／共 {total} 项：\n" +
                  ("\n".join(f"{row['goal_id'][:8]}｜{row['title']}｜"
                             f"{'completed' if row['confirmed_at'] else row['status']}"
                             for row in rows) if rows else "无。"))


def goal_detail(store, user_ref, command, find_project, result):
    match = re.fullmatch(r"查看归档项目目标详情 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})(?: 页 ([1-9][0-9]{0,3}))?", command)
    archived = find_project(user_ref, match[1].lower()) if match else None
    if not archived or archived.status != "archived":
        return result("请指定本人唯一已归档项目 ID 和 Goal ID。", waiting=True)
    rows = store.db.execute(
        "SELECT g.*,c.confirmed_at AS completed_at FROM personal_goals g "
        "LEFT JOIN goal_completions c ON c.goal_id=g.goal_id "
        "WHERE g.user_ref=? AND g.project_id=? AND substr(g.goal_id,1,8)=?",
        (user_ref, archived.project_id, match[2].lower())).fetchall()
    if len(rows) != 1:
        return result("该归档项目没有唯一匹配的 Goal。", waiting=True)
    goal = rows[0]
    page = int(match[3] or 1)
    task_count = store.db.execute(
        "SELECT COUNT(*) FROM personal_goal_tasks WHERE user_ref=? AND goal_id=?",
        (user_ref, goal["goal_id"])).fetchone()[0]
    evidence_count = store.db.execute(
        "SELECT COUNT(*) FROM goal_progress_evidence WHERE user_ref=? AND goal_id=?",
        (user_ref, goal["goal_id"])).fetchone()[0]
    tasks = store.db.execute(
        "SELECT task_id,title,status FROM personal_goal_tasks "
        "WHERE user_ref=? AND goal_id=? ORDER BY created_at,task_id LIMIT 20 OFFSET ?",
        (user_ref, goal["goal_id"], (page - 1) * 20)).fetchall()
    evidence = store.db.execute(
        "SELECT evidence_id,evidence_type,summary,source_ref,valid,recorded_at "
        "FROM goal_progress_evidence WHERE user_ref=? AND goal_id=? "
        "ORDER BY recorded_at DESC,evidence_id DESC LIMIT 10 OFFSET ?",
        (user_ref, goal["goal_id"], (page - 1) * 10)).fetchall()
    if page > 1 and not tasks and not evidence:
        return result(f"该归档 Goal 有 {task_count} 个 Task、{evidence_count} 条证据；第 {page} 页不存在。", waiting=True)
    disputed = {row[0] for row in store.db.execute(
        "SELECT evidence_id FROM goal_evidence_disputes WHERE user_ref=? "
        "AND goal_id=? AND status='open'", (user_ref, goal["goal_id"]))}
    lines = [f"归档项目 {archived.name}（{archived.project_id[:8]}）｜只读 Goal {goal['goal_id'][:8]}：{goal['title']}",
             f"状态：{'completed' if goal['completed_at'] else goal['status']}｜修订 {goal['revision']}｜完成标准：{goal['success_criteria'] or '未设置'}｜期限：{goal['deadline_note'] or '未设置'}",
             f"第 {page} 页｜Task 共 {task_count} 个，Goal 证据共 {evidence_count} 条；Task：" + ("；".join(f"{t['task_id'][:8]} {t['title']} {t['status']}" for t in tasks) if tasks else "无"),
             "Goal 证据："]
    lines.extend(f"{e['evidence_id'][:8]}｜{e['evidence_type']}｜{'争议待处理' if e['evidence_id'] in disputed else '有效' if e['valid'] else '已失效/待核验'}｜{e['recorded_at']}｜{e['summary']}" +
                 (f"｜来源：{e['source_ref'][:120]}" if e["source_ref"] else "") for e in evidence)
    if not evidence:
        lines.append("无")
    return result("\n".join(lines))


def task_detail(store, user_ref, command, find_project, result):
    match = re.fullmatch(r"查看归档项目任务详情 ([0-9a-fA-F]{8}) ([0-9a-fA-F]{8})(?: 页 ([1-9][0-9]{0,3}))?", command)
    archived = find_project(user_ref, match[1].lower()) if match else None
    if not archived or archived.status != "archived":
        return result("请指定本人唯一已归档项目 ID 和 Task ID。", waiting=True)
    rows = store.db.execute(
        "SELECT t.*,g.title AS goal_title FROM personal_goal_tasks t "
        "JOIN personal_goals g ON g.goal_id=t.goal_id AND g.user_ref=t.user_ref "
        "WHERE t.user_ref=? AND g.project_id=? AND substr(t.task_id,1,8)=?",
        (user_ref, archived.project_id, match[2].lower())).fetchall()
    if len(rows) != 1:
        return result("该归档项目没有唯一匹配的 Task。", waiting=True)
    task = rows[0]
    page = int(match[3] or 1)
    evidence_count = store.db.execute(
        "SELECT COUNT(*) FROM goal_evidence WHERE user_ref=? AND task_id=?",
        (user_ref, task["task_id"])).fetchone()[0]
    dispute_count = store.db.execute(
        "SELECT COUNT(*) FROM task_evidence_disputes WHERE user_ref=? AND task_id=?",
        (user_ref, task["task_id"])).fetchone()[0]
    handoff_count = store.db.execute(
        "SELECT COUNT(*) FROM agent_handoffs WHERE user_ref=? AND project_id=? AND task_id=?",
        (user_ref, archived.project_id, task["task_id"])).fetchone()[0]
    artifact_count = store.db.execute(
        "SELECT COUNT(*) FROM agent_artifacts WHERE user_ref=? AND project_id=? AND task_id=?",
        (user_ref, archived.project_id, task["task_id"])).fetchone()[0]
    evidence = store.db.execute(
        "SELECT evidence_id,evidence_type,summary,valid,invalid_reason,recorded_at "
        "FROM goal_evidence WHERE user_ref=? AND task_id=? "
        "ORDER BY recorded_at DESC,evidence_id DESC LIMIT 10 OFFSET ?",
        (user_ref, task["task_id"], (page - 1) * 10)).fetchall()
    disputes = store.db.execute(
        "SELECT dispute_id,status,reason FROM task_evidence_disputes "
        "WHERE user_ref=? AND task_id=? ORDER BY reported_at DESC,dispute_id DESC LIMIT 5 OFFSET ?",
        (user_ref, task["task_id"], (page - 1) * 5)).fetchall()
    handoffs = store.db.execute(
        "SELECT h.handoff_id,h.executor,h.status,h.return_summary,h.verification_note,"
        "h.verification_evidence_id,x.status AS execution_status,x.report_path,"
        "x.report_sha256 FROM agent_handoffs h LEFT JOIN codex_executions x "
        "ON x.handoff_id=h.handoff_id AND x.user_ref=h.user_ref "
        "WHERE h.user_ref=? AND h.project_id=? AND h.task_id=? "
        "ORDER BY h.created_at DESC,h.handoff_id DESC LIMIT 5 OFFSET ?",
        (user_ref, archived.project_id, task["task_id"], (page - 1) * 5)).fetchall()
    artifacts = store.db.execute(
        "SELECT artifact_id,handoff_id,relative_path,sha256,status,review_note,registered_at "
        "FROM agent_artifacts WHERE user_ref=? AND project_id=? AND task_id=? "
        "ORDER BY registered_at DESC,artifact_id DESC LIMIT 10 OFFSET ?",
        (user_ref, archived.project_id, task["task_id"], (page - 1) * 10)).fetchall()
    if page > 1 and not evidence and not disputes and not handoffs and not artifacts:
        return result(f"该归档 Task 有 {evidence_count} 条证据、{dispute_count} 条争议、"
                      f"{handoff_count} 次交接、{artifact_count} 条产物；第 {page} 页不存在。", waiting=True)
    lines = [f"归档项目 {archived.name}（{archived.project_id[:8]}）｜只读 Task {task['task_id'][:8]}：{task['title']}",
             f"Goal：{task['goal_title']}（{task['goal_id'][:8]}）｜状态：{task['status']}｜完成标准：{task['success_criteria']}",
             f"第 {page} 页｜Task 证据共 {evidence_count} 条、争议共 {dispute_count} 条、"
             f"交接共 {handoff_count} 次、产物共 {artifact_count} 条；证据："]
    lines.extend(f"{e['evidence_id'][:8]}｜{e['evidence_type']}｜{'有效' if e['valid'] else '已失效'}｜{e['recorded_at']}｜{e['summary']}" +
                 (f"｜失效原因：{e['invalid_reason']}" if e["invalid_reason"] else "") for e in evidence)
    if not evidence:
        lines.append("无")
    lines.extend(f"争议 {d['dispute_id'][:8]}｜{d['status']}｜{d['reason']}" for d in disputes)
    lines.extend(
        f"交接 {h['handoff_id'][:8]}｜{h['executor']}｜{h['status']}｜"
        f"回传：{h['return_summary'] or '无'}｜核验：{h['verification_note'] or '无'}｜"
        f"用户证据：{h['verification_evidence_id'][:8] if h['verification_evidence_id'] else '无'}｜"
        f"本地执行：{h['execution_status'] or '无'}" +
        (f"｜回执：{h['report_path']}｜SHA-256：{h['report_sha256']}"
         if h['execution_status'] == 'returned' and h['report_sha256'] else "")
        for h in handoffs)
    lines.extend(
        f"产物 {a['artifact_id'][:8]}｜交接 {a['handoff_id'][:8]}｜"
        f"文件 {a['relative_path']}｜SHA-256：{a['sha256']}｜"
        f"登记时人工状态：{a['status']}｜{a['registered_at']}" +
        (f"｜说明：{a['review_note']}" if a['review_note'] else "") +
        "｜归档历史引用，当前文件与回执未重新核验"
        for a in artifacts)
    return result("\n".join(lines))
