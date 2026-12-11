"""Source-bound specialist files, kept separate from user Task completion evidence."""

import hashlib
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import _SENSITIVE
from runtime.router.service import AgentRouter
from runtime.scope.store import ScopeStore


class AgentArtifactStore:
    def __init__(self, db):
        self.db = db
        self.router = AgentRouter(db)

    def _handoff(self, user_ref, project_id, short_id):
        project = ScopeStore(self.db).current(user_ref)
        if not project or project.project_id != project_id:
            return None
        return self.router._handoff(user_ref, project_id, short_id)

    def _artifact(self, user_ref, project_id, short_id):
        if not re.fullmatch(r"[0-9a-f]{8}", short_id):
            return None
        if not ScopeStore(self.db).current(user_ref) or ScopeStore(self.db).current(user_ref).project_id != project_id:
            return None
        rows = self.db.execute(
            "SELECT a.*,h.status AS handoff_status,x.workspace,x.report_path,x.report_sha256,"
            "x.status AS execution_status,b.base_revision FROM agent_artifacts a "
            "JOIN agent_handoffs h ON h.handoff_id=a.handoff_id "
            "JOIN codex_executions x ON x.execution_id=a.execution_id "
            "LEFT JOIN codex_execution_baselines b ON b.execution_id=x.execution_id "
            "WHERE a.user_ref=? AND a.project_id=? AND substr(a.artifact_id,1,8)=?",
            (user_ref, project_id, short_id)).fetchall()
        return rows[0] if len(rows) == 1 else None

    @staticmethod
    def _file(workspace, relative_path):
        root = Path(workspace).resolve(strict=True)
        value = relative_path.strip().replace("\\", "/")
        parts = value.split("/")
        if (not value or len(value) > 240 or any(part in {"", ".", ".."} for part in parts)
                or ":" in value or parts[0].startswith("~") or ".git" in {part.lower() for part in parts}
                or any(part.lower() in {".release", ".env", "models.env.txt"} for part in parts)
                or value.lower().endswith((".sqlite3", ".pem", ".p12"))):
            raise ValueError("invalid artifact path")
        path = root.joinpath(*parts)
        resolved = path.resolve(strict=True)
        if resolved != path or not resolved.is_relative_to(root) or not path.is_file():
            raise ValueError("artifact outside Git workspace or redirected")
        if path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("artifact too large")
        return path, "/".join(parts)

    @staticmethod
    def _hash(path):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _changed_since_baseline(workspace, relative_path, base):
        if not base:
            return False
        root = str(workspace)
        args = ["git", "-C", root]
        ignored = subprocess.run(args + ["check-ignore", "-q", "--", relative_path],
                                 capture_output=True, timeout=10, check=False)
        if ignored.returncode == 0 or ignored.returncode != 1:
            return False
        tracked = subprocess.run(args + ["ls-files", "--error-unmatch", "--", relative_path],
                                 capture_output=True, timeout=10, check=False)
        if tracked.returncode == 0:
            if base == "unborn":
                return True
            changed = subprocess.run(args + ["diff", "--quiet", base, "--", relative_path],
                                     capture_output=True, timeout=10, check=False)
            return changed.returncode == 1
        if tracked.returncode != 1:
            return False
        untracked = subprocess.run(args + ["status", "--porcelain=v1",
                                         "--untracked-files=all", "--", relative_path],
                                   capture_output=True, timeout=10, check=True)
        return bool(untracked.stdout)

    def _integrity(self, row):
        if row["status"] == "retracted":
            return "已撤回"
        if row["handoff_status"] in {"cancelled", "rejected"}:
            return "来源已撤销"
        if row["invalid_reason"]:
            return "已失效：" + row["invalid_reason"]
        if row["execution_status"] != "returned":
            return "回执不可用"
        from runtime.router.codex_cli import verify_receipt
        try:
            if verify_receipt(self.db, row["user_ref"], row["handoff_id"][:8],
                              row["workspace"]) != "verified":
                return "回执不匹配"
            path, _ = self._file(row["workspace"], row["relative_path"])
            if self._hash(path) != row["sha256"]:
                return self._invalidate(row, "产物已变化")
            if not self._changed_since_baseline(row["workspace"], row["relative_path"],
                                                row["base_revision"]):
                return self._invalidate(row, "相对交接起点无可核对改动")
        except (OSError, ValueError, subprocess.SubprocessError):
            return self._invalidate(row, "产物不可访问")
        return "人工代码/测试已核对" if row["status"] == "checked" else "待人工核验代码/测试"

    def _invalidate(self, row, reason):
        self.db.execute(
            "UPDATE agent_artifacts SET invalid_reason=?,invalidated_at=? "
            "WHERE artifact_id=? AND invalid_reason IS NULL AND status<>'retracted'",
            (reason, datetime.now(timezone.utc).isoformat(), row["artifact_id"]))
        return "已失效：" + reason

    def states(self, row):
        from runtime.router.codex_cli import verify_receipt
        if row["execution_status"] != "returned":
            receipt = "不可用"
        else:
            try:
                receipt = verify_receipt(
                    self.db, row["user_ref"], row["handoff_id"][:8], row["workspace"])
            except (OSError, ValueError):
                receipt = "不可访问"
        try:
            path, _ = self._file(row["workspace"], row["relative_path"])
            file_state = "未变化" if self._hash(path) == row["sha256"] else "已变化"
        except (OSError, ValueError):
            file_state = "不可访问"
        return receipt, file_state

    @staticmethod
    def review_label(row, state):
        if row["status"] == "retracted":
            return "已撤回"
        if row["status"] == "checked":
            return "当前有效" if state == "人工代码/测试已核对" else "历史已记录，当前失效"
        return "历史已记录，当前失效" if state.startswith("已失效：") else "待核验"

    def register(self, user_ref, project_id, handoff_short_id, relative_path):
        with transaction(self.db):
            handoff = self._handoff(user_ref, project_id, handoff_short_id)
            if not handoff or handoff["executor"] not in {"codex", "claude_code"} or handoff["status"] not in {
                    "needs_verification", "user_verified"}:
                return None
            reopening = handoff["status"] == "user_verified"
            if reopening and not self.invalid_accepted_for_task(
                    user_ref, project_id, handoff["task_id"]):
                return None
            resolved = self.router._task(
                user_ref, project_id, handoff["task_id"][:8],
                allow_completed=reopening or handoff["verification_evidence_id"] is not None)
            if (not resolved or resolved[0]["task_id"] != handoff["task_id"]
                    or resolved[0]["title"] != handoff["task_title"]
                    or resolved[0]["success_criteria"] != handoff["task_criteria"]
                    or resolved[1]["revision"] != handoff["goal_revision"]):
                return None
            execution = self.db.execute(
                "SELECT x.*,b.base_revision FROM codex_executions x "
                "LEFT JOIN codex_execution_baselines b ON b.execution_id=x.execution_id "
                "WHERE x.handoff_id=? AND x.user_ref=? "
                "AND x.project_id=? AND x.status='returned'",
                (handoff["handoff_id"], user_ref, project_id)).fetchone()
            if not execution or not execution["base_revision"]:
                return None
            from runtime.router.codex_cli import verify_receipt
            if verify_receipt(self.db, user_ref, handoff_short_id, execution["workspace"]) != "verified":
                return None
            try:
                path, name = self._file(execution["workspace"], relative_path)
                if not self._changed_since_baseline(
                        execution["workspace"], name, execution["base_revision"]):
                    return None
                digest = self._hash(path)
            except (OSError, ValueError, subprocess.SubprocessError):
                return None
            previous = self.db.execute(
                "SELECT artifact_id FROM agent_artifacts WHERE handoff_id=? AND relative_path=? AND sha256=?",
                (handoff["handoff_id"], name, digest)).fetchone()
            if previous:
                existing = self._artifact(user_ref, project_id, previous["artifact_id"][:8])
                if not existing or existing["status"] == "retracted" or existing["invalid_reason"]:
                    return None
            artifact_id = previous["artifact_id"] if previous else uuid4().hex
            stamp = datetime.now(timezone.utc).isoformat()
            if reopening:
                latest_evidence = self.db.execute(
                    "SELECT COALESCE(MAX(rowid),0) FROM goal_evidence WHERE task_id=?",
                    (handoff["task_id"],)).fetchone()[0]
                self.db.execute(
                    "UPDATE agent_handoffs SET status='needs_verification',"
                    "return_evidence_rowid=?,updated_at=? WHERE handoff_id=?",
                    (latest_evidence, stamp, handoff["handoff_id"]))
            if previous:
                return artifact_id[:8]
            self.db.execute(
                "INSERT INTO agent_artifacts "
                "(artifact_id,handoff_id,execution_id,task_id,project_id,user_ref,"
                "relative_path,sha256,status,review_note,registered_at,reviewed_at) "
                "VALUES (?,?,?,?,?,?,?,?, 'pending',NULL,?,NULL)",
                (artifact_id, handoff["handoff_id"], execution["execution_id"], handoff["task_id"],
                 project_id, user_ref, name, digest, stamp))
            return artifact_id[:8]

    def review(self, user_ref, project_id, artifact_short_id, note):
        if not 1 <= len(note.strip()) <= 500 or _SENSITIVE.search(note):
            return False
        with transaction(self.db):
            row = self._artifact(user_ref, project_id, artifact_short_id)
            if (not row or row["status"] != "pending" or row["invalid_reason"]
                    or row["handoff_status"] != "needs_verification"):
                return False
            if self._integrity(row) != "待人工核验代码/测试":
                return False
            self.db.execute(
                "UPDATE agent_artifacts SET status='checked',review_note=?,reviewed_at=? WHERE artifact_id=?",
                (note.strip(), datetime.now(timezone.utc).isoformat(), row["artifact_id"]))
            return True

    def retract(self, user_ref, project_id, artifact_short_id, reason):
        if not 1 <= len(reason.strip()) <= 500 or _SENSITIVE.search(reason):
            return False
        with transaction(self.db):
            row = self._artifact(user_ref, project_id, artifact_short_id)
            if not row or row["status"] == "retracted":
                return False
            stamp = datetime.now(timezone.utc).isoformat()
            history = ((row["review_note"] + "｜撤回：") if row["review_note"] else "撤回：")
            self.db.execute(
                "UPDATE agent_artifacts SET status='retracted',review_note=?,reviewed_at=? WHERE artifact_id=?",
                (history + reason.strip(), stamp, row["artifact_id"]))
            if row["handoff_status"] == "user_verified" and not self.checked_for_handoff(
                    user_ref, project_id, row["handoff_id"]):
                latest_evidence = self.db.execute(
                    "SELECT COALESCE(MAX(rowid),0) FROM goal_evidence WHERE task_id=?",
                    (row["task_id"],)).fetchone()[0]
                self.db.execute(
                    "UPDATE agent_handoffs SET status='needs_verification',"
                    "return_evidence_rowid=?,updated_at=? WHERE handoff_id=?",
                    (latest_evidence, stamp, row["handoff_id"]))
            return True

    def for_task(self, user_ref, project_id, task_short_id):
        project = ScopeStore(self.db).current(user_ref)
        if not project or project.project_id != project_id:
            return ()
        task = GoalTaskStore(self.db, GoalStore(self.db, project_id)).get(user_ref, task_short_id)
        if not task:
            return ()
        rows = self.db.execute(
            "SELECT a.*,h.status AS handoff_status,x.workspace,x.report_path,x.report_sha256,"
            "x.status AS execution_status,b.base_revision FROM agent_artifacts a "
            "JOIN agent_handoffs h ON h.handoff_id=a.handoff_id "
            "JOIN codex_executions x ON x.execution_id=a.execution_id "
            "LEFT JOIN codex_execution_baselines b ON b.execution_id=x.execution_id "
            "WHERE a.user_ref=? AND a.project_id=? AND a.task_id=? "
            "ORDER BY a.registered_at,a.artifact_id",
            (user_ref, project_id, task.task_id)).fetchall()
        return tuple((row, self._integrity(row)) for row in rows)

    def checked_for_handoff(self, user_ref, project_id, handoff_id):
        rows = self.db.execute(
            "SELECT a.*,h.status AS handoff_status,x.workspace,x.report_path,x.report_sha256,"
            "x.status AS execution_status,b.base_revision FROM agent_artifacts a "
            "JOIN agent_handoffs h ON h.handoff_id=a.handoff_id "
            "JOIN codex_executions x ON x.execution_id=a.execution_id "
            "LEFT JOIN codex_execution_baselines b ON b.execution_id=x.execution_id "
            "WHERE a.user_ref=? AND a.project_id=? AND a.handoff_id=? AND a.status='checked'",
            (user_ref, project_id, handoff_id)).fetchall()
        return any(self._integrity(row) == "人工代码/测试已核对" for row in rows)

    def invalid_accepted_for_task(self, user_ref, project_id, task_id):
        handoffs = self.db.execute(
            "SELECT h.handoff_id,h.status FROM agent_handoffs h "
            "JOIN codex_executions x ON x.handoff_id=h.handoff_id "
            "AND x.user_ref=h.user_ref AND x.project_id=h.project_id "
            "WHERE h.user_ref=? AND h.project_id=? AND h.task_id=? "
            "AND h.executor IN ('codex','claude_code') AND h.verification_evidence_id IS NOT NULL "
            "AND x.status='returned' ORDER BY h.created_at DESC,h.handoff_id DESC",
            (user_ref, project_id, task_id)).fetchall()
        return bool(handoffs) and (handoffs[0]["status"] != "user_verified" or
                   not self.checked_for_handoff(user_ref, project_id,
                                                handoffs[0]["handoff_id"]))
