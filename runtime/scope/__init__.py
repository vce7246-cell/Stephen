"""Project scope public API without importing the gateway during router startup."""

from runtime.scope.store import ScopeStore

__all__ = ["ScopeGateway", "ScopeStore"]


def __getattr__(name):
    if name == "ScopeGateway":
        from runtime.scope.gateway import ScopeGateway
        return ScopeGateway
    raise AttributeError(name)
