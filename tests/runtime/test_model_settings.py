"""Local model configuration has no network or credential side effects."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.wecom_dev import model_client, planner_fallback_client


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "models.env"
        path_patch = patch("runtime.conversation.model_settings.model_settings_path",
                           return_value=self.file)
        path_patch.start()
        self.addCleanup(path_patch.stop)
        env_patch = patch.dict(os.environ, {}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_missing_file_keeps_existing_environment(self):
        os.environ["PLANNER_MODEL"] = "original"
        self.assertEqual({"PLANNER_MODEL": "original"}, load_model_settings())

    def test_explicit_file_path_is_required_and_does_not_echo_contents(self):
        selected = Path(self.temp.name) / "models.env.txt"
        with self.assertRaisesRegex(ValueError, "explicit model settings file unavailable"):
            load_model_settings(selected)
        selected.write_text("PLANNER_MODEL=selected\nSTEPHEN_FALLBACK_API_KEY=private\n",
                            encoding="utf-8")
        self.assertEqual("selected", load_model_settings(selected)["PLANNER_MODEL"])
        selected.write_text("STEPHEN_FALLBACK_API_KEY=private\nBAD=value\n", encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            load_model_settings(selected)
        self.assertNotIn("private", str(raised.exception))

    def test_file_and_explicit_process_override(self):
        self.file.write_text("# local model routes\nPLANNER_MODEL=from-file\n"
                             "STEPHEN_FALLBACK_API_KEY='opaque#value=1'\n", encoding="utf-8")
        os.environ["PLANNER_MODEL"] = "from-process"
        settings = load_model_settings()
        self.assertEqual("from-process", settings["PLANNER_MODEL"])
        self.assertEqual("opaque#value=1", settings["STEPHEN_FALLBACK_API_KEY"])

    def test_invalid_or_duplicate_lines_hide_values(self):
        for content in ("STEPHEN_FALLBACK_API_KEY=private\n"
                        "STEPHEN_FALLBACK_API_KEY=other\n",
                        "OTHER_KEY=private\n", "STEPHEN_FALLBACK_API_KEY='private\n"):
            with self.subTest(content=content.split("=")[0]):
                self.file.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError) as raised:
                    load_model_settings()
                self.assertNotIn("private", str(raised.exception))

    def test_complete_primary_file_uses_local_cpa_without_legacy_config(self):
        self.file.write_text("PLANNER_MODEL=plan\nRESPONSE_MODEL=reply\n"
                             "STEPHEN_PRIMARY_ENDPOINT=http://127.0.0.1:8317/v1/chat/completions\n"
                             "STEPHEN_PRIMARY_API_KEY=local-secret\n", encoding="utf-8")
        settings = load_model_settings()
        with patch("runtime.conversation.wecom_dev.PROXY_CONFIG",
                   Path(self.temp.name) / "absent"):
            primary = model_client(settings["PLANNER_MODEL"], settings=settings)
        self.assertEqual("local-proxy", primary.provider_id)
        self.assertEqual("plan", primary.model_id)
        self.assertEqual("local-secret", primary.provider.api_key)
        self.assertIsNone(planner_fallback_client(primary, settings=settings))

    def test_incomplete_or_remote_primary_fails_closed_without_key_echo(self):
        for endpoint, key in (("http://127.0.0.1:8317/v1/chat/completions", ""),
                              ("https://remote.example/v1/chat/completions", "private")):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError) as raised:
                    model_client("plan", settings={"STEPHEN_PRIMARY_ENDPOINT": endpoint,
                                                   "STEPHEN_PRIMARY_API_KEY": key})
                self.assertNotIn("private", str(raised.exception))

    def test_deepseek_fallback_requires_official_chat_endpoint_and_json_mode(self):
        primary = model_client("plan", settings={
            "STEPHEN_PRIMARY_ENDPOINT": "http://127.0.0.1:8317/v1/chat/completions",
            "STEPHEN_PRIMARY_API_KEY": "local"})
        settings = {
            "STEPHEN_FALLBACK_PROVIDER_ID": "deepseek",
            "STEPHEN_FALLBACK_MODEL": "deepseek-v4-flash",
            "STEPHEN_FALLBACK_ENDPOINT": "https://platform.deepseek.com",
            "STEPHEN_FALLBACK_API_KEY": "synthetic",
            "STEPHEN_FALLBACK_APPROVAL": "personal-context"}
        with self.assertRaisesRegex(ValueError, "official Chat Completions endpoint"):
            planner_fallback_client(primary, settings=settings)
        settings["STEPHEN_FALLBACK_ENDPOINT"] = "https://api.deepseek.com/chat/completions"
        fallback = planner_fallback_client(primary, settings=settings)
        self.assertTrue(fallback.provider.json_object_planning)
        self.assertFalse(primary.provider.json_object_planning)

    def test_fallback_file_still_requires_complete_distinct_approved_route(self):
        primary = model_client("plan", settings={
            "STEPHEN_PRIMARY_ENDPOINT": "http://127.0.0.1:8317/v1/chat/completions",
            "STEPHEN_PRIMARY_API_KEY": "local"})
        self.file.write_text("STEPHEN_FALLBACK_PROVIDER_ID=independent\n"
                             "STEPHEN_FALLBACK_MODEL=second\n"
                             "STEPHEN_FALLBACK_ENDPOINT=https://other.example/v1/chat/completions\n"
                             "STEPHEN_FALLBACK_API_KEY=private\n"
                             "STEPHEN_FALLBACK_APPROVAL=personal-context\n", encoding="utf-8")
        alternate = planner_fallback_client(primary, settings=load_model_settings())
        self.assertEqual("independent", alternate.provider_id)
        self.file.write_text("STEPHEN_FALLBACK_API_KEY=private\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            planner_fallback_client(primary, settings=load_model_settings())


if __name__ == "__main__":
    unittest.main()
