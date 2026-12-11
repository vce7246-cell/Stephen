"""Read-only, project-bound model response with checked snapshot references."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from uuid import uuid4

from runtime.scope.context import ProjectContextBuilder
from runtime.memory.service import _SENSITIVE
from runtime.model_errors import LLMClientError, LLMInputError
from runtime.scope.store import ScopeStore


def project_model_identity(model) -> str:
    name = getattr(model, "model_id", "")
    provider = getattr(model, "provider", None)
    return model_route_identity(name, getattr(model, "provider_id", ""), getattr(provider, "endpoint", ""),
                                getattr(provider, "model", ""), getattr(provider, "api_key", ""))


def model_route_identity(name, provider_id, endpoint, model, binding) -> str:
    boundary = (provider_id, endpoint, model, binding)
    return name + ("|" + sha256("\0".join(boundary).encode("utf-8")).hexdigest()[:16]
                   if any(boundary) else "")

class ProjectContextIncomplete(ValueError):
    pass

class ProjectResponder:
    def __init__(self, store: ScopeStore, model):
        self.store, self.model = store, model

    def answer(self, user_ref: str, project_id: str, question: str, *, conversation_history=(), context_query=None) -> str:
        model_id = project_model_identity(self.model)
        if not self.store.model_access_active(user_ref, project_id, model_id):
            raise ValueError("project model access unavailable")
        if _SENSITIVE.search(question):
            raise ValueError("sensitive project request")
        if len(question) > 200:
            raise ValueError("project request exceeds context limit")
        selection = question if context_query is None else context_query
        snapshot = ProjectContextBuilder(self.store).build(user_ref, project_id, selection)
        snapshot['request'] = question
        snapshot["scope"].pop("user_ref", None)
        for goal in snapshot["goals"]:
            goal["evidence"] = [item for item in goal["evidence"]
                                if item["valid"] and not item["disputed"]]
            for task in goal["tasks"]:
                if task["evidence_disputed"]:
                    task["status"] = "needs_verification"
                task["evidence"] = [item for item in task["evidence"]
                                    if item["valid"] and not item["disputed"]]
        if _SENSITIVE.search(json.dumps(snapshot, ensure_ascii=False)):
            raise ValueError("sensitive project context")
        if conversation_history:
            if _SENSITIVE.search(json.dumps(conversation_history,ensure_ascii=False)):
                raise ValueError('sensitive conversation context')
            snapshot['conversation_history'] = list(conversation_history)
        if snapshot["critical_omission"]:
            raise ProjectContextIncomplete("matching project context omitted")
        if not snapshot["goals"] and not snapshot["memories"] and not snapshot.get("project_profile"):
            return "当前项目没有匹配的依据；请补充项目资料或换一个查询词。"
        allowed = {item["entry_id"] for field in snapshot.get("project_profile", {}).values()
                   if field["status"] == "available" for item in field["entries"]
                   if item["validity"] == "available"}
        for goal in snapshot["goals"]:
            allowed.add(goal["goal_id"])
            allowed.update(item["milestone_id"] for item in goal["milestones"])
            allowed.update(item["evidence_id"] for item in goal["evidence"] if item["valid"])
            for task in goal["tasks"]:
                if not task["evidence_disputed"]:
                    allowed.add(task["task_id"])
                if task["handoff"]:
                    allowed.add(task["handoff"]["handoff_id"])
                allowed.update(item["evidence_id"] for item in task["evidence"])
        allowed.update(item["memory_id"] for item in snapshot["memories"])
        if not self.store.model_access_active(user_ref, project_id, model_id):
            raise ValueError("project model access changed")
        reason = "invalid_output"
        try:
            raw = self.model.complete_project_response(snapshot)
            data = json.loads(raw)
            if (not isinstance(data, dict) or set(data) != {"response", "source_refs"}
                    or not isinstance(data["response"], str)
                    or not 1 <= len(data["response"].strip()) <= 2000
                    or not isinstance(data["source_refs"], list)
                    or not 1 <= len(data["source_refs"]) <= 5
                    or any(not isinstance(ref, str) or ref not in allowed
                           for ref in data["source_refs"])):
                raise ValueError("unsupported project response")
            if (project_model_identity(self.model) != model_id
                    or not self.store.model_access_active(user_ref, project_id, model_id)):
                reason = "context_changed"
                raise ValueError("project model access changed")
            current = ProjectContextBuilder(self.store).build(user_ref, project_id, selection)
            for goal in current["goals"]:
                goal["evidence"] = [item for item in goal["evidence"]
                                    if item["valid"] and not item["disputed"]]
                for task in goal["tasks"]:
                    if task["evidence_disputed"]:
                        task["status"] = "needs_verification"
                    task["evidence"] = [item for item in task["evidence"]
                                        if item["valid"] and not item["disputed"]]
            if (current.get("project_profile") != snapshot.get("project_profile")
                    or current["goals"] != snapshot["goals"]
                    or current["memories"] != snapshot["memories"]
                    or current["omitted"] != snapshot["omitted"]
                    or current["critical_omission"] != snapshot["critical_omission"]):
                reason = "context_changed"
                raise ValueError("project context changed")
            refs = "、".join(ref[:8] for ref in dict.fromkeys(data["source_refs"]))
            reduction = "部分次要材料已压缩；" if snapshot["truncated"] else ""
            warnings = "；".join(f"{field}={value['status']}" for field, value in
                                  snapshot.get("project_profile", {}).items() if value["status"] != "available")
            notice = f"资料待核实：{warnings}；不可作为有效事实。\n" if warnings else ""
            result = notice + f"项目依据整理（模型生成，未独立核验）：{reduction}{data['response'].strip()}\n依据 ID：{refs}"
            reason = None
        except LLMInputError:
            reason = "input_limit"
            raise
        except LLMClientError:
            reason = "provider_unavailable"
            raise
        finally:
            self.store.db.execute(
                "INSERT INTO project_model_routes "
                "(route_id,user_ref,project_id,provider_id,model_id,status,reason_code,at_utc,purpose) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, user_ref, project_id,
                 getattr(self.model, "provider_id", "未标明"), self.model.model_id,
                 "completed" if reason is None else "failed", reason,
                 datetime.now(timezone.utc).isoformat(), "answer"))
        return result



