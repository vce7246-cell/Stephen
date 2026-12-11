"""R3.2 local recap, confirmed budgets and provider receipt regressions."""

import json
import unittest
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from runtime.goals.execution import GoalExecutionControl, ProviderReply, execution_scope
from runtime.harness.llm_client import LLMClient, LLMClientError, OpenAICompatibleProvider
from runtime.cli.__main__ import execute, preview_control
from tests.runtime.test_goal_execution_control import GoalExecutionControlTests, POLICY
from tests.runtime.test_goal_dual_entry import GoalDualEntryTests


class ProactiveReviewBudgetTests(unittest.TestCase):
    def setUp(self):
        self.base = GoalExecutionControlTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.db = self.base.db
        self.f = self.base.f
        self.gid = self.f.fixture.short_id
        self.control = GoalExecutionControl(self.db)

    def configure(self, **changes):
        return self.base.configure(**changes)

    def recap(self):
        self.configure(periodic_recap=True, merge_seconds=0)

    def entry(self):
        e = GoalDualEntryTests(); e.setUp(); self.addCleanup(e.doCleanups)
        return e

    def change(self, e, **settings):
        return '设置目标预算 ' + e.gid + '：' + json.dumps(settings)

    def call(self, provider):
        self.configure()
        _, run, at = self.base.start()
        token = self.control.acquire(run, at)
        client = LLMClient(provider, provider_id='synthetic', model_id='mock-model')
        with execution_scope(self.control, run, token, lambda: at):
            try:
                value = client.complete_response({'question': 'synthetic'})
            except LLMClientError:
                value = None
        return run, at, value

    def test_periodic_no_change_sends_one_recap_per_cycle(self):
        self.recap(); self.f.review(); self.f.review()
        self.assertEqual(2, len(self.f.outbound.calls))
        self.assertIn('无变化', self.f.detail())
        self.assertIn('下一步', self.f.detail())

    def test_periodic_scheduler_same_tick_does_not_repeat(self):
        self.recap()
        from runtime.__main__ import tick
        from datetime import datetime
        at = datetime.fromisoformat(self.f.fixture.repository.one('schedules', 'schedule_id', self.f.fixture.schedule)['next_run_at'])
        for _ in range(2):
            tick(self.f.fixture.repository, at, agent=self.f.agent, channels=self.f.fixture.channels(self.f.outbound))
        self.assertEqual(1, len(self.f.outbound.calls))

    def test_periodic_repeated_blocker_is_visible_each_cycle(self):
        self.recap(); self.f.agent.failure = 'provider'
        self.f.review(); self.f.review()
        self.assertEqual(2, len(self.f.outbound.calls))
        self.assertIn('provider_unavailable', self.f.detail())
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM goal_progress_evidence WHERE valid=1').fetchone()[0])

    def test_periodic_unknown_remains_query_only(self):
        self.recap(); self.f.agent.version = None
        self.f.review(); self.f.review()
        self.assertEqual([], self.f.outbound.calls)
        self.assertIn('UNKNOWN', self.f.detail())

    def test_periodic_no_change_rechecks_source_before_send(self):
        self.recap(); self.f.review()
        original = self.f.fixture.repository.mark_sending
        def invalidate(*args, **kwargs):
            self.db.execute("UPDATE goal_progress_evidence SET valid=0")
            return original(*args, **kwargs)
        with patch.object(self.f.fixture.repository, 'mark_sending', side_effect=invalidate):
            self.f.review()
        self.assertEqual(1, len(self.f.outbound.calls))

    def test_periodic_pause_prevents_recap(self):
        self.recap(); self.f.review(); self.f.fixture.goals.pause('user-a', self.gid)
        from runtime.__main__ import tick
        from datetime import datetime
        at = datetime.fromisoformat(self.f.fixture.repository.one('schedules', 'schedule_id', self.f.fixture.schedule)['next_run_at'])
        tick(self.f.fixture.repository, at, agent=self.f.agent, channels=self.f.fixture.channels(self.f.outbound))
        self.assertEqual(1, len(self.f.outbound.calls))

    def test_periodic_unknown_receipt_is_not_replayed(self):
        self.recap(); self.f.review()
        from runtime.goals.notifications import GoalNotificationClaims
        from datetime import datetime, timezone
        row = self.db.execute('SELECT * FROM goal_review_feedback ORDER BY rowid DESC LIMIT 1').fetchone()
        self.db.execute("UPDATE goal_notification_claims SET status='pending'")
        self.db.execute("UPDATE notification_deliveries SET status='unknown'")
        self.assertEqual('uncertain', GoalNotificationClaims(self.db).claim(row['goal_id'], row['run_id'], None, datetime.now(timezone.utc)))

    def test_existing_non_periodic_same_facts_remain_silent(self):
        self.configure(merge_seconds=0); self.f.review(); self.f.review()
        self.assertEqual(1, len(self.f.outbound.calls))

    def test_budget_phone_preview_does_not_change_policy(self):
        e = self.entry(); response = e.phone(self.change(e, **POLICY))
        e.code(response)
        self.assertIsNone(GoalExecutionControl(e.db).policy(e.f.fixture.goal.goal_id))
        self.assertIn('预算', response.text)

    def test_budget_phone_confirmation_applies_independent_limits(self):
        e = self.entry(); response = e.phone(self.change(e, **POLICY))
        e.code(response); confirmed = e.phone('确认')
        self.assertEqual('completed', confirmed.status, confirmed.text)
        self.assertEqual(POLICY, GoalExecutionControl(e.db).policy(e.f.fixture.goal.goal_id))
        for text in ('目标预算 ' + e.gid,):
            self.assertIn('model_calls_per_day', e.phone(text).text)
            self.assertIn('cost_per_day', e.cli(text).text)

    def test_budget_change_does_not_expand_grant_or_reset_usage(self):
        self.configure(); _, run, at = self.base.start(); self.control.record_review(run, at)
        before = tuple(self.db.execute('SELECT * FROM automation_grants WHERE grant_id=?', (run['automation_grant_id'],)).fetchone())
        self.control.configure_policy('user-a', self.gid, {'reviews_per_day': 1}, at)
        self.assertEqual(1, self.control.usage('user-a', self.gid, at)['reviews'])
        self.assertEqual(before, tuple(self.db.execute('SELECT * FROM automation_grants WHERE grant_id=?', (run['automation_grant_id'],)).fetchone()))
        self.assertEqual('REVIEW_LIMIT', self.control.review_limit(dict(run, run_id='next'), at))

    def test_budget_patch_preserves_other_limits(self):
        self.configure(); _, _, at = self.base.start()
        self.control.configure_policy('user-a', self.gid, {'model_calls_per_day': 1}, at)
        self.assertEqual(dict(POLICY, model_calls_per_day=1), self.control.policy(self.f.fixture.goal.goal_id))

    def test_budget_old_preview_is_rejected_after_policy_change(self):
        e = self.entry(); c = GoalExecutionControl(e.db)
        response = e.phone(self.change(e, **POLICY)); code = e.code(response)
        from datetime import datetime, timezone
        c.configure_policy('user-a', e.gid, dict(POLICY, reviews_per_day=2), datetime.now(timezone.utc))
        result = e.phone('确认操作 ' + code)
        self.assertNotEqual('completed', result.status)
        self.assertEqual(2, c.policy(e.f.fixture.goal.goal_id)['reviews_per_day'])

    def test_budget_cross_session_confirmation_is_rejected(self):
        e = self.entry(); response = e.phone(self.change(e, **POLICY), room='A'); code = e.code(response)
        self.assertNotEqual('completed', e.phone('确认操作 ' + code, room='B').status)
        self.assertIsNone(GoalExecutionControl(e.db).policy(e.f.fixture.goal.goal_id))
        self.assertEqual('completed', e.phone('确认操作 ' + code, room='A').status)

    def test_budget_cli_requires_exact_preview_confirmation(self):
        e = self.entry(); command = self.change(e, **POLICY)
        with self.assertRaisesRegex(ValueError, 'write requires'):
            e.cli(command)
        mode, scope, state, target = preview_control(e.db, e.user, command)
        response = execute(e.db, e.user, e.sender, command, uuid4().hex, command, expected_mode=scope, expected_state=state)[0]
        self.assertEqual('completed', response.status, response.text)
        self.assertEqual(POLICY, GoalExecutionControl(e.db).policy(e.f.fixture.goal.goal_id))

    def test_budget_invalid_values_preserve_policy(self):
        self.configure(); _, _, at = self.base.start()
        for values in ({'model_calls_per_day': -1}, {'cost_per_day': 'n/a'}, {'periodic_recap': 'yes'}, {'new_permission': True}):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    self.control.configure_policy('user-a', self.gid, values, at)
                self.assertEqual(POLICY, self.control.policy(self.f.fixture.goal.goal_id))

    def test_budget_paused_or_other_user_cannot_configure(self):
        self.configure(); _, _, at = self.base.start()
        self.assertIsNone(self.control.configure_policy('other', self.gid, {'reviews_per_day': 9}, at))
        self.f.fixture.goals.pause('user-a', self.gid)
        self.assertIsNone(self.control.configure_policy('user-a', self.gid, {'reviews_per_day': 9}, at))

    def test_budget_unknown_cost_survives_budget_change(self):
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        call = self.control.reserve_model(run, token, at, 'mock', 'v1'); self.control.finish_model(call, None, None, at)
        self.control.configure_policy('user-a', self.gid, {'cost_per_day': '10'}, at)
        self.assertEqual(1, self.control.usage('user-a', self.gid, at)['unresolved_costs'])
        with self.assertRaisesRegex(LLMClientError, 'COST_UNKNOWN'):
            self.control.reserve_model(run, token, at, 'mock', 'v1')

    def test_budget_currency_change_with_existing_calls_rejected(self):
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        call = self.control.reserve_model(run, token, at, 'mock', 'v1'); self.control.finish_model(call, '.01', 'USD', at)
        with self.assertRaises(ValueError):
            self.control.configure_policy('user-a', self.gid, {'currency': 'EUR'}, at)

    def test_provider_receipt_records_actual_usage_cost_and_run(self):
        class Provider:
            def complete(inner, *args, **kwargs):
                return ProviderReply('{"response":"ok"}', cost='0.03', currency='USD', usage={'prompt_tokens': 12, 'completion_tokens': 8, 'total_tokens': 20})
        run, at, value = self.call(Provider())
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('known', row['status']); self.assertEqual('0.03', row['actual_cost'])
        self.assertEqual('completed', row['outcome'])
        self.assertEqual(20, json.loads(row['usage_json'])['total_tokens'])
        self.assertEqual(self.f.fixture.goal.goal_id, row['goal_id'])
        self.assertEqual((1, '0.03'), (self.control.usage('user-a', self.gid, at)['model_calls'], self.control.usage('user-a', self.gid, at)['known_cost']))

    def test_provider_tokens_without_price_stay_unknown(self):
        class Provider:
            def complete(inner, *args, **kwargs):
                return ProviderReply('ok', usage={'total_tokens': 20})
        run, at, _ = self.call(Provider()); row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('unknown', row['status']); self.assertIsNone(row['actual_cost'])
        self.assertEqual(20, json.loads(row['usage_json'])['total_tokens'])
        self.assertFalse(self.control.usage('user-a', self.gid, at)['cost_complete'])

    def test_provider_failure_with_bill_is_still_accounted(self):
        class BilledError(Exception):
            actual_cost = '0.02'; currency = 'USD'; usage = {'total_tokens': 5}
        class Provider:
            def complete(inner, *args, **kwargs): raise BilledError('synthetic failure')
        run, at, value = self.call(Provider()); self.assertIsNone(value)
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('known', row['status']); self.assertEqual('0.02', row['actual_cost'])
        self.assertEqual('failed', row['outcome'])
        self.assertEqual(5, json.loads(row['usage_json'])['total_tokens'])

    def test_provider_failure_without_receipt_is_unknown(self):
        class Provider:
            def complete(inner, *args, **kwargs): raise RuntimeError('synthetic')
        run, at, _ = self.call(Provider()); row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('unknown', row['status']); self.assertEqual('failed', row['outcome'])
        self.assertIsNone(row['usage_json']); self.assertIsNone(row['actual_cost'])

    def test_provider_timeout_does_not_replay_or_accept_late_bill(self):
        import threading
        release = threading.Event(); finished = threading.Event()
        class Provider:
            def complete(inner, *args, **kwargs):
                release.wait(2)
                finished.set()
                return ProviderReply('late', cost='.01', currency='USD', usage={'total_tokens': 1})
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        try:
            with execution_scope(self.control, run, token, lambda: at):
                with self.assertRaises(LLMClientError): LLMClient(Provider(), timeout=.01).complete_response({})
        finally:
            release.set(); self.assertTrue(finished.wait(2))
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('unknown', row['status']); self.assertEqual('timeout', row['outcome'])
        self.control.finish_model(row['call_id'], '.01', 'USD', at)
        self.assertEqual('unknown', self.control.model_rows(run['run_id'])[0]['status'])

    def test_invalid_usage_not_fabricated_or_saved_as_zero(self):
        class Provider:
            def complete(inner, *args, **kwargs): return ProviderReply('ok', usage={'total_tokens': -1, 'prompt_tokens': True})
        run, _, _ = self.call(Provider())
        self.assertIsNone(self.control.model_rows(run['run_id'])[0]['usage_json'])

    def test_adapter_preserves_token_usage_without_inventing_fee(self):
        import io
        response = {'choices': [{'message': {'content': 'ok'}}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 2, 'total_tokens': 9}}
        with patch('runtime.harness.llm_client.request.urlopen', return_value=io.StringIO(json.dumps(response))):
            reply = OpenAICompatibleProvider('https://synthetic.invalid/v1/chat/completions', 'mock', 'not-a-secret').complete({}, {}, timeout=1, max_output_tokens=30)
        self.assertEqual('ok', reply); self.assertEqual(9, reply.usage['total_tokens'])
        self.assertIsNone(reply.actual_cost); self.assertIsNone(reply.currency)

    def test_provider_known_fee_with_unknown_usage_is_not_discarded(self):
        class Provider:
            def complete(inner, *args, **kwargs): return ProviderReply('ok', cost='0.04', currency='USD')
        run, at, _ = self.call(Provider())
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('known', row['status']); self.assertIsNone(row['usage_json'])

    def test_invalid_output_retains_bill_and_failure_outcome(self):
        class Provider:
            def complete(inner, *args, **kwargs): return ProviderReply('x' * 3000, cost='.02', currency='USD', usage={'total_tokens': 1000})
        run, _, value = self.call(Provider()); self.assertIsNone(value)
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual('known', row['status']); self.assertEqual('invalid_output', row['outcome'])
        self.assertEqual('0.02', row['actual_cost'])

    def test_migration_preserves_prior_meter_and_is_idempotent(self):
        from runtime.database.connection import init_db
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        call = self.control.reserve_model(run, token, at, 'mock', 'v1'); self.control.finish_model(call, None, None, at)
        init_db(self.db); init_db(self.db)
        row = self.control.model_rows(run['run_id'])[0]
        self.assertEqual(call, row['call_id']); self.assertEqual('unknown', row['status'])
        self.assertIsNone(row['usage_json'])

    def periodic_boundary(self, boundary):
        from datetime import datetime
        from runtime.__main__ import tick
        self.recap(); self.f.review()
        f = self.f.fixture
        due = datetime.fromisoformat(f.repository.one('schedules', 'schedule_id', f.schedule)['next_run_at'])
        limit = (due + timedelta(seconds=10)).isoformat()
        if boundary == 'deadline':
            self.db.execute('UPDATE personal_goals SET deadline_note=? WHERE goal_id=?', (limit, f.goal.goal_id))
        elif boundary == 'grant':
            self.db.execute('UPDATE automation_grants SET expires_at=? WHERE grant_id=(SELECT automation_grant_id FROM schedules WHERE schedule_id=?)', (limit, f.schedule))
        elapsed = [0]
        original = f.repository.mark_sending
        def mark(*args, **kwargs):
            result = original(*args, **kwargs)
            if boundary == 'notification':
                self.db.execute("UPDATE automation_grants SET notification_scope_json='{}' WHERE grant_id=(SELECT automation_grant_id FROM schedules WHERE schedule_id=?)", (f.schedule,))
            elapsed[0] = 20
            return result
        with patch('runtime.workflows.runner.monotonic', side_effect=lambda: elapsed[0]), patch.object(f.repository, 'mark_sending', side_effect=mark):
            tick(f.repository, due, agent=self.f.agent, channels=f.channels(self.f.outbound))
        self.assertEqual(1, len(self.f.outbound.calls))

    def test_periodic_deadline_crossed_before_send_blocks_recap(self):
        self.periodic_boundary('deadline')

    def test_periodic_grant_expiry_before_send_blocks_recap(self):
        self.periodic_boundary('grant')

    def test_periodic_notification_authority_removed_before_send_blocks_recap(self):
        self.periodic_boundary('notification')

    def test_periodic_weekly_schedule_and_review_meter(self):
        f = self.f.fixture
        f.reviews.create_schedule_request('user-a', self.gid, 'weekly', 1, '09:00', 'Asia/Shanghai')
        code, _ = f.reviews.preview_authorization('user-a', self.gid, execution_policy=dict(POLICY, periodic_recap=True, merge_seconds=0))
        f.schedule = f.reviews.confirm_authorization('user-a', code)
        self.f.review(); self.f.review()
        self.assertEqual(2, len(self.f.outbound.calls))
        self.assertEqual(2, self.db.execute('SELECT count(*) FROM goal_review_meter').fetchone()[0])
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM goal_model_meter').fetchone()[0])

    def test_budget_configured_zero_reviews_blocks_autonomous_run(self):
        self.configure(merge_seconds=0, reviews_per_day=0)
        from runtime.__main__ import tick
        from datetime import datetime
        at = datetime.fromisoformat(self.f.fixture.repository.one('schedules', 'schedule_id', self.f.fixture.schedule)['next_run_at'])
        result = tick(self.f.fixture.repository, at, agent=self.f.agent, channels=self.f.fixture.channels(self.f.outbound))
        self.assertEqual([], result['processed'])
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM goal_review_meter').fetchone()[0])
        self.assertEqual(0, self.db.execute('SELECT count(*) FROM agent_outcomes').fetchone()[0])
        self.assertEqual([], self.f.outbound.calls)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM goal_control_decisions WHERE reason='REVIEW_LIMIT'").fetchone())

    def test_budget_lowered_model_count_blocks_next_call(self):
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        call = self.control.reserve_model(run, token, at, 'mock', 'v1'); self.control.finish_model(call, '.01', 'USD', at)
        self.control.configure_policy('user-a', self.gid, {'model_calls_per_day': 1}, at)
        with self.assertRaisesRegex(LLMClientError, 'MODEL_CALL_LIMIT'):
            self.control.reserve_model(run, token, at, 'mock', 'v1')
        self.assertEqual(1, self.control.usage('user-a', self.gid, at)['model_calls'])

    def test_budget_lowered_cost_blocks_next_call_independently(self):
        self.configure(); _, run, at = self.base.start(); token = self.control.acquire(run, at)
        call = self.control.reserve_model(run, token, at, 'mock', 'v1'); self.control.finish_model(call, '.10', 'USD', at)
        self.control.configure_policy('user-a', self.gid, {'cost_per_day': '.20'}, at)
        with self.assertRaisesRegex(LLMClientError, 'COST_LIMIT'):
            self.control.reserve_model(run, token, at, 'mock', 'v1')
        usage = self.control.usage('user-a', self.gid, at)
        self.assertEqual((0, 1, '0.10'), (usage['reviews'], usage['model_calls'], usage['known_cost']))

    def test_migration_upgrades_historical_rows_without_inventing_usage(self):
        from runtime.database.connection import init_db
        from runtime.core.clock import utc_text
        from tests.runtime.historical_schema import migrations_through

        fixture = GoalExecutionControlTests()
        self.addCleanup(fixture.doCleanups)
        with migrations_through("0052"):
            fixture.setUp()
            control, _ = fixture.configure()
            _, run, at = fixture.start()
            token = control.acquire(run, at)
            call = control.reserve_model(run, token, at, 'mock', 'v1')
        fixture.db.execute("UPDATE goal_model_meter SET status='known', actual_cost='.01', finished_at=? WHERE call_id=?",
                           (utc_text(at), call))
        before = dict(control.model_rows(run['run_id'])[0])
        init_db(fixture.db)
        init_db(fixture.db)
        after = dict(control.model_rows(run['run_id'])[0])
        self.assertEqual('unknown', after.pop('outcome'))
        self.assertIsNone(after.pop('usage_json'))
        self.assertEqual(before, after)
        self.assertEqual('ok', fixture.db.execute('PRAGMA quick_check').fetchone()[0])
        self.assertIsNone(fixture.db.execute('PRAGMA foreign_key_check').fetchone())
