"""Run an approved daily WeCom briefing schedule using existing Capability Grants."""

import argparse
import json
import logging
import os
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from runtime.__main__ import tick
from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_api import WeComAPI, _NoRedirect
from runtime.conversation.wecom_dev import (_calendar_capability, _gmail_capability,
                                            _research_transport, model_client)
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository, transaction
from runtime.harness.store import HarnessStore
from runtime.notifications.channels.wecom import wecom_channel_registry
from runtime.release.instance import single_instance
from runtime.scheduler.service import next_daily_at
from runtime.tasks.capability import TaskCapability, TaskConnection
from runtime.workflows.definitions import PERSONAL_BRIEFING_ID, PERSONAL_BRIEFING_VERSION
from runtime.workflows.personal_briefing import PersonalBriefingGateway


def _active_capabilities(db, user_ref: str, args, response_model):
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    calendar = gmail = research = None
    try:
        if args.calendar_grant_id:
            calendar = _calendar_capability(db, user_ref, args.calendar_grant_id, client_id)
    except ValueError:
        pass  # The briefing will label this section unavailable.
    try:
        if args.gmail_grant_id:
            gmail = _gmail_capability(db, user_ref, args.gmail_grant_id, client_id)
    except ValueError:
        pass
    if args.research_grant_id:
        candidate = AIResearchCapability(
            Repository(db), ResearchConnection(user_ref, args.research_grant_id, "Asia/Shanghai"),
            transport=_research_transport(db, user_ref, args.research_grant_id),
            synthesizer=response_model)
        if candidate.grants.active():
            research = candidate
    return calendar, gmail, research


def _schedule(db, grant_id: str, user_ref: str, at: str, now: datetime) -> None:
    repository = Repository(db)
    grant = repository.one("automation_grants", "grant_id", grant_id)
    if (not repository.valid_grant(grant_id, PERSONAL_BRIEFING_ID, now)
            or grant["user_ref"] != user_ref
            or json.loads(grant["notification_scope_json"]) !=
            {"version": 1, "channels": ["wecom"]}):
        raise ValueError("confirmed personal briefing WeCom Grant required")
    zone = grant["timezone"]
    due = next_daily_at(now, f"daily@{at}", zone)
    stamp = now.isoformat(timespec="seconds")
    schedule_id = f"personal-briefing:{grant_id}"
    existing = repository.one("schedules", "schedule_id", schedule_id)
    if existing is not None:
        if (existing["workflow_id"] != PERSONAL_BRIEFING_ID
                or existing["workflow_version"] != PERSONAL_BRIEFING_VERSION
                or existing["automation_grant_id"] != grant_id
                or existing["expression"] != f"daily@{at}"
                or existing["timezone"] != zone):
            raise ValueError("existing briefing schedule differs from requested configuration")
        return
    with transaction(db):
        db.execute(
            """INSERT OR IGNORE INTO schedules
            (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,timezone,
             enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
            VALUES (?,?,?,?,?,?,1,?,'run-once','forbid-overlap',?,?)""",
            (schedule_id, PERSONAL_BRIEFING_ID,
             PERSONAL_BRIEFING_VERSION, grant_id, f"daily@{at}", zone,
             due.astimezone(timezone.utc).isoformat(timespec="seconds"), stamp, stamp))


def main():
    parser = argparse.ArgumentParser(description="Approved daily WeCom briefing runner")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--workflow-grant-id", required=True)
    parser.add_argument("--calendar-grant-id")
    parser.add_argument("--gmail-grant-id")
    parser.add_argument("--research-grant-id")
    parser.add_argument("--at", default="08:00", help="local time HH:MM")
    parser.add_argument("--interval", type=float, default=30)
    parser.add_argument("--startup-status-file", type=Path)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")
    from runtime.release.managed_state import atomic_json
    stage = "config"
    ready = False
    diagnostics = None
    diagnostic_logger = logging.getLogger("runtime.notifications.sender")
    try:
        from runtime.release.runner_startup import load_environment
        load_environment()
        stage = "preflight"
        from runtime.release.preflight import GRANTS, inspect
        if not inspect(args.db, runner=True)["ready"]:
            raise RuntimeError("release runner preflight failed; inspect read-only status before starting")
        stage = "wecom"
        config = WeComConfig.from_environment()
        if len(set(config.sender_users.values())) != 1:
            raise ValueError("one WeCom local user binding required")
        user_ref = next(iter(config.sender_users.values()))
        response_model = model_client(os.environ.get("RESPONSE_MODEL"))
        outbound = WeComAPI(config, open_request=urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()).open)
        stage = "lock"
        with single_instance(args.db.parent / ".release" / "runner.lock"), closing(connect(args.db)) as db:
            from runtime.database.connection import require_schema
            require_schema(db)
            stage = "schedule"
            now = datetime.now(timezone.utc)
            _schedule(db, args.workflow_grant_id, user_ref, args.at, now)
            diagnostics = logging.FileHandler(
                args.db.parent / ".release" / "notification_sender_errors.log",
                encoding="utf-8", delay=True)
            diagnostics.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            diagnostic_logger.addHandler(diagnostics)
            diagnostic_logger.setLevel(logging.ERROR)
            diagnostic_logger.propagate = False
            registry = wecom_channel_registry(config, outbound)
            print(f"Personal Daily Briefing scheduler running: daily@{args.at} "
                  f"{Repository(db).one('automation_grants', 'grant_id', args.workflow_grant_id)['timezone']}",
                  flush=True)
            while True:
                stage = "tick"
                now = datetime.now(timezone.utc)
                calendar, gmail, research = _active_capabilities(db, user_ref, args, response_model)
                task_grant_id = GRANTS["task"]
                task_grant = Repository(db).one("automation_grants", "grant_id", task_grant_id)
                tasks = (TaskCapability(Repository(db), TaskConnection(
                    user_ref, task_grant_id, task_grant["timezone"])) if task_grant else None)
                agent = PersonalBriefingGateway(
                    user_ref=user_ref, workflow_grant_id=args.workflow_grant_id,
                    calendar=calendar, gmail=gmail, ai_research=research, tasks=tasks,
                    response_model=response_model, store=HarnessStore(db))
                tick(Repository(db), now, agent=agent, channels=registry)
                if not ready:
                    stage = "ready"
                    if args.startup_status_file:
                        atomic_json(args.startup_status_file, {"state": "ready", "pid": os.getpid(),
                                                               "stage": stage})
                    ready = True
                time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    except Exception:
        if not ready and args.startup_status_file:
            try:
                atomic_json(args.startup_status_file, {"state": "failed", "pid": os.getpid(),
                                                       "stage": stage})
            except OSError:
                pass
        raise
    finally:
        if diagnostics is not None:
            diagnostic_logger.removeHandler(diagnostics)
            diagnostics.close()


if __name__ == "__main__":
    main()
