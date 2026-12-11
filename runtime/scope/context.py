"""Small, source-labelled project snapshot for user inspection and later handoff."""

import json
import re
from datetime import datetime, timezone

from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.goals.progress import GoalProgressStore
from runtime.router.artifacts import AgentArtifactStore
from runtime.scope.store import ScopeStore


class ProjectContextBuilder:
    def __init__(self, store: ScopeStore, *, max_chars: int = 8000):
        self.store = store
        self.max_chars = max_chars

    @staticmethod
    def _relevant(query: str, *values: str | None) -> bool:
        if not query:
            return True
        if any(query in value or value in query for value in values if value):
            return True
        if not re.search(r"为什么|为何|解释|说明|原因|怎么理解|请分析|请归纳|下一步|谁|进展|进度|怎么样|如何", query):
            return False
        generic = {"这个", "那个", "当前", "现在", "目前", "什么", "为何", "怎么", "请问",
                   "关于", "项目", "目标", "任务", "原因", "说明", "解释", "一下",
                   "下一", "一步", "由谁", "谁来", "来做"}
        terms = {query[i:i + 2] for i in range(len(query) - 1)
                 if re.fullmatch(r"[\u4e00-\u9fff]{2}|[A-Za-z0-9]{2}", query[i:i + 2])}
        return any(term in value for term in terms - generic for value in values if value)

    def build(self, user_ref: str, project_id: str, query: str = "") -> dict:
        project = self.store.current(user_ref)
        if project is None or project.project_id != project_id:
            raise ValueError("current project scope required")
        query = query.strip()[:200]
        mentioned_ids = set(re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8}(?![0-9a-fA-F])", query))
        dependency_query = query in {"依赖", "前置任务", "任务依赖"}
        goals = GoalStore(self.store.db, project_id)
        tasks = GoalTaskStore(self.store.db, goals)
        progress = GoalProgressStore(self.store.db, goals)
        artifact_store = AgentArtifactStore(self.store.db)
        snapshot = {
            "scope": {"mode": "project", "project_id": project_id,
                      "project_name": project.name, "user_ref": user_ref},
            "request": query,
            "selected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "goals": [], "memories": [], "truncated": False,
            "critical_omission": False,
            "omitted": {"goals": 0, "tasks": 0, "dependencies": 0, "milestones": 0,
                        "evidence": 0, "artifacts": 0, "memories": 0},
            "selection": "优先当前项目中与请求文字匹配的有效来源；无查询词时取最近条目。",
        }
        def omit(kind, count, *, critical=False):
            if count:
                snapshot["omitted"][kind] += count
                snapshot["truncated"] = True
                snapshot["critical_omission"] |= critical

        for goal in goals.list(user_ref):
            milestones = progress.list_for_goal(user_ref, goal.goal_id[:8]) or ()
            goal_tasks = tasks.list_for_goal(user_ref, goal.goal_id[:8]) or ()
            if not (goal.goal_id[:8] in mentioned_ids
                    or self._relevant(query, goal.title, goal.success_criteria)
                    or any(item.task_id[:8] in mentioned_ids for item in goal_tasks)
                    or any(self._relevant(query, item.title, item.expected_evidence)
                           for item in milestones)
                    or any(self._relevant(query, item.title, item.success_criteria)
                           for item in goal_tasks)
                    or (dependency_query and any(
                        tasks.dependencies(user_ref, item.task_id[:8]) for item in goal_tasks))):
                continue
            if len(snapshot["goals"]) >= 3:
                omit("goals", 1, critical=True)
                continue
            matched_tasks = [task for task in goal_tasks if query and
                             (task.task_id[:8] in mentioned_ids
                              or self._relevant(query, task.title, task.success_criteria)
                              or (dependency_query and tasks.dependencies(
                                  user_ref, task.task_id[:8])))]
            other_tasks = [task for task in reversed(goal_tasks) if task not in matched_tasks]
            selected_tasks = (matched_tasks + other_tasks)[:4]
            omit("tasks", len(goal_tasks) - len(selected_tasks),
                 critical=len(matched_tasks) > 4)
            matched_milestones = [item for item in milestones if query and
                                  self._relevant(query, item.title, item.expected_evidence)]
            other_milestones = [item for item in reversed(milestones)
                                if item not in matched_milestones]
            selected_milestones = (matched_milestones + other_milestones)[:4]
            omit("milestones", len(milestones) - len(selected_milestones),
                 critical=len(matched_milestones) > 4)
            linked = []
            for task in selected_tasks:
                all_evidence = tasks.evidence(user_ref, task.task_id[:8]) or ()
                evidence = all_evidence[-2:]
                omit("evidence", len(all_evidence) - len(evidence),
                     critical="证据" in query or "验收" in query)
                handoff = self.store.db.execute(
                    "SELECT handoff_id,executor,status,updated_at,verification_evidence_id FROM agent_handoffs "
                    "WHERE task_id=? AND user_ref=? AND project_id=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (task.task_id, user_ref, project_id)).fetchone()
                all_artifacts = artifact_store.for_task(user_ref, project_id, task.task_id[:8])
                artifacts = all_artifacts[-2:]
                omit("artifacts", len(all_artifacts) - len(artifacts),
                     critical="产物" in query or "交付" in query)
                prerequisites = tasks.dependencies(user_ref, task.task_id[:8]) or ()
                omit("dependencies", max(0, len(prerequisites) - 4),
                     critical="依赖" in query or "前置" in query)
                open_disputes = {row[0] for row in self.store.db.execute(
                    "SELECT evidence_id FROM task_evidence_disputes WHERE task_id=? "
                    "AND user_ref=? AND status='open'", (task.task_id, user_ref))}
                linked.append({"task_id": task.task_id, "title": task.title,
                               "status": tasks.progress_status(user_ref, task.task_id[:8]),
                               "evidence_disputed": bool(open_disputes),
                               "success_criteria": task.success_criteria,
                               "source": "goal_task", "handoff": dict(handoff) if handoff else None,
                               "artifacts": [{"artifact_id": row["artifact_id"],
                                              "handoff_id": row["handoff_id"],
                                              "relative_path": row["relative_path"],
                                              "status": state, "source": "codex_handoff"}
                                             for row, state in artifacts],
                               "dependencies": [{"task_id": item.task_id, "title": item.title,
                                                "status": tasks.progress_status(user_ref, item.task_id[:8])}
                                                for item in prerequisites[:4]],
                               "evidence": [
                                   {"evidence_id": item.evidence_id, "summary": item.summary,
                                    "source": item.evidence_type, "recorded_at": item.recorded_at,
                                    "valid": bool(item.valid),
                                    "disputed": item.evidence_id in open_disputes}
                                   for item in evidence]})
            all_goal_evidence = progress.evidence_for_goal(user_ref, goal.goal_id[:8]) or ()
            goal_evidence = all_goal_evidence[-3:]
            omit("evidence", len(all_goal_evidence) - len(goal_evidence),
                 critical="证据" in query or "验收" in query)
            milestone_items = [{"milestone_id": item.milestone_id, "title": item.title,
                                "status": item.status, "expected_evidence": item.expected_evidence}
                               for item in selected_milestones]
            open_goal_disputes = {row[0] for row in self.store.db.execute(
                "SELECT evidence_id FROM goal_evidence_disputes WHERE goal_id=? "
                "AND user_ref=? AND status='open'", (goal.goal_id, user_ref))}
            evidence_items = [{"evidence_id": item["evidence_id"],
                               "milestone_id": item["milestone_id"],
                               "summary": item["summary"], "source": item["evidence_type"],
                               "valid": bool(item["valid"]),
                               "disputed": item["evidence_id"] in open_goal_disputes,
                               "recorded_at": item["recorded_at"]}
                              for item in goal_evidence]
            disputed = bool(open_goal_disputes) or bool(self.store.db.execute(
                "SELECT 1 FROM task_evidence_disputes WHERE goal_id=? AND user_ref=? "
                "AND status='open' LIMIT 1", (goal.goal_id, user_ref)).fetchone())
            snapshot["goals"].append({"goal_id": goal.goal_id, "title": goal.title,
                "evidence_disputed": disputed or any(t["evidence_disputed"] for t in linked),
                "status": goal.status, "revision": goal.revision,
                "confirmed_at": goal.confirmed_at,
                "success_criteria": goal.success_criteria, "deadline_note": goal.deadline_note,
                "review_rhythm": goal.review_rhythm, "source": "confirmed_goal" if goal.confirmed_at
                else "draft_goal", "tasks": linked,
                "milestones": milestone_items, "evidence": evidence_items})
        for row in self.store.memories(user_ref, project_id):
            if not self._relevant(query, row["key"], row["value"]):
                continue
            if len(snapshot["memories"]) >= 3:
                omit("memories", 1, critical=bool(query))
                continue
            snapshot["memories"].append({"memory_id": row["memory_id"],
                "category": row["category"], "key": row["key"], "value": row["value"],
                "source": row["source"], "updated_at": row["updated_at"]})
        profile = self.store.project_profile(user_ref, project_id)
        if any(value["entries"] for key, value in profile.items() if key != "项目名称"):
            matching = {key for key, value in profile.items() if key != "项目名称"
                        and value["entries"] and self._relevant(query, key, *(
                            item[part] for item in value["entries"] for part in ("value", "source")))}
            snapshot["project_profile"] = {key: value for key, value in profile.items()
                                           if value["entries"] and (not query or not matching
                                                                    or key == "项目名称" or key in matching)}
        def size():
            return len(json.dumps(snapshot, ensure_ascii=False))
        while size() > self.max_chars:
            snapshot["truncated"] = True
            if snapshot.get("project_profile"):
                snapshot["omitted"]["context_entries"] = sum(
                    len(item["entries"]) for item in snapshot.pop("project_profile").values())
                snapshot["critical_omission"] = True
            elif any(goal["evidence"] for goal in snapshot["goals"]):
                next(goal["evidence"] for goal in reversed(snapshot["goals"])
                     if goal["evidence"]).pop(0)
                omit("evidence", 1, critical="证据" in query or "验收" in query)
            elif any(goal["milestones"] for goal in snapshot["goals"]):
                next(goal["milestones"] for goal in reversed(snapshot["goals"])
                     if goal["milestones"]).pop()
                omit("milestones", 1, critical="里程碑" in query)
            elif any(goal["tasks"] and goal["tasks"][-1]["evidence"] for goal in snapshot["goals"]):
                next(goal["tasks"][-1]["evidence"] for goal in reversed(snapshot["goals"])
                     if goal["tasks"] and goal["tasks"][-1]["evidence"]).pop()
                omit("evidence", 1, critical="证据" in query or "验收" in query)
            elif any(task["artifacts"] for goal in snapshot["goals"]
                     for task in goal["tasks"]):
                next(task["artifacts"] for goal in reversed(snapshot["goals"])
                     for task in reversed(goal["tasks"]) if task["artifacts"]).pop(0)
                omit("artifacts", 1, critical="产物" in query or "交付" in query)
            elif any(goal["tasks"] for goal in snapshot["goals"]):
                next(goal["tasks"] for goal in reversed(snapshot["goals"])
                     if goal["tasks"]).pop()
                omit("tasks", 1, critical=bool(query))
            elif snapshot["memories"]:
                snapshot["memories"].pop()
                omit("memories", 1, critical=bool(query))
            elif snapshot["goals"]:
                snapshot["goals"].pop()
                omit("goals", 1, critical=True)
            else:
                raise ValueError("project scope exceeds context limit")
        return snapshot

    def describe(self, user_ref: str, project_id: str, query: str = "") -> str:
        data = self.build(user_ref, project_id, query)
        lines = [f"当前依据｜项目 {data['scope']['project_name']}（{project_id[:8]}）"]
        for goal in data["goals"]:
            lines.append(f"Goal {goal['goal_id'][:8]}｜{goal['title']}｜{goal['status']}｜修订 {goal['revision']}｜来源：{goal['source']}" +
                         ('｜证据争议待处理' if goal['evidence_disputed'] else ''))
            for milestone in goal["milestones"]:
                lines.append(f"  里程碑 {milestone['milestone_id'][:8]}｜{milestone['title']}｜{milestone['status']}")
            for item in goal["evidence"]:
                lines.append(f"  Goal 证据 {item['evidence_id'][:8]}｜{item['summary']}｜"
                             f"{'争议待处理' if item['disputed'] else '有效' if item['valid'] else '已失效/待核验'}｜来源：{item['source']}")
            for task in goal["tasks"]:
                lines.append(f"  Task {task['task_id'][:8]}｜{task['title']}｜{task['status']}" +
                             ("｜证据争议待处理" if task["evidence_disputed"] else ""))
                for prerequisite in task["dependencies"]:
                    lines.append(f"    前置任务 {prerequisite['task_id'][:8]}｜"
                                 f"{prerequisite['title']}｜{prerequisite['status']}")
                if task["handoff"]:
                    handoff = task["handoff"]
                    lines.append(f"    人工转交 {handoff['handoff_id'][:8]}｜{handoff['executor']}｜"
                                 f"{handoff['status']}｜来源：用户转交记录")
                for artifact in task["artifacts"]:
                    lines.append(f"    产物 {artifact['artifact_id'][:8]}｜交接 {artifact['handoff_id'][:8]}｜"
                                 f"{artifact['relative_path']}｜{artifact['status']}｜来源：Codex 交接文件引用")
                for item in task["evidence"]:
                    lines.append(f"    证据 {item['evidence_id'][:8]}｜{item['summary']}｜"
                                 f"{'争议待处理' if item['disputed'] else '有效' if item['valid'] else '已失效'}｜来源：{item['source']}")
        for item in data["memories"]:
            lines.append(f"记忆 {item['memory_id'][:8]}｜{item['key']}：{item['value']}｜来源：用户明确保存｜更新：{item['updated_at']}")
        for field, value in data.get("project_profile", {}).items():
            lines.append(f"项目资料 {field}｜{value['status']}")
            for item in value["entries"]:
                lines.append(f"  {item['entry_id']}｜{item['value']}｜{item['validity']}｜"
                             f"来源：{item['source']}（{item['verification']}）｜更新：{item['updated_at']}｜"
                             f"有效至：{item['valid_until']}")
        if data["truncated"]:
            counts = "、".join(f"{label} {data['omitted'][key]}" for key, label in
                              (("goals", "Goal"), ("tasks", "Task"), ("dependencies", "前置任务"),
                               ("milestones", "里程碑"), ("evidence", "证据"), ("artifacts", "产物"),
                               ("memories", "记忆"), ("context_entries", "项目资料"))
                              if data["omitted"].get(key))
            lines.append(f"已省略：{counts}；" +
                         ("关键匹配材料未进入当前快照，请缩小查询。" if data["critical_omission"]
                          else "次要材料未进入当前快照，可缩小查询查看。"))
        if len(lines) == 1:
            lines.append("没有匹配的项目依据。可调整查询词或补充项目资料。")
        return "\n".join(lines)



