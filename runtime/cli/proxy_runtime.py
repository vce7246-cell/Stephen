"""Explicit CLIProxyAPI route assembly for standalone and injected Broker Sessions."""
from datetime import datetime

from runtime.credentials.contracts import CredentialUseV1
from runtime.credentials.model_transport import BrokerAuthorizedModelTransport, model_resource
from runtime.harness.assistant_instructions import load_snapshot
from runtime.harness.llm_client import LLMClient, OpenAICompatibleProvider, ProxyCallCountConfig


PROXY_TIMEOUT = 20.0
_FIELDS = {'endpoint', 'model', 'credential_ref', 'account_ref', 'client_binding_ref',
           'binding_revision', 'model_grant_ref', 'expires_at', 'assistant_root'}


def _proxy_use(settings, user_ref):
    if (not isinstance(settings, dict) or settings.keys() != _FIELDS
            or any(not isinstance(settings[name], str) or not settings[name].strip()
                   for name in _FIELDS - {'binding_revision'})):
        raise ValueError('explicit CLIProxyAPI route and Broker metadata required')
    endpoint, model = settings['endpoint'], settings['model']
    if model != model.strip() or not model.isprintable():
        raise ValueError('exact CLIProxyAPI model required')
    return CredentialUseV1(
        settings['credential_ref'], user_ref, settings['account_ref'], 'local-proxy',
        settings['client_binding_ref'], 'openai-chat-completions/v1', ('model.complete',),
        model_resource(endpoint, model), 'cli-proxy', settings['model_grant_ref'],
        datetime.fromisoformat(settings['expires_at']),
    )


def create_proxy_client(settings, user_ref, credential_session):
    return _client(settings, _proxy_use(settings, user_ref), credential_session)


def verify_recorded_proxy_route(db, settings, user, dispatched_at):
    """Check a completed dispatch against the still-registered binding, without opening a transport."""
    from runtime.credentials.local_proxy import MODEL_GRANT, PROXY_ENDPOINT, _check
    from runtime.credentials.model_transport import broker_binding_identity
    from runtime.credentials.repository import CredentialMetadataRepository
    from runtime.scope.responder import model_route_identity

    use = _proxy_use(settings, user)
    revision = settings['binding_revision']
    if settings['endpoint'] != PROXY_ENDPOINT or type(revision) is not int or revision < 1:
        raise ValueError('exact standalone CLIProxyAPI binding required')
    repository = CredentialMetadataRepository(db)
    metadata = repository.read(use.credential_ref)
    if not metadata or metadata.access_expires_at != use.deadline_at:
        raise ValueError('proxy route expiry differs from its registration')
    _check(repository, use, revision, dispatched_at, MODEL_GRANT)
    return model_route_identity(settings['model'], use.provider, PROXY_ENDPOINT, settings['model'],
                                broker_binding_identity(use, revision))


def create_standalone_proxy_client(settings, user_ref, db, db_path, secret_directory, *, local_mock=False):
    from runtime.credentials.local_proxy import (
        MOCK_PROXY_ENDPOINT, PROXY_ENDPOINT, mock_proxy_credential_session, proxy_credential_session,
    )
    use = _proxy_use(settings, user_ref)
    revision = settings['binding_revision']
    endpoint = MOCK_PROXY_ENDPOINT if local_mock else PROXY_ENDPOINT
    if settings['endpoint'] != endpoint or type(revision) is not int or revision < 1:
        raise ValueError('exact standalone CLIProxyAPI binding required')
    if local_mock:
        session = mock_proxy_credential_session(db, db_path, use, revision, settings['model'])
    else:
        session = proxy_credential_session(db, db_path, secret_directory, use, revision)
    return _client(settings, use, session)


def _client(settings, use, credential_session):
    model = settings['model']
    transport = BrokerAuthorizedModelTransport(credential_session, use, settings['binding_revision'])
    provider = OpenAICompatibleProvider(settings['endpoint'], model, None,
                                        conversation_config=ProxyCallCountConfig(transport),
                                        assistant_snapshot=load_snapshot(settings['assistant_root']))
    return LLMClient(provider, timeout=PROXY_TIMEOUT, model_id=model, provider_id='local-proxy',
                     conversation_budget_required=True)
