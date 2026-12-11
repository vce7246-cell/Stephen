"""Explicit channel registration and deterministic single-channel resolution."""

from dataclasses import dataclass

from runtime.notifications.channels.base import NotificationChannelAdapter
from runtime.notifications.channels.capabilities import ChannelCapabilityDescriptor


class ChannelRegistryError(ValueError):
    pass


class DuplicateChannelError(ChannelRegistryError):
    pass


class UnknownChannelError(ChannelRegistryError):
    pass


class UnsupportedChannelCapability(ChannelRegistryError):
    pass


@dataclass(frozen=True)
class ChannelResolution:
    capabilities: ChannelCapabilityDescriptor
    adapter: NotificationChannelAdapter


class ChannelRegistry:
    def __init__(self) -> None:
        self._channels: dict[str, ChannelResolution] = {}

    def register(self, capabilities: ChannelCapabilityDescriptor,
                 adapter: NotificationChannelAdapter) -> None:
        if capabilities.channel_id in self._channels:
            raise DuplicateChannelError(f"duplicate channel: {capabilities.channel_id}")
        if not isinstance(adapter, NotificationChannelAdapter):
            raise TypeError("adapter must implement NotificationChannelAdapter")
        self._channels[capabilities.channel_id] = ChannelResolution(capabilities, adapter)

    def capabilities(self, channel_id: str) -> ChannelCapabilityDescriptor:
        try:
            return self._channels[channel_id].capabilities
        except KeyError as exc:
            raise UnknownChannelError(f"unknown channel: {channel_id}") from exc

    def list_enabled(self) -> tuple[ChannelCapabilityDescriptor, ...]:
        return tuple(item.capabilities for item in self._channels.values()
                     if item.capabilities.enabled)

    def resolve(self, preferred_channels: list[str], *, message_type: str,
                data_classification: str, title_length: int,
                has_body_ref: bool, has_action_refs: bool) -> ChannelResolution:
        known = False
        for channel_id in preferred_channels:
            resolution = self._channels.get(channel_id)
            if resolution is None:
                continue
            known = True
            if resolution.capabilities.supports(
                    message_type=message_type, data_classification=data_classification,
                    title_length=title_length, has_body_ref=has_body_ref,
                    has_action_refs=has_action_refs):
                return resolution
        if not known:
            raise UnknownChannelError("no preferred channel is registered")
        raise UnsupportedChannelCapability("no preferred channel supports this delivery")
