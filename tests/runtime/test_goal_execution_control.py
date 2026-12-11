"""Local control and metering scenarios; no network, credentials or live workers."""

import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from runtime.database.connection import connect
from runtime.database.repositories import transaction
from runtime.harness.llm_client import LLMClient, LLMClientError
from tests.runtime.test_goal_followup_notifications import GoalFollowupTests
from tests.runtime.test_goal_review_workflow import GoalReviewWorkflowTests


POLICY = dict(merge_seconds=60, review_interval_seconds=1800, reviews_per_day=4,
              notification_interval_seconds=120, model_calls_per_day=4,
              cost_per_day="1.00", cost_per_call="0.20", currency="USD")


class GoalExecutionControlTests(unittest.TestCase):
    def setUp(self):
        self.f = GoalFollowupTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db = self.f.db
        self.now = datetime.now(timezone.utc)

    def control(self):
        try:
            from runtime.goals.execution import GoalExecutionControl
        except ImportError:
            self.fail("Goal execution controls and independent meters are missing")
        return GoalExecutionControl(self.db)

    def configure(self, **overrides):
        control = self.control()
        policy = dict(POLICY, **overrides)
        preview, _ = self.f.fixture.reviews.preview_authorization("user-a", self.f.fixture.short_id,
                                                                  execution_policy=policy)
        schedule = self.f.fixture.reviews.confirm_authorization("user-a", preview)
        self.f.fixture.schedule = schedule
        return control, schedule

    def start(self, now=None):
        from runtime.scheduler.service import Scheduler
        f = self.f.fixture
        at = now or datetime.fromisoformat(f.repository.one("schedules", "schedule_id", f.schedule)["next_run_at"])
        Scheduler(f.repository).tick(at)
        event = self.db.execute("SELECT * FROM event_inbox ORDER BY rowid DESC LIMIT 1").fetchone()
        run = f.repository.get_or_create_run(event, at)
        return event, run, at

    def test_configuration_is_bound_to_confirmed_grant_not_preview(self):
        c = self.control()
        preview, _ = self.f.fixture.reviews.preview_authorization("user-a", self.f.fixture.short_id,
                                                                  execution_policy=POLICY)
        self.assertIsNone(c.policy(self.f.fixture.goal.goal_id))
        self.assertIsNotNone(self.f.fixture.reviews.confirm_authorization("user-a", preview))
        self.assertEqual(POLICY, c.policy(self.f.fixture.goal.goal_id))

    def test_invalid_policy_does_not_revoke_existing_authorization(self):
        self.control()
        with self.assertRaises(ValueError):
            self.f.fixture.reviews.preview_authorization("user-a", self.f.fixture.short_id,
                                                         execution_policy=dict(POLICY, model_calls_per_day=-1))
        self.assertEqual("active", self.f.fixture.reviews.authorization("user-a", self.f.fixture.short_id)["status"])

    def test_same_goal_claim_is_atomic_across_connections(self):
        c, _ = self.configure()
        event, run, at = self.start()
        other = connect(self.f.fixture.path)
        self.addCleanup(other.close)
        first = c.acquire(run, at)
        self.assertIsNotNone(first)
        from runtime.goals.execution import GoalExecutionControl
        self.assertIsNone(GoalExecutionControl(other).acquire(run, at))
        c.release(run["run_id"], first)
        self.assertIsNotNone(GoalExecutionControl(other).acquire(run, at))

    def test_simultaneous_claims_have_one_winner(self):
        c, _ = self.configure()
        _, run, at = self.start()
        from runtime.goals.execution import GoalExecutionControl
        barrier = threading.Barrier(2)
        winners = []
        def claim():
            db = connect(self.f.fixture.path)
            try:
                barrier.wait(timeout=3)
                winners.append(GoalExecutionControl(db).acquire(dict(run), at))
            finally:
                db.close()
        threads = [threading.Thread(target=claim) for _ in range(2)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=5)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(1, sum(x is not None for x in winners))

    def test_different_goals_have_independent_occupancy(self):
        c, _ = self.configure()
        _, run, at = self.start()
        second = GoalReviewWorkflowTests()
        # Add another authorized Goal in the same database, not a second global mutex.
        second.db = self.db; second.goals = self.f.fixture.goals; second.reviews = self.f.fixture.reviews
        g = second.goals.create("user-a", "第二个独立研究目标")
        for k,v in (("success_criteria","有来源材料"),("deadline_note","无期限"),("review_rhythm","每天复查")):
            second.goals.set_field("user-a",g.goal_id[:8],k,v)
        second.goals.confirm("user-a",g.goal_id[:8])
        second.reviews.create_schedule_request("user-a",g.goal_id[:8],"daily",None,"09:00","Asia/Shanghai")
        preview,_=second.reviews.preview_authorization("user-a",g.goal_id[:8],execution_policy=POLICY)
        sid=second.reviews.confirm_authorization("user-a",preview)
        self.db.execute("UPDATE schedules SET next_run_at=? WHERE schedule_id=?",(at.isoformat(),sid))
        from runtime.scheduler.service import Scheduler
        Scheduler(self.f.fixture.repository).tick(at)
        e=self.db.execute("SELECT * FROM event_inbox WHERE schedule_id=?",(sid,)).fetchone()
        r=self.f.fixture.repository.get_or_create_run(e,at)
        self.assertIsNotNone(c.acquire(run,at))
        self.assertIsNotNone(c.acquire(r,at))

    def test_wrong_token_cannot_release_or_validate_occupancy(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        self.assertFalse(c.release(run["run_id"],"wrong"))
        self.assertFalse(c.owns(run["run_id"],"wrong",at))
        self.assertTrue(c.owns(run["run_id"],token,at))

    def test_expired_pre_execution_claim_does_not_lock_goal_forever(self):
        c,_=self.configure();_,run,at=self.start();old=c.acquire(run,at)
        fresh=c.acquire(run,at+timedelta(minutes=6))
        self.assertIsNotNone(fresh);self.assertNotEqual(old,fresh)
        self.assertFalse(c.owns(run["run_id"],old,at+timedelta(minutes=6)))

    def test_expired_inflight_call_is_not_replayed(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        call=c.reserve_model(run,token,at,"mock","v1")
        self.assertIsNotNone(call)
        self.assertIsNone(c.acquire(run,at+timedelta(minutes=6)))
        self.assertEqual("unknown",c.model_rows(run["run_id"])[0]["status"])

    def test_review_quota_is_independent_of_model_and_cost(self):
        c,_=self.configure(reviews_per_day=1,review_interval_seconds=0)
        _,run,at=self.start()
        self.assertIsNone(c.review_limit(run,at))
        c.record_review(run,at)
        self.assertEqual("REVIEW_LIMIT",c.review_limit(dict(run,run_id="another"),at))
        usage=c.usage("user-a",self.f.fixture.short_id,at)
        self.assertEqual((1,0,"0",0),(usage["reviews"],usage["model_calls"],usage["known_cost"],usage["unknown_costs"]))

    def test_review_minimum_interval_and_local_day(self):
        c,_=self.configure();_,run,at=self.start();c.record_review(run,at)
        self.assertEqual("REVIEW_INTERVAL",c.review_limit(dict(run,run_id="new"),at+timedelta(seconds=1799)))
        self.assertIsNone(c.review_limit(dict(run,run_id="new"),at+timedelta(seconds=1800)))
        self.assertEqual(0,c.usage("user-a",self.f.fixture.short_id,at+timedelta(days=1))["reviews"])

    def test_model_limit_counts_each_retry_without_counting_reviews(self):
        c,_=self.configure(model_calls_per_day=1);_,run,at=self.start();token=c.acquire(run,at)
        call=c.reserve_model(run,token,at,"mock","v1");c.finish_model(call,"0.10","USD",at)
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,at,"mock","v1")
        u=c.usage("user-a",self.f.fixture.short_id,at)
        self.assertEqual((0,1,"0.10"),(u["reviews"],u["model_calls"],u["known_cost"]))

    def test_known_cost_limit_and_per_call_reservation(self):
        c,_=self.configure(cost_per_day="0.20",cost_per_call="0.20")
        _,run,at=self.start();t=c.acquire(run,at);a=c.reserve_model(run,t,at,"mock","v1")
        c.finish_model(a,"0.15","USD",at)
        with self.assertRaises(LLMClientError):c.reserve_model(run,t,at,"mock","v1")
        self.assertEqual("0.15",c.usage("user-a",self.f.fixture.short_id,at)["known_cost"])

    def test_unknown_cost_is_not_zero_and_blocks_next_model(self):
        c,_=self.configure();_,run,at=self.start();t=c.acquire(run,at);a=c.reserve_model(run,t,at,"mock","v1")
        c.finish_model(a,None,None,at)
        u=c.usage("user-a",self.f.fixture.short_id,at)
        self.assertEqual(1,u["unknown_costs"]);self.assertFalse(u["cost_complete"])
        with self.assertRaises(LLMClientError):c.reserve_model(run,t,at,"mock","v1")

    def test_wrong_currency_is_unknown_not_free(self):
        c,_=self.configure();_,run,at=self.start();t=c.acquire(run,at);a=c.reserve_model(run,t,at,"mock","v1")
        c.finish_model(a,"0.10","EUR",at)
        self.assertFalse(c.usage("user-a",self.f.fixture.short_id,at)["cost_complete"])

    def test_excess_charge_is_preserved_and_blocks_further_calls(self):
        c,_=self.configure();_,run,at=self.start();t=c.acquire(run,at);a=c.reserve_model(run,t,at,"mock","v1")
        c.finish_model(a,"1.20","USD",at)
        self.assertEqual("1.20",c.usage("user-a",self.f.fixture.short_id,at)["known_cost"])
        with self.assertRaises(LLMClientError):c.reserve_model(run,t,at,"mock","v1")

    def test_actual_llm_client_is_metered_and_retry_is_denied(self):
        c,_=self.configure(model_calls_per_day=1);_,run,at=self.start();token=c.acquire(run,at)
        from runtime.goals.execution import execution_scope, ProviderReply
        class P:
            calls=0
            def complete(self,*args,**kwargs):
                self.calls+=1;return ProviderReply('{}',cost="0.01",currency="USD")
        provider=P();client=LLMClient(provider)
        with execution_scope(c,run,token,lambda:at):
            self.assertEqual('{}',client.complete_plan({}))
            with self.assertRaises(LLMClientError):client.complete_plan({})
        self.assertEqual(1,provider.calls)
        self.assertEqual("0.01",c.usage("user-a",self.f.fixture.short_id,at)["known_cost"])

    def test_unconfigured_paid_path_is_blocked_not_implicitly_unlimited(self):
        c=self.control();_,run,at=self.start();t=c.acquire(run,at)
        from runtime.goals.execution import execution_scope
        class P:
            def complete(self,*a,**kw):raise AssertionError("must not call provider")
        with execution_scope(c,run,t,lambda:at):
            with self.assertRaises(LLMClientError):LLMClient(P()).complete_plan({})

    def test_timeout_is_charged_unknown_and_no_automatic_retry(self):
        c,_=self.configure();_,run,at=self.start();t=c.acquire(run,at)
        from runtime.goals.execution import execution_scope
        class P:
            def complete(self,*a,**kw):raise TimeoutError("mock uncertain billing")
        with execution_scope(c,run,t,lambda:at):
            with self.assertRaises(LLMClientError):LLMClient(P()).complete_plan({})
            with self.assertRaises(LLMClientError):LLMClient(P()).complete_plan({})
        self.assertEqual(1,len(c.model_rows(run["run_id"])))

    def test_pause_and_revoke_before_model_are_not_bypassed_by_budget(self):
        c,_=self.configure();_,run,at=self.start();t=c.acquire(run,at)
        self.f.fixture.goals.pause("user-a",self.f.fixture.short_id)
        with self.assertRaises(LLMClientError):c.reserve_model(run,t,at,"mock","v1")
        self.assertIsNotNone(c.usage("user-a",self.f.fixture.short_id,at))
        self.assertIsNone(c.usage("someone-else",self.f.fixture.short_id,at))

    def test_notification_rate_limit_preserves_feedback_and_recovers(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0)
        from runtime.__main__ import tick
        f=self.f.fixture;_,_,at=self.start()
        def run(when):return tick(f.repository,when,agent=self.f.agent,channels=f.channels(self.f.outbound))
        run(at)
        self.f.agent.version="second version"
        from runtime.goals.tasks import GoalTaskStore
        tasks=GoalTaskStore(self.db,f.goals)
        task=tasks.create("user-a",f.short_id,"补充研究材料","用户核对材料")
        tasks.start("user-a",task.task_id[:8]);tasks.add_user_evidence("user-a",task.task_id[:8],"材料由我核对")
        tasks.complete("user-a",task.task_id[:8])
        run(at+timedelta(seconds=10))
        self.assertEqual(1,len(self.f.outbound.calls))
        self.assertEqual(2,self.db.execute("SELECT count(*) FROM goal_review_feedback").fetchone()[0])
        self.assertIn("限频",self.f.fixture.reviews.latest_notification_reason("user-a",f.short_id))
        run(at+timedelta(seconds=121))
        self.assertEqual(2,len(self.f.outbound.calls))

    def test_event_window_defers_without_running_and_preserves_reason(self):
        c,_=self.configure();event,run,at=self.start()
        self.assertEqual("EVENT_WINDOW",c.event_gate(event,run,at))
        self.assertEqual(0,c.usage("user-a",self.f.fixture.short_id,at)["reviews"])
        self.assertIsNone(c.event_gate(event,run,at+timedelta(seconds=60)))

    def test_same_fact_and_blocker_contracts_are_reused(self):
        self.control()
        self.f.test_same_fact_reworded_and_random_reference_does_not_notify_again()
        self.f.agent.failure="provider"
        self.f.review();self.f.review()
        self.assertEqual(2,len(self.f.outbound.calls))

    def test_new_version_and_recurrent_blocker_are_not_merged_away(self):
        self.control()
        self.f.test_new_blocker_after_recovery_is_a_new_business_transition()

    def test_review_lease_is_released_after_success_and_failure(self):
        c=self.control();self.f.review()
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_review_leases").fetchone()[0])
        self.f.agent.failure="provider";self.f.review()
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_review_leases").fetchone()[0])

    def test_policy_preview_does_not_authorize_scope_or_reset_usage(self):
        c,_=self.configure();_,run,at=self.start();c.record_review(run,at)
        self.configure()
        self.assertEqual(1,c.usage("user-a",self.f.fixture.short_id,at)["reviews"])
        self.assertEqual(0,c.usage("user-a",self.f.fixture.short_id,at)["model_calls"])

    def task_event(self, at):
        from runtime.goals.tasks import GoalTaskStore
        tasks=GoalTaskStore(self.db,self.f.fixture.goals)
        t=tasks.create("user-a",self.f.fixture.short_id,"核对另一条材料","本人核对材料")
        tasks.start("user-a",t.task_id[:8]);tasks.add_user_evidence("user-a",t.task_id[:8],"核对完毕")
        tasks.complete("user-a",t.task_id[:8])
        self.db.execute("UPDATE event_inbox SET received_at=? WHERE source_event_ref=?",(at.isoformat(),t.task_id))
        return self.db.execute("SELECT * FROM event_inbox WHERE source_event_ref=?",(t.task_id,)).fetchone()

    def test_timer_and_two_task_events_share_one_review_and_keep_all_reasons(self):
        c,_=self.configure();event,run,at=self.start()
        one=self.task_event(at+timedelta(seconds=10));two=self.task_event(at+timedelta(seconds=20))
        from runtime.__main__ import tick
        f=self.f.fixture
        out=tick(f.repository,at+timedelta(seconds=61),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(1,len(out["processed"]))
        links=self.db.execute("SELECT * FROM goal_review_event_links WHERE run_id=?",(run["run_id"],)).fetchall()
        self.assertEqual({event["event_id"],one["event_id"],two["event_id"]},{x["event_id"] for x in links})
        self.assertEqual(1,c.usage("user-a",f.short_id,at)["reviews"])
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM event_inbox WHERE processing_status!='dispatched'").fetchone()[0])

    def test_merged_event_cannot_be_revived_by_a_second_runner(self):
        c,_=self.configure();event,run,at=self.start();two=self.task_event(at+timedelta(seconds=10))
        other=self.f.fixture.repository.get_or_create_run(two,at)
        from runtime.workflows.runner import WorkflowRunner
        from runtime.notifications.service import NotificationService
        f=self.f.fixture;runner=WorkflowRunner(f.repository,self.f.agent,NotificationService(f.repository,f.channels(self.f.outbound)))
        runner.run(event,at+timedelta(seconds=61))
        self.assertEqual("succeeded_silent",runner.run(two,at+timedelta(seconds=62)))
        self.assertEqual(1,c.usage("user-a",f.short_id,at)["reviews"])

    def test_review_quota_defers_task_event_without_invoking_agent(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0,reviews_per_day=1)
        event,run,at=self.start()
        from runtime.__main__ import tick
        f=self.f.fixture;tick(f.repository,at,agent=self.f.agent,channels=f.channels(self.f.outbound))
        calls=len(self.f.agent.calls);two=self.task_event(at+timedelta(seconds=10))
        result=tick(f.repository,at+timedelta(seconds=10),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual([],result["processed"]);self.assertEqual(calls,len(self.f.agent.calls))
        self.assertEqual("pending",self.db.execute("SELECT processing_status FROM event_inbox WHERE event_id=?",(two["event_id"],)).fetchone()[0])
        self.assertIn("REVIEW_LIMIT",c.describe("user-a",f.short_id,at))

    def test_unknown_cost_does_not_disappear_at_midnight(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        call=c.reserve_model(run,token,at,"mock","v1");c.finish_model(call,None,None,at)
        c.release(run["run_id"],token)
        later=at+timedelta(days=1);token=c.acquire(run,later)
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,later,"mock","v1")
        self.assertIn("UNKNOWN",c.describe("user-a",self.f.fixture.short_id,later))

    def test_actual_zero_cost_and_nonzero_cost_are_distinguishable(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        for cost in ("0","0.05"):
            call=c.reserve_model(run,token,at,"mock","v1");c.finish_model(call,cost,"USD",at)
        rows=c.model_rows(run["run_id"])
        self.assertEqual(["0","0.05"],[x["actual_cost"] for x in rows])
        self.assertTrue(c.usage("user-a",self.f.fixture.short_id,at)["cost_complete"])

    def test_pending_notification_is_not_sent_after_pause(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0)
        _,_,at=self.start();from runtime.__main__ import tick
        f=self.f.fixture;tick(f.repository,at,agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.f.agent.version="new version";self.task_event(at+timedelta(seconds=10))
        tick(f.repository,at+timedelta(seconds=10),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_notice_queue WHERE status='pending'").fetchone()[0])
        f.goals.pause("user-a",f.short_id)
        tick(f.repository,at+timedelta(seconds=121),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(1,len(self.f.outbound.calls))
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_notice_queue WHERE status='pending'").fetchone()[0])

    def test_recover_does_not_steal_live_goal_event_or_sending_receipt(self):
        c,_=self.configure();event,run,at=self.start();token=c.acquire(run,at)
        self.db.execute("UPDATE event_inbox SET processing_status='claimed',claimed_until_at=? WHERE event_id=?",
                        ((at+timedelta(minutes=5)).isoformat(),event["event_id"]))
        self.f.fixture.repository.recover(at+timedelta(seconds=1))
        self.assertEqual("claimed",self.db.execute("SELECT processing_status FROM event_inbox WHERE event_id=?",(event["event_id"],)).fetchone()[0])
        self.assertTrue(c.owns(run["run_id"],token,at))

    def test_0051_reentry_keeps_old_feedback_and_meters(self):
        c=self.control();self.f.review()
        old=[tuple(x) for x in self.db.execute("SELECT * FROM goal_review_feedback")]
        from runtime.database.connection import init_db
        init_db(self.db);init_db(self.db)
        self.assertEqual(old,[tuple(x) for x in self.db.execute("SELECT * FROM goal_review_feedback")])
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_review_meter").fetchone()[0])

    def test_two_suppressed_versions_remain_queryable_and_merge_on_flush(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0)
        _,_,at=self.start();from runtime.__main__ import tick
        f=self.f.fixture;tick(f.repository,at,agent=self.f.agent,channels=f.channels(self.f.outbound))
        for seconds in (10,20):
            self.f.agent.version=str(seconds);self.task_event(at+timedelta(seconds=seconds))
            tick(f.repository,at+timedelta(seconds=seconds),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(3,self.db.execute("SELECT count(*) FROM goal_review_feedback").fetchone()[0])
        tick(f.repository,at+timedelta(seconds=121),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(2,len(self.f.outbound.calls))
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_notice_queue WHERE status='merged'").fetchone()[0])

    def test_unknown_receipt_is_not_replayed_by_notification_flush(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0)
        from tests.runtime.test_goal_review_workflow import RecordingOutbound
        class Unknown(RecordingOutbound):
            def send_text(self,*args):super().send_text(*args);raise TimeoutError("synthetic unknown")
        self.f.outbound=Unknown();_,_,at=self.start();from runtime.__main__ import tick
        f=self.f.fixture;tick(f.repository,at,agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.task_event(at+timedelta(seconds=10));tick(f.repository,at+timedelta(seconds=10),agent=self.f.agent,channels=f.channels(self.f.outbound))
        tick(f.repository,at+timedelta(seconds=121),agent=self.f.agent,channels=f.channels(self.f.outbound))
        self.assertEqual(1,len(self.f.outbound.calls))

    def test_zero_cost_budget_blocks_provider_even_with_zero_reservation(self):
        c,_=self.configure(cost_per_day="0",cost_per_call="0")
        _,run,at=self.start();token=c.acquire(run,at)
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,at,"mock","v1")
        self.assertEqual([],c.model_rows(run["run_id"]))

    def test_reapproval_without_policy_does_not_remove_confirmed_limits(self):
        c,_=self.configure()
        p,_=self.f.fixture.reviews.preview_authorization("user-a",self.f.fixture.short_id)
        self.f.fixture.reviews.confirm_authorization("user-a",p)
        self.assertEqual(POLICY,c.policy(self.f.fixture.goal.goal_id))

    def test_control_history_is_owner_scoped_and_keeps_merged_feedback(self):
        c,_=self.configure();event,run,at=self.start();one=self.task_event(at+timedelta(seconds=1))
        from runtime.__main__ import tick
        f=self.f.fixture;tick(f.repository,at+timedelta(seconds=61),agent=self.f.agent,channels=f.channels(self.f.outbound))
        history=c.history("user-a",f.short_id)
        self.assertEqual(2,len(history["events"]))
        self.assertEqual(1,len(history["feedback"]))
        self.assertIsNone(c.history("other-user",f.short_id))

    def test_runner_exception_and_timeout_release_occupancy(self):
        c=self.control()
        from runtime.workflows.runner import WorkflowRunner
        with patch.object(WorkflowRunner,"_run",side_effect=TimeoutError("synthetic execution timeout")):
            with self.assertRaises(TimeoutError):self.f.review()
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_review_leases").fetchone()[0])

    def test_0051_failure_rolls_back_new_tables_and_keeps_old_rows(self):
        import sqlite3
        from runtime.database import connection
        from pathlib import Path
        fixture=GoalReviewWorkflowTests()
        prior=[p for p in connection._files() if p.name<'0051_']
        with patch.object(connection,"_files",return_value=prior):fixture.setUp()
        self.addCleanup(fixture.tearDown)
        old=tuple(fixture.db.execute("SELECT * FROM personal_goals").fetchone())
        original=next(p for p in connection._files() if p.name.startswith('0051_'))
        broken=Path(fixture.temp.name)/original.name
        broken.write_text(original.read_text()+"\nINSERT INTO missing_table VALUES (1);",encoding='utf-8')
        with patch.object(connection,"_files",return_value=[*prior,broken]):
            with self.assertRaises(sqlite3.OperationalError):connection.init_db(fixture.db)
        self.assertEqual(old,tuple(fixture.db.execute("SELECT * FROM personal_goals").fetchone()))
        self.assertFalse(fixture.db.execute("SELECT 1 FROM sqlite_master WHERE name='goal_model_meter'").fetchone())

    def test_model_calls_are_budgeted_during_actual_runner_execution(self):
        c,_=self.configure(merge_seconds=0,review_interval_seconds=0,model_calls_per_day=1)
        from runtime.goals.execution import ProviderReply
        class P:
            calls=0
            def complete(self,*a,**kw):self.calls+=1;return ProviderReply('{}',cost='0.01',currency='USD')
        p=P();client=LLMClient(p)
        original=self.f.agent.invoke
        def invoke(request):
            client.complete_plan({})
            with self.assertRaises(LLMClientError):client.complete_research({})
            return original(request)
        self.f.agent.invoke=invoke
        self.f.review()
        self.assertEqual(1,p.calls)
        rows=self.db.execute("SELECT * FROM goal_model_meter").fetchall()
        self.assertEqual(1,len(rows));self.assertEqual('0.01',rows[0]['actual_cost'])

    def test_two_goals_enter_runner_body_concurrently(self):
        self.test_different_goals_have_independent_occupancy()
        from runtime.workflows.runner import WorkflowRunner
        from runtime.database.repositories import Repository
        rows=self.db.execute("SELECT * FROM goal_review_leases").fetchall()
        for row in rows:self.control().release(row['run_id'],row['token'])
        runs=self.db.execute("SELECT * FROM workflow_runs").fetchall()
        self.assertEqual(2,len(runs))
        at=datetime.fromisoformat(runs[0]['created_at'])+timedelta(seconds=61)
        barrier=threading.Barrier(2);results=[];errors=[]
        def body(runner,event,now):
            barrier.wait(timeout=3)
            run=runner.repository.get_or_create_run(event,now)
            runner.repository.set_run(run['run_id'],'succeeded',now)
            return 'succeeded'
        def execute(row):
            db=connect(self.f.fixture.path)
            try:
                e=db.execute("SELECT * FROM event_inbox WHERE event_id=?",(row['trigger_event_id'],)).fetchone()
                results.append(WorkflowRunner(Repository(db),None,None).run(e,at))
            except Exception as exc:errors.append(str(exc))
            finally:db.close()
        with patch.object(WorkflowRunner,'_run',body):
            workers=[threading.Thread(target=execute,args=(dict(row),)) for row in runs]
            for worker in workers:worker.start()
            for worker in workers:worker.join(timeout=5)
        self.assertFalse(any(w.is_alive() for w in workers));self.assertEqual([],errors)
        self.assertEqual(['succeeded','succeeded'],results)

    def test_different_goals_have_independent_notification_slots(self):
        self.test_different_goals_have_independent_occupancy()
        c=self.control();rows=self.db.execute("SELECT * FROM goal_review_leases").fetchall()
        with transaction(self.db):
            for row in rows:
                self.assertTrue(c.notice_slot(row,self.now))
        self.assertEqual(2,self.db.execute("SELECT count(*) FROM goal_notice_slots").fetchone()[0])

    def test_budget_policy_is_visible_in_authorization_preview(self):
        self.configure()
        from runtime.goals.gateway import GoalGateway
        class Agent:harness=None
        state,text=GoalGateway(Agent(),self.f.fixture.goals)._handle('user-a','预览目标复查授权 '+self.f.fixture.short_id)
        self.assertIn('cost_per_day',text)
        self.assertIn('model_calls_per_day',text)

    def test_pause_preserves_known_fee_currency_and_query_without_authorizing_calls(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        call=c.reserve_model(run,token,at,'mock','v1');c.finish_model(call,'0.03','USD',at)
        self.f.fixture.goals.pause('user-a',self.f.fixture.short_id)
        u=c.usage('user-a',self.f.fixture.short_id,at)
        self.assertEqual(('0.03','USD'),(u['known_cost'],u['currency']))
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,at,'mock','v1')

    def test_billing_above_reserved_bound_stops_even_before_daily_limit(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        call=c.reserve_model(run,token,at,'mock','v1');c.finish_model(call,'0.30','USD',at)
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,at,'mock','v1')
        self.assertEqual('0.30',c.usage('user-a',self.f.fixture.short_id,at)['known_cost'])

    def test_plain_provider_text_is_unknown_cost_not_a_free_call(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        from runtime.goals.execution import execution_scope
        class P:
            calls=0
            def complete(self,*a,**kw):self.calls+=1;return '{}'
        p=P()
        with execution_scope(c,run,token,lambda:at):
            LLMClient(p).complete_plan({})
            with self.assertRaises(LLMClientError):LLMClient(p).complete_plan({})
        self.assertEqual(1,p.calls);self.assertIsNone(c.model_rows(run['run_id'])[0]['actual_cost'])

    def test_historical_unmetered_execution_is_not_assumed_free(self):
        c,_=self.configure();_,run,at=self.start();token=c.acquire(run,at)
        e=self.task_event(at)
        old=self.f.fixture.repository.get_or_create_run(e,at)
        self.f.fixture.repository.set_run(old['run_id'],'running',at)
        self.f.fixture.repository.set_run(old['run_id'],'succeeded',at)
        usage=c.usage('user-a',self.f.fixture.short_id,at)
        self.assertTrue(usage['historical_usage_unknown'])
        self.assertEqual('REVIEW_USAGE_UNKNOWN',c.review_limit(run,at))
        with self.assertRaises(LLMClientError):c.reserve_model(run,token,at,'mock','v1')

    def harness_provider(self, provider):
        from runtime.ai_research import AIResearchCapability, ResearchConnection
        from runtime.harness import Harness, LLMPlanner
        from runtime.harness.gateway import HarnessGateway
        from runtime.harness.store import HarnessStore
        f=self.f.fixture
        due=datetime.fromisoformat(f.repository.one('schedules','schedule_id',f.schedule)['next_run_at'])
        class NoNetwork:
            def get(self,url):raise AssertionError('no research request allowed')
        source=AIResearchCapability(f.repository,ResearchConnection('user-a',self.f.agent.grant_override,'Asia/Shanghai'),
                                   NoNetwork(),clock=lambda:due)
        self.f.agent=HarnessGateway(Harness(LLMPlanner(LLMClient(provider)),ai_research=source,
                                           store=HarnessStore(self.db)),clock=lambda:due)

    def test_budget_denial_is_not_misreported_as_provider_failure(self):
        self.control()
        class P:
            calls=0
            def complete(self,*a,**kw):self.calls+=1;return '{}'
        p=P();self.harness_provider(p);self.f.review()
        self.assertEqual(0,p.calls)
        self.assertIn('BUDGET_CONFIGURATION_REQUIRED',self.f.detail())

    def test_model_limit_has_actionable_feedback_before_provider(self):
        self.configure(merge_seconds=0,model_calls_per_day=0)
        class P:
            def complete(self,*a,**kw):raise AssertionError('model budget must prevent call')
        self.harness_provider(P());self.f.review()
        self.assertIn('MODEL_CALL_LIMIT',self.f.detail())
        self.assertIn('预算',self.f.detail())

    def test_real_provider_failure_under_confirmed_budget_retains_original_reason(self):
        self.configure(merge_seconds=0)
        class P:
            calls=0
            def complete(self,*a,**kw):self.calls+=1;raise RuntimeError('SECRET untrusted provider error')
        p=P();self.harness_provider(p);self.f.review()
        self.assertEqual(1,p.calls);self.assertIn('provider_unavailable',self.f.detail())
        self.assertNotIn('SECRET',self.f.detail())
