"""Brokered credential use for the one approved public GitHub Releases source."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from runtime.credentials.contracts import CredentialRejected, CredentialUseV1
from runtime.credentials.persistent import PersistentCredentialBroker


GITHUB_BINDING = "github-releases-public-read/v1"
GITHUB_CLIENT_BINDING = "local-wecom-github-public-read/v1"
GITHUB_SCOPE = "public-read"  # Local broker scope; public Releases need no GitHub repository permission.
GITHUB_ACCOUNT = "huggingface/transformers"
GITHUB_RESOURCE = "github-transformers"


class GitHubPublicReadBroker(PersistentCredentialBroker):
    """Read existing approved metadata and DPAPI material; no token enrollment."""

    def __init__(self, repository, store, grant_is_active):
        super().__init__(repository, store, grant_is_active)
        self.__store = store

    def _secret_present(self, credential_ref):
        metadata = self.describe(credential_ref)
        return (metadata is not None and metadata.provider == "github"
                and metadata.provider_binding_ref == GITHUB_BINDING
                and self.__store.has(credential_ref, metadata.binding_revision))

    def bind_mock(self, **kwargs):
        raise CredentialRejected("mock_binding_denied")

    def rotate_mock_binding(self, *args, **kwargs):
        raise CredentialRejected("mock_binding_denied")

    def _stage_verified(self, *args, **kwargs):
        raise CredentialRejected("activation_denied")

    def activate_verified(self, *args, **kwargs):
        raise CredentialRejected("activation_denied")


class BrokerAuthorizedGitHubRead:
    """Unwrap only after a current broker lease for the fixed public resource."""

    def __init__(self, broker: GitHubPublicReadBroker, store, metadata, grant_ref: str):
        if not isinstance(broker, GitHubPublicReadBroker):
            raise TypeError("GitHub public-read broker required")
        self.__broker, self.__store = broker, store
        self.__metadata, self.__grant_ref = metadata, grant_ref

    def bearer(self) -> str:
        metadata = self.__metadata
        use = CredentialUseV1(
            metadata.credential_ref, metadata.local_user_ref, GITHUB_ACCOUNT, "github",
            GITHUB_CLIENT_BINDING, GITHUB_BINDING, (GITHUB_SCOPE,), GITHUB_RESOURCE,
            uuid4().hex, self.__grant_ref,
            datetime.now(timezone.utc) + timedelta(seconds=30))
        lease = self.__broker.acquire(use)
        if not self.__broker.validate_lease(lease, use).valid:
            raise CredentialRejected("credential_unavailable")
        return "Bearer " + self.__store.access_token(metadata.credential_ref,
                                                       lease.binding_revision)
