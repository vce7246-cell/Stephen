"""Replaceable boundaries. The MVP implementations never access external services."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AgentInvocation:
    invocation_id: str
    workflow_run_id: str
    trigger_summary: str
    automation_grant_id: str
    allowed_capabilities: tuple[str, ...]


@dataclass(frozen=True)
class AgentResult:
    fixture_id: str
    meaningful: bool
    title: str = ""


class AgentGateway(Protocol):
    def invoke(self, request: AgentInvocation) -> AgentResult: ...


class NotificationAdapter(Protocol):
    def send(self, notification_id: str, title: str) -> str: ...


class ConnectorAdapter(Protocol):
    """Reserved interface only; no connector is instantiated in the MVP."""

    def collect(self, source_key: str) -> None: ...
