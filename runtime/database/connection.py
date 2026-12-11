"""SQLite initialization and checked, forward-only migrations."""

import filecmp
import hashlib
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from runtime.core.contracts_v1 import AgentOutcomeV1, DeliveryReceiptV1, NotificationIntentV1
from runtime.database.legacy_checksums import LEGACY_CRLF, LEGACY_MIXED


MIGRATIONS = Path(__file__).with_name("migrations")


def connect(path: str | Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=check_same_thread)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    return db


def _files() -> list[Path]:
    return sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))


def _validate(db: sqlite3.Connection, before: dict[str, int], version: str) -> None:
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise RuntimeError("database integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("database foreign key check failed")
    for table, count in before.items():
        if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != count:
            raise RuntimeError(f"migration changed historical row count: {table}")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "agent_outcomes" in tables:
        for row in db.execute("SELECT payload_json FROM agent_outcomes"):
            AgentOutcomeV1.from_json(row[0])
    if "notification_intents" in tables:
        if (version == "0003_notification_contract" and db.execute(
                "SELECT COUNT(*) FROM notification_intents").fetchone()[0]
                != before["notification_deliveries"]):
            raise RuntimeError("notification intent backfill mismatch")
        for row in db.execute("SELECT payload_json FROM notification_intents"):
            NotificationIntentV1.from_json(row[0])
        for row in db.execute("SELECT payload_json FROM delivery_receipts"):
            DeliveryReceiptV1.from_json(row[0])
    if version == "0004_credential_metadata":
        if not {"credential_metadata", "credential_authorization_attempts"} <= tables:
            raise RuntimeError("credential metadata tables missing")
        for table in ("credential_metadata", "credential_authorization_attempts"):
            if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != 0:
                raise RuntimeError("credential migration must not backfill")
    if version == "0005_harness_state":
        for table in ("harness_sessions", "harness_tasks", "harness_trace_events"):
            if table not in tables or db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("harness migration must create empty tables")
    if version == "0006_conversation_gateway":
        for table in ("conversation_sessions", "conversation_messages"):
            if table not in tables or db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("conversation migration must create empty tables")
    if version == "0007_wecom_delivery":
        if "wecom_deliveries" not in tables or db.execute(
                "SELECT COUNT(*) FROM wecom_deliveries").fetchone()[0]:
            raise RuntimeError("WeCom migration must create an empty table")
    if version == "0009_long_term_memory":
        if "memories" not in tables or db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]:
            raise RuntimeError("memory migration must create an empty table")
    if version == "0010_personal_tasks":
        if "personal_tasks" not in tables or db.execute("SELECT COUNT(*) FROM personal_tasks").fetchone()[0]:
            raise RuntimeError("task migration must create an empty table")
    if version == "0011_approval_requests":
        if "approval_requests" not in tables or db.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]:
            raise RuntimeError("approval migration must create an empty table")
    if version == "0012_personal_goals":
        if "personal_goals" not in tables or db.execute("SELECT COUNT(*) FROM personal_goals").fetchone()[0]:
            raise RuntimeError("goal migration must create an empty table")
    if version == "0013_goal_tasks_evidence":
        for table in ("personal_goal_tasks", "goal_evidence"):
            if table not in tables or db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("goal task migration must create empty tables")
    if version == "0014_goal_reviews":
        if "goal_reviews" not in tables or db.execute("SELECT COUNT(*) FROM goal_reviews").fetchone()[0]:
            raise RuntimeError("goal review migration must create an empty table")
    if version == "0017_goal_progress":
        for table in ("goal_milestones", "goal_progress_evidence", "goal_completions"):
            if table not in tables or db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError("goal progress migration must create empty tables")
    if version == "0043_natural_control_approvals":
        if "natural_control_approvals" not in tables or db.execute(
                "SELECT COUNT(*) FROM natural_control_approvals").fetchone()[0]:
            raise RuntimeError("natural control approvals migration must create an empty table")
    if version == "0036_completed_task_evidence_disputes":
        if "task_evidence_disputes" not in tables or db.execute(
                "SELECT COUNT(*) FROM task_evidence_disputes").fetchone()[0]:
            raise RuntimeError("Task evidence dispute migration must create an empty table")
    if version == "0033_goal_task_dependencies":
        if "goal_task_dependencies" not in tables or db.execute(
                "SELECT COUNT(*) FROM goal_task_dependencies").fetchone()[0]:
            raise RuntimeError("Goal Task dependency migration must create an empty table")
    if version == "0030_codex_executions":
        if "codex_executions" not in tables or db.execute(
                "SELECT COUNT(*) FROM codex_executions").fetchone()[0]:
            raise RuntimeError("Codex execution migration must create an empty table")
    if version == "0041_codex_execution_baselines":
        if "codex_execution_baselines" not in tables or db.execute(
                "SELECT COUNT(*) FROM codex_execution_baselines").fetchone()[0]:
            raise RuntimeError("Codex baseline migration must create an empty table")
    if version == "0040_agent_artifacts":
        if "agent_artifacts" not in tables or db.execute(
                "SELECT COUNT(*) FROM agent_artifacts").fetchone()[0]:
            raise RuntimeError("agent artifact migration must create an empty table")
    if version == "0039_personal_primary_response_access":
        if "personal_primary_response_access" not in tables or db.execute(
                "SELECT COUNT(*) FROM personal_primary_response_access").fetchone()[0]:
            raise RuntimeError("primary response access migration must create an empty table")
    if version == "0038_personal_planning_model":
        if "personal_planning_model_access" not in tables or db.execute(
                "SELECT COUNT(*) FROM personal_planning_model_access").fetchone()[0]:
            raise RuntimeError("planning model access migration must create an empty table")
    if version == "0037_personal_response_model":
        if "personal_response_model_access" not in tables or db.execute(
                "SELECT COUNT(*) FROM personal_response_model_access").fetchone()[0]:
            raise RuntimeError("response model access migration must create an empty table")
    if version == "0029_planner_fallback_access":
        if "planner_fallback_access" not in tables or db.execute(
                "SELECT COUNT(*) FROM planner_fallback_access").fetchone()[0]:
            raise RuntimeError("planner fallback access migration must create an empty table")
    if version == "0027_agent_handoffs":
        if "agent_handoffs" not in tables or db.execute(
                "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0]:
            raise RuntimeError("agent handoff migration must create an empty table")
    if version == "0026_goal_evidence_disputes":
        if "goal_evidence_disputes" not in tables or db.execute(
                "SELECT COUNT(*) FROM goal_evidence_disputes").fetchone()[0]:
            raise RuntimeError("goal evidence dispute migration must create an empty table")
    if version == "0025_goal_source_rechecks":
        if "goal_source_rechecks" not in tables or db.execute(
                "SELECT COUNT(*) FROM goal_source_rechecks").fetchone()[0]:
            raise RuntimeError("goal source recheck migration must create an empty table")
    if version == "0046_project_model_route_purpose":
        columns = {row[1] for row in db.execute("PRAGMA table_info(project_model_routes)")}
        if "purpose" not in columns:
            raise RuntimeError("project model route purpose migration missing column")
    if version == "0045_project_model_alternates":
        roles = {row[1] for row in db.execute("PRAGMA table_info(project_model_access)")}
        if "role" not in roles:
            raise RuntimeError("project alternate migration missing role")
    if version == "0044_project_model_routes":
        if "project_model_routes" not in tables or db.execute(
                "SELECT COUNT(*) FROM project_model_routes").fetchone()[0]:
            raise RuntimeError("project model route migration must create an empty table")
    if version == "0024_project_model_access":
        if "project_model_access" not in tables or db.execute(
                "SELECT COUNT(*) FROM project_model_access").fetchone()[0]:
            raise RuntimeError("project model access migration must create an empty table")
    if version == "0023_ai_research_source_refs":
        if "ai_research_source_refs" not in tables or db.execute(
                "SELECT COUNT(*) FROM ai_research_source_refs").fetchone()[0]:
            raise RuntimeError("research source migration must create an empty table")
    if version == "0019_goal_evidence_resolution":
        columns = {row[1] for row in db.execute("PRAGMA table_info(goal_progress_evidence)")}
        if not {"resolved_at", "resolution_note"} <= columns:
            raise RuntimeError("goal evidence resolution migration missing columns")
    if version == "0018_goal_personal_task_links":
        if "goal_personal_task_links" not in tables or db.execute(
                "SELECT COUNT(*) FROM goal_personal_task_links").fetchone()[0]:
            raise RuntimeError("goal task link migration must create an empty table")
    if version == "0015_goal_review_schedule_request":
        if "goal_schedule_requests" not in tables or db.execute("SELECT COUNT(*) FROM goal_schedule_requests").fetchone()[0]:
            raise RuntimeError("goal review request migration must create an empty table")


def _applied(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT version, checksum FROM schema_migrations"))


def _migrations() -> dict[str, tuple[str, str]]:
    migrations = {}
    for path in _files():
        source = path.read_bytes().replace(b"\r\n", b"\n")
        migrations[path.stem] = (hashlib.sha256(source).hexdigest(), source.decode("utf-8"))
    return migrations


def _verify_checksums(applied, migrations):
    for version, checksum in applied.items():
        digest, sql = migrations[version]
        if checksum == digest or (digest in LEGACY_MIXED and checksum == LEGACY_MIXED[digest]):
            continue
        if digest in LEGACY_CRLF and checksum == hashlib.sha256(sql.replace("\n", "\r\n").encode()).hexdigest():
            continue
        raise RuntimeError(f"migration checksum mismatch: {version}.sql")


def _pending_batches(versions: list[str], applied: set[str]) -> list[list[str]]:
    if applied - set(versions):
        raise RuntimeError("database has an unknown migration")
    pending = [version for version in versions if version not in applied]
    if applied == set(versions[:len(applied)]):
        return [[version] for version in pending]

    # Published TUI and briefing runtimes had independent migration sequences.
    # Only bridge these known cuts. Apply the entire missing historical group in
    # one transaction so a crash cannot leave a new, ambiguous ledger shape.
    core = {version for version in versions if version[:4] <= "0047"}
    business = {version for version in versions if version[:4] <= "0062"}
    archive = "0063_personal_task_archiving"
    sessions = "0063_tui_sessions"
    research = "0064_ai_research_read_evidence"
    if applied not in (core | {archive}, core | {archive, research},
                       core | {archive, sessions}, core | {archive, sessions, research},
                       business | {archive, research}):
        raise RuntimeError("database migration history has a gap")
    bridge = [version for version in pending if version <= research]
    return [bridge] + [[version] for version in pending if version > research]


def _backup_before_upgrade(location: str, first_version: str) -> None:
    target = Path(location + f".pre-{first_version}.bak")
    # init_db holds BEGIN IMMEDIATE. A second reader sees the exact committed
    # source state and does not deadlock on the writer's own transaction.
    with TemporaryDirectory(dir=target.parent) as staging:
        snapshot = Path(staging) / "snapshot.sqlite3"
        uri = Path(location).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(snapshot)) as backup:
            source.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError(f"backup integrity check failed: {target}")
        try:
            if os.name == "nt":
                snapshot.rename(target)  # Windows rename is exclusive, including on FAT.
            else:
                target.hardlink_to(snapshot)
        except FileExistsError as exc:
            # A failed migration may already have produced this exact backup.
            # Preserve an unrelated backup and never use it as a rollback point.
            if not filecmp.cmp(snapshot, target, shallow=False):
                raise RuntimeError(f"backup already exists: {target}") from exc


def _apply_sql(db: sqlite3.Connection, sql: str) -> None:
    # executescript() implicitly commits an open transaction. Use SQLite's
    # statement parser to keep triggers, comments and quoted semicolons intact.
    parts = sql.split(";")
    statement = ""
    for part in parts[:-1]:
        statement += part + ";"
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    remaining = statement + parts[-1]
    if remaining.strip():
        db.execute(remaining)


def init_db(db: sqlite3.Connection) -> None:
    if db.in_transaction:
        raise RuntimeError("finish the current transaction before running init-db")
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at TEXT NOT NULL)")
    applied = _applied(db)
    migrations = _migrations()
    batches = _pending_batches(list(migrations), set(applied))
    _verify_checksums(applied, migrations)
    had_applied = bool(applied)
    location = db.execute("PRAGMA database_list").fetchone()["file"]
    for versions in batches:
        rebuild_delivery = "0008_wecom_notification" in versions
        if rebuild_delivery:
            db.execute("PRAGMA foreign_keys=OFF")
        try:
            db.execute("BEGIN IMMEDIATE")
            if _applied(db) != applied:
                raise RuntimeError("database migration history changed concurrently; retry init-db")
            if had_applied and location:
                _backup_before_upgrade(location, versions[0])
            for version in versions:
                digest, sql = migrations[version]
                existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                before = {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in ("automation_grants", "schedules", "event_inbox", "workflow_runs",
                                        "workflow_steps", "notification_deliveries", "agent_outcomes",
                                        "notification_intents", "delivery_receipts", "agent_handoffs") if table in existing}
                _apply_sql(db, sql)
                _validate(db, before, version)
                stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
                db.execute("INSERT INTO schema_migrations VALUES (?,?,?)", (version, digest, stamp))
                applied[version] = digest
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        finally:
            if rebuild_delivery:
                db.execute("PRAGMA foreign_keys=ON")


def require_schema(db: sqlite3.Connection) -> None:
    try:
        applied = _applied(db)
    except sqlite3.OperationalError as exc:
        raise RuntimeError("database not initialized; run init-db") from exc
    migrations = _migrations()
    if applied.keys() != migrations.keys():
        raise RuntimeError("database schema version differs; run init-db after backup")
    _verify_checksums(applied, migrations)
