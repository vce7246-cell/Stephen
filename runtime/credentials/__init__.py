"""Mock credentials and opt-in desktop Google OAuth connection boundaries."""

from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.persistent import PersistentCredentialBroker
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.credentials.secret_store import MockSecretStore
from runtime.credentials.oauth_mock import (
    FakeOAuthCallback, MockAuthorizationRequest, MockOAuthFlow, MockOAuthSessionStore,
)
from runtime.credentials.google_oauth import (
    GoogleCodeExchange, GoogleIdentityVerifier, GoogleOAuthBroker,
    GoogleOAuthConfig, GoogleOAuthFlow,
)
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.contracts import (
    AuthorizationAttemptV1, CredentialBroker, CredentialMetadataV1, CredentialRejected, CredentialUseV1,
    CredentialValidationV1, RevocationReceiptV1, ScopedLeaseV1,
)

__all__ = [
    "CredentialBroker", "CredentialMetadataV1", "CredentialRejected", "CredentialUseV1",
    "CredentialValidationV1", "RevocationReceiptV1", "ScopedLeaseV1", "MockCredentialBroker",
    "PersistentCredentialBroker", "CredentialMetadataRepository", "MockSecretStore",
    "AuthorizationAttemptV1", "FakeOAuthCallback", "MockAuthorizationRequest",
    "MockOAuthFlow", "MockOAuthSessionStore",
    "GoogleCodeExchange", "GoogleIdentityVerifier", "GoogleOAuthBroker",
    "GoogleOAuthConfig", "GoogleOAuthFlow", "WindowsDPAPISecretStore",
]
