"""Offline startup tests; no production database, tokens, or runner process."""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.release import runner_startup


def synthetic_config():
    return {
        "WECOM_CORP_ID": "test-corp",
        "WECOM_AGENT_ID": "12",
        "WECOM_CORP_SECRET": "not-a-real-secret",
        "WECOM_CALLBACK_TOKEN": "not-a-real-token",
        "WECOM_ENCODING_AES_KEY": base64.b64encode(bytes(range(32))).decode().rstrip("="),
        "WECOM_SENDER_USERS_JSON": json.dumps({"fake-sender": "user"}),
        "GOOGLE_OAUTH_CLIENT_ID": "fake-client-id",
        "GOOGLE_OAUTH_CLIENT_SECRET": "not-a-real-client-secret",
        "PLANNER_MODEL": "gpt-6-luna",
        "RESPONSE_MODEL": "gpt-6-sol",
    }


class RunnerStartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "runner-startup.dpapi"

    def test_missing_config_fails_closed_without_changing_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            result = runner_startup.check(Path(self.temp.name) / "unused.db", self.path)
            self.assertEqual(["startup_config_missing"], result["errors"])
            self.assertNotIn("WECOM_CORP_SECRET", os.environ)

    def test_save_load_and_environment_are_complete(self):
        config = synthetic_config()
        with patch("runtime.release.runner_startup._protect", side_effect=lambda data, unprotect=False: data):
            runner_startup.save(config, self.path)
            self.assertEqual(config, runner_startup.load(self.path))
            with patch.dict(os.environ, {}, clear=True):
                runner_startup.load_environment(self.path)
                self.assertEqual(config["GOOGLE_OAUTH_CLIENT_ID"], os.environ["GOOGLE_OAUTH_CLIENT_ID"])

    def test_missing_field_rejected_before_writing(self):
        config = synthetic_config()
        del config["GOOGLE_OAUTH_CLIENT_SECRET"]
        with self.assertRaisesRegex(runner_startup.StartupConfigError, "startup_config_incomplete"):
            runner_startup.save(config, self.path)
        self.assertFalse(self.path.exists())

    def test_existing_config_not_overwritten(self):
        self.path.write_bytes(b"prior-encrypted-data")
        with self.assertRaisesRegex(runner_startup.StartupConfigError, "startup_config_exists"):
            runner_startup.save(synthetic_config(), self.path)
        self.assertEqual(b"prior-encrypted-data", self.path.read_bytes())

    def test_decryption_failure_is_redacted(self):
        self.path.write_bytes(b"invalid-ciphertext")
        with patch("runtime.release.runner_startup._protect", side_effect=OSError("private details")):
            with self.assertRaisesRegex(runner_startup.StartupConfigError,
                                        "^startup_config_decryption_failed$"):
                runner_startup.load(self.path)

    def test_failed_replace_preserves_previous_config(self):
        self.path.write_bytes(b"prior-encrypted-data")
        with patch("runtime.release.runner_startup._protect", side_effect=OSError("encrypt failed")):
            with self.assertRaises(OSError):
                runner_startup.save(synthetic_config(), self.path, replace=True)
        self.assertEqual(b"prior-encrypted-data", self.path.read_bytes())

    def test_failed_first_write_leaves_no_partial_config(self):
        with patch("runtime.release.runner_startup._protect", return_value=b"encrypted"), patch(
                "runtime.release.runner_startup.os.rename", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                runner_startup.save(synthetic_config(), self.path)
        self.assertFalse(self.path.exists())
        self.assertEqual([], list(self.path.parent.glob(".runner-startup-*")))

    def test_manual_configuration_uses_client_file_and_hidden_inputs(self):
        client_file = Path(self.temp.name) / "fake-client.json"
        client_file.write_text(json.dumps({"installed": {"client_id": "fake-client-id",
                                                         "client_secret": "fake-secret"}}))
        with patch("runtime.release.runner_startup.getpass.getpass",
                   side_effect=["fake-sender", "fake-corp-secret", "fake-token",
                                synthetic_config()["WECOM_ENCODING_AES_KEY"]]), patch(
                       "builtins.input", side_effect=["fake-corp", "12"]), patch(
                       "runtime.release.runner_startup.save") as save:
            runner_startup._configure(client_file, replace=False)
        self.assertEqual("fake-secret", save.call_args.args[0]["GOOGLE_OAUTH_CLIENT_SECRET"])
        self.assertEqual({"fake-sender": "user"}, json.loads(
            save.call_args.args[0]["WECOM_SENDER_USERS_JSON"]))

    def test_check_uses_existing_read_only_preflight(self):
        with patch("runtime.release.runner_startup.load_environment") as load, patch(
                "runtime.release.preflight.inspect", return_value={"ready": True}) as inspect:
            result = runner_startup.check(Path("fake.db"), self.path)
        load.assert_called_once_with(self.path)
        inspect.assert_called_once_with(Path("fake.db"), runner=True)
        self.assertTrue(result["ready"])

    def test_update_wecom_outbound_validates_then_preserves_other_fields(self):
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        class Opener:
            def open(self, request, timeout):
                self_request = request
                self.assert_gettoken(self_request)
                return Response(b'{"errcode":0,"access_token":"fake-token","expires_in":7200}')

            @staticmethod
            def assert_gettoken(request):
                if "/gettoken?" not in request.full_url or request.data is not None:
                    raise AssertionError("only gettoken is permitted")

        original = synthetic_config()
        with patch("runtime.release.runner_startup._protect", side_effect=lambda data, unprotect=False: data):
            runner_startup.save(original, self.path)
            with patch("builtins.input", side_effect=["new-corp", "UPDATE WECOM"]), patch(
                    "runtime.release.runner_startup.getpass.getpass",
                    return_value="verified-secret"), patch(
                    "runtime.release.runner_startup.urllib.request.build_opener",
                    return_value=Opener()):
                runner_startup._update_wecom_outbound(self.path)
            updated = runner_startup.load(self.path)
        self.assertEqual("new-corp", updated.pop("WECOM_CORP_ID"))
        self.assertEqual("verified-secret", updated.pop("WECOM_CORP_SECRET"))
        original.pop("WECOM_CORP_ID")
        original.pop("WECOM_CORP_SECRET")
        self.assertEqual(original, updated)

    def test_update_wecom_outbound_rejection_preserves_original(self):
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        class Opener:
            def open(self, request, timeout):
                return Response(b'{"errcode":40001,"errmsg":"private credential"}')

        with patch("runtime.release.runner_startup._protect", side_effect=lambda data, unprotect=False: data):
            runner_startup.save(synthetic_config(), self.path)
            original_bytes = self.path.read_bytes()
            with patch("builtins.input", return_value=""), patch(
                    "runtime.release.runner_startup.getpass.getpass",
                    return_value="wrong-secret"), patch(
                    "runtime.release.runner_startup.urllib.request.build_opener",
                    return_value=Opener()):
                with self.assertRaisesRegex(runner_startup.StartupConfigError,
                                            "wecom_gettoken_rejected_40001") as captured:
                    runner_startup._update_wecom_outbound(self.path)
            self.assertEqual(original_bytes, self.path.read_bytes())
            self.assertNotIn("private", str(captured.exception))
            self.assertNotIn("wrong-secret", str(captured.exception))

    def test_update_wecom_outbound_requires_confirmation(self):
        with patch("runtime.release.runner_startup._protect", side_effect=lambda data, unprotect=False: data):
            runner_startup.save(synthetic_config(), self.path)
            original_bytes = self.path.read_bytes()
            with patch("builtins.input", side_effect=["", "NO"]), patch(
                    "runtime.release.runner_startup.getpass.getpass",
                    return_value="candidate-secret"), patch(
                    "runtime.release.runner_startup.WeComAPI._access_token",
                    return_value="synthetic-token"), patch(
                    "runtime.release.runner_startup.urllib.request.build_opener"):
                with self.assertRaisesRegex(runner_startup.StartupConfigError,
                                            "wecom_update_not_confirmed"):
                    runner_startup._update_wecom_outbound(self.path)
            self.assertEqual(original_bytes, self.path.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_real_dpapi_survives_fresh_process_with_synthetic_data(self):
        runner_startup.save(synthetic_config(), self.path)
        process = subprocess.run(
            [sys.executable, "-c",
             "from pathlib import Path; from runtime.release.runner_startup import load; "
             "load(Path(__import__('sys').argv[1])); print('ready')", str(self.path)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(0, process.returncode, "fresh process could not decrypt fake configuration")
        self.assertEqual("ready", process.stdout.strip())


if __name__ == "__main__":
    unittest.main()
