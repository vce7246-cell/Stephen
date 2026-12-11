"""Offline release wiring and fail-closed startup checks."""

import json
import subprocess
import tempfile
import unittest
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runtime.calendar.google_connect import client_binding_ref
from runtime.credentials.google_oauth import CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE
from runtime.conversation.wecom_dev import create_app
from runtime.workflows.personal_briefing_dev import _active_capabilities
from runtime.credentials.contracts import CredentialMetadataV1, CredentialUseV1
from runtime.credentials.google_oauth import CALENDAR_SCOPE, GMAIL_SCOPE, OIDC_SCOPE
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db
from runtime.gmail.google_connect import client_binding_ref as gmail_binding
from runtime.release import preflight
from runtime.release.instance import single_instance
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE
from runtime.tool_adapters.google_gmail import GMAIL_BINDING
from runtime.tool_adapters.google_gmail import GMAIL_READ_SCOPE
from tests.runtime.test_personal_tasks import wecom_config


class FakeStore:
    def has(self, ref, revision):
        return revision == 2 and ref in {'calendar-credential', 'gmail-credential',
                                         'calendar-write-credential'}

    def access_token(self, ref, revision):
        return 'fake-access'

    def refresh_token(self, ref, revision):
        if not self.has(ref, revision):
            raise ValueError('unknown credential')
        return 'fake-refresh'


