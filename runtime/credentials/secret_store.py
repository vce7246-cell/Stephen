"""Valueless mock presence records, never OAuth tokens."""

from typing import Protocol


class SecretPresenceStore(Protocol):
    def add(self, credential_ref: str) -> None: ...
    def contains(self, credential_ref: str) -> bool: ...
    def remove(self, credential_ref: str) -> None: ...


class MockSecretStore:
    def __init__(self) -> None:
        self.__records: set[str] = set()

    def add(self, credential_ref: str) -> None:
        self.__records.add(credential_ref)

    def contains(self, credential_ref: str) -> bool:
        return credential_ref in self.__records

    def remove(self, credential_ref: str) -> None:
        self.__records.discard(credential_ref)
