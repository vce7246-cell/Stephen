"""Convert due schedules to durable facts, not direct Agent calls."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from runtime.database.repositories import Repository
from runtime.workflows.definitions import (
    WORKFLOW_ID, WORKFLOW_VERSION, CALENDAR_BRIEFING_ID, CALENDAR_BRIEFING_VERSION,
    AI_RESEARCH_BRIEFING_ID, AI_RESEARCH_BRIEFING_VERSION,
    PERSONAL_BRIEFING_ID, PERSONAL_BRIEFING_VERSION,
    TASK_REMINDER_ID, TASK_REMINDER_VERSION, GOAL_REVIEW_ID, GOAL_REVIEW_VERSION,
)


def next_daily_at(now: datetime, expression: str, timezone: str) -> datetime:
    if not expression.startswith("daily@"):
        raise ValueError("expected daily@HH:MM")
    hour, minute = map(int, expression[6:].split(":"))
    local = now.astimezone(ZoneInfo(timezone))
    target = datetime.combine(local.date(), time(hour, minute), ZoneInfo(timezone))
    if target <= local:
        target += timedelta(days=1)
    return target


def next_weekly_at(now: datetime, expression: str, timezone: str) -> datetime:
    """Return the next local weekly occurrence; weekday is Monday=0 through Sunday=6."""
    parts = expression.split("@")
    if len(parts) != 3 or parts[0] != "weekly":
        raise ValueError("expected weekly@WEEKDAY@HH:MM")
    weekday = int(parts[1])
    if not 0 <= weekday <= 6:
        raise ValueError("weekday must be between 0 and 6")
    hour, minute = map(int, parts[2].split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("time must be HH:MM")
    zone = ZoneInfo(timezone)
    local = now.astimezone(zone)
    days = (weekday - local.weekday()) % 7
    target_date = local.date() + timedelta(days=days)
    target = datetime.combine(target_date, time(hour, minute), zone)
    if target <= local:
        target += timedelta(days=7)
    return target


def current_weekly_at(now: datetime, expression: str, timezone: str) -> datetime:
    """Return this week's local occurrence, even when it has not happened yet."""
    parts = expression.split("@")
    if len(parts) != 3 or parts[0] != "weekly":
        raise ValueError("expected weekly@WEEKDAY@HH:MM")
    weekday = int(parts[1])
    if not 0 <= weekday <= 6:
        raise ValueError("weekday must be between 0 and 6")
    hour, minute = map(int, parts[2].split(":"))
    zone = ZoneInfo(timezone)
    local = now.astimezone(zone)
    days = weekday - local.weekday()
    return datetime.combine(local.date() + timedelta(days=days), time(hour, minute), zone)

def next_scheduled_at(now: datetime, expression: str, timezone: str) -> datetime:
    if expression.startswith("daily@"):
        return next_daily_at(now, expression, timezone)
    if expression.startswith("weekly@"):
        return next_weekly_at(now, expression, timezone)
    raise ValueError("unsupported schedule expression")


class Scheduler:
    def __init__(self, repository: Repository):
        self.repository = repository

    def tick(self, now: datetime) -> list[str]:
        created = []
        for schedule in self.repository.due_schedules(now):
            if (schedule["workflow_id"], schedule["workflow_version"]) == (
                    TASK_REMINDER_ID, TASK_REMINDER_VERSION):
                event_id = self.repository.enqueue_due_task(schedule["schedule_id"], now)
                if event_id:
                    created.append(event_id)
                continue
            if (schedule["workflow_id"], schedule["workflow_version"]) not in {
                    (WORKFLOW_ID, WORKFLOW_VERSION),
                    (CALENDAR_BRIEFING_ID, CALENDAR_BRIEFING_VERSION),
                    (AI_RESEARCH_BRIEFING_ID, AI_RESEARCH_BRIEFING_VERSION),
                    (PERSONAL_BRIEFING_ID, PERSONAL_BRIEFING_VERSION),
                    (GOAL_REVIEW_ID, GOAL_REVIEW_VERSION)}:
                raise RuntimeError("unregistered workflow definition")
            if schedule["misfire_policy"] != "run-once" or schedule["concurrency_policy"] != "forbid-overlap":
                raise RuntimeError("unsupported MVP schedule policy")
            if schedule["expression"].startswith("weekly@"):
                this_week_at = current_weekly_at(now, schedule["expression"], schedule["timezone"])
                if this_week_at > now:
                    self.repository.defer_schedule(schedule["schedule_id"], this_week_at, now)
                    continue
                local_date = this_week_at.date().isoformat()
            else:
                local_date = now.astimezone(ZoneInfo(schedule["timezone"])).date().isoformat()
            if schedule["expression"] == "once" and schedule["workflow_id"] == PERSONAL_BRIEFING_ID:
                next_at = now
            else:
                next_at = next_scheduled_at(now, schedule["expression"], schedule["timezone"])
            event_id = self.repository.enqueue_due(schedule["schedule_id"], local_date, next_at, now)
            if event_id:
                created.append(event_id)
        return created


