"""Project preparation budget contract; all providers and projects are synthetic."""
import json
import threading
import unittest

from runtime.goals.execution import GoalExecutionControl, ProviderReply, execution_scope
from runtime.harness.llm_client import LLMClient, LLMClientError
from runtime.scope.responder import project_model_identity
from tests.runtime import test_project_execution as project_fixture
from tests.runtime import test_goal_execution_control as review_fixture


class SyntheticProvider:
    endpoint = model = api_key = ""

    def __init__(self, reply, error=None, release=None):
        self.reply, self.error, self.release = reply, error, release
        self.calls = 0
        self.finished = threading.Event()

    def complete(self, *args, **kwargs):
        self.calls += 1
        if self.release is not None:
            self.release.wait(2)
        self.finished.set()
        if self.error is not None:
            raise self.error
        return self.reply


class ProjectExecutionBudgetTests(unittest.TestCase):
    """Admitted calls must be metered; pre-provider denial is safe, not a positive integration proof."""
    def setUp(self):
        self.f = project_fixture.ProjectExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db = self.f.db

    def client(self, *, cost="0.02", currency="USD", error=None, release=None):
        provider = SyntheticProvider(ProviderReply(json.dumps(self.f.spec()), cost=cost,
            currency=currency, usage={"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20}),
            error=error, release=release)
        client = LLMClient(provider, timeout=.05 if release else 1,
            max_input_tokens=20000, max_output_tokens=4000,
            provider_id="synthetic-project-budget", model_id="synthetic-model")
        identity = project_model_identity(client)
        code = self.f.store.preview_model_access(self.f.user, self.f.pid, identity)
        self.assertTrue(self.f.store.confirm_model_access(self.f.user, self.f.pid, identity, code))
        return client, provider

    def prepare(self, client):
        return self.f.service().prepare(self.f.user, self.f.session, self.f.pid, self.f.task,
            {"files": ["README.md"], "instruction": "Prepare the synthetic single Task only"}, client)

    def invoke(self, client, provider):
        try:
            return "ready", self.prepare(client)
        except (ValueError, LLMClientError) as exc:
            if provider.calls == 0:
                self.assertEqual(0, self.db.execute("SELECT count(*) FROM project_task_executions").fetchone()[0])
                return "blocked", exc
            return "failed", exc

    def meter(self):
        rows = self.db.execute("SELECT * FROM goal_model_meter WHERE goal_id=?", (self.f.goal,)).fetchall()
        self.assertEqual(1, len(rows), "project model call has no Goal/Run/Call meter")
        return rows[0]

    def test_missing_project_budget_blocks_before_provider(self):
        client, provider = self.client()
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare(client)
        self.assertEqual(0, provider.calls)

    def test_project_receipt_links_goal_run_call_and_usage(self):
        client, provider = self.client()
        state, _ = self.invoke(client, provider)
        if state == "blocked":
            return
        self.assertEqual("ready", state)
        row = self.meter()
        self.assertEqual(self.f.goal, row["goal_id"])
        self.assertTrue(row["call_id"])
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (row["run_id"],)).fetchone())
        self.assertEqual(20, json.loads(row["usage_json"])["total_tokens"])
        self.assertEqual(("known", "0.02", "USD"), (row["status"], row["actual_cost"], row["currency"]))
        self.assertEqual(1, provider.calls)

    def test_missing_amount_stays_unknown(self):
        client, provider = self.client(cost=None)
        state, _ = self.invoke(client, provider)
        if state == "blocked":
            return
        self.assertEqual("ready", state)
        row = self.meter()
        self.assertEqual("unknown", row["status"])
        self.assertIsNone(row["actual_cost"])
        self.assertEqual(20, json.loads(row["usage_json"])["total_tokens"])

    def test_missing_currency_stays_unknown(self):
        client, provider = self.client(currency=None)
        state, _ = self.invoke(client, provider)
        if state == "blocked":
            return
        self.assertEqual("ready", state)
        row = self.meter()
        self.assertEqual("unknown", row["status"])
        self.assertIsNone(row["actual_cost"])

    def test_failure_retains_unknown_without_automatic_retry(self):
        client, provider = self.client(error=RuntimeError("synthetic provider failure"))
        state, _ = self.invoke(client, provider)
        if state == "blocked":
            return
        self.assertEqual("failed", state)
        self.assertEqual(1, provider.calls)
        row = self.meter()
        self.assertEqual(("unknown", "failed"), (row["status"], row["outcome"]))
        self.assertIsNone(row["actual_cost"])

    def test_timeout_retains_unknown_without_late_reconciliation(self):
        release = threading.Event()
        client, provider = self.client(release=release)
        try:
            state, _ = self.invoke(client, provider)
        finally:
            release.set()
            if provider.calls:
                self.assertTrue(provider.finished.wait(2))
        if state == "blocked":
            return
        self.assertEqual("failed", state)
        self.assertEqual(1, provider.calls)
        row = self.meter()
        self.assertEqual(("unknown", "timeout"), (row["status"], row["outcome"]))
        self.assertIsNone(row["actual_cost"])

    def test_failed_preparation_is_not_replayed(self):
        client, provider = self.client(error=RuntimeError("synthetic uncertain result"))
        states = [self.invoke(client, provider)[0] for _ in range(2)]
        if states[0] == "blocked":
            self.assertEqual(0, provider.calls)
            return
        self.assertEqual("failed", states[0])
        self.assertEqual(1, provider.calls, "second prepare must not replay an unresolved provider call")

    def test_unrelated_review_context_cannot_pay_for_project_call(self):
        fixture = review_fixture.GoalExecutionControlTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        control, _ = fixture.configure()
        _, run, at = fixture.start()
        token = control.acquire(run, at)
        client, provider = self.client()
        with execution_scope(control, run, token, lambda: at):
            with self.assertRaises((ValueError, LLMClientError)):
                self.prepare(client)
        self.assertEqual(0, provider.calls)
        self.assertEqual([], control.model_rows(run["run_id"]))

    def test_explicit_manifest_still_needs_no_model(self):
        draft = self.f.prepare()
        self.assertEqual("ready", draft["status"])
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_model_meter").fetchone()[0])
        self.assertFalse((self.f.root / "result.py").exists())

    def test_existing_control_has_no_project_budget_contract(self):
        control = GoalExecutionControl(self.db)
        self.assertIsNone(control.goal({"workflow_id": "project-task-execution"}))
        self.assertIsNone(control.usage(self.f.user, self.f.goal, fixture_now()))
        self.assertIsNone(control.policy(self.f.goal))
        from runtime.goals.reviews import GoalReviewStore
        from runtime.goals.store import GoalStore
        reviews = GoalReviewStore(self.db, GoalStore(self.db, self.f.pid))
        self.assertIsNone(reviews.create_schedule_request(self.f.user, self.f.goal[:8], "daily", None, "09:00", "UTC"))
        self.assertIsNone(reviews.preview_authorization(self.f.user, self.f.goal[:8], execution_policy=review_fixture.POLICY))
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_review_policies").fetchone()[0])


