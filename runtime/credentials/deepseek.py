"""The explicitly approved DeepSeek CLI route and local Broker session."""
from runtime.credentials.contracts import CredentialRejected
from runtime.credentials.local_proxy import _dpapi_session
from runtime.credentials.model_transport import model_resource


ENDPOINT = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-flash'
CLIENT_BINDING = 'stephen-cli-deepseek-flash'
MODEL_GRANT = 'cli-deepseek.model.complete'


def deepseek_credential_session(db, db_path, secret_directory, use, revision):
    if (use.provider != 'deepseek' or use.client_binding_ref != CLIENT_BINDING
            or use.provider_binding_ref != 'openai-chat-completions/v1'
            or use.required_scopes != ('model.complete',)
            or use.resource_ref != model_resource(ENDPOINT, MODEL)
            or type(revision) is not int or revision < 1):
        raise CredentialRejected('deepseek_binding_or_grant_denied')
    return _dpapi_session(db, db_path, secret_directory, use, revision, MODEL_GRANT)
