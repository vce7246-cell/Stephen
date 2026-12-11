"""Single confirmed project proposal; synthetic providers only."""
import json
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

from runtime.goals.execution import ProviderReply
from runtime.harness.llm_client import LLMClientError, OpenAICompatibleProvider, PROJECT_EXECUTION_SCHEMA
from tests.runtime import test_project_execution_budget as budget_tests


class SupervisedProjectPilotTests(unittest.TestCase):
    def setUp(self):
        self.base = budget_tests.ProjectBudgetContractTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.db, self.f = self.base.db, self.base.f
        self.provider = self.base.provider
        del self.provider.cost_bound
        self.provider.input_token_bound = lambda *a, **k: 3000
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), usage={"prompt_tokens": 100, "completion_tokens": 200})
        self.base.limits = dict(mode="supervised_once", accept_unknown_cost=True,
            max_calls=1, auto_retries=0, max_input_tokens=20000, max_output_tokens=4000)

    def detail(self, draft):
        return self.f.service().budget_detail(self.f.user, self.f.pid, draft["budget_id"])

    def test_confirmed_unknown_cost_records_run_call_usage(self):
        draft = self.base.authorize()
        output = self.base.prepare()
        detail = self.detail(draft)
        self.assertEqual("ready", output["status"])
        self.assertEqual(1, detail["model_calls"])
        call = detail["calls"][0]
        self.assertEqual(("unknown", None, "UNKNOWN", "UNKNOWN"),
            (call["status"], call["actual_cost"], call["currency"], call["ceiling"]))
        self.assertEqual(self.f.goal, call["goal_id"])
        self.assertEqual(100, json.loads(call["usage_json"])["prompt_tokens"])
        self.assertEqual(detail["run_id"], call["run_id"])
        self.assertFalse(detail["cost_complete"])
        self.assertEqual("UNKNOWN", detail["actual_cost"])
        self.assertEqual(1, self.provider.calls)
        self.assertFalse((self.f.root / "result.py").exists())

    def test_preview_discloses_unknown_risk_and_not_money_cap(self):
        draft = self.base.preview()
        self.assertEqual("pending", draft["status"])
        self.assertIn("UNKNOWN", draft["notice"])
        self.assertIn("不等于货币费用上限", draft["notice"])
        self.assertIn("20000", draft["notice"])
        self.assertIn("4000", draft["notice"])
        self.assertEqual(0, self.provider.calls)

    def test_no_confirmation_no_provider(self):
        self.base.test_confirmation_required()

    def test_unknown_fee_risk_must_be_explicit(self):
        for value in (False, None, "yes", 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.base.preview(accept_unknown_cost=value)
        self.assertEqual(0, self.provider.calls)

    def test_one_call_zero_retry_and_exact_caps_required(self):
        for change in ({"max_calls": 2}, {"auto_retries": 1}, {"max_input_tokens": 20001},
                       {"max_output_tokens": 4001}, {"max_cost": "0"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.base.preview(**change)
        self.assertEqual(0, self.provider.calls)

    def test_unknown_input_bound_denied(self):
        del self.provider.input_token_bound
        with self.assertRaises(ValueError):
            self.base.preview()
        self.assertEqual(0, self.provider.calls)

    def test_input_limit_blocks_before_reservation(self):
        self.provider.input_token_bound = lambda *a, **k: 20001
        with self.assertRaises(ValueError):
            self.base.preview()
        self.assertEqual(0, self.provider.calls)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_model_meter").fetchone()[0])

    def test_input_rechecked_before_provider(self):
        self.base.authorize()
        self.provider.input_token_bound = lambda *a, **k: 20001
        with self.assertRaises((ValueError, LLMClientError)):
            self.base.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_changed_token_limits_need_new_confirmation(self):
        self.base.authorize()
        with self.assertRaises((ValueError, LLMClientError)):
            self.base.prepare(model=replace(self.base.client, max_output_tokens=4001))
        self.assertEqual(0, self.provider.calls)

    def test_cross_session_denied(self):
        self.base.test_cross_session_request_denied()

    def test_changed_plan_denied(self):
        self.base.test_plan_version_change_denied()

    def test_model_change_denied(self):
        self.base.test_model_change_denied()

    def test_expired_budget_denied(self):
        self.base.test_expired_budget_denied()

    def test_duplicate_success_denied(self):
        self.base.test_single_call_no_replay_after_success()

    def test_reservation_committed_before_provider(self):
        self.base.test_reservation_is_committed_before_provider()

    def test_failure_unknown_no_retry(self):
        self.base.test_failure_unknown_no_retry_or_new_budget_bypass()

    def test_timeout_unknown_no_replay(self):
        draft = self.base.authorize()
        self.provider.release = threading.Event()
        with self.assertRaises(LLMClientError):
            self.base.prepare()
        self.provider.release.set()
        self.provider.finished.wait(1)
        self.assertEqual("timeout", self.detail(draft)["calls"][0]["outcome"])
        with self.assertRaises((ValueError, LLMClientError)):
            self.base.prepare()
        self.assertEqual(1, self.provider.calls)

    def test_usage_over_output_limit_rejected_and_recorded(self):
        draft = self.base.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), usage={"completion_tokens": 4001})
        with self.assertRaises(LLMClientError):
            self.base.prepare()
        call = self.detail(draft)["calls"][0]
        self.assertEqual("invalid_output", call["outcome"])
        self.assertEqual(4001, json.loads(call["usage_json"])["completion_tokens"])
        self.assertEqual(1, self.provider.calls)

    def test_usage_over_input_limit_rejected_and_recorded(self):
        draft = self.base.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), usage={"prompt_tokens": 20001})
        with self.assertRaises(LLMClientError):
            self.base.prepare()
        self.assertEqual("invalid_output", self.detail(draft)["calls"][0]["outcome"])

    def test_reliable_receipt_retained_without_invented_ceiling(self):
        draft = self.base.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), cost="0.02", currency="USD", usage={"total_tokens": 20})
        self.base.prepare()
        detail = self.detail(draft)
        self.assertEqual(("known", "0.02", "USD", "UNKNOWN"), tuple(detail["calls"][0][k] for k in ("status", "actual_cost", "currency", "ceiling")))
        self.assertFalse(detail["cost_bound_breached"])
        self.assertEqual("0.02", detail["actual_cost"])

    def test_unresolved_call_requires_manual_review(self):
        self.base.authorize()
        self.base.prepare()
        with self.assertRaises(ValueError):
            self.base.preview()
        self.assertEqual(1, self.provider.calls)

    def test_concurrent_requests_only_one_call(self):
        self.base.test_atomic_concurrent_requests_only_one_provider_call()


    def test_process_abort_keeps_unknown_reservation(self):
        self.base.test_process_abort_keeps_durable_unresolved_reservation()

    def test_other_user_project_and_task_cannot_borrow(self):
        self.base.test_cross_user_and_project_denied()

    def test_other_task_cannot_borrow(self):
        self.base.test_other_task_cannot_borrow_budget()

    def test_review_scope_cannot_pay(self):
        self.base.test_unrelated_review_scope_cannot_pay()

    def test_gateway_risk_preview_and_confirmation(self):
        self.base.test_gateway_budget_preview_confirm_and_query()

    def test_cli_confirmation_and_no_repeat(self):
        self.base.test_cli_budget_confirm_generation_and_duplicate_request()

    def test_phone_generation_does_not_execute_files(self):
        self.base.test_phone_real_service_generation_meters_without_file_execution()

    def test_paused_goal_cannot_generate(self):
        self.base.test_goal_paused_before_reservation_blocks_and_budget_stays_queryable()

    def test_unknown_currency_never_turns_cost_into_zero(self):
        draft = self.base.authorize()
        self.provider.reply = ProviderReply(json.dumps(self.f.spec()), cost="0.02", usage={"total_tokens": 20})
        self.base.prepare()
        detail = self.detail(draft)
        self.assertEqual("UNKNOWN", detail["actual_cost"])
        self.assertIsNone(detail["calls"][0]["actual_cost"])

    def test_changed_assistant_snapshot_needs_new_approval(self):
        from types import SimpleNamespace
        self.provider.assistant_snapshot = SimpleNamespace(sha256="first")
        self.base.authorize()
        self.provider.assistant_snapshot = SimpleNamespace(sha256="changed")
        with self.assertRaises((ValueError, LLMClientError)):
            self.base.prepare()
        self.assertEqual(0, self.provider.calls)

    def test_model_revocation_blocks_generation(self):
        self.base.test_pause_or_model_revocation_before_call_denied()


