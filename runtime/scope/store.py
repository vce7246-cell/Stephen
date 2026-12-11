"""Authenticated user's current project and explicit project knowledge."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.database.repositories import transaction


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Project:
    project_id: str
    user_ref: str
    name: str
    status: str
    created_at: str
    updated_at: str
    sensitivity: str = "standard"


class ScopeStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def projects(self, user_ref: str) -> tuple[Project, ...]:
        if not user_ref:
            raise ValueError("user required")
        return tuple(Project(**dict(row)) for row in self.db.execute(
            "SELECT * FROM projects WHERE user_ref=? ORDER BY created_at, project_id", (user_ref,)))

    def create(self, user_ref: str, name: str) -> Project:
        name = name.strip()
        if not user_ref or not name or len(name) > 80:
            raise ValueError("invalid project")
        stamp = _now()
        with transaction(self.db):
            self.db.execute("INSERT INTO projects "
                            "(project_id,user_ref,name,status,created_at,updated_at) "
                            "VALUES (?,?,?,?,?,?)",
                            (str(uuid4()), user_ref, name, "active", stamp, stamp))
        return next(project for project in self.projects(user_ref) if project.name == name)

    def current(self, user_ref: str) -> Project | None:
        row = self.db.execute("""SELECT p.* FROM user_mode m JOIN projects p
            ON p.project_id=m.project_id AND p.user_ref=m.user_ref
            WHERE m.user_ref=? AND p.status='active'""", (user_ref,)).fetchone()
        return Project(**dict(row)) if row else None

    def select(self, user_ref: str, project_id: str | None) -> Project | None:
        if not user_ref:
            raise ValueError("user required")
        project = None
        if project_id is not None:
            row = self.db.execute("""SELECT * FROM projects WHERE user_ref=?
                AND project_id=? AND status='active'""", (user_ref, project_id)).fetchone()
            if row is None:
                raise ValueError("unknown or archived project")
            project = Project(**dict(row))
        with transaction(self.db):
            self.db.execute("""INSERT INTO user_mode VALUES (?,?,?)
                ON CONFLICT(user_ref) DO UPDATE SET project_id=excluded.project_id,
                updated_at=excluded.updated_at""", (user_ref, project_id, datetime.now(timezone.utc).isoformat()))
        return project

    def set_sensitivity(self, user_ref: str, project_id: str, sensitivity: str) -> bool:
        if sensitivity not in {"standard", "sensitive"}:
            raise ValueError("unsupported project sensitivity")
        with transaction(self.db):
            current = self.current(user_ref)
            if not current or current.project_id != project_id or current.sensitivity == sensitivity:
                return False
            stamp = _now()
            self.db.execute("UPDATE projects SET sensitivity=?, updated_at=? "
                            "WHERE project_id=? AND user_ref=? AND status='active'",
                            (sensitivity, stamp, project_id, user_ref))
            self.db.execute("UPDATE project_model_access SET status='disabled',approval_code=NULL "
                            "WHERE project_id=? AND user_ref=? AND status!='disabled'",
                            (project_id, user_ref))
            if sensitivity == "sensitive":
                self.db.execute("UPDATE agent_handoffs SET status='cancelled',approval_code=NULL, "
                                "updated_at=? WHERE project_id=? AND user_ref=? "
                                "AND status IN ('pending','ready')",
                                (stamp, project_id, user_ref))
        return True

    def archive(self, user_ref: str, project_id: str) -> bool:
        with transaction(self.db):
            changed = self.db.execute("""UPDATE projects SET status='archived', updated_at=?
                WHERE user_ref=? AND project_id=? AND status='active'""",
                (_now(), user_ref, project_id))
            if changed.rowcount:
                stamp = _now()
                self.db.execute("UPDATE project_model_access SET status='disabled',approval_code=NULL "
                                "WHERE user_ref=? AND project_id=? AND status!='disabled'",
                                (user_ref, project_id))
                self.db.execute("UPDATE agent_handoffs SET status='cancelled',approval_code=NULL, "
                                "updated_at=? WHERE user_ref=? AND project_id=? "
                                "AND status IN ('pending','ready')",
                                (stamp, user_ref, project_id))
                self.db.execute("""UPDATE personal_goals SET status='paused', revision=revision+1,
                    updated_at=? WHERE user_ref=? AND project_id=? AND status='confirmed'
                    AND NOT EXISTS (SELECT 1 FROM goal_completions c
                        WHERE c.goal_id=personal_goals.goal_id AND c.confirmed_at IS NOT NULL)""",
                    (_now(), user_ref, project_id))
                self.db.execute("UPDATE user_mode SET project_id=NULL, updated_at=? WHERE user_ref=? AND project_id=?",
                                (_now(), user_ref, project_id))
        return changed.rowcount == 1

    def memories(self, user_ref: str, project_id: str) -> tuple[sqlite3.Row, ...]:
        return tuple(self.db.execute("""SELECT * FROM project_memories
            WHERE user_ref=? AND project_id=? AND status='active'
            ORDER BY updated_at DESC, memory_id""", (user_ref, project_id)))

    def memory_preview_row(self, user_ref: str, project_id: str, memory_id: str | None,
                           *, active_only: bool) -> sqlite3.Row | None:
        status_filter = " AND status='active'" if active_only else ""
        return self.db.execute(
            "SELECT memory_id,category,key FROM project_memories "
            "WHERE user_ref=? AND project_id=? AND memory_id=?" + status_filter,
            (user_ref, project_id, memory_id)).fetchone()

    def memory_control_revision_rows(self, user_ref: str, project_id: str | None) -> list[tuple]:
        return [tuple(row) for row in self.db.execute(
            "SELECT memory_id,category,key,value,status,updated_at FROM project_memories "
            "WHERE user_ref=? AND project_id IS ? ORDER BY memory_id", (user_ref, project_id))]

    def archived_memories(self, user_ref: str, project_id: str) -> tuple[sqlite3.Row, ...]:
        project = self.db.execute("""SELECT 1 FROM projects WHERE user_ref=?
            AND project_id=? AND status='archived'""", (user_ref, project_id)).fetchone()
        return self.memories(user_ref, project_id) if project else ()

    def save_memory(self, user_ref: str, project_id: str, category: str,
                    key: str, value: str) -> sqlite3.Row:
        key, value = key.strip(), value.strip()
        if (category not in {"Decision", "Knowledge"} or not key or not value
                or len(key) > 80 or len(value) > 300):
            raise ValueError("invalid project memory")
        if self.current(user_ref) is None or self.current(user_ref).project_id != project_id:
            raise ValueError("project mode required")
        stamp = _now()
        with transaction(self.db):
            previous = self.db.execute("""SELECT * FROM project_memories
                WHERE user_ref=? AND project_id=? AND category=? AND key=?""",
                (user_ref, project_id, category, key)).fetchone()
            if (previous and category == "Decision" and previous["status"] == "active"
                    and previous["value"] != value):
                revision = self.db.execute("""SELECT COALESCE(MAX(revision),0)+1
                    FROM project_memory_revisions WHERE memory_id=?""",
                    (previous["memory_id"],)).fetchone()[0]
                self.db.execute("""INSERT INTO project_memory_revisions
                    VALUES (?,?,?,?,?,?)""", (previous["memory_id"], revision,
                    previous["value"], previous["source"],
                    previous["updated_at"], stamp))
            self.db.execute("""INSERT INTO project_memories VALUES (?,?,?,?,?,?,'user_explicit',?,?,'active')
                ON CONFLICT(project_id,category,key) DO UPDATE SET value=excluded.value,
                updated_at=excluded.updated_at, status='active'""",
                (str(uuid4()), project_id, user_ref, category, key, value, stamp, stamp))
        return self.db.execute("""SELECT * FROM project_memories
            WHERE user_ref=? AND project_id=? AND category=? AND key=?""",
            (user_ref, project_id, category, key)).fetchone()

    def memory_versions(self, user_ref: str, project_id: str, memory_id: str):
        current = self.db.execute("""SELECT * FROM project_memories
            WHERE user_ref=? AND project_id=? AND memory_id=? AND category='Decision'""",
            (user_ref, project_id, memory_id)).fetchone()
        if current is None:
            return None, ()
        history = tuple(self.db.execute("""SELECT revision,value,source,recorded_at,replaced_at
            FROM project_memory_revisions WHERE memory_id=? ORDER BY revision DESC""",
            (memory_id,)))
        return current, history

    def delete_memory(self, user_ref: str, project_id: str, memory_id: str) -> bool:
        if not self.current(user_ref) or self.current(user_ref).project_id != project_id:
            return False
        with transaction(self.db):
            changed = self.db.execute("""DELETE FROM project_memories
                WHERE user_ref=? AND project_id=? AND memory_id=?""",
                (user_ref, project_id, memory_id))
        return changed.rowcount == 1

    def disable_memory(self, user_ref: str, project_id: str, memory_id: str) -> bool:
        with transaction(self.db):
            changed = self.db.execute("""UPDATE project_memories SET status='disabled', updated_at=?
                WHERE user_ref=? AND project_id=? AND memory_id=? AND status='active'""",
                (_now(), user_ref, project_id, memory_id))
        return changed.rowcount == 1






    def preview_model_access(self, user_ref: str, project_id: str, model_id: str,
                             role: str = "primary") -> str:
        current = self.current(user_ref)
        if (role not in ("primary", "alternate") or not model_id or len(model_id) > 120
                or not current or current.project_id != project_id or current.sensitivity != "standard"):
            raise ValueError("current project and model required")
        code = uuid4().hex[:8]
        with transaction(self.db):
            self.db.execute("""INSERT INTO project_model_access VALUES (?, ?, ?, ?,'pending',?,?,NULL)
                ON CONFLICT(project_id,role) DO UPDATE SET user_ref=excluded.user_ref,
                model_id=excluded.model_id,status='pending',approval_code=excluded.approval_code,
                requested_at=excluded.requested_at,approved_at=NULL""",
                (project_id, role, user_ref, model_id, code, _now()))
        return code

    def confirm_model_access(self, user_ref: str, project_id: str,
                             model_id: str, code: str, role: str = "primary") -> bool:
        current = self.current(user_ref)
        if (role not in ("primary", "alternate") or not current
                or current.project_id != project_id or current.sensitivity != "standard"):
            return False
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM project_model_access "
                                  "WHERE project_id=? AND role=? AND user_ref=?",
                                  (project_id, role, user_ref)).fetchone()
            if (not row or row["status"] != "pending" or row["model_id"] != model_id
                    or row["approval_code"] != code or datetime.now(timezone.utc) -
                    datetime.fromisoformat(row["requested_at"]) > timedelta(minutes=10)):
                return False
            self.db.execute("""UPDATE project_model_access SET status='active',approval_code=NULL,
                approved_at=? WHERE project_id=? AND role=? AND user_ref=?""",
                            (_now(), project_id, role, user_ref))
        return True

    def model_access_active(self, user_ref: str, project_id: str, model_id: str) -> bool:
        current = self.current(user_ref)
        return bool(current and current.project_id == project_id and current.sensitivity == "standard" and self.db.execute(
            """SELECT 1 FROM project_model_access WHERE project_id=? AND user_ref=?
               AND model_id=? AND status='active'""", (project_id, user_ref, model_id)).fetchone())

    def disable_model_access(self, user_ref: str, project_id: str) -> bool:
        with transaction(self.db):
            changed = self.db.execute("""UPDATE project_model_access SET status='disabled',
                approval_code=NULL WHERE project_id=? AND user_ref=? AND status!='disabled'""",
                (project_id, user_ref))
        return changed.rowcount > 0

    def _context_project(self, user_ref, project_id):
        project = self.current(user_ref)
        if project is None or project.project_id != project_id:
            raise ValueError("current project scope required")
        return project

    def context_history(self, user_ref, project_id):
        self._context_project(user_ref, project_id)
        rows = [dict(row) for row in self.db.execute(
            "SELECT e.*,r.read_id,r.quote FROM project_context_entries e "
            "LEFT JOIN project_file_context_refs r ON r.entry_id=e.entry_id "
            "WHERE e.user_ref=? AND e.project_id=? ORDER BY e.created_at,e.entry_id",
            (user_ref, project_id))]
        from runtime.scope.files import ProjectFileService
        files = ProjectFileService(self)
        sources = {}
        for row in rows:
            read_id = row.pop("read_id")
            quote = row.pop("quote")
            if read_id:
                if read_id not in sources:
                    source = files._row(user_ref, project_id, read_id)
                    sources[read_id] = {key: source[key] for key in (
                        "read_id", "relative_path", "sha256", "mtime_ns", "read_at")}
                    sources[read_id]["status"] = files.source_status(user_ref, project_id, read_id)
                row["file_source"] = {**sources[read_id], "quote": quote}
        return rows

    def project_profile(self, user_ref, project_id):
        from runtime.scope.project_context import profile
        return profile(self._context_project(user_ref, project_id),
                       self.context_history(user_ref, project_id))

    def save_context(self, user_ref, project_id, data):
        from runtime.scope.project_context import validate_entry
        data = validate_entry(data)
        with transaction(self.db):
            self._context_project(user_ref, project_id)
            stamp = datetime.now(timezone.utc).isoformat()
            if data.get("replace", False):
                self.db.execute("UPDATE project_context_entries SET status='superseded',updated_at=? "
                                "WHERE user_ref=? AND project_id=? AND field=? AND status='active'",
                                (stamp, user_ref, project_id, data["field"]))
            ref = str(uuid4())
            self.db.execute("INSERT INTO project_context_entries "
                "(entry_id,project_id,user_ref,field,value,source,verification,valid_until,"
                "created_at,updated_at,status) VALUES (?,?,?,?,?,?,?,?,?,?,'active')",
                (ref, project_id, user_ref, data["field"], data["value"], data["source"],
                 "user_confirmed" if data["source"] == "用户确认" else "unverified",
                 data.get("valid_until"), stamp, stamp))
        return ref

    def context_impact(self, user_ref, project_id, command):
        from runtime.scope.project_context import parse_command
        import json
        project = self._context_project(user_ref, project_id)
        action, data = parse_command(command)
        rows = self.context_history(user_ref, project_id)
        if action == "withdraw":
            row = next((row for row in rows if row["entry_id"] == data and row["status"] == "active"), None)
            if row is None:
                raise ValueError("active project context record required")
            detail = f"撤回 {row['field']}：{row['value']}｜来源：{row['source']}；保留历史"
        else:
            current = [row for row in rows if row["field"] == data["field"] and row["status"] == "active"]
            old = json.dumps([{"id": row["entry_id"], "value": row["value"], "source": row["source"]}
                              for row in current], ensure_ascii=False)
            detail = (f"{data['field']}：{old} → {data['value']}｜来源：{data['source']}｜"
                      f"有效至：{data.get('valid_until') or 'UNKNOWN'}；" +
                      ("显式替代当前同字段记录，保留历史" if data.get("replace") else "保留原记录，冲突时明确标记") +
                      "；仅用户确认的来源可用，外部标签未核验为 UNKNOWN")
        return f"项目 {project.name}（{project_id}）｜{detail}；不改变 Goal/Task 验收或授权"

    def apply_context(self, user_ref, project_id, command):
        from runtime.scope.project_context import parse_command
        with transaction(self.db):
            self.context_impact(user_ref, project_id, command)
            action, data = parse_command(command)
            if action == "update":
                return self.save_context(user_ref, project_id, data)
            self.db.execute("UPDATE project_context_entries SET status='withdrawn',updated_at=? "
                            "WHERE entry_id=? AND user_ref=? AND project_id=? AND status='active'",
                            (datetime.now(timezone.utc).isoformat(), data, user_ref, project_id))
            return data

    def project_progress(self, user_ref, project_id):
        self._context_project(user_ref, project_id)
        from runtime.goals.store import GoalStore
        goal_store = GoalStore(self.db, project_id)
        goals = [{"source_ref": goal.goal_id, "title": goal.title, "status": goal.status,
                  "updated_at": goal.updated_at, "source": "personal_goals"}
                 for goal in goal_store.list(user_ref)]
        tasks = [dict(row) for row in self.db.execute(
            "SELECT t.task_id AS source_ref,t.goal_id,t.title,t.status,t.block_reason,t.updated_at,"
            "'personal_goal_tasks' AS source FROM personal_goal_tasks t "
            "JOIN personal_goals g ON g.goal_id=t.goal_id "
            "WHERE t.user_ref=? AND g.user_ref=? AND g.project_id=? ORDER BY t.task_id",
            (user_ref, user_ref, project_id))]
        # Report through the existing verified progress logic, never infer acceptance from saved prose.
        from runtime.goals.tasks import GoalTaskStore
        task_store = GoalTaskStore(self.db, goal_store)
        for row in tasks:
            row["status"] = task_store.progress_status(user_ref, row["source_ref"][:8])
        for row in goals + tasks:
            row["validity"] = "runtime_record"
        return goals + tasks
