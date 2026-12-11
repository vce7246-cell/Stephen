"""Provider-agnostic notification channel framework."""

from runtime.notifications.channels.base import NotificationChannelAdapter
from runtime.notifications.channels.capabilities import ChannelCapabilityDescriptor
from runtime.notifications.channels.mock import MockNotificationAdapter, mock_channel_registry
from runtime.notifications.channels.wecom import WeComNotificationAdapter, wecom_channel_registry
from runtime.notifications.channels.registry import (
    ChannelRegistry, ChannelResolution, DuplicateChannelError,
    UnknownChannelError, UnsupportedChannelCapability,
)

__all__ = [
    "NotificationChannelAdapter", "ChannelCapabilityDescriptor", "ChannelRegistry",
    "ChannelResolution", "DuplicateChannelError", "UnknownChannelError",
    "UnsupportedChannelCapability", "MockNotificationAdapter", "mock_channel_registry",
    "WeComNotificationAdapter", "wecom_channel_registry",
]
