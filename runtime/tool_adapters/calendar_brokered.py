"""Mock Calendar provider boundary mediated by a credential lease."""

from dataclasses import replace
from datetime import timedelta

from runtime.credentials import CredentialRejected, CredentialUseV1, MockCredentialBroker
from runtime.tool_adapters.base import ProviderRequest, ProviderResponse
from runtime.tool_adapters.calendar_mock import MockCalendarReadProvider


CALENDAR_READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned.readonly"


class BrokeredCalendarMockProvider:
    def __init__(self, broker: MockCredentialBroker, provider: MockCalendarReadProvider,
                 *, user_ref: str, grant_ref: str) -> None:
        self.broker = broker
        self.provider = provider
        self.user_ref = user_ref
        self.grant_ref = grant_ref

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        if (not request.credential_ref or request.binding_id != "calendar-read-mock-v1"
                or len(request.resources) != 2
                or request.resources != (request.arguments.get("account_ref"),
                                         request.arguments.get("calendar_id"))):
            raise CredentialRejected("binding_mismatch")
        use = CredentialUseV1(
            credential_ref=request.credential_ref, local_user_ref=self.user_ref,
            account_ref=request.resources[0], provider="google",
            client_binding_ref="mock-client",
            provider_binding_ref=request.binding_id, required_scopes=(CALENDAR_READ_SCOPE,),
            resource_ref=request.resources[1], tool_call_id=request.call_id,
            grant_ref=self.grant_ref, deadline_at=self.broker.now() + timedelta(minutes=5),
        )
        lease = self.broker.acquire(use)
        self._validate(lease, use)
        response = self.provider.execute(replace(request, credential_ref=None))
        self._validate(lease, use, read_occurred=True)
        return response

    def _validate(self, lease, use, *, read_occurred=False) -> None:
        validation = self.broker.validate_lease(lease, use)
        if not validation.valid:
            raise CredentialRejected(validation.reason_code or "credential_unavailable",
                                     read_occurred=read_occurred)
