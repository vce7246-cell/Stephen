"""Deterministic Task Skill: explicit intent and bounded Chinese time parsing."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


_CREATE = re.compile(r"^(?:请|帮我)?\s*(.*?)提醒我\s*(.+?)[。！!？?]*$")
_TIME = re.compile(
    r"^(今天|明天|后天)\s*(上午|下午|晚上)\s*(\d{1,2})点"
    r"(?:(半)|(\d{1,2})分?)?$"
)
_AFTER_MINUTES = re.compile(r"^([1-9]\d?)分钟后$")
_DEFER = re.compile(
    r"^延期(?:提醒|任务)\s*(今天|明天|后天)\s*(上午|下午|晚上)\s*"
    r"(\d{1,2})点(?:(半)|(\d{1,2})分?)?\s*(.+?)$")


@dataclass(frozen=True)
class TaskRequest:
    tool_id: str
    title: str = ""
    due: datetime | None = None
    question: str | None = None


class TaskSkill:
    @staticmethod
    def intent(text: str) -> str | None:
        if not isinstance(text, str):
            return None
        clean = text.strip()
        if clean.startswith(("完成", "已完成")):
            return "task.complete"
        if clean.startswith(("延期提醒", "延期任务")):
            return "task.defer"
        if clean.startswith(("取消提醒", "取消任务", "取消待办")):
            return "task.cancel"
        if re.search(r"待办|我的任务|列出任务", clean) and re.search(
                r"什么|哪些|列出|查看|还有", clean):
            return "task.list"
        if "提醒我" in clean:
            return "task.create"
        return None

    def parse(self, text: str, now: datetime, timezone_name: str) -> TaskRequest:
        tool_id = self.intent(text)
        if tool_id is None:
            raise ValueError("unsupported task intent")
        clean = text.strip().rstrip("。！!？? ")
        if tool_id == "task.list":
            return TaskRequest(tool_id)
        if tool_id in {"task.complete", "task.cancel"}:
            prefix = ("已完成" if clean.startswith("已完成") else "完成") if tool_id == "task.complete" else (
                "取消提醒" if clean.startswith("取消提醒") else
                "取消任务" if clean.startswith("取消任务") else "取消待办")
            title = clean[len(prefix):].strip()
            if tool_id == "task.complete" and not title:
                return TaskRequest(tool_id, question="请说明要完成哪项任务。")
            return TaskRequest(tool_id, title=title)
        if tool_id == "task.defer":
            match = _DEFER.fullmatch(clean)
            if not match:
                return TaskRequest(tool_id, question="请给出延期后的确切时间和任务名称，例如“延期提醒明天下午3点提交报告”。")
            day, period, hour_text, half, minute_text, title = match.groups()
            hour, minute = int(hour_text), 30 if half else int(minute_text or 0)
            if not 1 <= hour <= 12 or minute > 59:
                return TaskRequest(tool_id, question="延期时间无效，请给出确切日期和时间。")
            if period == "上午":
                hour %= 12
            elif period == "下午":
                hour = 12 if hour == 12 else hour + 12
            elif hour < 6 or hour == 12:
                return TaskRequest(tool_id, question="“晚上”的时刻不明确，请改用上午或下午的明确时间。")
            else:
                hour += 12
            local_now = now.astimezone(ZoneInfo(timezone_name))
            due = (local_now + timedelta(days={"今天": 0, "明天": 1, "后天": 2}[day])).replace(
                hour=hour, minute=minute, second=0, microsecond=0)
            if due <= local_now:
                return TaskRequest(tool_id, question="该延期时间已经过去，请提供未来的日期和时间。")
            return TaskRequest(tool_id, title=title.strip(), due=due)
        match = _CREATE.fullmatch(clean)
        if not match or not match[2].strip():
            return TaskRequest(tool_id, question="请说明提醒内容和确切时间。")
        when, title = match[1].strip(), match[2].strip()
        relative = _AFTER_MINUTES.fullmatch(when)
        if relative:
            return TaskRequest(tool_id, title=title,
                               due=now.astimezone(ZoneInfo(timezone_name)) +
                               timedelta(minutes=int(relative[1])))
        time_match = _TIME.fullmatch(when)
        if not time_match:
            return TaskRequest(tool_id, question="请给出确切日期和时间，例如“明天下午3点提醒我提交报告”。")
        day, period, hour_text, half, minute_text = time_match.groups()
        hour = int(hour_text)
        minute = 30 if half else int(minute_text or 0)
        if not 1 <= hour <= 12 or minute > 59:
            return TaskRequest(tool_id, question="提醒时间无效，请给出确切日期和时间。")
        if period == "上午":
            hour %= 12
        elif period == "下午":
            hour = 12 if hour == 12 else hour + 12
        else:
            if hour < 6 or hour == 12:
                return TaskRequest(tool_id, question="“晚上”的时刻不明确，请改用上午或下午的明确时间。")
            hour += 12
        local_now = now.astimezone(ZoneInfo(timezone_name))
        due = (local_now + timedelta(days={"今天": 0, "明天": 1, "后天": 2}[day])).replace(
            hour=hour, minute=minute, second=0, microsecond=0)
        if due <= local_now:
            return TaskRequest(tool_id, question="该时间已经过去，请提供未来的日期和时间。")
        return TaskRequest(tool_id, title=title, due=due)
