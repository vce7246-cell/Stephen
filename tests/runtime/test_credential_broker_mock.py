import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone

from runtime.credentials import CredentialRejected, CredentialUseV1, MockCredentialBroker
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE


class CredentialBrokerMockTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 9, 23, tzinfo=timezone.utc)
        self.grant_active = True
        self.broker = MockCredentialBroker(
            lambda grant, user, account, resource: self.grant_active and
            (grant, user, account, resource) ==
            ('grant-1', 'user-1', 'account-1', 'calendar-1'),
            clock=lambda: self.now,
        )
        self.metadata = self.broker.bind_mock(
            provider='google', local_user_ref='user-1', account_ref='account-1',
            client_binding_ref='mock-client', provider_binding_ref='calendar-read-mock-v1',
            granted_scopes=(CALENDAR_READ_SCOPE,),
            access_expires_at=self.now + timedelta(hours=1),
        )
        self.use = CredentialUseV1(
            credential_ref=self.metadata.credential_ref, local_user_ref='user-1',
            account_ref='account-1', provider='google', client_binding_ref='mock-client',
            provider_binding_ref='calendar-read-mock-v1',
            required_scopes=(CALENDAR_READ_SCOPE,), resource_ref='calendar-1',
            tool_call_id='call-1', grant_ref='grant-1',
            deadline_at=self.now + timedelta(minutes=10),
        )

    def test_valid_acquisition_and_lease_binding(self):
        self.assertTrue(self.broker.validate(self.use).valid)
        lease = self.broker.acquire(self.use)
        self.assertEqual(self.metadata.binding_revision, lease.binding_revision)
        self.assertEqual(self.now + timedelta(minutes=5), lease.expires_at)
        self.assertEqual((CALENDAR_READ_SCOPE,), lease.required_scopes)
        self.assertTrue(self.broker.validate_lease(lease, self.use).valid)
        self.assertFalse(self.broker.validate_lease(
            lease, replace(self.use, tool_call_id='different-call')).valid)

    def test_revoked_credential_invalidates_existing_lease(self):
        lease = self.broker.acquire(self.use)
        receipt = self.broker.revoke(self.metadata.credential_ref, 'user-1', 'disconnect')
        self.assertTrue(receipt.local_disabled)
        self.assertEqual('unknown', receipt.remote_status)
        self.assertEqual('revoked', self.broker.describe(self.metadata.credential_ref).status)
        self.assertFalse(self.broker.validate_lease(lease, self.use).valid)
        with self.assertRaises(CredentialRejected):
            self.broker.acquire(self.use)

    def test_lease_expiry(self):
        lease = self.broker.acquire(self.use)
        self.now += timedelta(minutes=5)
        self.assertTrue(self.broker.validate(self.use).valid)
        validation = self.broker.validate_lease(lease, self.use)
        self.assertFalse(validation.valid)
        self.assertEqual('lease_expired', validation.reason_code)

    def test_binding_revision_mismatch(self):
        lease = self.broker.acquire(self.use)
        self.broker.rotate_mock_binding(self.metadata.credential_ref, 'user-1')
        self.assertEqual('binding_revision_mismatch',
                         self.broker.validate_lease(lease, self.use).reason_code)
        self.assertTrue(self.broker.validate_lease(self.broker.acquire(self.use), self.use).valid)

    def test_insufficient_scope_and_wrong_account(self):
        for use, code in (
            (replace(self.use, required_scopes=('gmail.readonly',)), 'insufficient_scope'),
            (replace(self.use, account_ref='account-2'), 'binding_mismatch'),
        ):
            self.assertEqual(code, self.broker.validate(use).reason_code)
            with self.assertRaises(CredentialRejected) as caught:
                self.broker.acquire(use)
            self.assertEqual(code, caught.exception.code)

    def test_grant_revocation_invalidates_lease(self):
        lease = self.broker.acquire(self.use)
        self.grant_active = False
        self.assertEqual('grant_denied', self.broker.validate_lease(lease, self.use).reason_code)
        with self.assertRaises(CredentialRejected):
            self.broker.acquire(self.use)

    def test_no_secret_content_in_public_contracts(self):
        lease = self.broker.acquire(self.use)
        for value in (self.metadata, lease, self.broker.validate(self.use),
                      self.broker.revoke(self.metadata.credential_ref, 'user-1', 'disconnect')):
            self.assertFalse(set(asdict(value)) & {'token', 'access_token', 'refresh_token',
                                                   'secret', 'authorization_header'})
        self.assertFalse(hasattr(self.broker, 'secret_store'))
        self.assertFalse(hasattr(self.broker, 'get_secret'))


if __name__ == '__main__':
    unittest.main()
