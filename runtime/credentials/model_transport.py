"""Existing Broker leases authorize one budget-admitted chat HTTP request.

No credential registration, refresh, pricing or budget issuance lives here.
The injected session factory owns its connection in the calling Provider thread.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from urllib import request

from runtime.core.model_dispatch import ConversationDispatch, conversation_dispatch
from runtime.credentials.calendar_transport import _NoRedirect
from runtime.credentials.contracts import CredentialRejected, CredentialUseV1


def model_resource(endpoint, model):
    return 'model-route:' + sha256((endpoint + '\0' + model).encode('utf-8')).hexdigest()


def broker_binding_identity(use, revision):
    # Stable nonsecret inputs used both at dispatch and when verifying historical calls.
    return 'broker:' + sha256(json.dumps([
        use.credential_ref, revision, use.provider, use.local_user_ref, use.account_ref,
        use.client_binding_ref, use.provider_binding_ref, use.resource_ref,
    ], separators=(',', ':')).encode()).hexdigest()


class BrokerAuthorizedModelTransport:
    def __init__(self, credential_session, use, binding_revision):
        if (not callable(credential_session) or not isinstance(use, CredentialUseV1)
                or use.provider_binding_ref != 'openai-chat-completions/v1'
                or use.required_scopes != ('model.complete',)
                or type(binding_revision) is not int or binding_revision < 1):
            raise ValueError('explicit model credential binding required')
        self._session, self._use, self._revision = credential_session, use, binding_revision

    @property
    def use(self):
        return self._use

    @property
    def binding_revision(self):
        return self._revision

    @property
    def binding_identity(self):
        return broker_binding_identity(self.use, self.binding_revision)

    def complete(self, endpoint, model, body, *, call_id, user_ref, provider_id, timeout):
        admission = conversation_dispatch.get()
        if (not isinstance(admission, ConversationDispatch)
                or (admission.call_id, admission.user_ref, admission.provider_id) != (call_id, user_ref, provider_id)):
            raise CredentialRejected('budget_dispatch_required')
        admission.claim_transport(self)
        if (user_ref != self.use.local_user_ref or provider_id != self.use.provider
                or self.use.resource_ref != model_resource(endpoint, model)
                or not call_id):
            raise CredentialRejected('binding_mismatch')
        use = replace(self.use, tool_call_id=call_id,
            deadline_at=min(self.use.deadline_at, datetime.now(timezone.utc)+timedelta(seconds=timeout)))
        with self._session() as (broker, secrets):
            lease = broker.acquire(use)
            if lease.binding_revision != self.binding_revision:
                raise CredentialRejected('binding_revision_mismatch')
            def check():
                if not broker.validate_lease(lease, use).valid:
                    raise CredentialRejected('credential_unavailable')
            check()
            # Only this Broker-side transport unwraps the token, after durable admission.
            token = secrets.access_token(lease.credential_ref, lease.binding_revision)
            check()
            outgoing = request.Request(endpoint, body, {
                'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            # No redirects, proxy discovery, fallback, refresh or automatic retries.
            with request.build_opener(request.ProxyHandler({}), _NoRedirect()).open(
                    outgoing, timeout=timeout) as response:
                raw = response.read(1024 * 1024 + 1)
            check()
        if len(raw) > 1024 * 1024:
            raise ValueError('oversized model response')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('invalid model response')
        return data
