"""Approved, single-user WeCom notification transport."""

from runtime.conversation.wecom import WeComConfig, WeComOutbound
from runtime.core.clock import utc_now, utc_text
from runtime.core.contracts_v1 import ApprovedDeliveryV1, DeliveryReceiptV1, VERSION
from runtime.notifications.channels.capabilities import ChannelCapabilityDescriptor
from runtime.notifications.channels.registry import ChannelRegistry


WECOM_CAPABILITIES = ChannelCapabilityDescriptor(
    channel_id="wecom", adapter_version="1.0", enabled=True,
    message_types=("plain_text",), data_classes=("sensitive",),
    max_title_length=1900, allows_body_ref=False, allows_action_refs=False,
    recipient_kind="bound-local-user", initiation_policy="active-automation-grant",
    receipt_mode="synchronous", opt_in_requirements=("active-automation-grant",),
)


class WeComNotificationAdapter:
    def __init__(self, config: WeComConfig, outbound: WeComOutbound):
        self.config, self.outbound = config, outbound

    def send(self, delivery: ApprovedDeliveryV1) -> DeliveryReceiptV1:
        delivery = ApprovedDeliveryV1.from_dict(delivery.to_dict())
        recipients = [sender for sender, user in self.config.sender_users.items()
                      if user == delivery.bound_recipient_ref]
        if delivery.channel != "wecom" or len(recipients) != 1 or (
                len(delivery.safe_title.encode("utf-8")) > 2048):
            raise ValueError("unbound WeCom recipient or oversized notification")
        self.outbound.send_text(recipients[0], delivery.safe_title)
        return DeliveryReceiptV1(
            contract_version=VERSION, notification_id=delivery.notification_id,
            channel="wecom", status="delivered", observed_at=utc_text(utc_now()),
            effect_certainty="observed",
            provider_receipt_ref=f"wecom-observed:{delivery.notification_id}")


def wecom_channel_registry(config: WeComConfig, outbound: WeComOutbound) -> ChannelRegistry:
    registry = ChannelRegistry()
    registry.register(WECOM_CAPABILITIES, WeComNotificationAdapter(config, outbound))
    return registry
