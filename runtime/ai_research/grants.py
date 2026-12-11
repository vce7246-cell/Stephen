"""User-controlled source access for the fixed, read-only AI Research catalog."""

import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.ai_research.sources import SourceCatalog
from runtime.core.clock import utc_text
from runtime.database.repositories import Repository, transaction
from runtime.workflows.definitions import AI_RESEARCH_BRIEFING_ID


def active_source_grants(db, user_ref, now=None):
    """Grant IDs that pass the same fixed-source check as the executing adapter."""
    from runtime.ai_research.integration import ResearchConnection, ResearchGrantChecker

    repository = Repository(db)
    instant = now or datetime.now(timezone.utc)
    return tuple(row["grant_id"] for row in db.execute(
        "SELECT grant_id FROM automation_grants WHERE user_ref=? AND "
        "workflow_id=? AND status='active' ORDER BY confirmed_at DESC,grant_id",
        (user_ref, AI_RESEARCH_BRIEFING_ID)) if ResearchGrantChecker(
            repository, ResearchConnection(user_ref, row["grant_id"], "Asia/Shanghai"),
            SourceCatalog.for_grant(repository, row["grant_id"]),
            clock=lambda: instant).active())


class ResearchSourceAccess:
    def __init__(self, db):
        self.db = db
        self.catalog = SourceCatalog("2")

    def _scope(self):
        return {"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                "source_catalog_version": self.catalog.version,
                "sources": [source.source_id for source in self.catalog.sources]}

    def active(self, user_ref):
        return active_source_grants(self.db, user_ref)

    def preview(self, user_ref):
        now = datetime.now(timezone.utc)
        stamp = utc_text(now)
        grant_id = uuid4().hex
        with transaction(self.db):
            self.db.execute(
                "UPDATE automation_grants SET status='revoked',revoked_at=?,updated_at=? "
                "WHERE user_ref=? AND workflow_id=? AND status='draft'",
                (stamp, stamp, user_ref, AI_RESEARCH_BRIEFING_ID))
            self.db.execute(
                """INSERT INTO automation_grants
                (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,
                 valid_from_at,expires_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,'draft',?,?,?,?)""",
                (grant_id, AI_RESEARCH_BRIEFING_ID, user_ref,
                 json.dumps(self._scope()), json.dumps({"version": 1, "channels": []}),
                 "Asia/Shanghai", stamp, utc_text(now + timedelta(minutes=10)), stamp, stamp))
        return grant_id[:8]

    def confirm(self, user_ref, code):
        if not re.fullmatch(r"[0-9a-f]{8}", code):
            return None
        now = datetime.now(timezone.utc)
        stamp = utc_text(now)
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT * FROM automation_grants WHERE user_ref=? AND workflow_id=? "
                "AND status='draft' AND substr(grant_id,1,8)=?",
                (user_ref, AI_RESEARCH_BRIEFING_ID, code)).fetchall()
            if len(rows) != 1:
                return None
            row = rows[0]
            if (datetime.fromisoformat(row["expires_at"]) <= now or row["timezone"] != "Asia/Shanghai"
                    or json.loads(row["scope_json"]) != self._scope()
                    or json.loads(row["notification_scope_json"]) != {"version": 1, "channels": []}):
                return None
            self.db.execute(
                "UPDATE automation_grants SET status='active',confirmed_at=?,"
                "expires_at=?,updated_at=? WHERE grant_id=? AND status='draft'",
                (stamp, utc_text(now + timedelta(days=90)), stamp, row["grant_id"]))
            return row["grant_id"]

    def disable(self, user_ref):
        stamp = utc_text(datetime.now(timezone.utc))
        with transaction(self.db):
            result = self.db.execute(
                "UPDATE automation_grants SET status='revoked',revoked_at=?,updated_at=? "
                "WHERE user_ref=? AND workflow_id=? AND status IN ('active','draft')",
                (stamp, stamp, user_ref, AI_RESEARCH_BRIEFING_ID))
            return result.rowcount
