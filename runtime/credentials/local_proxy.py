"""Use an existing proxy client credential for one exact, authorized local model route."""
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
import json
import sqlite3

from runtime.core.clock import utc_now
from runtime.credentials.contracts import CredentialRejected, CredentialUseV1, CredentialValidationV1
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.model_transport import model_resource
from runtime.credentials.persistent import PersistentCredentialBroker
from runtime.credentials.repository import CredentialMetadataRepository


PROXY_ENDPOINT = 'http://127.0.0.1:8317/v1/chat/completions'
MOCK_PROXY_ENDPOINT = 'http://127.0.0.1:8318/v1/chat/completions'
MODEL_GRANT = 'cli-proxy.model.complete'


def _grant_active(db, use, revision, now, workflow):
    terms = dict(credential_ref=use.credential_ref, account_ref=use.account_ref,
                 provider=use.provider, client_binding_ref=use.client_binding_ref,
                 provider_binding_ref=use.provider_binding_ref, binding_revision=revision,
                 required_scopes=list(use.required_scopes), resource_ref=use.resource_ref)
    row = db.execute('SELECT * FROM automation_grants WHERE grant_id=?', (use.grant_ref,)).fetchone()
    if not (row and row['workflow_id'] == workflow and row['user_ref'] == use.local_user_ref
            and row['status'] == 'active' and not row['revoked_at'] and row['confirmed_at']):
        return False
    try:
        start, end, confirmed = (datetime.fromisoformat(row[field])
                                 for field in ('valid_from_at', 'expires_at', 'confirmed_at'))
        scope = json.loads(row['scope_json'])
        return (start <= now < end and confirmed <= now and scope == terms
                and type(scope['binding_revision']) is int)
    except (ValueError, TypeError):
        return False


def _check(repo, use, revision, now, workflow):
    metadata = repo.read(use.credential_ref)
    if not (metadata and metadata.status == 'active' and not metadata.revoked_at
            and metadata.binding_revision == revision and metadata.granted_scopes == use.required_scopes
            and metadata.access_expires_at and metadata.access_expires_at.utcoffset() is not None
            and now < min(metadata.access_expires_at, use.deadline_at)
            and (metadata.provider, metadata.local_user_ref, metadata.account_ref,
                 metadata.client_binding_ref, metadata.provider_binding_ref) ==
                (use.provider, use.local_user_ref, use.account_ref,
                 use.client_binding_ref, use.provider_binding_ref)
            and _grant_active(repo.db, use, revision, now, workflow)):
        raise CredentialRejected('proxy_binding_or_grant_denied')


def verified_successor_use(db, grant_ref, user, model, previous_revision, now):
    """Verify the immediate successor using only the current registration and exact model Grant."""
    if type(previous_revision) is not int or previous_revision < 1 or not isinstance(grant_ref, str):
        raise CredentialRejected('proxy_rotation_binding_denied')
    row = db.execute("SELECT scope_json FROM automation_grants WHERE grant_id=? AND user_ref=? AND workflow_id=?",
                     (grant_ref, user, MODEL_GRANT)).fetchone()
    scope = json.loads(row[0]) if row else None
    if not isinstance(scope, dict) or not isinstance(scope.get('credential_ref'), str):
        raise CredentialRejected('proxy_rotation_binding_denied')
    repo = CredentialMetadataRepository(db)
    metadata = repo.read(scope['credential_ref'])
    if not metadata or not metadata.access_expires_at:
        raise CredentialRejected('proxy_rotation_binding_denied')
    use = CredentialUseV1(metadata.credential_ref, user, metadata.account_ref, 'local-proxy',
                          metadata.client_binding_ref, 'openai-chat-completions/v1', ('model.complete',),
                          model_resource(PROXY_ENDPOINT, model), 'cli-proxy', grant_ref, metadata.access_expires_at)
    _check(repo, use, previous_revision + 1, now, MODEL_GRANT)
    return use


class _LocalModelBroker(PersistentCredentialBroker):
    """Use the existing Lease implementation. This session never enrolls credentials."""

    def __init__(self, repo, store, use, revision, workflow):
        self._store, self._use, self._revision = store, use, revision
        self._workflow = workflow
        super().__init__(repo, store, self._grant_current)

    def _grant_current(self, grant, user, account, resource):
        use = self._use
        return (grant, user, account, resource) == (use.grant_ref, use.local_user_ref, use.account_ref,
                                                   use.resource_ref) and _grant_active(
            self.repository.db, use, self._revision, self.now(), self._workflow)

    def validate(self, use):
        if (replace(use, tool_call_id=self._use.tool_call_id, deadline_at=self._use.deadline_at) != self._use
                or use.deadline_at > self._use.deadline_at):
            return CredentialValidationV1(False, 'unknown', None, None, 'binding_mismatch')
        # Check metadata and the current Grant before any secret-store access.
        try:
            _check(self.repository, use, self._revision, self.now(), self._workflow)
        except CredentialRejected:
            return CredentialValidationV1(False, 'unknown', None, None, 'proxy_binding_or_grant_denied')
        return super().validate(use)

    def _secret_present(self, credential_ref):
        return self._store.has(credential_ref, self._revision)

    def _enrollment_denied(self, *args, **kwargs):
        raise CredentialRejected('proxy_enrollment_denied')

    bind_mock = rotate_mock_binding = activate_verified = _stage_verified = _enrollment_denied


def proxy_credential_session(db, db_path, secret_directory, use, revision):
    return _dpapi_session(db, db_path, secret_directory, use, revision, MODEL_GRANT)


def _dpapi_session(db, db_path, secret_directory, use, revision, workflow):
    """Verify only metadata at startup; open the DPAPI store on admitted calls."""
    def open_store():
        if not secret_directory.is_dir():
            raise CredentialRejected('proxy_secret_store_unavailable')
        return WindowsDPAPISecretStore(secret_directory)

    return _model_session(db, db_path, use, revision, open_store, workflow)


def mock_proxy_credential_session(db, db_path, use, revision, model):
    if (model != 'gpt-6-luna' or use.account_ref != 'synthetic-account-a'
            or use.resource_ref != model_resource(MOCK_PROXY_ENDPOINT, model)):
        raise CredentialRejected('dedicated_mock_binding_denied')

    class SyntheticStore:
        def has(self, credential_ref, binding_revision):
            return (credential_ref, binding_revision) == (use.credential_ref, revision)

        def access_token(self, credential_ref, binding_revision):
            if not self.has(credential_ref, binding_revision):
                raise CredentialRejected('proxy_binding_or_grant_denied')
            return 'stephen-synthetic-client'

    return _model_session(db, db_path, use, revision, SyntheticStore, MODEL_GRANT)


def _model_session(db, db_path, use, revision, open_store, workflow):
    _check(CredentialMetadataRepository(db), use, revision, utc_now(), workflow)
    uri = db_path.as_uri() + '?mode=ro'

    @contextmanager
    def session():
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as session_db:
            session_db.row_factory = sqlite3.Row
            repo = CredentialMetadataRepository(session_db)
            _check(repo, use, revision, utc_now(), workflow)
            store = open_store()
            yield _LocalModelBroker(repo, store, use, revision, workflow), store
    return session