def fixture_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


class ExistingReviewBudgetTests(unittest.TestCase):
    """Reference contract only: these do not prove project budgeting support."""
    def setUp(self):
        self.f = review_fixture.GoalExecutionControlTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def scoped(self, limit):
        control, _ = self.f.configure(model_calls_per_day=limit)
        _, run, at = self.f.start()
        token = control.acquire(run, at)
        return control, run, token, at

    def client(self):
        provider = SyntheticProvider(ProviderReply("{}", cost="0.02", currency="USD", usage={"total_tokens": 20}))
        return LLMClient(provider, provider_id="synthetic", model_id="synthetic"), provider

    def test_review_zero_budget_blocks_before_provider(self):
        control, run, token, at = self.scoped(0)
        client, provider = self.client()
        with execution_scope(control, run, token, lambda: at):
            with self.assertRaisesRegex(LLMClientError, "MODEL_CALL_LIMIT"):
                client.complete_project_execution({})
        self.assertEqual(0, provider.calls)

    def test_review_single_call_limit_cannot_be_retried(self):
        control, run, token, at = self.scoped(1)
        client, provider = self.client()
        with execution_scope(control, run, token, lambda: at):
            client.complete_project_execution({})
            with self.assertRaisesRegex(LLMClientError, "MODEL_CALL_LIMIT"):
                client.complete_project_execution({})
        self.assertEqual(1, provider.calls)
        self.assertEqual(1, len(control.model_rows(run["run_id"])))

    def test_review_receipt_keeps_existing_goal_run_call_usage(self):
        control, run, token, at = self.scoped(1)
        client, provider = self.client()
        with execution_scope(control, run, token, lambda: at):
            client.complete_project_execution({})
        row = control.model_rows(run["run_id"])[0]
        self.assertEqual(self.f.f.fixture.goal.goal_id, row["goal_id"])
        self.assertEqual(run["run_id"], row["run_id"])
        self.assertEqual(("known", "0.02", 20), (row["status"], row["actual_cost"], json.loads(row["usage_json"])["total_tokens"]))
        self.assertEqual(1, provider.calls)


