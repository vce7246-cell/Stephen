"""Task Skill boundary over the local Task Store and a minimum-scope Grant."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolResultV1, VERSION
from runtime.database.repositories import Repository
from runtime.tasks.skill import TaskSkill
from runtime.tasks.store import TaskStore, grant_active
from runtime.tool_adapters.base import RuntimeToolOutcomeV1


@dataclass(frozen=True)
class TaskAnswer:
    outcome: RuntimeToolOutcomeV1


@dataclass(frozen=True)
class TaskReply:
    text: str
    status: str
    answer: TaskAnswer | None = None


@dataclass(frozen=True)
class TaskConnection:
    user_ref: str
    grant_ref: str
    timezone: str


class TaskCapability:
    def __init__(self, repository: Repository, connection: TaskConnection,
                 clock=lambda: datetime.now(timezone.utc)):
        self.repository = repository
        self.connection = connection
        self.clock = clock
        self.store = TaskStore(repository.db)
        self.skill = TaskSkill()

    def grant_active(self) -> bool:
        c = self.connection
        grant = self.repository.one("automation_grants", "grant_id", c.grant_ref)
        return bool(grant and grant["timezone"] == c.timezone and grant_active(
            self.repository, c.grant_ref, c.user_ref, self.clock()))

    def ask(self, text: str) -> TaskReply:
        if not self.grant_active():
            return TaskReply("任务权限未获批准或已失效。", "authorization_required")
        now = self.clock()
        request = self.skill.parse(text, now, self.connection.timezone)
        if request.question:
            return TaskReply(request.question, "needs_input")
        user = self.connection.user_ref
        task_id = None
        changed = False
        if request.tool_id == "task.create":
            task, changed = self.store.create(user, self.connection.grant_ref,
                                              request.title, request.due,
                                              self.connection.timezone, now)
            if not changed and task.grant_id != self.connection.grant_ref:
                return TaskReply("相同提醒仍绑定旧授权；请先取消该任务，再重新创建。", "needs_input")
            task_id = task.task_id
            text = ("已创建" if changed else "已存在相同") + f"提醒：{task.title}，{request.due.strftime('%Y-%m-%d %H:%M')}。"
        elif request.tool_id == "task.list":
            tasks = self.store.list_open(user, now)
            lines = []
            stopped = False
            for item in tasks[:5]:
                due = datetime.fromisoformat(item.due_time)
                schedule = self.repository.one("schedules", "schedule_id", f"task:{item.task_id}")
                label = "｜已过期" if due <= now else ""
                if not schedule or not schedule["enabled"]:
                    label += "｜提醒已停用"
                    stopped = True
                lines.append(
                    f"{item.title[:40]}｜"
                    f"{due.astimezone(ZoneInfo(self.connection.timezone)).strftime('%m-%d %H:%M')}"
                    f"{label}｜ID：{item.task_id}")
            text = ("待办：\n" + "\n".join(lines)
                    + (f"\n另有 {len(tasks) - 5} 项未显示。" if len(tasks) > 5 else "")
                    + ("\n已停用的提醒不会自动补发。归档前可延期、完成或取消待办。" if stopped else "")
                    if tasks else "目前没有待办任务。")
        elif request.tool_id == "task.defer":
            matches = self.store.resolve_open(user, request.title, now)
            if len(matches) != 1:
                return TaskReply("请指定唯一的任务名称或 ID；可先问“我还有什么待办？”。", "needs_input")
            task_id = matches[0].task_id
            if matches[0].grant_id != self.connection.grant_ref:
                return TaskReply("请使用原授权延期，或取消后重新创建提醒。", "needs_input")
            changed = self.store.defer(user, task_id, request.due,
                                       self.connection.timezone, now)
            if not changed:
                return TaskReply("无法延期，请核对待办状态、提醒和同名任务的时间。", "needs_input")
            text = f"已延期提醒：{matches[0].title}，{request.due.strftime('%Y-%m-%d %H:%M')}。"
        else:
            matches = self.store.resolve_open(user, request.title, now)
            if len(matches) != 1:
                return TaskReply("请指定唯一的任务名称或 ID；可先问“我还有什么待办？”。",
                                 "needs_input")
            task_id = matches[0].task_id
            status = "completed" if request.tool_id == "task.complete" else "cancelled"
            changed = self.store.change_status(user, task_id, status, now)
            if not changed:
                return TaskReply("该任务已不在待办列表中。", "needs_input")
            text = ("已完成：" if status == "completed" else "已取消提醒：") + matches[0].title
        call_id = str(uuid4())
        effect = "observed" if changed else "no_effect"
        result = ToolResultV1(
            VERSION, call_id, request.tool_id, "success",
            {"task_id": task_id}, ["write-local"] if changed else [],
            [f"task:{task_id}"] if changed and task_id else [],
            [f"task:{task_id}"] if task_id else [],
            {"category": "local_task"})
        outcome = RuntimeToolOutcomeV1(
            VERSION, f"interactive:{call_id}", f"interactive:{call_id}",
            f"task:{call_id}", result, effect,
            "do_not_retry" if changed else "safe_bounded")
        return TaskReply(text, "success", TaskAnswer(outcome))
