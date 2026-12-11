"""Local channel used by the Runtime demo and contract tests."""

from runtime.core.clock import utc_now, utc_text
from runtime.core.contracts_v1 import ApprovedDeliveryV1, DeliveryReceiptV1, VERSION
from runtime.notifications.channels.base import NotificationChannelAdapter
from runtime.notifications.channels.capabilities import ChannelCapabilityDescriptor
from runtime.notifications.channels.registry import ChannelRegistry


MOCK_CAPABILITIES = ChannelCapabilityDescriptor(
    channel_id="mock", adapter_version="1.0", enabled=True,
    message_types=("plain_text",), data_classes=("internal",),
    max_title_length=120, allows_body_ref=False, allows_action_refs=False,
    recipient_kind="local-demo", initiation_policy="preconfigured-local-demo",
    receipt_mode="synchronous", opt_in_requirements=("active-automation-grant",),
)


class MockNotificationAdapter:
    def send(self, delivery: ApprovedDeliveryV1) -> DeliveryReceiptV1:
        delivery = ApprovedDeliveryV1.from_dict(delivery.to_dict())
        print(f"[mock notification] {delivery.notification_id}: {delivery.safe_title}")
        return DeliveryReceiptV1(
            contract_version=VERSION, notification_id=delivery.notification_id,
            channel=delivery.channel, status="delivered", observed_at=utc_text(utc_now()),
            effect_certainty="observed",
            provider_receipt_ref=f"mock-receipt:{delivery.notification_id}",
        )


def mock_channel_registry(adapter: NotificationChannelAdapter | None = None) -> ChannelRegistry:
    registry = ChannelRegistry()
    registry.register(MOCK_CAPABILITIES, adapter or MockNotificationAdapter())
    return registry