class ProjectBudgetContractTests(unittest.TestCase):
    """Positive project admission is required; denial alone cannot satisfy these tests."""
    def setUp(self):
        self.f = project_fixture.ProjectExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db = self.f.db
        self.request = {"files": ["README.md"], "instruction": "Prepare this Task only"}
        self.limits = {"max_calls": 1, "auto_retries": 0, "max_cost": "0.10",
                       "cost_per_call": "0.05", "currency": "USD"}
        self.provider = SyntheticProvider(ProviderReply(json.dumps(self.f.spec()), cost="0.02",
            currency="USD", usage={"total_tokens": 20}))
        self.provider.cost_bound = lambda *a, **k: {"amount": "0.03", "currency": "USD",
                                                   "basis": "synthetic bounded tariff v1"}
        self.client = LLMClient(self.provider, timeout=.1, max_input_tokens=20000,
            max_output_tokens=4000, provider_id="synthetic", model_id="synthetic")
        identity = project_model_identity(self.client)
        code = self.f.store.preview_model_access(self.f.user, self.f.pid, identity)
        self.f.store.confirm_model_access(self.f.user, self.f.pid, identity, code)

    def preview(self, **changes):
        return self.f.service().preview_budget(self.f.user, self.f.session, self.f.pid,
            self.f.task, self.request, self.client, dict(self.limits, **changes))

    def confirm(self, draft):
        from runtime.conversation.control_approval import ControlApproval
        command = "确认项目任务预算 " + draft["budget_id"]
        approval = ControlApproval(self.db)
        code, _ = approval.preview(self.f.session, self.f.user, command, self.f.pid, canonical=True)
        claimed, error = approval.claim(self.f.session, self.f.user, code)
        self.assertIsNone(error)
        self.assertEqual(command, claimed)
        return self.f.service().confirm_budget(self.f.user, self.f.session, self.f.pid, draft["budget_id"])

    def prepare(self, **changes):
        return self.f.service().prepare(self.f.user, changes.get("session", self.f.session),
            changes.get("project", self.f.pid), self.f.task,
            changes.get("request", self.request), changes.get("model", self.client))

    def authorize(self):
        draft = self.preview()
        self.confirm(draft)
        return draft

    def test_missing_budget_blocks_provider(self):
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_positive_confirmation_run_call_usage_cost(self):
        draft = self.authorize()
        output = self.prepare()
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertEqual("ready", output["status"])
        self.assertEqual(1, detail["model_calls"])
        self.assertEqual("0.02", detail["known_cost"])
        self.assertTrue(detail["cost_complete"])
        call = detail["calls"][0]
        self.assertEqual(self.f.goal, call["goal_id"])
        self.assertEqual(20, json.loads(call["usage_json"])["total_tokens"])
        run = self.db.execute("SELECT * FROM workflow_runs WHERE run_id=?", (call["run_id"],)).fetchone()
        self.assertEqual("project-task-generation", run["workflow_id"])
        self.assertIsNone(run["automation_grant_id"])
        self.assertEqual(output["execution_id"], detail["execution_id"])
        self.assertFalse((self.f.root / "result.py").exists())

    def test_reservation_is_committed_before_provider(self):
        self.authorize()
        from runtime.database.connection import connect
        path = self.db.execute("PRAGMA database_list").fetchone()[2]
        original = self.provider.complete
        def observe(*args, **kwargs):
            other = connect(path)
            try:
                row = other.execute("SELECT * FROM goal_model_meter WHERE goal_id=?", (self.f.goal,)).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual("reserved", row["status"])
                self.assertIsNotNone(other.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (row["run_id"],)).fetchone())
            finally:
                other.close()
            return original(*args, **kwargs)
        self.provider.complete = observe
        self.prepare()

    def test_single_call_no_replay_after_success(self):
        self.authorize()
        self.prepare()
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(1, self.provider.calls)

    def test_confirmation_required(self):
        draft = self.preview()
        with self.assertRaises(ValueError):
            self.f.service().confirm_budget(self.f.user, self.f.session, self.f.pid, draft["budget_id"])
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_cross_session_request_denied(self):
        self.authorize()
        self.f.phone("当前项目上下文", room="other-budget-room")
        session = self.db.execute("SELECT session_id FROM harness_sessions ORDER BY rowid DESC").fetchone()[0]
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare(session=session)
        self.assertEqual(0, self.provider.calls)

    def test_changed_request_denied(self):
        self.authorize()
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare(request=dict(self.request, instruction="changed"))
        self.assertEqual(0, self.provider.calls)

    def test_expired_budget_denied(self):
        self.authorize()
        self.db.execute("UPDATE project_task_model_budgets SET expires_at='2000-01-01T00:00:00+00:00'")
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_plan_version_change_denied(self):
        self.authorize()
        self.db.execute("UPDATE project_development_plans SET request_json=request_json||' ' WHERE plan_id=?", (self.f.plan_id,))
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_model_change_denied(self):
        self.authorize()
        from dataclasses import replace
        model = replace(self.client, model_id="other")
        identity = project_model_identity(model)
        code = self.f.store.preview_model_access(self.f.user, self.f.pid, identity)
        self.f.store.confirm_model_access(self.f.user, self.f.pid, identity, code)
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare(model=model)
        self.assertEqual(0, self.provider.calls)

    def test_missing_reliable_cost_basis_denied(self):
        del self.provider.cost_bound
        with self.assertRaises((ValueError, LLMClientError)):
            self.preview()
        self.assertEqual(0, self.provider.calls)

    def test_invalid_currency_and_call_limits_denied(self):
        for change in ({"currency": "UNKNOWN"}, {"max_calls": 0}, {"auto_retries": 1},
                       {"max_cost": "0.01"}, {"cost_per_call": "0.01"}):
            with self.subTest(change=change), self.assertRaises((ValueError, LLMClientError)):
                self.preview(**change)
        self.assertEqual(0, self.provider.calls)

    def test_failure_unknown_no_retry_or_new_budget_bypass(self):
        draft = self.authorize()
        self.provider.error = RuntimeError("synthetic failure")
        with self.assertRaises(LLMClientError):
            self.prepare()
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertEqual("unknown", detail["calls"][0]["status"])
        self.assertEqual("failed", detail["calls"][0]["outcome"])
        self.assertFalse(detail["cost_complete"])
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        with self.assertRaises((ValueError, LLMClientError)):
            self.authorize()
        self.assertEqual(1, self.provider.calls)

    def test_timeout_late_reply_not_replayed(self):
        draft = self.authorize()
        self.provider.release = threading.Event()
        try:
            with self.assertRaises(LLMClientError):
                self.prepare()
        finally:
            self.provider.release.set()
            self.provider.finished.wait(2)
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertEqual(("unknown", "timeout"), (detail["calls"][0]["status"], detail["calls"][0]["outcome"]))
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(1, self.provider.calls)

    def test_missing_receipt_amount_or_currency_unknown(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), usage={"total_tokens": 20})
        self.prepare()
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertIsNone(detail["calls"][0]["actual_cost"])
        self.assertFalse(detail["cost_complete"])
        self.assertEqual("unknown", detail["calls"][0]["status"])

    def test_unrelated_review_scope_cannot_pay(self):
        self.authorize()
        with execution_scope(object(), {}, "other", fixture_now):
            with self.assertRaises((ValueError, LLMClientError)):
                self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_gateway_budget_preview_confirm_and_query(self):
        from runtime.conversation.control import control_gateway
        from runtime.conversation.adapter import LocalMockAdapter
        self.f.f.f.f.mobile = control_gateway(self.db, (LocalMockAdapter({"phone": self.f.user}, channel="wecom"),), response_model=self.client)
        command = "预览项目任务预算 " + self.f.task + "：" + json.dumps({"request": self.request, "limits": self.limits})
        result = self.f.phone(command)
        self.assertIn("budget_id", result.text)
        bid = self.db.execute("SELECT budget_id FROM project_task_model_budgets").fetchone()[0]
        self.f.phone("确认项目任务预算 " + bid)
        self.assertEqual("pending", self.f.service().budget_detail(self.f.user, self.f.pid, bid)["status"])
        self.f.phone("确认")
        self.assertEqual("active", self.f.service().budget_detail(self.f.user, self.f.pid, bid)["status"])
        self.assertIn(bid, self.f.phone("项目任务预算 " + bid).text)
        self.assertEqual(0, self.provider.calls)


    def test_cross_user_and_project_denied(self):
        self.authorize()
        with self.assertRaises((ValueError, LLMClientError)):
            self.f.service().prepare("other-user", self.f.session, self.f.pid, self.f.task, self.request, self.client)
        self.f.store.select(self.f.user, self.f.f.f.b.project_id)
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_other_task_cannot_borrow_budget(self):
        self.authorize()
        other = self.f.f.service().detail(self.f.user, self.f.pid, self.f.plan_id)["task_ids"]["T03"]
        with self.assertRaises((ValueError, LLMClientError)):
            self.f.service().prepare(self.f.user, self.f.session, self.f.pid, other, self.request, self.client)
        self.assertEqual(0, self.provider.calls)

    def test_pause_or_model_revocation_before_call_denied(self):
        self.authorize()
        self.f.store.disable_model_access(self.f.user, self.f.pid)
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_preview_cancel_and_stale_confirmation(self):
        draft = self.preview()
        self.f.service().revoke_budget(self.f.user, self.f.session, self.f.pid, draft["budget_id"])
        with self.assertRaises((ValueError, LLMClientError, TypeError)):
            self.confirm(draft)
        self.assertEqual(0, self.provider.calls)

    def test_changed_tariff_blocks_before_provider(self):
        self.authorize()
        self.provider.cost_bound = lambda *a, **k: {"amount": "0.04", "currency": "USD", "basis": "changed tariff"}
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_process_abort_keeps_durable_unresolved_reservation(self):
        from unittest.mock import patch
        draft = self.authorize()
        with patch("runtime.harness.llm_client.threading.Thread.start", side_effect=SystemExit("synthetic abort")):
            with self.assertRaises(SystemExit):
                self.prepare()
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertEqual("reserved", detail["calls"][0]["status"])
        self.assertFalse(detail["cost_complete"])
        with self.assertRaises((ValueError, LLMClientError)):
            self.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_atomic_concurrent_requests_only_one_provider_call(self):
        from runtime.database.connection import connect
        from runtime.scope.store import ScopeStore
        from runtime.scope.task_execution import ProjectTaskExecution
        self.authorize()
        path = self.db.execute("PRAGMA database_list").fetchone()[2]
        barrier = threading.Barrier(2)
        results = []
        def worker():
            db = connect(path)
            try:
                barrier.wait(3)
                ProjectTaskExecution(ScopeStore(db)).prepare(self.f.user, self.f.session, self.f.pid,
                    self.f.task, self.request, self.client)
                results.append("ready")
            except (ValueError, LLMClientError):
                results.append("blocked")
            finally:
                db.close()
        workers = [threading.Thread(target=worker) for _ in range(2)]
        for w in workers: w.start()
        for w in workers: w.join(5)
        self.assertEqual(["blocked", "ready"], sorted(results))
        self.assertEqual(1, self.provider.calls)
        self.assertEqual(1, self.db.execute("SELECT count(*) FROM goal_model_meter WHERE goal_id=?", (self.f.goal,)).fetchone()[0])

    def test_post_model_invalid_manifest_still_keeps_call(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply("{}", cost="0.02", currency="USD")
        with self.assertRaises(ValueError):
            self.prepare()
        detail = self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])
        self.assertEqual(1, detail["model_calls"])
        self.assertIsNone(detail["execution_id"])
        self.assertEqual("invalid_output", detail["calls"][0]["outcome"])
        self.assertEqual("invalid_manifest", self.db.execute("SELECT failure_code FROM workflow_runs WHERE run_id=?", (detail["run_id"],)).fetchone()[0])
        self.assertEqual(1, self.provider.calls)


    def test_missing_amount_with_known_currency_stays_unknown(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), currency="USD", usage={"total_tokens":20})
        self.prepare()
        row = self.f.service().budget_detail(self.f.user,self.f.pid,draft["budget_id"])["calls"][0]
        self.assertEqual("unknown",row["status"])
        self.assertIsNone(row["actual_cost"])

    def test_missing_currency_with_known_amount_stays_unknown(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), cost="0.02", usage={"total_tokens":20})
        self.prepare()
        row = self.f.service().budget_detail(self.f.user,self.f.pid,draft["budget_id"])["calls"][0]
        self.assertEqual("unknown",row["status"])
        self.assertIsNone(row["actual_cost"])

    def test_reported_cost_breach_is_visible_and_blocks_new_budget(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), cost="0.06",currency="USD")
        self.prepare()
        detail = self.f.service().budget_detail(self.f.user,self.f.pid,draft["budget_id"])
        self.assertTrue(detail["cost_bound_breached"])
        self.assertEqual("0.06",detail["known_cost"])
        with self.assertRaises(ValueError):
            self.preview()
        self.assertEqual(1,self.provider.calls)

    def test_currency_mismatch_receipt_remains_unknown(self):
        draft = self.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), cost="0.02",currency="EUR")
        self.prepare()
        row = self.f.service().budget_detail(self.f.user,self.f.pid,draft["budget_id"])["calls"][0]
        self.assertEqual("unknown",row["status"])
        self.assertIsNone(row["actual_cost"])

    def test_nested_transaction_never_calls_provider_before_commit(self):
        from runtime.database.repositories import transaction
        self.authorize()
        with transaction(self.db):
            with self.assertRaises(ValueError):
                self.prepare()
        self.assertEqual(0,self.provider.calls)
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_model_meter WHERE goal_id=?",(self.f.goal,)).fetchone()[0])

    def test_goal_paused_before_reservation_blocks_and_budget_stays_queryable(self):
        from runtime.goals.store import GoalStore
        draft = self.authorize()
        GoalStore(self.db,self.f.pid).pause(self.f.user,self.f.goal[:8])
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(0,self.provider.calls)
        self.assertEqual(0,self.f.service().budget_detail(self.f.user,self.f.pid,draft["budget_id"])["model_calls"])

    def test_phone_real_service_generation_meters_without_file_execution(self):
        from runtime.conversation.control import control_gateway
        from runtime.conversation.adapter import LocalMockAdapter
        self.f.f.f.f.mobile = control_gateway(self.db,(LocalMockAdapter({"phone":self.f.user},channel="wecom"),),response_model=self.client)
        self.authorize()
        result = self.f.phone("准备项目任务 "+self.f.task+"："+json.dumps(self.request))
        self.assertIn('"status": "ready"',result.text)
        self.assertEqual(1,self.provider.calls)
        self.assertFalse((self.f.root/"result.py").exists())

    def test_cli_budget_confirm_generation_and_duplicate_request(self):
        from runtime.cli.__main__ import execute, preview_control
        from uuid import uuid4
        def call(command, write=False):
            args = {}
            if write:
                _, scope, state, _ = preview_control(self.db,self.f.user,command)
                args=dict(expected_mode=scope,expected_state=state)
            return execute(self.db,self.f.user,self.f.f.f.f.sender,command,
                uuid4().hex if write else None,command if write else None,
                response_model=self.client,**args)[0]
        result=call("预览项目任务预算 "+self.f.task+"："+json.dumps({"request":self.request,"limits":self.limits}))
        self.assertIn("budget_id",result.text)
        bid=self.db.execute("SELECT budget_id FROM project_task_model_budgets").fetchone()[0]
        result=call("确认项目任务预算 "+bid,True)
        self.assertIn('"status": "active"',result.text)
        command="准备项目任务 "+self.f.task+"："+json.dumps(self.request)
        self.assertIn('"status": "ready"',call(command).text)
        self.assertIn(bid,call("项目任务预算 "+bid).text)
        call(command)
        self.assertEqual(1,self.provider.calls)
        self.assertFalse((self.f.root/"result.py").exists())


