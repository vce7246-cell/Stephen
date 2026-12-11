"""Local database maintenance and workflow runner. See python -m runtime --help."""

import argparse
import json
import signal
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from runtime.core.agent_gateway import MockAgentGateway
from runtime.core.clock import utc_now
from runtime.database.connection import connect, init_db, require_schema
from runtime.database.repositories import Repository
from runtime.events.inbox import EventInbox
from runtime.notifications.channels import MockNotificationAdapter, mock_channel_registry
from runtime.notifications.service import NotificationService
from runtime.scheduler.service import Scheduler
from runtime.tasks.notification import TaskAwareAgentGateway
from runtime.workflows.runner import WorkflowRunner


def tick(repository: Repository, now: datetime, agent=None, adapter=None, channels=None) -> dict:
    if (agent is None or isinstance(agent, MockAgentGateway)) and repository.db.execute(
            "SELECT 1 FROM schedules WHERE workflow_id='goal-review' AND enabled=1 "
            "UNION SELECT 1 FROM event_inbox e JOIN schedules s ON s.schedule_id=e.schedule_id "
            "WHERE s.workflow_id='goal-review' AND e.processing_status IN ('pending','claimed') "
            "LIMIT 1").fetchone():
        raise RuntimeError("Goal review requires an explicitly configured Harness and channel gateway")
    agent = agent or MockAgentGateway()
    adapter = adapter or MockNotificationAdapter()
    repository.recover(now)
    created = Scheduler(repository).tick(now)
    inbox = EventInbox(repository)
    runner = WorkflowRunner(repository, TaskAwareAgentGateway(agent, repository, lambda: now),
                            NotificationService(repository, channels or mock_channel_registry(adapter)))
    processed = []
    while event := inbox.claim(now):
        outcome = runner.run(event, now)
        if outcome == "deferred":
            continue
        inbox.dispatch(event["event_id"])
        run = repository.db.execute(
            "SELECT run_id FROM workflow_runs WHERE trigger_event_id=?", (event["event_id"],)
        ).fetchone()
        processed.append({"event_id": event["event_id"], "run_id": run["run_id"] if run else None,
                          "outcome": outcome})
    runner.flush_goal_notices(now)
    return {"created_events": created, "processed": processed,
            "mock_agent_invocations": list(getattr(agent, "calls", [])),
            "notifications": [dict(row) for row in repository.db.execute(
                "SELECT notification_id,run_id,status FROM notification_deliveries ORDER BY created_at") ]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Personal Assistant Runtime MVP")
    parser.add_argument("--db", type=Path, default=Path("runtime_state.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db")
    snapshot = commands.add_parser("snapshot-db", help="back up or restore to a new database file")
    snapshot.add_argument("--to", type=Path, required=True, help="unused path in an existing directory")
    seed = commands.add_parser("seed-demo")
    seed.add_argument("--timezone", default="Asia/Shanghai")
    seed.add_argument("--at", default="09:00", help="daily local HH:MM")
    seed.add_argument("--due-now", action="store_true", help="trigger once on next run-once")
    commands.add_parser("run-once")
    serve = commands.add_parser("serve")
    serve.add_argument("--interval", type=float, default=30.0)
    args = parser.parse_args()
    if args.command == "snapshot-db":
        from runtime.database.snapshot import snapshot_db
        try:
            snapshot_db(args.db, args.to)
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"snapshot failed: {exc}\n")
        print(f"snapshot saved to {args.to}")
        return
    if args.command == "init-db":
        args.db.parent.mkdir(parents=True, exist_ok=True)
    db = connect(args.db)
    try:
        if args.command == "init-db":
            init_db(db)
            print(f"initialized {args.db}")
            return
        require_schema(db)
        repository = Repository(db)
        if args.command == "seed-demo":
            hour, minute = map(int, args.at.split(":"))
            zone = ZoneInfo(args.timezone)
            now = utc_now()
            local = now.astimezone(zone)
            due = datetime.combine(local.date(), datetime.min.time().replace(hour=hour, minute=minute), zone)
            if args.due_now:
                due = now - timedelta(seconds=1)
            elif due <= local:
                due += timedelta(days=1)
            repository.seed_demo(now, due, args.timezone, f"daily@{args.at}")
            print("seeded local Mock-only grant and schedule (idempotent)")
            return
        if args.command == "run-once":
            print(json.dumps(tick(repository, utc_now()), ensure_ascii=False, indent=2))
            return
        if args.interval <= 0:
            parser.error("--interval must be positive")
        stopping = False

        def stop(_signum, _frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        while not stopping:
            tick(repository, utc_now())
            time.sleep(args.interval)
    finally:
        db.close()


if __name__ == "__main__":
    main()
