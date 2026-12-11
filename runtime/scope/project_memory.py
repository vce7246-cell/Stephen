"""Project memory commands for the current project."""

import re

from runtime.memory.service import _SENSITIVE, match_memory_target, memory_scope_conflict


def decision_versions(store, user_ref, project, versions, result):
    current, history = store.memory_versions(
        user_ref, project.project_id, versions[1].lower())
    if current is None:
        return result("当前项目没有找到这条决策。", waiting=True)
    lines = [f"当前决策｜{current['key']}：{current['value']}（{current['status']}；{current['updated_at']}）"]
    lines += [f"已替换版本 {row['revision']}｜{row['value']}（{row['replaced_at']} 被替换）"
              for row in history]
    return result("项目决策版本：\n" + "\n".join(lines))


def delete_memory(store, user_ref, project, purge, result):
    changed = store.delete_memory(user_ref, project.project_id, purge[1].lower())
    return result("已删除项目长期记忆条目及其决策版本。" if changed else
                  "当前项目没有找到这条记忆。", waiting=not changed)


def list_memories(store, user_ref, project, command, result):
    match = re.fullmatch(r"列出项目记忆(?: 页 ([1-9][0-9]{0,3}))?", command)
    if not match:
        return result("请说“列出项目记忆”或“列出项目记忆 页 <页码>”。", waiting=True)
    records = store.memories(user_ref, project.project_id)
    page = int(match[1] or 1)
    selected = records[(page - 1) * 10:page * 10]
    if not selected and page > 1:
        return result(f"当前项目记忆共 {len(records)} 条；第 {page} 页不存在。", waiting=True)
    return result(f"当前项目记忆｜第 {page} 页／共 {len(records)} 条：\n" +
                  ("\n".join(
                      f"{r['category']}｜{r['key']}：{r['value']}（ID：{r['memory_id']}；"
                      f"来源：用户明确保存；可信程度：用户确认，未外部核验；"
                      f"形成：{r['created_at']}；更新：{r['updated_at']}）"
                      for r in selected) if selected else "无。"))


def save_memory(store, user_ref, project, command, match, result):
    if _SENSITIVE.search(command):
        return result("这类敏感信息不能写入长期记忆。")
    category = "Decision" if match[1] == "决策" else "Knowledge"
    try:
        record = store.save_memory(user_ref, project.project_id,
                                   category, match[2], match[3])
    except ValueError:
        return result("项目记忆需要明确的名称与不超过 300 字的内容。", waiting=True)
    return result(f"已保存到项目 {project.name}：{record['key']}（ID：{record['memory_id']}）。")


def correct_memory(store, user_ref, project, match, result):
    record = store.db.execute(
        "SELECT * FROM project_memories WHERE user_ref=? AND project_id=? "
        "AND memory_id=? AND status='active'",
        (user_ref, project.project_id, match[1].lower())).fetchone()
    if record is None:
        return result("当前项目没有找到这条有效记忆。", waiting=True)
    if _SENSITIVE.search(match[2]):
        return result("这类敏感信息不能写入长期记忆。")
    try:
        store.save_memory(user_ref, project.project_id, record["category"],
                          record["key"], match[2])
    except ValueError:
        return result("内容须非空且不超过 300 字。", waiting=True)
    return result("已修正当前项目记忆；后续只读取新内容。")


def withdraw_memory(store, user_ref, project, match, result):
    changed = store.disable_memory(user_ref, project.project_id, match[1].lower())
    return result("已撤回当前项目记忆。" if changed else "当前项目没有找到这条有效记忆。")


def change_by_description(store, user_ref, project, command, natural_withdraw, natural_correct, result):
    if memory_scope_conflict(command, True):
        return result("这看起来是个人记忆；请先进入个人模式再核对。"
                      "当前项目记忆未修改。", waiting=True)
    record = match_memory_target(
        store.memories(user_ref, project.project_id),
        (natural_withdraw or natural_correct)[1])
    if record is None:
        return result("当前项目未找到唯一匹配的记忆；可先查看项目记忆。", waiting=True)
    if natural_withdraw:
        store.disable_memory(user_ref, project.project_id, record["memory_id"])
        return result("已撤回当前项目记忆；后续 Context 不再引用。")
    value = natural_correct[2].strip()
    if _SENSITIVE.search(value):
        return result("这类敏感信息不能写入长期记忆。", waiting=True)
    try:
        store.save_memory(user_ref, project.project_id, record["category"],
                          record["key"], value)
    except ValueError:
        return result("内容须非空且不超过 300 字。", waiting=True)
    return result("已修正当前项目记忆；后续只读取新内容。")
