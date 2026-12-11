import io
import json
import socket
import sqlite3
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from runtime.core.clock import utc_now
from runtime.credentials import import_local_proxy as enrollment
from runtime.credentials.contracts import CredentialRejected, CredentialUseV1
from runtime.credentials.local_proxy import MODEL_GRANT, PROXY_ENDPOINT, proxy_credential_session
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.model_transport import model_resource
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, init_db


class EnrollmentTests(unittest.TestCase):
    def setUp(self):
        for owner, name in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                            (socket, 'getaddrinfo')):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError('network forbidden')))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'fixture.sqlite'
        with closing(connect(self.db)) as db:
            init_db(db)
        self.store = self.root / 'dpapi'
        self.binding = self.root / 'identity.json'
        self.binding.write_text(json.dumps({'windows_sid': 'S-1-5-21-123', 'user_ref': 'synthetic-user'}),
                                encoding='utf-8')
        self.token = 'synthetic-proxy-client-credential'
        self.expires = (utc_now() + timedelta(hours=1)).replace(microsecond=0)
        self.args = ['--db', str(self.db), '--binding', str(self.binding), '--proxy-secret-store',
                     str(self.store), '--expires-at', self.expires.isoformat()]

    def run_enrollment(self, args=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(enrollment, 'windows_sid', return_value='S-1-5-21-123'), \
                patch.object(enrollment, '_read_secret', return_value=self.token) as prompt, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = enrollment.main(self.args if args is None else args)
        self.assertNotIn(self.token, stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue(), stderr.getvalue(), prompt.call_count

    def metadata(self):
        with closing(connect(self.db)) as db:
            row = db.execute('SELECT credential_ref FROM credential_metadata').fetchone()
            return CredentialMetadataRepository(db).read(row[0]) if row else None

    def test_module_command_stores_only_encrypted_client_secret_and_needs_separate_grant(self):
        code, stdout, stderr, prompts = self.run_enrollment()
        self.assertEqual((code, stderr, prompts), (0, '', 1))
        receipt = json.loads(stdout)
        self.assertEqual(receipt['endpoint'], PROXY_ENDPOINT)
        self.assertEqual(receipt['model'], 'gpt-6-luna')
        self.assertEqual(receipt['account_ref'], 'cliproxyapi-8317-shared-pool')
        self.assertFalse(receipt['proxy_acceptance_verified'])
        metadata = self.metadata()
        self.assertEqual((metadata.local_user_ref, metadata.account_ref, metadata.granted_scopes,
                          metadata.last_validated_at, metadata.access_expires_at),
                         ('synthetic-user', receipt['account_ref'], ('model.complete',), None, self.expires))
        files = list(self.store.glob('*.dpapi'))
        self.assertEqual(len(files), 1)
        self.assertNotIn(self.token.encode(), files[0].read_bytes())
        self.assertNotIn(self.token.encode(), self.db.read_bytes())
        self.assertTrue(WindowsDPAPISecretStore(self.store).has(metadata.credential_ref, 1))
        use = CredentialUseV1(metadata.credential_ref, metadata.local_user_ref, metadata.account_ref,
                              metadata.provider, metadata.client_binding_ref, metadata.provider_binding_ref,
                              metadata.granted_scopes, model_resource(receipt['endpoint'], receipt['model']),
                              'synthetic-call', 'not-granted', self.expires)
        with closing(connect(self.db)) as db, patch.object(WindowsDPAPISecretStore, 'has',
                                                            side_effect=AssertionError('secret read')):
            self.assertEqual(db.execute('SELECT count(*) FROM automation_grants').fetchone()[0], 0)
            with self.assertRaisesRegex(CredentialRejected, 'proxy_binding_or_grant_denied'):
                proxy_credential_session(db, self.db, self.store, use, 1)
            terms = dict(credential_ref=use.credential_ref, account_ref=use.account_ref,
                         provider=use.provider, client_binding_ref=use.client_binding_ref,
                         provider_binding_ref=use.provider_binding_ref, binding_revision=1,
                         required_scopes=list(use.required_scopes), resource_ref=use.resource_ref)
            start = (utc_now() - timedelta(minutes=1)).isoformat()
            db.execute('INSERT INTO automation_grants (grant_id,workflow_id,user_ref,scope_json,'
                       'notification_scope_json,timezone,status,valid_from_at,expires_at,confirmed_at,'
                       'created_at,updated_at) VALUES (?,?,?,?,\'{}\',\'UTC\',\'active\',?,?,?,?,?)',
                       (use.grant_ref, MODEL_GRANT, use.local_user_ref, json.dumps(terms), start,
                        self.expires.isoformat(), start, start, start))
            with self.assertRaisesRegex(CredentialRejected, 'proxy_binding_or_grant_denied'):
                proxy_credential_session(db, self.db, self.store,
                                         replace(use, resource_ref=model_resource(PROXY_ENDPOINT, 'other-model')), 1)
            session = proxy_credential_session(db, self.db, self.store, use, 1)
        with session() as (broker, _):
            self.assertTrue(broker.validate(use).valid)
            self.assertEqual(broker._leases, {})

    def test_duplicate_refused_before_prompt_without_replacing_ciphertext(self):
        self.assertEqual(self.run_enrollment()[0], 0)
        target, = self.store.glob('*.dpapi')
        before = target.read_bytes()
        code, stdout, stderr, prompts = self.run_enrollment()
        self.assertEqual((code, stdout, prompts), (1, '', 0))
        self.assertIn('already enrolled', stderr)
        self.assertEqual(target.read_bytes(), before)

    def test_secret_write_failure_rolls_back_metadata_and_hides_error_detail(self):
        with patch.object(WindowsDPAPISecretStore, 'put', side_effect=OSError(self.token)):
            self.assertEqual(self.run_enrollment()[0], 1)
        self.assertIsNone(self.metadata())
        self.assertEqual(list(self.store.glob('*.dpapi')), [])

    def test_commit_failure_does_not_leave_enrolled_metadata_or_ciphertext(self):
        db = connect(self.db)
        self.addCleanup(db.close)
        with patch.object(enrollment, '_connect_existing', return_value=db), \
                patch.object(enrollment, 'transaction', self.failed_commit):
            self.assertEqual(self.run_enrollment()[0], 1)
        self.assertIsNone(self.metadata())
        self.assertEqual(list(self.store.glob('*.dpapi')), [])

    @staticmethod
    @contextmanager
    def failed_commit(db):
        from runtime.database.repositories import transaction
        with transaction(db):
            yield
            raise sqlite3.OperationalError('synthetic commit failure')

    def test_noninteractive_input_is_rejected_before_reading_secret(self):
        with patch.object(enrollment.sys, 'stdin', io.StringIO(self.token)), \
                patch.object(enrollment.getpass, 'getpass', side_effect=AssertionError('prompted')):
            with self.assertRaisesRegex(ValueError, 'interactive'):
                enrollment._read_secret()

    def test_missing_database_or_invalid_expiry_never_prompts(self):
        missing = self.root / 'missing.sqlite'
        for args in ([self.args[0], str(missing), *self.args[2:]],
                     [*self.args[:-1], '2099-01-01T12:00:00']):
            code, stdout, _, prompts = self.run_enrollment(args)
            self.assertEqual((code, stdout, prompts), (1, '', 0))
        self.assertFalse(missing.exists())
        self.assertFalse(self.store.exists())
