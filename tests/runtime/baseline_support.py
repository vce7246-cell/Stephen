"""Opt-in fixtures for the frozen v1.2 behavior baselines."""

from datetime import datetime, timezone
from itertools import count
import socket
from uuid import UUID

import pytest

from runtime.conversation.model_settings import MODEL_KEYS
from runtime.harness import assistant_instructions
from tests.runtime.test_assistant_instructions import TEXT


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = cls(2026, 9, 24, 4, tzinfo=timezone.utc)
        return instant.replace(tzinfo=None) if tz is None else instant.astimezone(tz)


def fixed_uuids():
    # Production commands accept eight-digit prefixes, which must also be unique.
    sequence = count(1)
    return lambda: UUID(int=next(sequence) << 96, version=4)


@pytest.fixture
def synthetic_assistant(tmp_path, monkeypatch):
    for key in MODEL_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("STEPHEN_ASSISTANT_ROOT", str(tmp_path))
    (tmp_path / "ASSISTANT.md").write_bytes(TEXT.encode("utf-8"))
    monkeypatch.setattr(assistant_instructions, "_snapshot", None)

    def unexpected_network(*args, **kwargs):
        pytest.fail("Unexpected network access in an offline characterization test")

    monkeypatch.setattr(socket, "create_connection", unexpected_network)
    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    snapshot = assistant_instructions.get_process_snapshot()
    snapshot.require_ready()
    return snapshot