class ProjectBudgetMigrationTests(unittest.TestCase):
    def test_incremental_0058_preserves_0057_records_and_is_idempotent(self):
        from unittest.mock import patch
        from runtime.database import connection
        files = [path for path in connection._files() if path.name[:4] <= "0058"]
        self.assertEqual("0058_project_task_model_budgets", files[-1].stem)
        fixture = project_fixture.ProjectExecutionTests()
        with patch.object(connection, "_files", return_value=files[:-1]):
            fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        db = fixture.db
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'schema_migrations'")]
        before = {name: [tuple(r) for r in db.execute('SELECT * FROM "'+name+'"')] for name in tables}
        history = [tuple(r) for r in db.execute("SELECT * FROM schema_migrations ORDER BY version")]
        self.assertTrue(before["personal_goals"])
        self.assertTrue(before["personal_goal_tasks"])
        with patch.object(connection, "_files", return_value=files):
            connection.init_db(db)
        for name, records in before.items():
            self.assertEqual(records, [tuple(r) for r in db.execute('SELECT * FROM "'+name+'"')], name)
        self.assertEqual(history, [tuple(r) for r in db.execute("SELECT * FROM schema_migrations ORDER BY version")][:-1])
        for name in ("project_task_model_budgets", "project_task_model_runs"):
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0])
        migrated = [tuple(r) for r in db.execute("SELECT * FROM schema_migrations ORDER BY version")]
        with patch.object(connection, "_files", return_value=files):
            connection.init_db(db)
        self.assertEqual(migrated, [tuple(r) for r in db.execute("SELECT * FROM schema_migrations ORDER BY version")])
        self.assertEqual("ok", db.execute("PRAGMA quick_check").fetchone()[0])
        self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())
