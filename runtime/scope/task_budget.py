"""One confirmed project proposal, one durable Run/Call; no review Grant."""
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from runtime.cli.state import control_revision
from runtime.database.repositories import transaction
from runtime.goals.execution import GoalExecutionControl, amount, current_execution
from runtime.harness.llm_client import LLMClient, PROJECT_EXECUTION_SCHEMA
from runtime.model_errors import LLMClientError
from runtime.scope.responder import project_model_identity


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class ProjectTaskBudget:
    def __init__(self, service):
        self.service, self.db = service, service.db

    def snapshot(self, user, session, project, task, goal, request, model, payload):
        if not isinstance(model, LLMClient):
            raise ValueError("metered LLMClient required for project proposal")
        if current_execution() is not None:
            raise ValueError("project proposal cannot borrow an execution context")
        _, root = self.service.files._root(user, project)
        binding = dict(user_ref=user, session_id=session, project_id=project, task_id=task.task_id,
                       goal_id=goal.goal_id, goal_revision=goal.revision,
                       model_identity=project_model_identity(model), provider_id=model.provider_id,
                       model_id=model.model_id, plan_version=self.service._plan(user, project, task, goal),
                       state_revision=control_revision(self.db, user), root_version=root)
        stable_payload = json.loads(_json(payload))
        for source in stable_payload["files"]:
            source.pop("read_at", None)
        binding["input_hash"] = hashlib.sha256(_json(dict(binding=binding, request=request,
            payload=stable_payload, limits=[model.timeout, model.max_input_tokens, model.max_output_tokens])).encode()).hexdigest()
        return binding

    def cost_basis(self, model, payload):
        # Adapter-provided bounded tariff/quote only, never a user-entered price guess.
        bound = getattr(model.provider, "cost_bound", None)
        if not callable(bound):
            raise ValueError("reliable provider cost bound required; cost UNKNOWN")
        value = bound(payload, PROJECT_EXECUTION_SCHEMA, max_output_tokens=model.max_output_tokens)
        if (not isinstance(value, dict) or set(value) != {"amount", "currency", "basis"}
                or not isinstance(value["basis"], str) or not 1 <= len(value["basis"]) <= 500
                or not isinstance(value["currency"], str) or len(value["currency"]) != 3
                or not value["currency"].isascii() or not value["currency"].isalpha()
                or not value["currency"].isupper()):
            raise ValueError("reliable amount, currency and tariff/quote basis required")
        return dict(value, amount=str(amount(value["amount"])))

    def supervised_basis(self, model, payload):
        bound = getattr(model.provider, "input_token_bound", None)
        value = bound(payload, PROJECT_EXECUTION_SCHEMA, max_output_tokens=model.max_output_tokens) if callable(bound) else None
        if type(value) is not int or value <= 0 or value > model.max_input_tokens:
            raise ValueError("full request input token upper bound unavailable or exceeds limit")
        return {"amount": None, "currency": None, "basis": "UNKNOWN; Owner accepts unknown cost for one supervised call",
                "assistant_sha256": getattr(getattr(model.provider, "assistant_snapshot", None), "sha256", None)}

    def settings(self, limits, basis, model=None):
        if isinstance(limits, dict) and limits.get("mode") == "supervised_once":
            if (set(limits) != {"mode", "accept_unknown_cost", "max_calls", "auto_retries", "max_input_tokens", "max_output_tokens"}
                    or limits["accept_unknown_cost"] is not True
                    or type(limits["max_calls"]) is not int or limits["max_calls"] != 1
                    or type(limits["auto_retries"]) is not int or limits["auto_retries"] != 0
                    or type(limits["max_input_tokens"]) is not int or limits["max_input_tokens"] != model.max_input_tokens
                    or type(limits["max_output_tokens"]) is not int or limits["max_output_tokens"] != model.max_output_tokens):
                raise ValueError("explicit UNKNOWN cost acceptance, one call, zero retries and exact token caps required")
            return limits

        if (not isinstance(limits, dict) or set(limits) != {"max_calls", "auto_retries", "max_cost", "cost_per_call", "currency"}
                or type(limits["max_calls"]) is not int or limits["max_calls"] != 1
                or type(limits["auto_retries"]) is not int or limits["auto_retries"] != 0):
            raise ValueError("one call and zero automatic retries required")
        total, ceiling = amount(limits["max_cost"]), amount(limits["cost_per_call"])
        if limits["currency"] != basis["currency"] or not total > 0 or not amount(basis["amount"]) <= ceiling <= total:
            raise ValueError("explicit currency and sufficient independent cost ceiling required")
        return dict(limits, max_cost=str(total), cost_per_call=str(ceiling))

    def _unresolved(self, binding):
        rows = self.db.execute("SELECT m.status,m.actual_cost,m.ceiling FROM project_task_model_runs r "
            "JOIN project_task_model_budgets b ON b.budget_id=r.budget_id "
            "JOIN goal_model_meter m ON m.run_id=r.run_id "
            "WHERE b.user_ref=? AND b.project_id=? AND b.task_id=?",
            (binding["user_ref"], binding["project_id"], binding["task_id"]))
        return any(row["status"] != "known" or (row["ceiling"] != "UNKNOWN" and amount(row["actual_cost"]) > amount(row["ceiling"])) for row in rows)

    def preview(self, binding, model, payload, limits, now):
        basis = self.supervised_basis(model, payload) if isinstance(limits, dict) and limits.get("mode") == "supervised_once" else self.cost_basis(model, payload)
        settings = self.settings(limits, basis, model)
        with transaction(self.db):
            if self._unresolved(binding):
                raise ValueError("unresolved project call or cost breach; manual review required")
            self.db.execute("UPDATE project_task_model_budgets SET status='revoked' WHERE user_ref=? AND project_id=? "
                            "AND task_id=? AND status IN ('pending','active')",
                            (binding["user_ref"], binding["project_id"], binding["task_id"]))
            bid = uuid4().hex
            row = dict(binding, budget_id=bid, settings_json=_json(settings), cost_basis_json=_json(basis),
                       status="pending", created_at=now.isoformat(), expires_at=(now+timedelta(minutes=10)).isoformat())
            self.db.execute("INSERT INTO project_task_model_budgets ("+",".join(row)+") VALUES ("+
                            ",".join("?" for _ in row)+")", tuple(row.values()))
        return self.detail(binding["user_ref"], binding["project_id"], bid)

    def pending(self, user, project, bid, now):
        self.service._scope(user, project)
        row = self.db.execute("SELECT * FROM project_task_model_budgets WHERE budget_id=? AND user_ref=? AND project_id=?",
                              (bid,user,project)).fetchone()
        if not row or row["status"] != "pending" or row["expires_at"] <= now.isoformat():
            raise ValueError("budget preview expired or unavailable")
        task, goal, _ = self.service._task(user, project, row["task_id"])
        if (row["goal_id"] != goal.goal_id or row["goal_revision"] != goal.revision
                or row["state_revision"] != control_revision(self.db, user)
                or row["plan_version"] != self.service._plan(user, project, task, goal)
                or row["root_version"] != self.service.files._root(user, project)[1]
                or not self.service.store.model_access_active(user, project, row["model_identity"])):
            raise ValueError("budget binding changed; re-preview required")
        return row

    def confirm(self, user, session, project, bid, now):
        with transaction(self.db):
            row = self.pending(user, project, bid, now)
            approval = self.db.execute("SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
                "AND project_id=? AND command=? AND status='consumed'", (session,user,project,"确认项目任务预算 "+bid)).fetchone()
            if (row["session_id"] != session or not approval or approval["expires_at"] <= now.isoformat()
                    or approval["state_revision"] != control_revision(self.db, user)):
                raise ValueError("current session budget preview and explicit confirmation required")
            self.db.execute("UPDATE project_task_model_budgets SET status='active',confirmed_at=? WHERE budget_id=?",
                            (now.isoformat(),bid))
        return self.detail(user, project, bid)

    def revoke(self, user, session, project, bid):
        self.service._scope(user, project)
        with transaction(self.db):
            self.db.execute("UPDATE project_task_model_budgets SET status='revoked' WHERE budget_id=? AND user_ref=? "
                            "AND project_id=? AND session_id=? AND status IN ('pending','active')", (bid,user,project,session))

    def admission(self, binding, model, payload):
        if self.db.in_transaction:
            raise ValueError("project model reservation requires a durable top-level transaction")
        return dict(binding, run_id=uuid4().hex, model=model, payload=payload)

    def reserve_model(self, run, token, now, provider_id, model_id):
        if self.db.in_transaction:
            raise LLMClientError("durable model reservation required")
        with transaction(self.db):
            # Recheck authorization and all mutable bindings while holding SQLite's writer lock.
            task, goal, _ = self.service._task(run["user_ref"], run["project_id"], run["task_id"])
            if (goal.revision != run["goal_revision"] or control_revision(self.db,run["user_ref"]) != run["state_revision"]
                    or self.service._plan(run["user_ref"],run["project_id"],task,goal) != run["plan_version"]
                    or self.service.files._root(run["user_ref"],run["project_id"])[1] != run["root_version"]
                    or not self.service.store.model_access_active(run["user_ref"],run["project_id"],run["model_identity"])
                    or provider_id != run["provider_id"] or model_id != run["model_id"]):
                raise LLMClientError("project budget scope changed")
            row = self.db.execute("SELECT * FROM project_task_model_budgets WHERE user_ref=? AND project_id=? "
                "AND task_id=? AND session_id=? AND input_hash=? AND status='active' AND expires_at>?",
                (run["user_ref"],run["project_id"],run["task_id"],run["session_id"],run["input_hash"],now.isoformat())).fetchone()
            if not row or self._unresolved(run):
                raise LLMClientError("active project budget required or call UNKNOWN")
            if self.db.execute("SELECT 1 FROM project_task_model_runs WHERE user_ref=? AND project_id=? AND task_id=? AND input_hash=?",
                (run["user_ref"],run["project_id"],run["task_id"],run["input_hash"])).fetchone():
                raise LLMClientError("project request already reserved; no replay")
            limits = json.loads(row["settings_json"])
            basis = self.supervised_basis(run["model"], run["payload"]) if limits.get("mode") == "supervised_once" else self.cost_basis(run["model"], run["payload"])
            if _json(basis) != row["cost_basis_json"]:
                raise LLMClientError("cost basis changed; re-preview required")
            settings = self.settings(limits, basis, run["model"])
            event, call, stamp = uuid4().hex, uuid4().hex, now.isoformat()
            self.db.execute("INSERT INTO event_inbox (event_id,event_type,source,subject_ref,deduplication_key,occurred_at,received_at,data_classification,processing_status) "
                "VALUES (?,'project-task-generation','project-task-budget',?,?,?,?,'private','dispatched')",
                (event,run["task_id"],row["budget_id"],stamp,stamp))
            self.db.execute("INSERT INTO workflow_runs (run_id,workflow_id,workflow_version,trigger_event_id,status,attempt_count,created_at,started_at,updated_at) "
                "VALUES (?,'project-task-generation','1',?,'running',1,?,?,?)", (run["run_id"],event,stamp,stamp,stamp))
            self.db.execute("INSERT INTO project_task_model_runs (run_id,budget_id,user_ref,project_id,task_id,input_hash) VALUES (?,?,?,?,?,?)",
                (run["run_id"],row["budget_id"],run["user_ref"],run["project_id"],run["task_id"],run["input_hash"]))
            self.db.execute("INSERT INTO goal_model_meter (call_id,run_id,goal_id,provider_id,model_id,started_at,local_day,status,ceiling,currency) "
                "VALUES (?,?,?,?,?,?,?,'reserved',?,?)", (call,run["run_id"],run["goal_id"],provider_id,model_id,stamp,
                 now.date().isoformat(),settings.get("cost_per_call", "UNKNOWN"),settings.get("currency", "UNKNOWN")))
            self.db.execute("UPDATE project_task_model_budgets SET status='consumed' WHERE budget_id=?", (row["budget_id"],))
        return call

    def finish_model(self, call_id, cost, currency, now, *, usage=None, outcome="unknown"):
        exceeded = False
        with transaction(self.db):
            limits = json.loads(self.db.execute("SELECT b.settings_json FROM project_task_model_budgets b "
                "JOIN project_task_model_runs r ON r.budget_id=b.budget_id JOIN goal_model_meter m ON m.run_id=r.run_id "
                "WHERE m.call_id=?", (call_id,)).fetchone()[0])
            if limits.get("mode") == "supervised_once":
                exceeded = any(isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] > limits[limit]
                    for key, limit in (("prompt_tokens", "max_input_tokens"), ("input_tokens", "max_input_tokens"),
                                       ("completion_tokens", "max_output_tokens"), ("output_tokens", "max_output_tokens")))
                if exceeded:
                    outcome = "invalid_output"
                if isinstance(currency, str) and len(currency) == 3 and currency.isascii() and currency.isalpha() and currency.isupper():
                    self.db.execute("UPDATE goal_model_meter SET currency=? WHERE call_id=? AND status='reserved'", (currency, call_id))
            GoalExecutionControl(self.db).finish_model(call_id,cost,currency,now,usage=usage,outcome=outcome)
            row = self.db.execute("SELECT * FROM goal_model_meter WHERE call_id=?", (call_id,)).fetchone()
            self.db.execute("UPDATE workflow_runs SET status=?,failure_code=?,finished_at=?,updated_at=? WHERE run_id=?",
                ("succeeded" if outcome == "completed" else "failed", None if outcome == "completed" else outcome,
                 now.isoformat(),now.isoformat(),row["run_id"]))
        if exceeded:
            raise LLMClientError("provider reported usage exceeds confirmed token limit; no replay")

    def finish_proposal(self, run, execution_id, now):
        with transaction(self.db):
            if execution_id:
                self.db.execute("UPDATE project_task_model_runs SET execution_id=? WHERE run_id=?", (execution_id,run["run_id"]))
            else:
                self.db.execute("UPDATE goal_model_meter SET outcome='invalid_output' WHERE run_id=? AND outcome='completed'", (run["run_id"],))
                self.db.execute("UPDATE workflow_runs SET status='failed',failure_code='invalid_manifest',updated_at=? WHERE run_id=? AND status='succeeded'",
                                (now.isoformat(),run["run_id"]))

    def detail(self, user, project, bid):
        self.service._scope(user, project)
        row = self.db.execute("SELECT * FROM project_task_model_budgets WHERE budget_id=? AND user_ref=? AND project_id=?", (bid,user,project)).fetchone()
        if not row:
            raise ValueError("project budget unavailable")
        data = dict(row)
        data["limits"] = json.loads(data.pop("settings_json"))
        data["cost_basis"] = json.loads(data.pop("cost_basis_json"))
        run = self.db.execute("SELECT * FROM project_task_model_runs WHERE budget_id=?", (bid,)).fetchone()
        data["run_id"] = run["run_id"] if run else None
        data["execution_id"] = run["execution_id"] if run else None
        calls = [dict(x) for x in self.db.execute("SELECT * FROM goal_model_meter WHERE run_id=?", (data["run_id"],))]
        data.update(calls=calls, model_calls=len(calls),
            known_cost=str(sum((amount(x["actual_cost"]) for x in calls if x["status"] == "known"), amount("0"))),
            cost_complete=bool(calls) and all(x["status"] == "known" for x in calls),
            unresolved_costs=sum(x["status"] != "known" for x in calls),
            cost_bound_breached=any(x["status"] == "known" and x["ceiling"] != "UNKNOWN" and amount(x["actual_cost"]) > amount(x["ceiling"]) for x in calls))
        data["actual_cost"] = data["known_cost"] if data["cost_complete"] else "UNKNOWN"
        data["notice"] = "仅授权本会话生成一次方案；不是文件执行授权。reserved/unknown 不可重放，费用待人工核对。"
        if data["limits"].get("mode") == "supervised_once":
            data["notice"] += (f"人工监督：费用及货币上限 UNKNOWN；确认即单独接受本次未知费用风险。最多 1 次调用，自动重试 0；"
                f"输入上限 {data['limits']['max_input_tokens']}（完整请求 UTF-8 字节保守上界），输出上限 {data['limits']['max_output_tokens']} Token。"
                "Token 限制不等于货币费用上限；需另行确认文件执行。")
        return data
