"""The v1.1 health command checks local availability without doing work."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime.database.connection import connect, init_db
from runtime.release.v11_health import inspect


class V11HealthTests(unittest.TestCase):
    def test_reports_healthy_local_services_without_reading_private_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "v11.sqlite3"
            db = connect(db_path)
            init_db(db)
            db.execute("INSERT INTO wecom_deliveries (message_id,sender_ref,body_hash,status,created_at,updated_at) VALUES "
                       "('private-message-id','private-user','hash','unknown',"
                       "'2026-10-22','2026-10-22')")
            db.execute("INSERT INTO wecom_deliveries (message_id,sender_ref,body_hash,status,created_at,updated_at) VALUES "
                       "('queued-message-id','private-user','hash2','queued',"
                       "'2026-10-22','2026-10-22')")
            db.close()
            web_config = root / "web.json"
            web_config.write_text("private configuration", encoding="utf-8")
            with patch("runtime.release.v11_health._tcp_available", return_value=True), patch(
                    "runtime.release.v11_health._http_status",
                    side_effect=[401, 200, 401]) as http:
                result = inspect(db_path, web_config)
            self.assertTrue(result["locally_healthy"])
            self.assertEqual({"queued": 1, "sending": 0, "unknown": 1,
                              "latest_unknown_reason": {"stage": None, "category": None,
                                                        "code": None}},
                             result["wecom_delivery_attention"])
            self.assertNotIn("private-message-id", str(result))
            self.assertNotIn("queued-message-id", str(result))
            self.assertEqual([("/wecom/callback", 8765), ("/login", 8766), ("/", 8766)],
                             [call.args for call in http.call_args_list])
            self.assertNotIn("private configuration", str(result))

    def test_missing_database_and_wrong_auth_status_are_not_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("runtime.release.v11_health._tcp_available", return_value=True), patch(
                    "runtime.release.v11_health._http_status", side_effect=[401, 200, 200]):
                result = inspect(root / "missing.sqlite3", root / "missing.json")
            self.assertFalse(result["locally_healthy"])
            self.assertFalse(result["checks"]["database"])
            self.assertIsNone(result["wecom_delivery_attention"])
            self.assertFalse(result["checks"]["web_private_rejected"])

    def test_unreadable_web_config_reports_unhealthy_without_crashing(self):
        with patch.object(Path, "is_file", side_effect=PermissionError), patch(
                "runtime.release.v11_health._database_ok", return_value=True), patch(
                "runtime.release.v11_health._tcp_available", return_value=True), patch(
                "runtime.release.v11_health._http_status", side_effect=[401, 200, 401]):
            result = inspect(Path("v11.sqlite3"), Path("web.json"))
        self.assertFalse(result["locally_healthy"])
        self.assertFalse(result["checks"]["web_config_present"])
