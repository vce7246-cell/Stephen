"""Transport-only boundary implemented by every notification channel."""

from typing import Protocol, runtime_checkable

from runtime.core.contracts_v1 import ApprovedDeliveryV1, DeliveryReceiptV1


@runtime_checkable
class NotificationChannelAdapter(Protocol):
    def send(self, delivery: ApprovedDeliveryV1) -> DeliveryReceiptV1: ...
