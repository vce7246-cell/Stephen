"""Durable identities for sources observed through authorized AI Research calls."""

import sqlite3
import hashlib
import json
from datetime import datetime, timezone

from runtime.database.repositories import transaction


class ResearchSourceRefs:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def record(self, connection, catalog, search_result, snapshot) -> None:
        if not snapshot or search_result.status not in {"success", "partial"}:
            return
        observed = datetime.now(timezone.utc).isoformat()
        refs = set(search_result.provenance)
        with transaction(self.db):
            for ref, item in snapshot.items.items():
                if ref not in refs:
                    continue
                # A complete observed body is a known version; a snippet is not.
                version = None
                if item.content and not item.content_truncated:
                    version = "body:" + hashlib.sha256(json.dumps(
                        [item.title, item.content], ensure_ascii=False).encode()).hexdigest()
                elif item.updated_at:
                    version = "updated:" + item.updated_at
                self.db.execute(
                    "INSERT OR IGNORE INTO ai_research_source_refs "
                    "(provenance_ref,user_ref,grant_ref,search_call_ref,source_catalog_version,"
                    "source_id,stable_id,canonical_url,published_at,observed_at,source_version) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (ref, connection.user_ref, connection.grant_ref, search_result.call_id,
                     catalog.version, item.source_id, item.stable_id, item.canonical_url,
                     item.published_at, observed, version))

    def get(self, user_ref: str, provenance_ref: str):
        return self.db.execute(
            "SELECT * FROM ai_research_source_refs WHERE user_ref=? AND provenance_ref=?",
            (user_ref, provenance_ref)).fetchone()

    def record_run(self, workflow_run_id, answer, connection, catalog, snapshot) -> None:
        search = answer.search.result
        read = answer.read.result if answer.read else None
        data = (read.data or {}) if read else {}
        failures = {row["item_ref"]: row["reason_code"] for row in data.get("failures", [])}
        with transaction(self.db):
            self.record(connection, catalog, search, snapshot)
            self.db.execute("""INSERT INTO ai_research_run_searches
                (workflow_run_id, search_call_ref, read_call_ref, status, rule_version)
                VALUES (?, ?, ?, ?, 1)""", (workflow_run_id, search.call_id,
                                             read.call_id if read else None, answer.status))
            for item, decision in zip(data.get("items", []), answer.reliability, strict=True):
                ref = item["provenance_ref"]
                if ref != decision["item_ref"]:
                    raise ValueError("research decision does not match read item")
                self.db.execute("""INSERT INTO ai_research_read_items
                    (provenance_ref, excerpt_kind, char_count, truncated, reliable, reason, fetch_error)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (ref, item["excerpt_kind"], len(item["excerpt"].strip()), item["truncated"],
                     decision["reliable"], decision.get("reason"), failures.get(ref)))
            discovered = self.db.execute(
                "SELECT discovered FROM ai_research_run_coverage WHERE search_call_ref=?",
                (search.call_id,)).fetchone()[0]
            if discovered != len((search.data or {}).get("items", [])):
                raise ValueError("research source identities missing from audit")
