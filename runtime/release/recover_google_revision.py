"""One-time operator-controlled recovery of inaccessible Google revisions."""

import argparse
import json
import os
import sqlite3
import uuid
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_dev import (
    _calendar_capability, _gmail_capability, client_binding_ref,
    gmail_client_binding_ref,
)
from runtime.credentials.contracts import CredentialRejected
from runtime.credentials.google_oauth import CALENDAR_BINDING, GMAIL_BINDING
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.database.connection import connect
from runtime.release.instance import single_instance
from runtime.release.runner_startup import load_environment


@dataclass(frozen=True)
class RecoveryTarget:
    local_appdata: Path
    runner_pid: int
    runner_start_ticks: int
    next_run_at: str
    calendar_grant: str
    gmail_grant: str


class RecoveryStopped(Exception):
    pass


def _conditions(db, database, store, target):
    state = json.loads((database.parent / ".release" / "managed.json").read_text(encoding="utf-8-sig"))
    runner = state.get("runner") or {}
    if runner.get("Id") != target.runner_pid or runner.get("StartTicks") != target.runner_start_ticks:
        raise RecoveryStopped("managed_identity_changed")
    now = datetime.now(timezone.utc)
    schedule = db.execute("SELECT next_run_at FROM schedules WHERE enabled=1").fetchall()
    if (len(schedule) != 1 or schedule[0][0] != target.next_run_at
            or datetime.fromisoformat(target.next_run_at) <= now):
        raise RecoveryStopped("schedule_changed_or_due")
    checks = (
        "SELECT count(*) FROM event_inbox WHERE processing_status!='dispatched'",
        "SELECT count(*) FROM workflow_runs WHERE status NOT IN ('succeeded','succeeded_silent','blocked','cancelled','failed')",
        "SELECT count(*) FROM notification_deliveries WHERE status IN ('pending','sending')",
    )
    if any(db.execute(query).fetchone()[0] for query in checks):
        raise RecoveryStopped("queue_not_empty")
    user = next(iter(WeComConfig.from_environment().sender_users.values()))
    client = os.environ["GOOGLE_OAUTH_CLIENT_ID"]
    targets = []
    for name, binding, client_ref in (
        ("calendar", CALENDAR_BINDING, client_binding_ref(client)),
        ("gmail", GMAIL_BINDING, gmail_client_binding_ref(client)),
    ):
        rows = db.execute(
            "SELECT credential_ref,binding_revision,updated_at,created_at "
            "FROM credential_metadata WHERE provider='google' AND status='active' "
            "AND local_user_ref=? AND client_binding_ref=? AND provider_binding_ref=?",
            (user, client_ref, binding),
        ).fetchall()
        if not rows or len({row["created_at"] for row in rows}) != len(rows):
            raise RecoveryStopped(name + "_metadata_ambiguous")
        row = max(rows, key=lambda item: item["created_at"])
        ref = row["credential_ref"]
        if row["binding_revision"] != 4 or store.has(ref, 4) or not store.has(ref, 3):
            raise RecoveryStopped(name + "_revision_or_file_changed")
        store.refresh_token(ref, 3)
        targets.append((name, ref, row["updated_at"]))
    return user, client, targets


def _restore_metadata(db, targets, at):
    expired = (at - timedelta(minutes=1)).isoformat()
    db.execute("BEGIN IMMEDIATE")
    try:
        for name, ref, updated_at in targets:
            cursor = db.execute(
                "UPDATE credential_metadata SET binding_revision=3,access_expires_at=?,updated_at=? "
                "WHERE credential_ref=? AND binding_revision=4 AND status='active' AND updated_at=?",
                (expired, at.isoformat(), ref, updated_at),
            )
            if cursor.rowcount != 1:
                raise RecoveryStopped(name + "_concurrent_metadata_change")
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise


def _backup(db, database):
    target = database.parent / ".release" / ("oauth-recovery-" + uuid.uuid4().hex + ".sqlite3")
    if target.exists():
        raise RecoveryStopped("backup_collision")
    with closing(sqlite3.connect(target)) as backup:
        db.backup(backup)
        if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RecoveryStopped("backup_integrity_failed")
    return target


def run(database, target: RecoveryTarget, *, recover=False):
    load_environment()
    if Path(os.environ["LOCALAPPDATA"]) != target.local_appdata:
        raise RecoveryStopped("localappdata_mismatch")
    store = WindowsDPAPISecretStore()
    if not recover:
        with closing(sqlite3.connect("file:" + database.resolve().as_posix() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            _conditions(db, database, store, target)
        return {"stage": "precheck", "ready": True}
    with single_instance(database.parent / ".release" / "runner.lock"), closing(connect(database)) as db:
        user, client, targets = _conditions(db, database, store, target)
        with ExitStack() as locks:
            for _, ref, _ in targets:
                locks.enter_context(store.refresh_lock(ref))
            _conditions(db, database, store, target)
            backup = _backup(db, database)
            print(json.dumps({"stage": "backup", "path": str(backup)}), flush=True)
            _conditions(db, database, store, target)
            _restore_metadata(db, targets, datetime.now(timezone.utc))
        for name, ref, _ in targets:
            print(json.dumps({"stage": "refresh_" + name}), flush=True)
            if name == "calendar":
                _calendar_capability(db, user, target.calendar_grant, client, refresh=True)
            else:
                _gmail_capability(db, user, target.gmail_grant, client, refresh=True)
            row = db.execute("SELECT binding_revision,status FROM credential_metadata WHERE credential_ref=?", (ref,)).fetchone()
            if row["binding_revision"] != 4 or row["status"] != "active" or not store.has(ref, 4):
                raise RecoveryStopped(name + "_post_refresh_invalid")
        return {"stage": "recovered", "ready": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--expected-local-appdata", type=Path, required=True)
    parser.add_argument("--expected-runner-pid", type=int, required=True)
    parser.add_argument("--expected-runner-start-ticks", type=int, required=True)
    parser.add_argument("--expected-next-run-at", required=True)
    parser.add_argument("--calendar-grant-id", required=True)
    parser.add_argument("--gmail-grant-id", required=True)
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    try:
        target = RecoveryTarget(
            args.expected_local_appdata, args.expected_runner_pid, args.expected_runner_start_ticks,
            args.expected_next_run_at, args.calendar_grant_id, args.gmail_grant_id,
        )
        result = run(args.db, target, recover=args.recover)
        print(json.dumps(result), flush=True)
    except CredentialRejected as exc:
        reason = exc.code if exc.code in {"reauth_required", "refresh_failed", "insufficient_scope", "grant_denied"} else "credential_rejected"
        print(json.dumps({"ready": False, "error": reason}), flush=True)
        raise SystemExit(1) from None
    except (RecoveryStopped, OSError, ValueError, KeyError, sqlite3.Error, RuntimeError) as exc:
        reason = str(exc) if isinstance(exc, RecoveryStopped) else type(exc).__name__
        print(json.dumps({"ready": False, "error": reason}), flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
