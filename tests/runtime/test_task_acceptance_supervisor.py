"""One-shot acceptance gate: encrypted callbacks, temporary SQLite, no live IO."""
from datetime import datetime, timedelta, timezone
import importlib
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.runtime import test_natural_task_creation as fixtures
from tests.runtime import test_wecom_adapter as protocol
from runtime.conversation.wecom import VerifiedWeComText
from runtime.conversation.wecom_callback import WeComCallbackApp, WeComCallbackService


class Clock:
    def __init__(self):
        self.start = datetime.now(timezone.utc).replace(microsecond=0)
        self.elapsed = 0
        self.wall_shift = 0

    def wall(self): return self.start + timedelta(seconds=self.elapsed + self.wall_shift)
    def monotonic(self): return float(self.elapsed)


class TaskAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.NaturalTaskCreationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.db, self.scope = self.f.db, self.f.scope
        self.phone_before_gate('当前模式')
        self.session = self.db.execute("SELECT harness_session_ref FROM conversation_sessions WHERE channel='wecom' AND sender_ref='alice'").fetchone()[0]
        self.m = importlib.import_module('runtime.release.task_acceptance')
        self.clock = Clock()
        self.journal = self.m.TrialJournal(self.f.f.path.parent / 'trial.jsonl', secrets=('synthetic-secret-value', 'alice'))
        self.trial = self.m.TaskTrial(self.f.f.path, user_ref='user', sender_ref='alice',
            session_id=self.session, project_id=self.f.f.a.project_id, goal_id=self.f.goal.goal_id,
            journal=self.journal, clock=self.clock, start_at=self.clock.start, start_monotonic=0)
        self.service = WeComCallbackService(self.f.f.service.adapter, self.f.f.service.deliveries,
            self.f.f.service.gateway_factory, admission=self.trial)
        self.app = WeComCallbackApp(self.service)
        self.f.f.outbound.calls.clear()

    def phone_before_gate(self, text): return self.f.phone(text)

    def callback(self, text, *, mid=None, sender='alice', created=None, process=True):
        with patch.object(protocol.time, 'time', return_value=(created or self.clock.wall()).timestamp()):
            query, body = self.f.f.protocol.callback(text=text, msg_id=mid or uuid4().hex, sender=sender)
        status = self.f.f.protocol.call_app(self.app, 'POST', query, body)[0]
        if process: self.service.process_one()
        return status

    def count(self): return self.db.execute('SELECT COUNT(*) FROM personal_goal_tasks').fetchone()[0]
    def preview(self):
        for i, text in enumerate(self.m.INPUTS[:3]):
            self.clock.elapsed = 10 + i * 10
            self.assertEqual('200 OK', self.callback(text))
        self.assertEqual(3, self.trial.phase)
        self.assertEqual(0, self.count())

    def events(self):
        return [json.loads(x) for x in self.journal.path.read_text(encoding='utf-8').splitlines()]

    def test_normal_four_steps_create_exactly_one_planned_task(self):
        goal0 = dict(self.db.execute('SELECT * FROM personal_goals WHERE goal_id=?', (self.f.goal.goal_id,)).fetchone())
        self.preview()
        self.clock.elapsed = 40
        self.callback('确认')
        self.assertEqual(1, self.count())
        task = self.db.execute('SELECT * FROM personal_goal_tasks').fetchone()
        self.assertEqual(('user', self.f.goal.goal_id, 'planned', 'required'),
                         (task['user_ref'], task['goal_id'], task['status'], task['necessity']))
        self.assertEqual(self.m.SUCCESS_CRITERIA, task['success_criteria'])
        self.assertEqual(goal0, dict(self.db.execute('SELECT * FROM personal_goals WHERE goal_id=?', (self.f.goal.goal_id,)).fetchone()))
        self.assertTrue(self.trial.complete)
        for t in ['goal_task_milestones', 'project_task_executions', 'project_task_model_budgets', 'codex_executions']:
            self.assertEqual(0, self.db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0])
        self.f.launch.assert_not_called()

    def test_default_service_has_no_gate_and_keeps_existing_behavior(self):
        self.assertIsNone(self.f.f.service.admission)
        self.f.phone('我现在有哪些目标')
        self.assertEqual(0, self.count())

    def test_old_confirmation_rejected_before_claim(self):
        self.callback('确认', created=self.clock.start-timedelta(seconds=1))
        self.assertTrue(self.trial.stopped)
        self.assertEqual([], self.f.f.outbound.calls)
        self.assertEqual(0, self.count())

    def test_old_confirmation_cannot_consume_new_pending(self):
        self.preview()
        before = self.f.f.approval()
        self.clock.elapsed = 40
        self.callback('确认', created=self.clock.start-timedelta(seconds=1))
        self.assertEqual(before, self.f.f.approval())
        self.assertEqual(0, self.count())

    def test_duplicate_message_id_is_rejected_without_second_claim(self):
        self.callback(self.m.INPUTS[0], mid='one-message')
        before = self.db.execute('SELECT COUNT(*) FROM wecom_deliveries').fetchone()[0]
        self.callback(self.m.INPUTS[0], mid='one-message')
        self.assertEqual(before, self.db.execute('SELECT COUNT(*) FROM wecom_deliveries').fetchone()[0])
        self.assertEqual(1, len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)

    def test_known_historical_message_id_is_rejected(self):
        oldid = self.db.execute("SELECT message_id FROM wecom_deliveries ORDER BY rowid LIMIT 1").fetchone()[0]
        self.callback(self.m.INPUTS[0], mid=oldid)
        self.assertTrue(self.trial.stopped)
        self.assertEqual([], self.f.f.outbound.calls)

    def test_wrong_known_sender_rejected_before_claim(self):
        before = self.db.execute('SELECT COUNT(*) FROM wecom_deliveries').fetchone()[0]
        self.callback(self.m.INPUTS[0], sender='bob')
        self.assertEqual(before, self.db.execute('SELECT COUNT(*) FROM wecom_deliveries').fetchone()[0])
        self.assertTrue(self.trial.stopped)

    def test_bad_signature_stops_listener_gate_and_records_exception(self):
        query, body = self.f.f.protocol.callback(text=self.m.INPUTS[0])
        query['msg_signature'] = 'invalid'
        self.assertEqual('401 Unauthorized', self.f.f.protocol.call_app(self.app, 'POST', query, body)[0])
        self.assertTrue(self.trial.stopped)
        self.assertTrue(any(x['event']=='exception' and x['component']=='listener' for x in self.events()))

    def test_out_of_stage_confirmation_rejected(self):
        self.callback('确认')
        self.assertTrue(self.trial.stopped)
        self.assertEqual(0, self.count())

    def test_future_creation_time_rejected(self):
        self.callback(self.m.INPUTS[0], created=self.clock.wall()+timedelta(seconds=3))
        self.assertTrue(self.trial.stopped)

    def test_creation_time_must_match_received_at(self):
        msg = VerifiedWeComText('bad-time', 'alice', self.m.INPUTS[0], self.clock.wall().isoformat(),
                                int(self.clock.wall().timestamp())-1)
        self.assertFalse(self.trial.admit(msg))

    def test_missing_creation_time_rejected_only_when_gate_enabled(self):
        msg = VerifiedWeComText('missing-time', 'alice', self.m.INPUTS[0], self.clock.wall().isoformat())
        self.assertFalse(self.trial.admit(msg))

    def test_queued_request_rechecked_before_business_processing(self):
        self.clock.elapsed = 10
        self.callback(self.m.INPUTS[0], process=False)
        self.clock.elapsed = 181
        self.service.process_one()
        self.assertTrue(self.trial.stopped)
        self.assertEqual([], self.f.f.outbound.calls)

    def test_criteria_after_cutoff_creates_no_approval(self):
        self.callback(self.m.INPUTS[0]); self.callback(self.m.INPUTS[1])
        self.clock.elapsed = 150
        self.callback(self.m.INPUTS[2])
        self.assertTrue(self.trial.stopped)
        self.assertIsNone(self.f.f.approval())

    def test_queued_criteria_past_cutoff_creates_no_approval(self):
        self.callback(self.m.INPUTS[0]); self.callback(self.m.INPUTS[1])
        self.clock.elapsed = 149
        self.callback(self.m.INPUTS[2], process=False)
        self.clock.elapsed = 151
        self.service.process_one()
        self.assertIsNone(self.f.f.approval())

    def test_preview_deadline_stops_without_offering_confirmation(self):
        self.clock.elapsed = 180
        self.assertFalse(self.trial.tick())
        self.assertTrue(self.trial.stopped)
        self.assertEqual([], self.f.f.outbound.calls)

    def test_late_preview_receipt_never_opens_confirmation(self):
        self.callback(self.m.INPUTS[0]); self.callback(self.m.INPUTS[1])
        original = self.f.f.outbound.send_text
        def delayed(*args):
            original(*args)
            self.clock.elapsed = 181
        with patch.object(self.f.f.outbound, 'send_text', side_effect=delayed):
            self.callback(self.m.INPUTS[2])
        self.assertTrue(self.trial.stopped)
        self.assertEqual(2, self.trial.phase)
        self.callback('确认')
        self.assertEqual(0, self.count())

    def test_confirmation_after_240_seconds_rejected(self):
        self.preview(); before = self.f.f.approval()
        self.clock.elapsed = 240
        self.callback('确认')
        self.assertEqual(0, self.count()); self.assertEqual(before, self.f.f.approval())

    def test_wall_clock_rollback_cannot_extend_monotonic_window(self):
        self.clock.elapsed = 301; self.clock.wall_shift = -100
        self.assertFalse(self.trial.tick())

    def test_approval_expiry_still_rejects_confirmation(self):
        self.preview()
        self.db.execute("UPDATE natural_control_approvals SET expires_at=? WHERE session_id=?",
            ((datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(),self.session))
        self.callback('确认')
        self.assertEqual(0,self.count())
        self.assertEqual('pending',self.f.f.approval()['status'])

    def test_project_change_rejects_without_consuming_approval(self):
        self.preview(); before = self.f.f.approval()
        self.scope.select('user',self.f.f.b.project_id)
        self.callback('确认')
        self.assertEqual(0,self.count()); self.assertEqual(before,self.f.f.approval())

    def test_same_code_cannot_be_consumed_again(self):
        self.preview(); self.callback('确认'); before=self.f.f.approval()
        self.callback('确认')
        self.assertEqual(1,self.count()); self.assertEqual(before,self.f.f.approval())

    def test_operational_error_records_listener_traceback_and_sqlite_fields(self):
        def broken():
            self.db.execute('SELECT * FROM nonexistent_for_trial')
        self.service.gateway_factory=broken
        with self.assertRaises(sqlite3.OperationalError): self.callback(self.m.INPUTS[0])
        events=[x for x in self.events() if x['event']=='exception']
        self.assertEqual('listener',events[0]['component'])
        self.assertEqual('OperationalError',events[0]['exception_type'])
        self.assertEqual('SQLITE_ERROR',events[0]['sqlite_errorname'])
        self.assertIn('Traceback',events[0]['traceback'])
        self.assertIn('broken',events[0]['traceback'])
        self.assertTrue(self.trial.stopped)

    def test_parent_error_records_redacted_message_and_complete_stack(self):
        try: raise sqlite3.OperationalError('synthetic-secret-value token=hidden-value')
        except sqlite3.OperationalError as exc:
            self.journal.exception('parent','observe_task',exc,elapsed=123)
        row=self.events()[-1]
        self.assertEqual('parent',row['component']); self.assertEqual('observe_task',row['stage'])
        self.assertIn('Traceback',row['traceback']); self.assertIn('sqlite_errorcode',row)
        raw=self.journal.path.read_text(encoding='utf-8')
        self.assertNotIn('synthetic-secret-value',raw); self.assertNotIn('hidden-value',raw)

    def test_abnormal_exit_leaves_sending_and_disallows_replay(self):
        self.f.f.outbound.failure='crash'
        with self.assertRaises(SystemExit): self.callback(self.m.INPUTS[0],mid='crashed-send')
        self.assertTrue(self.trial.stopped)
        self.assertEqual('sending',self.f.f.delivery('crashed-send')['status'])
        self.callback(self.m.INPUTS[0],mid='crashed-send')
        self.assertEqual(1,len(self.f.f.outbound.calls)); self.assertEqual(0,self.count())

    def test_unknown_send_preserved_no_retry(self):
        self.f.f.outbound.failure='unknown'
        with self.assertLogs('runtime.conversation.wecom_callback',level='ERROR'):
            self.callback(self.m.INPUTS[0],mid='unknown-send')
        self.assertTrue(self.trial.stopped)
        self.assertEqual('unknown',self.f.f.delivery('unknown-send')['status'])
        self.callback(self.m.INPUTS[0],mid='unknown-send')
        self.assertEqual(1,len(self.f.f.outbound.calls))

    def test_eventless_tick_does_not_query_database(self):
        with patch.object(self.trial,'observe',side_effect=AssertionError('no polling SQL')):
            self.assertTrue(self.trial.tick())

    def test_concurrent_duplicate_cannot_admit_two_messages(self):
        msg=VerifiedWeComText('concurrent','alice',self.m.INPUTS[0],self.clock.wall().isoformat(),int(self.clock.wall().timestamp()))
        results=[]
        threads=[threading.Thread(target=lambda:results.append(self.trial.admit(msg))) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(1,results.count(True))

    def test_second_sender_cannot_confirm_valid_approval(self):
        self.preview(); before=self.f.f.approval()
        self.callback('确认',sender='bob')
        self.assertEqual(0,self.count());self.assertEqual(before,self.f.f.approval())

    def test_new_trial_rejects_existing_effective_pending_approval(self):
        self.preview()
        with self.assertRaises(ValueError):
            self.m.TaskTrial(self.f.f.path,user_ref='user',sender_ref='alice',session_id=self.session,
                project_id=self.f.f.a.project_id,goal_id=self.f.goal.goal_id,journal=self.journal,
                clock=self.clock,start_at=self.clock.start,start_monotonic=0)

    def test_preview_business_result_past_deadline_is_not_sent(self):
        self.callback(self.m.INPUTS[0]);self.callback(self.m.INPUTS[1])
        gateway=self.service.gateway_factory()
        receive=gateway.receive
        def delayed(*args):
            result=receive(*args)
            self.clock.elapsed=181
            return result
        with patch.object(gateway,'receive',side_effect=delayed):
            self.service._gateway_local.gateway=gateway
            self.callback(self.m.INPUTS[2])
        self.assertEqual(2,len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)

    def test_preview_ready_keeps_at_least_120_seconds(self):
        self.preview()
        row=[r for r in self.events() if r['event']=='step_sent' and r['phase']==2][0]
        self.assertGreaterEqual(row['remaining'],120)

    def test_launcher_without_enable_flag_never_starts_process(self):
        with patch.object(self.m.subprocess,'Popen') as spawn:
            with self.assertRaises(SystemExit):self.m.main([])
        spawn.assert_not_called()

    def test_trial_cannot_be_attached_to_model_enabled_app(self):
        from runtime.conversation.wecom_dev import create_app
        with self.assertRaises(ValueError):
            create_app(self.f.f.path,None,control_only=True,models_path=self.journal.path,
                       wecom_config=self.f.f.protocol.config,admission=self.trial)

    def test_parent_monitor_deadline_terminates_only_owned_process(self):
        from unittest.mock import Mock
        proc=Mock();proc.poll.return_value=None
        self.clock.elapsed=301
        self.m.watch_process(proc,self.journal,self.journal.path.parent/'empty-child.jsonl',
                             start=0,clock=self.clock,pause=lambda _:None)
        proc.terminate.assert_called_once_with()

    def test_parent_monitor_sql_error_is_not_retried(self):
        from unittest.mock import Mock
        proc=Mock();proc.poll.return_value=None
        def broken(_):self.db.execute('SELECT * FROM missing_parent_table')
        with patch.object(self.m,'read_events',side_effect=broken) as read:
            with self.assertRaises(sqlite3.OperationalError):
                self.m.watch_process(proc,self.journal,self.journal.path,start=0,
                                     clock=self.clock,pause=lambda _:None)
        self.assertEqual(1,read.call_count)

    def test_context_state_change_cannot_reuse_preview(self):
        self.preview();before=self.f.f.approval()
        self.scope.create('user','New unrelated metadata')
        self.callback('确认')
        self.assertEqual(0,self.count());self.assertEqual(before,self.f.f.approval())

    def test_sent_status_is_verified_before_opening_confirmation(self):
        self.callback(self.m.INPUTS[0]);self.callback(self.m.INPUTS[1])
        with patch.object(self.service.deliveries,'mark_sent',return_value=None):
            self.callback(self.m.INPUTS[2])
        self.assertTrue(self.trial.stopped)
        self.assertEqual(2,self.trial.phase)
        self.assertEqual(0,self.count())

    def test_parent_main_captures_real_sql_error_without_retry_or_live_child(self):
        from types import SimpleNamespace
        sid='S-1-5-21-111-222-333-1001'
        binding=self.journal.path.parent/'binding.json'
        binding.write_text(json.dumps({'windows_sid':sid,'user_ref':'user'}),encoding='utf-8')
        audit=self.journal.path.parent/'parent-run'
        class Process:
            pid=424242
            returncode=None
            def poll(self):return self.returncode
            def terminate(self):self.returncode=-1
            def wait(self,**kwargs):return self.returncode
        proc=Process()
        def broken(*args,**kwargs):self.db.execute('SELECT * FROM absent_parent_probe')
        with patch('runtime.cli.__main__.windows_sid',return_value=sid), \
             patch.object(self.m.subprocess,'run',return_value=SimpleNamespace(stdout='{"ports":0,"services":0}')), \
             patch.object(self.m.subprocess,'Popen',return_value=proc) as spawn, \
             patch.object(self.m,'watch_process',side_effect=broken) as watch:
            code=self.m.main(['--enable-task-acceptance','--db',str(self.f.f.path),
                '--binding',str(binding),'--audit-dir',str(audit),'--user','user',
                '--session',self.session,'--project',self.f.f.a.project_id,'--goal',self.f.goal.goal_id,
                '--expect-goal-revision',str(self.f.goals.get('user',self.f.goal.goal_id[:8]).revision)])
        self.assertEqual(1,code);self.assertEqual(1,spawn.call_count);self.assertEqual(1,watch.call_count)
        events=[json.loads(s) for s in (audit/'parent-events.jsonl').read_text(encoding='utf-8').splitlines()]
        event=next(e for e in events if e['event']=='exception')
        self.assertEqual(('parent','observe_listener','OperationalError','SQLITE_ERROR'),
                         (event['component'],event['stage'],event['exception_type'],event['sqlite_errorname']))
        self.assertIn('broken',event['traceback']);self.assertEqual(0,self.count())

    def test_expected_goal_revision_mismatch_blocks_before_business(self):
        with self.assertRaises(ValueError):
            self.m.TaskTrial(self.f.f.path,user_ref='user',sender_ref='alice',session_id=self.session,
                project_id=self.f.f.a.project_id,goal_id=self.f.goal.goal_id,journal=self.journal,
                clock=self.clock,expected_revision=self.f.goals.get('user',self.f.goal.goal_id[:8]).revision+1)

    def test_real_control_only_factory_receives_opt_in_gate_without_start(self):
        from dataclasses import replace
        from runtime.conversation.wecom_dev import create_app
        config=replace(self.f.f.protocol.config,sender_users={'alice':'user'})
        app,service=create_app(self.f.f.path,None,control_only=True,wecom_config=config,admission=self.trial)
        self.assertIs(self.trial,service.admission)
        self.assertIsNone(service._worker)

    def test_disabled_launcher_with_complete_arguments_cannot_spawn(self):
        with patch.object(self.m.subprocess,'Popen') as spawn:
            with self.assertRaises(SystemExit):
                self.m.main(['--db',str(self.f.f.path),'--binding',str(self.journal.path),
                    '--audit-dir',str(self.journal.path.parent/'disabled'),'--user','user','--session',self.session,
                    '--project',self.f.f.a.project_id,'--goal',self.f.goal.goal_id,'--expect-goal-revision','5'])
        spawn.assert_not_called()

    def test_goal_revision_five_with_planned_milestone_stays_unchanged(self):
        from runtime.goals.store import GoalStore
        from runtime.goals.progress import GoalProgressStore
        self.scope.select('user',self.f.f.b.project_id)
        goals=GoalStore(self.db,self.f.f.b.project_id)
        g=goals.create('user','Synthetic homepage reliability')
        for field,value in [('success_criteria','离线测试可核验'),('deadline_note','无期限'),('review_rhythm','手动复查')]:
            goals.set_field('user',g.goal_id[:8],field,value)
        milestone=GoalProgressStore(self.db,goals).add('user',g.goal_id[:8],'工程质量','完整日志和人工验收')
        goals.confirm('user',g.goal_id[:8])
        original=dict(self.db.execute('SELECT * FROM personal_goals WHERE goal_id=?',(g.goal_id,)).fetchone())
        self.assertEqual(5,original['revision'])
        self.trial=self.m.TaskTrial(self.f.f.path,user_ref='user',sender_ref='alice',session_id=self.session,
            project_id=self.f.f.b.project_id,goal_id=g.goal_id,journal=self.journal,
            clock=self.clock,start_at=self.clock.start,start_monotonic=0,expected_revision=5)
        self.service.admission=self.trial
        self.preview();self.callback('确认')
        self.assertEqual(1,self.count())
        self.assertEqual(original,dict(self.db.execute('SELECT * FROM personal_goals WHERE goal_id=?',(g.goal_id,)).fetchone()))
        self.assertEqual('planned',self.db.execute('SELECT status FROM goal_milestones WHERE milestone_id=?',(milestone.milestone_id,)).fetchone()[0])
        self.assertEqual(0,self.db.execute('SELECT COUNT(*) FROM goal_task_milestones').fetchone()[0])

    def test_delivery_claim_sql_error_is_recorded_before_queueing(self):
        with patch.object(self.service.deliveries,'claim',side_effect=sqlite3.OperationalError('synthetic claim failure')):
            with self.assertRaises(sqlite3.OperationalError):self.callback(self.m.INPUTS[0])
        self.assertTrue(self.trial.stopped)
        self.assertTrue(any(e['event']=='exception' and e['stage']=='callback_claim' for e in self.events()))
        self.assertEqual(0,self.count())

    def test_full_queue_records_failure_without_automatic_replay(self):
        for _ in range(100):self.service._queue.put_nowait(None)
        self.assertEqual('503 Service Unavailable',self.callback(self.m.INPUTS[0],process=False))
        self.assertTrue(self.trial.stopped)
        self.assertTrue(any(e['event']=='exception' and e['stage']=='callback_queue' for e in self.events()))
        self.assertEqual(0,self.count())

    def test_redaction_preserves_numeric_json_fields(self):
        journal=self.m.TrialJournal(self.journal.path.parent/'numeric.jsonl',secrets=('1',))
        journal.record('probe',phase=1,message='1')
        data=json.loads(journal.path.read_text(encoding='utf-8'))
        self.assertEqual(1,data['phase']);self.assertEqual('[REDACTED]',data['message'])

    def test_second_precision_cannot_admit_message_from_before_start(self):
        self.trial.start_at=self.clock.start+timedelta(microseconds=500000)
        self.clock.elapsed=1
        self.callback(self.m.INPUTS[0],created=self.clock.start)
        self.assertTrue(self.trial.stopped)
        self.assertEqual([],self.f.f.outbound.calls)
