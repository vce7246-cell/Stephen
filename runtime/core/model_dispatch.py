"""One budget reservation admits one provider dispatch and one Broker transport."""

import threading
from contextvars import ContextVar

from runtime.model_errors import LLMClientError


class ConversationDispatch:
    def __init__(self, provider, call_id, user_ref, provider_id):
        self.provider, self.call_id, self.user_ref, self.provider_id = provider, call_id, user_ref, provider_id
        self._lock, self._used, self._transport_used = threading.Lock(), False, False

    def claim(self, provider):
        with self._lock:
            if self.provider is not provider or self._used:
                raise LLMClientError('one budget reservation per provider dispatch required')
            self._used = True

    def claim_transport(self, transport):
        with self._lock:
            if (not self._used or self._transport_used
                    or self.provider.conversation_config.transport is not transport):
                raise LLMClientError('one admitted transport request required')
            self._transport_used = True


conversation_dispatch = ContextVar('conversation_provider_dispatch', default=None)
