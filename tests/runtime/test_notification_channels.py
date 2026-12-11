import unittest

from runtime.core.contracts_v1 import ApprovedDeliveryV1, DeliveryReceiptV1, VERSION
from runtime.notifications.channels import (
    ChannelCapabilityDescriptor, ChannelRegistry, DuplicateChannelError,
    MockNotificationAdapter, UnknownChannelError, UnsupportedChannelCapability,
)


def capabilities(channel_id="test", *, enabled=True, message_types=("plain_text",),
                 data_classes=("internal",), max_title_length=120):
    return ChannelCapabilityDescriptor(
        channel_id=channel_id, adapter_version="1.0", enabled=enabled,
        message_types=message_types, data_classes=data_classes,
        max_title_length=max_title_length, allows_body_ref=False,
        allows_action_refs=False, recipient_kind="verified-user",
        initiation_policy="explicit-opt-in", receipt_mode="synchronous",
        opt_in_requirements=("verified-binding",),
    )


class StubAdapter:
    def send(self, delivery):
        raise AssertionError("registry tests must not send")


class NotificationChannelFrameworkTests(unittest.TestCase):
    def test_adapter_registration_and_duplicate_rejection(self):
        registry = ChannelRegistry()
        adapter = StubAdapter()
        registry.register(capabilities(), adapter)
        self.assertIs(adapter, registry.resolve(
            ["test"], message_type="plain_text", data_classification="internal",
            title_length=5, has_body_ref=False, has_action_refs=False).adapter)
        with self.assertRaises(DuplicateChannelError):
            registry.register(capabilities(), StubAdapter())
        with self.assertRaises(TypeError):
            ChannelRegistry().register(capabilities(), object())

    def test_capability_lookup_and_enabled_discovery(self):
        registry = ChannelRegistry()
        enabled = capabilities("enabled")
        disabled = capabilities("disabled", enabled=False)
        registry.register(enabled, StubAdapter())
        registry.register(disabled, StubAdapter())
        self.assertEqual(enabled, registry.capabilities("enabled"))
        self.assertEqual((enabled,), registry.list_enabled())
        with self.assertRaises(UnknownChannelError):
            registry.capabilities("missing")

    def test_resolution_uses_preference_order_and_capability_intersection(self):
        registry = ChannelRegistry()
        short = StubAdapter()
        fallback = StubAdapter()
        registry.register(capabilities("short", max_title_length=4), short)
        registry.register(capabilities("fallback", max_title_length=120), fallback)
        resolved = registry.resolve(
            ["short", "fallback"], message_type="plain_text",
            data_classification="internal", title_length=5,
            has_body_ref=False, has_action_refs=False,
        )
        self.assertEqual("fallback", resolved.capabilities.channel_id)
        self.assertIs(fallback, resolved.adapter)

    def test_unsupported_capability_and_unknown_channel_are_rejected(self):
        registry = ChannelRegistry()
        registry.register(capabilities(), StubAdapter())
        for request in (
            {"message_type": "attachment", "data_classification": "internal",
             "title_length": 5, "has_body_ref": False, "has_action_refs": False},
            {"message_type": "plain_text", "data_classification": "sensitive",
             "title_length": 5, "has_body_ref": False, "has_action_refs": False},
            {"message_type": "plain_text", "data_classification": "internal",
             "title_length": 5, "has_body_ref": True, "has_action_refs": False},
        ):
            with self.subTest(request=request), self.assertRaises(UnsupportedChannelCapability):
                registry.resolve(["test"], **request)
        with self.assertRaises(UnknownChannelError):
            registry.resolve(
                ["telegram"], message_type="plain_text", data_classification="internal",
                title_length=5, has_body_ref=False, has_action_refs=False,
            )

    def test_mock_adapter_delivery_contract_regression(self):
        delivery = ApprovedDeliveryV1(
            contract_version=VERSION, notification_id="notice-1", channel="mock",
            bound_recipient_ref="local-demo", safe_title="Demo update",
            content_classification="internal", idempotency_key="run-1:mock",
        )
        receipt = MockNotificationAdapter().send(delivery)
        self.assertIsInstance(receipt, DeliveryReceiptV1)
        self.assertEqual("notice-1", receipt.notification_id)
        self.assertEqual("mock", receipt.channel)
        self.assertEqual("delivered", receipt.status)
        self.assertEqual("observed", receipt.effect_certainty)
        self.assertEqual("mock-receipt:notice-1", receipt.provider_receipt_ref)


if __name__ == "__main__":
    unittest.main()