class FakeModel:
    def complete_plan(self, request):
        raise AssertionError('offline wiring must not call a model')

    def complete_response(self, request):
        raise AssertionError('offline wiring must not call a model')


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.db = connect(self.path)
        init_db(self.db)
        self.proxy_config = Path(self.temp.name) / 'config.toml'
        self.proxy_config.write_text('host = "127.0.0.1"\nport = 8317\n')
        now = datetime.now(timezone.utc)
        self.now = now
        grants = (
            (preflight.GRANTS['research'], 'daily-ai-research-briefing',
             {'version': 1, 'capabilities': ['ai-research-search', 'ai-research-read'],
              'source_catalog_version': '2', 'sources': [
                  'github-transformers', 'blog-huggingface', 'blog-pytorch']}, []),
            (preflight.GRANTS['calendar'], 'daily-calendar-briefing',
             {'version': 1, 'capabilities': ['calendar-read'], 'accounts': ['google-sub'],
              'calendars': ['primary']}, ['mock']),
            (preflight.GRANTS['gmail'], 'interactive-gmail-read',
             {'version': 1, 'capabilities': ['gmail-read'], 'accounts': ['google-sub'],
              'mailboxes': ['inbox']}, []),
            (preflight.GRANTS['task'], 'personal-task-reminder',
             {'version': 1, 'capabilities': ['task-manage']}, ['wecom']),
            (preflight.GRANTS['briefing'], 'daily-personal-briefing',
             {'version': 1, 'capabilities': []}, ['wecom']),
        )
        for grant_id, workflow, scope, channels in grants:
            self.db.execute("""INSERT INTO automation_grants
                (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                 status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
                (grant_id, workflow, 'user', json.dumps(scope),
                 json.dumps({'version': 1, 'channels': channels}), 'Asia/Shanghai',
                 (now - timedelta(hours=1)).isoformat(timespec='seconds'),
                 (now + timedelta(hours=2)).isoformat(timespec='seconds'),
                 now.isoformat(timespec='seconds'), now.isoformat(timespec='seconds'),
                 now.isoformat(timespec='seconds')))
        metadata = CredentialMetadataRepository(self.db)
        for ref, binding, provider, scopes in (
            ('calendar-credential', client_binding_ref('desktop-id'),
             'google-calendar-events-list/v3', (CALENDAR_SCOPE, OIDC_SCOPE)),
            ('gmail-credential', gmail_binding('desktop-id'), GMAIL_BINDING,
             (GMAIL_SCOPE, OIDC_SCOPE))):
            metadata.create(CredentialMetadataV1(
                ref, 'google', 'user', 'google-sub', binding, provider, scopes, 'active',
                now + timedelta(hours=1), None, 2, now, now))

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_one_gateway_registers_only_existing_read_and_task_tools(self):
        with patch('runtime.conversation.wecom_dev.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.conversation.wecom_dev.model_client', return_value=FakeModel()), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            _, service = create_app(self.path, preflight.GRANTS['research'],
                                    preflight.GRANTS['calendar'], preflight.GRANTS['gmail'],
                                    preflight.GRANTS['task'])
            gateway = service.gateway_factory()
        try:
            harness = gateway.agent.harness
            self.assertEqual({'calendar.read', 'gmail.read', 'gmail.body', 'gmail.attachment',
                              'ai_research.search',
                              'task.create', 'task.list', 'task.complete', 'task.cancel', 'task.defer'},
                             set(harness._bindings))
            self.assertIsNotNone(gateway.agent.store)
            session_id = gateway.agent.create_session('user')
            help_reply = gateway.agent.interactive(session_id, 'user', '我现在能请求什么？')
            self.assertEqual('completed', help_reply.state)
            self.assertIn('日程：', help_reply.text)
            self.assertIn('邮件：', help_reply.text)
            self.assertIn('研究：', help_reply.text)
            self.assertIn('待办：', help_reply.text)
            self.assertIn('目前不支持发送邮件', help_reply.text)
        finally:
            gateway.agent.harness.store.db.close()

    def test_preflight_is_read_only_and_stale_schedule_blocks_runner(self):
        before = self.db.total_changes
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            self.assertTrue(preflight.inspect(self.path, probe_model=False)['ready'])
            self.db.execute("""INSERT INTO schedules
                (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
                 timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
                 VALUES ('old','daily-personal-briefing','1',?,'daily@09:00',
                 'Asia/Shanghai',1,?,'run-once','forbid-overlap',?,?)""",
                 (preflight.GRANTS['briefing'],
                  (self.now - timedelta(days=1)).isoformat(timespec='seconds'),
                  self.now.isoformat(timespec='seconds'), self.now.isoformat(timespec='seconds')))
            self.assertFalse(preflight.inspect(self.path, runner=True, probe_model=False)['ready'])
        self.assertEqual(before + 1, self.db.total_changes)

    def test_paused_briefing_does_not_hide_missing_grant_or_pending_event(self):
        stamp = self.now.isoformat(timespec='seconds')
        self.db.execute("""INSERT INTO schedules
            (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
             timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
            VALUES ('paused','daily-personal-briefing','1',?,'daily@09:00',
                    'Asia/Shanghai',0,?,'run-once','forbid-overlap',?,?)""",
            (preflight.GRANTS['briefing'],
             (self.now - timedelta(days=1)).isoformat(timespec='seconds'), stamp, stamp))
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            before = self.db.total_changes
            self.assertTrue(preflight.inspect(self.path, runner=True, probe_model=False)['ready'])
            self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?",
                            (preflight.GRANTS['briefing'],))
            revoked = preflight.inspect(self.path, runner=True, probe_model=False)
            self.assertIn('Daily Briefing Grant unavailable', revoked['errors'])
            self.db.execute("UPDATE automation_grants SET status='active' WHERE grant_id=?",
                            (preflight.GRANTS['briefing'],))
            self.db.execute("""INSERT INTO event_inbox
                (event_id,event_type,source,schedule_id,deduplication_key,occurred_at,
                 received_at,data_classification,processing_status)
                VALUES ('pending','schedule.due','scheduler','paused','pending-key',?,?,
                        'internal','pending')""", (stamp, stamp))
            pending = preflight.inspect(self.path, runner=True, probe_model=False)
            self.assertIn('past-due schedule or pending event blocks runner', pending['errors'])
            self.assertEqual(before + 3, self.db.total_changes)

    def test_preflight_warns_before_grant_expiry_without_renewing_it(self):
        far_expiry = (self.now + timedelta(days=30)).isoformat(timespec='seconds')
        near_expiry = (self.now + timedelta(days=3)).isoformat(timespec='seconds')
        self.db.execute("UPDATE automation_grants SET expires_at=?", (far_expiry,))
        self.db.execute("UPDATE automation_grants SET expires_at=? WHERE grant_id=?",
                        (near_expiry, preflight.GRANTS['task']))
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            result = preflight.inspect(self.path, probe_model=False)
        self.assertTrue(result['ready'], result['errors'])
        self.assertEqual(1, len(result['warnings']))
        self.assertIn('task Grant expires at', result['warnings'][0])
        self.assertEqual(near_expiry, self.db.execute(
            "SELECT expires_at FROM automation_grants WHERE grant_id=?",
            (preflight.GRANTS['task'],)).fetchone()[0])

    def test_preflight_reports_expired_google_access_separately_from_grant(self):
        self.db.execute("UPDATE credential_metadata SET access_expires_at=? WHERE provider='google'",
                        ((self.now - timedelta(minutes=1)).isoformat(),))
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            result = preflight.inspect(self.path, probe_model=False)
        self.assertIn('Calendar: access expired; refresh required', result['errors'])
        self.assertIn('Gmail: access expired; refresh required', result['errors'])
        self.assertFalse(any('Grant denied' in error for error in result['errors']))

    def test_expired_access_is_deferred_to_broker_for_runner_and_listener(self):
        self.db.execute("""INSERT INTO automation_grants
            (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
             status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ('wecom-calendar-write', 'interactive-calendar-write', 'user',
             json.dumps({'version': 1, 'capabilities': ['calendar-create', 'calendar-update'],
                         'accounts': ['google-sub'], 'calendars': ['primary']}),
             json.dumps({'version': 1, 'channels': []}), 'Asia/Shanghai',
             (self.now - timedelta(hours=1)).isoformat(timespec='seconds'),
             (self.now + timedelta(hours=2)).isoformat(timespec='seconds'),
             self.now.isoformat(timespec='seconds'), self.now.isoformat(timespec='seconds'),
             self.now.isoformat(timespec='seconds')))
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1(
            'calendar-write-credential', 'google', 'user', 'google-sub',
            client_binding_ref('desktop-id'), CALENDAR_WRITE_BINDING,
            (CALENDAR_WRITE_SCOPE, OIDC_SCOPE), 'active',
            self.now + timedelta(hours=1), None, 2, self.now, self.now))
        self.db.execute("UPDATE credential_metadata SET access_expires_at=? WHERE provider='google'",
                        ((self.now - timedelta(hours=12)).isoformat(),))
        before = self.db.total_changes
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WeComConfig.from_environment',
                       return_value=wecom_config()), patch(
                       'runtime.conversation.wecom_dev.model_client', return_value=FakeModel()), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch(
                       'runtime.conversation.wecom_dev.GoogleOAuthBroker.acquire',
                       side_effect=AssertionError('construction must not refresh')), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            self.assertTrue(preflight.inspect(
                self.path, runner=True, probe_model=False, calendar_write=True)['ready'])
            args = SimpleNamespace(calendar_grant_id=preflight.GRANTS['calendar'],
                                   gmail_grant_id=preflight.GRANTS['gmail'],
                                   research_grant_id=None)
            calendar, gmail, _ = _active_capabilities(self.db, 'user', args, None)
            self.assertIsNotNone(calendar)
            self.assertIsNotNone(gmail)
            _, service = create_app(self.path, preflight.GRANTS['research'],
                                    preflight.GRANTS['calendar'], preflight.GRANTS['gmail'],
                                    calendar_write_grant_id='wecom-calendar-write')
            gateway = service.gateway_factory()
            try:
                self.assertIn('calendar.read', gateway.agent.harness._bindings)
                self.assertIn('gmail.read', gateway.agent.harness._bindings)
                self.assertIn('calendar.create', gateway.agent.harness._bindings)
            finally:
                gateway.agent.harness.store.db.close()
        self.assertEqual(before, self.db.total_changes)

    def test_runner_overnight_refresh_persists_without_replacing_refresh_token(self):
        class RotatingStore:
            def __init__(self):
                self.records = {(ref, 2): ('old-access', 'retained-refresh') for ref in
                                ('calendar-credential', 'gmail-credential')}

            def has(self, ref, revision):
                return (ref, revision) in self.records

            def refresh_token(self, ref, revision):
                return self.records[(ref, revision)][1]

            def put(self, ref, revision, access, refresh):
                if (ref, revision) in self.records:
                    raise FileExistsError()
                self.records[(ref, revision)] = (access, refresh)

            @contextmanager
            def refresh_lock(self, ref):
                yield

        store = RotatingStore()
        self.db.execute("UPDATE credential_metadata SET access_expires_at=? WHERE provider='google'",
                        ((self.now - timedelta(hours=12)).isoformat(),))
        args = SimpleNamespace(calendar_grant_id=preflight.GRANTS['calendar'],
                               gmail_grant_id=preflight.GRANTS['gmail'],
                               research_grant_id=None)
        calls = []

        def refresh(exchange, token):
            calls.append('refresh')
            return 'new-access', None, 3600, None

        with patch('runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                   return_value=store), patch(
                       'runtime.credentials.google_oauth.GoogleCodeExchange.refresh', refresh), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            calendar, gmail, _ = _active_capabilities(self.db, 'user', args, None)
            self.assertEqual([], calls)
            for capability, resource, scope in ((calendar, 'primary', CALENDAR_SCOPE),
                                                (gmail, 'inbox', GMAIL_SCOPE)):
                connection = capability.connection
                metadata = CredentialMetadataRepository(self.db).read(connection.credential_ref)
                use = CredentialUseV1(
                    metadata.credential_ref, 'user', metadata.account_ref, 'google',
                    metadata.client_binding_ref, metadata.provider_binding_ref, (scope,),
                    resource, 'isolated-read', connection.grant_ref,
                    self.now + timedelta(minutes=10))
                self.assertEqual(3, capability.broker.acquire(use).binding_revision)
                self.assertEqual('retained-refresh', store.records[(metadata.credential_ref, 3)][1])
            self.assertEqual(2, len(calls))
            with closing(connect(self.path)) as restarted:
                fresh_calendar, fresh_gmail, _ = _active_capabilities(
                    restarted, 'user', args, None)
                self.assertIsNotNone(fresh_calendar)
                self.assertIsNotNone(fresh_gmail)
                self.assertEqual(3, CredentialMetadataRepository(restarted).read(
                    fresh_calendar.connection.credential_ref).binding_revision)
            self.assertEqual(2, len(calls))

    def test_preflight_builds_read_capabilities_with_and_without_refresh(self):
        uses = []

        def acquire(broker, use):
            uses.append(use)
            return object()

        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch(
                       'runtime.conversation.wecom_dev.GoogleOAuthBroker.acquire', acquire), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            ordinary = preflight.inspect(self.path, probe_model=False)
            self.assertTrue(ordinary['ready'], ordinary['errors'])
            self.assertEqual([], uses)
            refreshing = preflight.inspect(self.path, probe_model=False,
                                           refresh_google=True)
        self.assertTrue(refreshing['ready'], refreshing['errors'])
        self.assertEqual({('google-calendar-events-list/v3', (CALENDAR_READ_SCOPE,)),
                          (GMAIL_BINDING, (GMAIL_READ_SCOPE,))},
                         {(use.provider_binding_ref, use.required_scopes) for use in uses})
        self.assertEqual(2, len(uses))

    def test_historical_unknown_and_blocked_run_do_not_retry_or_block_new_runner(self):
        now = self.now.isoformat(timespec='seconds')
        self.db.execute("""INSERT INTO schedules
            (schedule_id,workflow_id,workflow_version,automation_grant_id,expression,
             timezone,enabled,next_run_at,misfire_policy,concurrency_policy,created_at,updated_at)
            VALUES ('paused','daily-personal-briefing','1',?,'daily@09:00',
                    'Asia/Shanghai',0,?,'run-once','forbid-overlap',?,?)""",
            (preflight.GRANTS['briefing'],
             (self.now - timedelta(days=1)).isoformat(timespec='seconds'), now, now))
        self.db.execute("""INSERT INTO event_inbox
            (event_id,event_type,source,deduplication_key,occurred_at,received_at,
             data_classification,processing_status)
            VALUES ('historic-event','reminder-due','scheduler','historic-key',?,?,
                    'sensitive','dispatched')""", (now, now))
        self.db.execute("""INSERT INTO workflow_runs
            (run_id,workflow_id,workflow_version,trigger_event_id,automation_grant_id,
             logical_date,status,attempt_count,created_at,updated_at)
            VALUES ('historic-run','personal-task-reminder','1','historic-event',?,
                    '2026-10-02','blocked',0,?,?)""",
            (preflight.GRANTS['task'], now, now))
        self.db.execute("""INSERT INTO notification_deliveries
            (notification_id,run_id,automation_grant_id,channel,recipient_ref,priority,
             data_classification,title,deduplication_key,status,created_at,updated_at)
            VALUES ('historic-notification','historic-run',?,'wecom','user','normal',
                    'sensitive','redacted','historic-delivery','unknown',?,?)""",
            (preflight.GRANTS['task'], now, now))
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            result = preflight.inspect(self.path, runner=True, probe_model=False)
        self.assertTrue(result['ready'], result['errors'])
        self.assertTrue(any('never auto-retry' in warning for warning in result['warnings']))
        self.assertEqual('unknown', self.db.execute(
            "SELECT status FROM notification_deliveries WHERE notification_id='historic-notification'"
        ).fetchone()[0])

    def test_single_instance_guard(self):
        lock = Path(self.temp.name) / 'instance.lock'
        with single_instance(lock):
            with self.assertRaises(RuntimeError):
                with single_instance(lock):
                    pass
        with single_instance(lock):
            pass

    def test_public_model_bind_is_rejected_without_starting_anything(self):
        self.proxy_config.write_text('host = "0.0.0.0"\nport = 8317\n')
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            result = preflight.inspect(self.path, probe_model=False)
        self.assertFalse(result['ready'])
        self.assertIn('model service must bind loopback port 8317, not a public interface',
                      result['errors'])

    def test_public_live_model_listener_is_rejected_even_when_config_is_loopback(self):
        output = 'TCP    0.0.0.0:8317    0.0.0.0:0    LISTENING    1234\n'
        with patch('runtime.release.preflight.WeComConfig.from_environment',
                   return_value=wecom_config()), patch(
                       'runtime.release.preflight.model_client', return_value=object()), patch(
                       'runtime.release.preflight.PROXY_CONFIG', self.proxy_config), patch(
                       'runtime.release.preflight.subprocess.run',
                       return_value=subprocess.CompletedProcess([], 0, output, '')), patch(
                       'runtime.release.preflight.socket.create_connection',
                       return_value=nullcontext()), patch(
                       'runtime.conversation.wecom_dev.WindowsDPAPISecretStore',
                       return_value=FakeStore()), patch.dict(
                       'os.environ', {'GOOGLE_OAUTH_CLIENT_ID': 'desktop-id'}):
            result = preflight.inspect(self.path, probe_model=True)
        self.assertFalse(result['ready'])
        self.assertIn('model service is not confirmed loopback-only on port 8317',
                      result['errors'])


if __name__ == '__main__':
    unittest.main()