class SupervisedProviderBoundsTests(unittest.TestCase):
    def test_full_wire_input_bound_includes_system_schema_and_snapshot(self):
        from runtime.harness.assistant_instructions import load_snapshot
        import os
        provider = OpenAICompatibleProvider("http://127.0.0.1:9/v1/chat/completions", "synthetic", "synthetic",
            assistant_snapshot=load_snapshot(os.environ["STEPHEN_ASSISTANT_ROOT"]))
        captured = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"choices":[{"message":{"content":"{}"}}]}'
        def opened(req, **kwargs):
            captured.append(json.loads(req.data))
            return Response()
        with patch("runtime.harness.llm_client.request.build_opener") as opener:
            opener.return_value.open = opened
            bound = provider.input_token_bound({"text": "中文"}, PROJECT_EXECUTION_SCHEMA, max_output_tokens=4000)
            self.assertEqual([], captured)
            provider.complete({"text": "中文"}, PROJECT_EXECUTION_SCHEMA, timeout=1, max_output_tokens=4000)
        body = captured[0]
        self.assertEqual(len(json.dumps(body).encode("utf-8")), bound)
        self.assertIn("system", body["messages"][0]["role"])
        self.assertEqual(4000, body["max_completion_tokens"])
        self.assertGreater(bound, len(json.dumps({"text": "中文"}).encode()))
