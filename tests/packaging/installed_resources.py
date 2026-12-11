"""Run with the wheel's Python: python -I tests/packaging/installed_resources.py."""

import unittest
from importlib.metadata import distribution
from pathlib import Path
from zoneinfo import ZoneInfo

import runtime
from runtime.conversation.wecom_dev import PUBLIC_PAGES
from runtime.credentials.broker import MockCredentialBroker
from runtime.tool_adapters.calendar_mock import MockCalendarReadProvider, calendar_read_mock_registry


class InstalledResourcesTests(unittest.TestCase):
    def test_running_installed_runtime(self):
        installed = distribution("stephen-tui").locate_file("runtime/__init__.py")
        self.assertEqual(Path(runtime.__file__).resolve(), installed.resolve())
        self.assertNotEqual(installed.resolve(), Path(__file__).resolve().parents[2] / "runtime/__init__.py")

    def test_calendar_registry_and_timezone(self):
        broker = MockCredentialBroker(lambda *args: False)
        registry = calendar_read_mock_registry(MockCalendarReadProvider(), broker,
                                               user_ref="sample", grant_ref="sample")
        binding = registry.resolve("calendar.read", "calendar-read", "1.0")
        self.assertEqual(binding.descriptor.binding_id, "calendar-read-mock-v1")
        self.assertEqual(ZoneInfo("Asia/Shanghai").key, "Asia/Shanghai")

    def test_wecom_public_pages(self):
        for url in ("/", "/privacy"):
            with self.subTest(url=url):
                self.assertIn("<html", PUBLIC_PAGES[url].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
