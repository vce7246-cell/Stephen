"""Static capability metadata; it never grants permission to send."""

from dataclasses import dataclass


DATA_CLASSES = frozenset({"public", "internal", "important", "sensitive", "secret"})
RECEIPT_MODES = frozenset({"synchronous", "asynchronous"})


def _values(value: tuple[str, ...], name: str) -> None:
    if not value or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{name} must contain non-empty strings")
    if len(value) != len(set(value)):
        raise ValueError(f"{name} must not contain duplicates")


@dataclass(frozen=True)
class ChannelCapabilityDescriptor:
    channel_id: str
    adapter_version: str
    enabled: bool
    message_types: tuple[str, ...]
    data_classes: tuple[str, ...]
    max_title_length: int
    allows_body_ref: bool
    allows_action_refs: bool
    recipient_kind: str
    initiation_policy: str
    receipt_mode: str
    opt_in_requirements: tuple[str, ...]

    def __post_init__(self) -> None:
        for name in ("channel_id", "adapter_version", "recipient_kind", "initiation_policy"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        _values(self.message_types, "message_types")
        _values(self.data_classes, "data_classes")
        _values(self.opt_in_requirements, "opt_in_requirements")
        if not set(self.data_classes) <= DATA_CLASSES:
            raise ValueError("unsupported data class")
        if type(self.max_title_length) is not int or self.max_title_length <= 0:
            raise ValueError("max_title_length must be positive")
        if type(self.allows_body_ref) is not bool or type(self.allows_action_refs) is not bool:
            raise ValueError("content capability flags must be booleans")
        if self.receipt_mode not in RECEIPT_MODES:
            raise ValueError("unsupported receipt_mode")

    def supports(self, *, message_type: str, data_classification: str,
                 title_length: int, has_body_ref: bool, has_action_refs: bool) -> bool:
        return (
            self.enabled
            and message_type in self.message_types
            and data_classification in self.data_classes
            and title_length <= self.max_title_length
            and (not has_body_ref or self.allows_body_ref)
            and (not has_action_refs or self.allows_action_refs)
        )
