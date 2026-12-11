"""Read-only local health check for the v1.1 acceptance services."""

import argparse
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from runtime.database.connection import require_schema


def _http_status(path: str, port: int) -> int | None:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=3) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (OSError, urllib.error.URLError):
        return None


def _tcp_available(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def _database_ok(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(
                f"file:{path.resolve().as_posix()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            require_schema(db)
            return (db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                    and db.execute("PRAGMA foreign_key_check").fetchone() is None)
    except (OSError, sqlite3.Error, RuntimeError, ValueError):
        return False


def _delivery_counts(path: Path) -> dict | None:
    try:
        with closing(sqlite3.connect(
                f"file:{path.resolve().as_posix()}?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT status,COUNT(*) FROM wecom_deliveries "
                              "WHERE status IN ('queued','sending','unknown') GROUP BY status")
            counts = {"queued": 0, "sending": 0, "unknown": 0}
            counts.update(rows.fetchall())
            latest = db.execute(
                """SELECT error_stage,error_category,error_code FROM wecom_deliveries
                   WHERE status='unknown' ORDER BY updated_at DESC LIMIT 1""").fetchone()
            if latest is not None:
                counts["latest_unknown_reason"] = {
                    "stage": latest[0], "category": latest[1], "code": latest[2]}
            return counts
    except (OSError, sqlite3.Error, ValueError):
        return None


def inspect(db_path: Path, web_config: Path) -> dict:
    try:
        web_config_present = web_config.is_file()
    except OSError:
        web_config_present = False
    checks = {
        "database": _database_ok(db_path),
        "web_config_present": web_config_present,
        "model_loopback_reachable": _tcp_available(8317),
        "wecom_unsigned_rejected": _http_status("/wecom/callback", 8765) == 401,
        "web_login_available": _http_status("/login", 8766) == 200,
        "web_private_rejected": _http_status("/", 8766) == 401,
    }
    return {"locally_healthy": all(checks.values()), "checks": checks,
            "wecom_delivery_attention": _delivery_counts(db_path) if checks["database"] else None,
            "scope": "local availability only; delivery counts require manual review, never retry automatically"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Stephen v1.1 local health check")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--web-config", type=Path, required=True)
    args = parser.parse_args(argv)
    result = inspect(args.db, args.web_config)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["locally_healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
