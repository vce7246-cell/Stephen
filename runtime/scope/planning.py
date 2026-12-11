"""Project-bound planning drafts; existing control approval owns business writes."""
import json
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.core.goal_deadlines import deadline_state
from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.service import _SENSITIVE
from runtime.scope.context import ProjectContextBuilder
from runtime.scope.files import ProjectFileService
from runtime.scope.responder import project_model_identity


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _text(value, limit=1000):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or _SENSITIVE.search(value) or any(ord(c) < 32 and c not in "\n\t" for c in value)):
        raise ValueError("invalid or sensitive planning text")
    return value.strip()


def _strings(value, minimum=0, maximum=12):
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError("invalid planning list")
    return [_text(item) for item in value]


class ProjectPlanService:
    def __init__(self, store):
        self.store, self.db = store, store.db
        self.files = ProjectFileService(store)

    def _context(self, user, project):
        self.store._context_project(user, project)
        data = ProjectContextBuilder(self.store).build(user, project)
        data["scope"].pop("user_ref", None)
        data.pop("selected_at", None)
        data["missing_context"] = [field for field, value in self.store.project_profile(user, project).items() if value["status"] == "UNKNOWN"]
        if data["critical_omission"]:
            raise ValueError("project context incomplete; narrow the project before planning")
        return data, sha256(_json(data).encode()).hexdigest()

    def _request(self, data):
        if not isinstance(data, dict) or data.keys() - {"requirement", "files", "deadline_note", "completion_mode"}:
            raise ValueError("specify requirement, files, deadline_note and completion_mode")
        result, questions = dict(data), []
        if not isinstance(data.get("requirement", ""), str):
            raise ValueError("requirement must be text")
        if not data.get("requirement", "").strip():
            questions.append("请说明需求背景、目标、预期结果与约束。")
        else:
            result["requirement"] = _text(data["requirement"], 2000)
        result["files"] = _strings(data.get("files", []), maximum=5)
        mode = data.get("completion_mode")
        if mode not in {"direct", "milestones", None}:
            raise ValueError("completion_mode must be direct or milestones")
        if mode is None:
            questions.append("请明确采用 Milestone 计划（milestones）还是无 Milestone 直接验收（direct）。")
        deadline = data.get("deadline_note")
        if deadline is None:
            questions.append("请明确期限及其时区，或明确无期限。")
        elif deadline_state(_text(deadline, 200), datetime.now(timezone.utc)) not in {"future", "unlimited"}:
            questions.append("期限已逾期或含糊，请确认未来准确时间及其时区，或明确无期限。")
        return result, questions

    def _validate(self, plan, sources):
        keys = {"status", "questions", "title", "success_criteria", "background", "current_state", "approach", "changes", "tasks", "risks", "unknowns"}
        if not isinstance(plan, dict) or set(plan) != keys or plan["status"] not in {"ready", "clarification"}:
            raise ValueError("invalid development plan")
        plan["questions"] = _strings(plan["questions"])
        if plan["status"] == "clarification" and not plan["questions"] or plan["status"] == "ready" and plan["questions"]:
            raise ValueError("clarification status and questions disagree")
        if plan["status"] == "clarification":
            return {"status": "clarification", "questions": plan["questions"]}
        plan["title"] = _text(plan["title"], 100)
        plan["success_criteria"] = _text(plan["success_criteria"])
        allowed = {s["source_id"]: s for s in sources}
        def statement(item):
            if not isinstance(item, dict) or set(item) != {"text", "basis", "source_refs", "quote"}:
                raise ValueError("statement requires fact/inference/unknown and references")
            item["text"] = _text(item["text"])
            refs = _strings(item["source_refs"], maximum=5)
            item["source_refs"] = refs
            if item["basis"] not in {"fact", "inference", "unknown"} or any(ref not in allowed for ref in refs):
                raise ValueError("unknown planning source or basis")
            if not isinstance(item["quote"], str):
                raise ValueError("invalid quotation")
            if item["basis"] == "fact":
                if (not refs or not item["quote"].strip() or len(item["quote"]) > 1000
                        or any(item["quote"] not in allowed[ref]["text"] for ref in refs)):
                    raise ValueError("fact requires exact available source quotation; source claims remain unverified")
        for key in ("background", "current_state", "approach", "risks"):
            if not isinstance(plan[key], list) or not 1 <= len(plan[key]) <= 10:
                raise ValueError("missing plan section")
            for item in plan[key]:
                statement(item)
        plan["unknowns"] = _strings(plan["unknowns"])
        if not isinstance(plan["changes"], list) or not 1 <= len(plan["changes"]) <= 12:
            raise ValueError("missing change analysis")
        for change in plan["changes"]:
            if (not isinstance(change, dict) or set(change) != {"category", "module", "files", "reason"}
                    or change["category"] not in {"necessary", "optional", "deferred"}):
                raise ValueError("invalid change scope")
            change["module"] = _text(change["module"], 100)
            change["files"] = _strings(change["files"])
            statement(change["reason"])
        if not isinstance(plan["tasks"], list) or not 1 <= len(plan["tasks"]) <= 12:
            raise ValueError("missing ordered tasks")
        seen = set()
        for task in plan["tasks"]:
            if (not isinstance(task, dict) or set(task) != {"key", "title", "objective", "inputs", "deliverables", "acceptance", "depends_on", "necessity"}
                    or task["necessity"] not in {"required", "reference"}):
                raise ValueError("task necessity must be explicit")
            key = _text(task["key"], 20)
            deps = _strings(task["depends_on"])
            if key in seen or len(deps) != len(set(deps)) or any(dep not in seen for dep in deps):
                raise ValueError("tasks must be ordered with earlier prerequisites; no cycles")
            for name in ("title", "objective"):
                task[name] = _text(task[name], 200)
            for name in ("inputs", "deliverables", "acceptance"):
                task[name] = _strings(task[name], minimum=1)
            if len("；".join(task["acceptance"])) > 1000:
                raise ValueError("task acceptance exceeds existing Goal Task limit")
            task["key"], task["depends_on"] = key, deps
            seen.add(key)
        return plan

    def generate(self, user, project, request, model, *, previous=None):
        context, fingerprint = self._context(user, project)
        request, questions = self._request(request)
        version = control_revision(self.db, user)
        sources = []
        if questions:
            plan = {"status": "clarification", "questions": questions}
        else:
            for relative in request["files"]:
                data = self.files.read(user, project, relative)
                if "listing" in data:
                    raise ValueError("select individual files, not a directory")
                sources.append({"source_id": data["read_id"], "type": "file", "text": data["content"],
                                **{k: v for k, v in data.items() if k != "content"}})
            sources.append({"source_id": "requirement:" + sha256(request["requirement"].encode()).hexdigest(),
                            "type": "user_requirement", "text": request["requirement"], "verification": "user_statement"})
            for memory in context["memories"]:
                sources.append({"source_id": memory["memory_id"], "type": "project_memory", "text": memory["value"],
                                "source": memory["source"], "updated_at": memory["updated_at"], "verification": "recorded_statement_only"})
            for field, profile in context.get("project_profile", {}).items():
                if profile["status"] == "available":
                    for entry in profile["entries"]:
                        if entry["validity"] == "available":
                            sources.append({"source_id": entry["entry_id"], "type": "context", "text": entry["value"],
                                            "field": field, "source": entry["source"], "updated_at": entry["updated_at"], "verification": entry["verification"]})
            for goal in context["goals"]:
                sources.append({"source_id": goal["goal_id"], "type": "goal_record",
                                "text": _json({key: goal[key] for key in ("goal_id", "title", "status", "success_criteria")}),
                                "verification": "recorded_state_only"})
                for task in goal["tasks"]:
                    sources.append({"source_id": task["task_id"], "type": "task_record",
                                    "text": _json({key: value for key, value in task.items() if key in {"task_id", "title", "status", "criteria"}}),
                                    "verification": "recorded_state_only"})
            model_id = project_model_identity(model) if model else ""
            if not model_id or not self.store.model_access_active(user, project, model_id):
                raise ValueError("project model authorization required")
            payload = {"requirement": request, "context": context, "sources": sources,
                       "limits": "analysis only; no execution; facts are source observations, not independently verified; conflict/UNKNOWN must be disclosed; optional/deferred changes are not required tasks"}
            if _SENSITIVE.search(_json(payload)):
                raise ValueError("sensitive planning input cannot be sent to model")
            reason = "invalid_output"
            try:
                if control_revision(self.db, user) != version:
                    raise ValueError("project changed before planning")
                plan = self._validate(json.loads(model.complete_project_plan(payload)), sources)
                if project_model_identity(model) != model_id or not self.store.model_access_active(user, project, model_id):
                    raise ValueError("model authorization changed")
                if (control_revision(self.db, user) != version or self._context(user, project)[1] != fingerprint
                        or any(self.files.source_status(user, project, source["read_id"]) != "available" for source in sources if source["type"] == "file")):
                    raise ValueError("project or file changed during model analysis")
                reason = None
            finally:
                self.db.execute("INSERT INTO project_model_routes "
                    "(route_id,user_ref,project_id,provider_id,model_id,status,reason_code,at_utc,purpose) VALUES (?,?,?,?,?,?,?,?,?)",
                    (uuid4().hex, user, project, getattr(model, "provider_id", "未标明"), model.model_id,
                     "completed" if reason is None else "failed", reason, datetime.now(timezone.utc).isoformat(), "answer"))
        if (control_revision(self.db, user) != version or self._context(user, project)[1] != fingerprint
                or any(self.files.source_status(user, project, s["read_id"]) != "available" for s in sources if s["type"] == "file")):
            raise ValueError("project or file changed; regenerate plan")
        if plan["status"] == "ready":
            # Source quality is observed locally; a model cannot omit these warnings.
            plan["unknowns"].extend(f"ProjectContext.{field}=UNKNOWN；资料缺失或尚未核验。" for field in context["missing_context"])
            for field, profile in context.get("project_profile", {}).items():
                if profile["status"] != "available":
                    plan["unknowns"].append(f"ProjectContext.{field}={profile['status']}；资料待确认，不作为已核验事实。")
        sources = [{k: v for k, v in s.items() if k != "text"} for s in sources]
        plan_id = uuid4().hex
        with transaction(self.db):
            self.db.execute("INSERT INTO project_development_plans "
                "(plan_id,project_id,user_ref,status,request_json,plan_json,sources_json,state_version,context_version,created_at,previous_plan_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (plan_id, project, user, plan["status"], _json(request), _json(plan), _json(sources), version,
                fingerprint, datetime.now(timezone.utc).isoformat(), previous))
        return self.detail(user, project, plan_id)

    def _row(self, user, project, plan_id):
        self.store._context_project(user, project)
        row = self.db.execute("SELECT * FROM project_development_plans WHERE plan_id=? AND user_ref=? AND project_id=?", (plan_id, user, project)).fetchone()
        if row is None:
            raise ValueError("unknown scoped development plan")
        return row

    def detail(self, user, project, plan_id):
        row = self._row(user, project, plan_id)
        result = {"plan_id": row["plan_id"], "status": row["status"], "project_id": project,
                  "request": json.loads(row["request_json"]), "plan": json.loads(row["plan_json"]),
                  "sources": json.loads(row["sources_json"]), "goal_id": row["goal_id"],
                  "previous_plan_id": row["previous_plan_id"], "created_at": row["created_at"],
                  "confirmed_at": row["confirmed_at"], "task_ids": json.loads(row["task_ids_json"]) if row["task_ids_json"] else {},
                  "note": "模型推断非验收 Evidence；fact 仅表示来源有此记录，未独立核验；UNKNOWN 与冲突须人工确认。"}
        if row["goal_id"]:
            goals = GoalStore(self.db, project)
            goal = goals.get(user, row["goal_id"][:8])
            result["tracking"] = {"goal": asdict(goal) if goal else None,
                                  "tasks": [asdict(t) for t in (GoalTaskStore(self.db, goals).list_for_goal(user, row["goal_id"][:8]) or ())]}
        return result

    def _ready(self, user, project, plan_id):
        row = self._row(user, project, plan_id)
        if row["status"] != "ready" or row["goal_id"]:
            raise ValueError("unused ready plan required; clarify or regenerate")
        if row["state_version"] != control_revision(self.db, user) or row["context_version"] != self._context(user, project)[1]:
            raise ValueError("project context or authorization changed; regenerate plan")
        for source in json.loads(row["sources_json"]):
            if source["type"] == "file" and self.files.source_status(user, project, source["read_id"]) != "available":
                raise ValueError("planning file stale or unavailable; regenerate plan")
        request = json.loads(row["request_json"])
        if self._request(request)[1]:
            raise ValueError("plan deadline now requires clarification")
        return row

    def impact(self, user, project, plan_id):
        self._ready(user, project, plan_id)
        return _json(self.detail(user, project, plan_id)) + "；确认后创建一个 Goal 与列出的 Task（必要性及依赖按预览）；手动复查；无自动执行、通知或新增授权；milestones 模式仍须另行补齐里程碑；未满足 R2 验收前不能完成。"

    def cancel(self, user, project, plan_id, *, status="cancelled"):
        with transaction(self.db):
            row = self._row(user, project, plan_id)
            if row["status"] not in {"ready", "clarification"}:
                raise ValueError("plan is no longer editable")
            self.db.execute("UPDATE project_development_plans SET status=? WHERE plan_id=?", (status, plan_id))
            self.db.execute("UPDATE natural_control_approvals SET status='expired' WHERE user_ref=? AND project_id=? "
                            "AND command=? AND status='pending'", (user, project, "采用开发计划 " + plan_id))

    def revise(self, user, project, plan_id, request, model):
        # Any revision invalidates the old approval even if the next model call fails.
        previous = json.loads(self._row(user, project, plan_id)["request_json"])
        if not isinstance(request, dict):
            raise ValueError("revision fields required")
        self.cancel(user, project, plan_id, status="superseded")
        return self.generate(user, project, {**previous, **request}, model, previous=plan_id)

    def apply(self, user, project, plan_id):
        # The shared gateway calls this only after ControlApproval/CLI confirmation.
        with transaction(self.db):
            row = self._ready(user, project, plan_id)
            plan, request = json.loads(row["plan_json"]), json.loads(row["request_json"])
            goals = GoalStore(self.db, project)
            goal = goals.create(user, plan["title"])
            for field, value in (("success_criteria", plan["success_criteria"]), ("deadline_note", request["deadline_note"]),
                                 ("review_rhythm", "手动复查"), ("completion_mode", request["completion_mode"])):
                if not goals.set_field(user, goal.goal_id[:8], field, value):
                    raise ValueError("Goal creation failed")
            confirmed, error = goals.confirm(user, goal.goal_id[:8])
            if error or not confirmed:
                raise ValueError(error or "Goal confirmation failed")
            tasks, ids = GoalTaskStore(self.db, goals), {}
            for task in plan["tasks"]:
                item = tasks.create(user, goal.goal_id[:8], task["title"], "；".join(task["acceptance"]))
                if not item:
                    raise ValueError("Task creation failed; no partial records retained")
                ids[task["key"]] = item.task_id
            for task in plan["tasks"]:
                for dependency in task["depends_on"]:
                    if not tasks.add_dependency(user, ids[task["key"]][:8], ids[dependency][:8]):
                        raise ValueError("Task dependency creation failed")
            for task in plan["tasks"]:
                if not tasks.set_necessity(user, ids[task["key"]][:8], task["necessity"]):
                    raise ValueError("Task necessity update failed")
            # Existing R2 necessity changes revise the Goal; confirm the approved final plan.
            confirmed, error = goals.confirm(user, goal.goal_id[:8])
            if error or not confirmed:
                raise ValueError(error or "Final Goal plan confirmation failed")
            if any(self.files.source_status(user, project, source["read_id"]) != "available"
                   for source in json.loads(row["sources_json"]) if source["type"] == "file"):
                raise ValueError("planning file changed during creation; all records rolled back")
            self.db.execute("UPDATE project_development_plans SET status='created',goal_id=?,task_ids_json=?,confirmed_at=? WHERE plan_id=?",
                (goal.goal_id, _json(ids), datetime.now(timezone.utc).isoformat(), plan_id))
        return self.detail(user, project, plan_id)

