"""Read-only release checks; never starts a listener or runs scheduler.tick."""

import argparse
import json
import os
import subprocess
import socket
import sqlite3
import tomllib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_dev import (_calendar_capability, _calendar_write_capabilities,
                                            _gmail_capability,
                                            model_client, PROXY_CONFIG)
from runtime.database.connection import require_schema
from runtime.database.connection import connect
from runtime.credentials.contracts import CredentialRejected
from runtime.database.repositories import Repository
from runtime.tasks.capability import TaskCapability, TaskConnection


GRANTS = {
    name: os.environ.get(f"STEPHEN_{name.upper()}_GRANT_ID", f"wecom-{name}")
    for name in ("research", "calendar", "gmail", "task", "briefing")
}
CALENDAR_WRITE_GRANT = os.environ.get("STEPHEN_CALENDAR_WRITE_GRANT_ID", "wecom-calendar-write")


def inspect(database: Path, *, runner: bool = False, probe_model=True,
            refresh_google=False, calendar_write=False) -> dict:
    errors, warnings = [], []
    config = None
    try:
        config = WeComConfig.from_environment()
        if len(set(config.sender_users.values())) != 1:
            raise ValueError("one bound local user required")
    except (ValueError, RuntimeError):
        errors.append("WeCom configuration or user binding unavailable")
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        errors.append("Google Desktop client ID unavailable")
    try:
        proxy = tomllib.loads(PROXY_CONFIG.read_text(encoding="utf-8-sig"))
        if proxy.get("host") not in ("127.0.0.1", "localhost", "::1") or proxy.get("port") != 8317:
            errors.append("model service must bind loopback port 8317, not a public interface")
        model_client(os.environ.get("PLANNER_MODEL"))
        model_client(os.environ.get("RESPONSE_MODEL"))
        if probe_model:
            listeners = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"], capture_output=True,
                text=True, timeout=3, check=False)
            if listeners.returncode != 0:
                raise OSError("cannot inspect model listener")
            binds = []
            for line in listeners.stdout.splitlines():
                fields = line.split()
                if (len(fields) >= 5 and fields[0].upper() == "TCP"
                        and fields[3].upper() == "LISTENING"):
                    address, separator, port = fields[1].rpartition(":")
                    if separator and port == "8317":
                        binds.append(address.strip("[]"))
            if not binds or any(address not in ("127.0.0.1", "localhost", "::1")
                                for address in binds):
                errors.append("model service is not confirmed loopback-only on port 8317")
            with socket.create_connection(("127.0.0.1", 8317), timeout=2):
                pass
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, RuntimeError):
        errors.append("local model configuration or port 8317 unavailable")
    if not database.is_file():
        errors.append("Runtime database unavailable")
        return {"ready": False, "errors": errors, "warnings": warnings}
    try:
        with closing(connect(database) if refresh_google else sqlite3.connect(
                f"file:{database.resolve().as_posix()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            require_schema(db)
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("integrity")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("foreign keys")
            repository = Repository(db)
            now = datetime.now(timezone.utc)
            for name, grant_id in GRANTS.items():
                grant = repository.one("automation_grants", "grant_id", grant_id)
                if grant and grant["status"] == "active":
                    expires_at = datetime.fromisoformat(grant["expires_at"])
                    if now < expires_at <= now + timedelta(days=7):
                        local_expiry = expires_at.astimezone(ZoneInfo("Asia/Shanghai"))
                        warnings.append(f"{name} Grant expires at "
                                        f"{local_expiry.isoformat(timespec='seconds')}; "
                                        "renewal requires user approval")
            user = next(iter(config.sender_users.values())) if config else None
            if user:
                research = AIResearchCapability(
                    repository, ResearchConnection(user, GRANTS["research"], "Asia/Shanghai"))
                if not research.grants.active():
                    errors.append("AI Research Grant unavailable")
                grant = repository.one("automation_grants", "grant_id", GRANTS["task"])
                if not grant or not TaskCapability(
                        repository, TaskConnection(user, GRANTS["task"],
                                                   grant["timezone"])).grant_active():
                    errors.append("Task Grant unavailable")
                for name, factory in (("Calendar", _calendar_capability),
                                      ("Gmail", _gmail_capability)):
                    try:
                        factory(db, user, GRANTS[name.lower()], client_id,
                                refresh=refresh_google,
                                require_current_access=not (refresh_google or runner))
                    except CredentialRejected as exc:
                        errors.append(f"{name} authorization failed: {exc.code}")
                    except ValueError as exc:
                        stage = {
                            "one active Google Calendar credential required": "credential metadata unavailable",
                            "one active Gmail credential for one account required": "credential metadata unavailable",
                            "Google Calendar credential unavailable for this Windows user": "DPAPI access unavailable",
                            "Gmail credential unavailable for this Windows user": "DPAPI access unavailable",
                            "active Calendar Grant for bound account required": "Grant denied for bound account",
                            "active Gmail Grant for bound account required": "Grant denied for bound account",
                            "Google Calendar refresh authorization unavailable": "refresh authorization unavailable",
                            "Gmail refresh authorization unavailable": "refresh authorization unavailable",
                            "Google Calendar access expired; startup refresh required": "access expired; refresh required",
                            "Gmail access expired; startup refresh required": "access expired; refresh required",
                        }.get(str(exc), "credential validation failed")
                        errors.append(f"{name}: {stage}")
                    except (OSError, RuntimeError):
                        errors.append(f"{name}: DPAPI or credential store unavailable")
                if calendar_write:
                    try:
                        _calendar_write_capabilities(
                            db, user, CALENDAR_WRITE_GRANT, client_id,
                            refresh=refresh_google,
                            require_current_access=not (refresh_google or runner))
                    except CredentialRejected as exc:
                        errors.append(f"Calendar write authorization failed: {exc.code}")
                    except (ValueError, OSError, RuntimeError):
                        errors.append("Calendar write Grant, credential or DPAPI unavailable")
                grant = repository.one("automation_grants", "grant_id", GRANTS["briefing"])
                if (not repository.valid_grant(GRANTS["briefing"],
                                               "daily-personal-briefing", now)
                        or grant["user_ref"] != user
                        or json.loads(grant["notification_scope_json"]) !=
                        {"version": 1, "channels": ["wecom"]}):
                    errors.append("Daily Briefing Grant unavailable")
            unknown = db.execute(
                "SELECT count(*) FROM notification_deliveries WHERE status='unknown'").fetchone()[0]
            blocked = db.execute(
                "SELECT count(*) FROM workflow_runs WHERE status='blocked'").fetchone()[0]
            inbound = db.execute(
                "SELECT count(*) FROM wecom_deliveries WHERE status='unknown'").fetchone()[0]
            if unknown or blocked or inbound:
                warnings.append(f"historical unknown/blocked: notifications={unknown}, "
                                f"runs={blocked}, inbound={inbound}; never auto-retry")
            overdue = db.execute(
                "SELECT count(*) FROM schedules WHERE enabled=1 AND next_run_at<=?",
                (now.isoformat(timespec="seconds"),)).fetchone()[0]
            pending = db.execute(
                "SELECT count(*) FROM event_inbox WHERE processing_status IN ('pending','processing')"
            ).fetchone()[0]
            if overdue or pending:
                warnings.append(f"past-due schedules={overdue}, pending events={pending}; "
                                "runner must not start without operator reconciliation")
                if runner:
                    errors.append("past-due schedule or pending event blocks runner")
    except (sqlite3.Error, ValueError, RuntimeError, KeyError):
        errors.append("Runtime schema or database integrity unavailable")
    return {"ready": not errors, "errors": errors, "warnings": warnings}


def main():
    parser = argparse.ArgumentParser(description="Read-only MVP release preflight")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--runner", action="store_true")
    parser.add_argument("--skip-model-port", action="store_true")
    parser.add_argument("--refresh-google", action="store_true")
    parser.add_argument("--calendar-write", action="store_true")
    args = parser.parse_args()
    result = inspect(args.db, runner=args.runner, probe_model=not args.skip_model_port,
                     refresh_google=args.refresh_google, calendar_write=args.calendar_write)
    print(json.dumps(result, ensure_ascii=False))
    if not result["ready"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
