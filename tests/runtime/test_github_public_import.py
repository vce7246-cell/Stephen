"""Local GitHub public-read enrollment; no real token or network."""

import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.credentials.github_public import GITHUB_SCOPE
from runtime.credentials.import_github_public import import_token
from runtime.conversation.wecom_dev import _research_transport
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository


class _Store:
    def __init__(self):
        self.data = {}

    def put(self, ref, revision, token, refresh):
        self.data[ref, revision] = token

    def has(self, ref, revision):
        return (ref, revision) in self.data

    def access_token(self, ref, revision):
        return self.data[ref, revision]

    def remove(self, ref):
        self.data = {key: value for key, value in self.data.items() if key[0] != ref}


class _Opener:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0
        self.authenticated = False
        self.authenticated_github = False
        self.replies = {}

    def open(self, request, timeout):
        self.calls += 1
        self.authenticated = request.get_header("Authorization") == "Bearer github_pat_fixture"
        if request.full_url.startswith("https://api.github.com/"):
            self.authenticated_github = self.authenticated
        if self.fail:
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized",
                {"Content-Type": "application/json", "X-RateLimit-Limit": "5000",
                 "X-RateLimit-Remaining": "4998"}, io.BytesIO(b"secret-response-body"))
        response = io.BytesIO(self.replies.get(request.full_url, b"[]"))
        response.status = 200
        response.headers = {"X-RateLimit-Limit": "5000",
                            "X-RateLimit-Remaining": "4999",
                            "X-RateLimit-Reset": "2000000000",
                            "Content-Type": "application/json; charset=utf-8"}
        return response


class GitHubPublicImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        now = datetime.now(timezone.utc)
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("grant", "daily-ai-research-briefing", "user",
             json.dumps({"version": 1, "capabilities": ["ai-research-search", "ai-research-read"],
                         "source_catalog_version": "1",
                         "sources": ["github-transformers", "blog-openai"]}),
             json.dumps({"version": 1, "channels": ["mock"]}), "Asia/Shanghai",
             (now - timedelta(days=1)).isoformat(),
             (now + timedelta(days=1)).isoformat(), now.isoformat(),
             now.isoformat(), now.isoformat()))
        self.store = _Store()
        self.opener = _Opener()
        self.patches = (
            patch("runtime.credentials.import_github_public.WeComConfig.from_environment",
                  return_value=SimpleNamespace(sender_users={"wecom": "user"})),
            patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore",
                  return_value=self.store),
            patch("runtime.ai_research.sources.urllib.request.build_opener",
                  return_value=self.opener),
        )
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.db.close()
        self.temp.cleanup()

    def _import(self, token="github_pat_fixture", diagnostic_sink=None):
        return import_token(self.path, "grant", read_token=lambda _: token,
                            store_factory=lambda: self.store,
                            diagnostic_sink=diagnostic_sink)

    def test_import_uses_brokered_transport_and_safe_metadata(self):
        rate = self._import()
        self.assertEqual(5000, rate["limit"])
        self.assertEqual(4999, rate["remaining"])
        self.assertTrue(self.opener.authenticated_github)
        row = self.db.execute("select * from credential_metadata").fetchone()
        self.assertEqual([GITHUB_SCOPE], json.loads(row["granted_scopes_json"]))
        self.assertEqual("active", row["status"])
        self.assertNotIn("github_pat_fixture", str(dict(row)))
        with self.assertRaisesRegex(ValueError, "already exists"):
            self._import()
        self.assertEqual(1, self.opener.calls)

    def test_failed_validation_disables_metadata_and_removes_secret(self):
        self.opener.fail = True
        diagnostics = []
        with self.assertRaises(urllib.error.HTTPError) as failure:
            self._import(diagnostic_sink=diagnostics.append)
        self.assertNotIn("github_pat_fixture", str(failure.exception))
        self.assertEqual({"validation_stage": "release_fetch", "http_status": 401,
                          "rate_limit_remaining": 4998, "rate_limit_limit": 5000,
                          "response_content_type": "application/json",
                          "error_category": "http_error"}, diagnostics[0])
        self.assertNotIn("github_pat_fixture", json.dumps(diagnostics))
        self.assertNotIn("secret-response-body", json.dumps(diagnostics))
        self.assertEqual("disabled", self.db.execute(
            "select status from credential_metadata").fetchone()[0])
        self.assertEqual({}, self.store.data)

    def test_anonymous_limit_bucket_is_rejected(self):
        self.opener.replies = {}
        original_open = self.opener.open

        def anonymous_bucket(request, timeout):
            response = original_open(request, timeout)
            response.headers["X-RateLimit-Limit"] = "60"
            return response

        self.opener.open = anonymous_bucket
        diagnostics = []
        with self.assertRaisesRegex(ValueError, "authenticated GitHub rate-limit"):
            self._import(diagnostic_sink=diagnostics.append)
        self.assertEqual("rate_limit_check", diagnostics[0]["validation_stage"])
        self.assertEqual("authenticated_rate_bucket_unavailable",
                         diagnostics[0]["error_category"])
        self.assertEqual(60, diagnostics[0]["rate_limit_limit"])
        self.assertEqual({}, self.store.data)

    def test_rejects_classic_token_before_storage(self):
        diagnostics = []
        with self.assertRaisesRegex(ValueError, "fine-grained"):
            self._import("ghp_fixture", diagnostic_sink=diagnostics.append)
        self.assertEqual("token_format", diagnostics[0]["validation_stage"])
        self.assertEqual("token_format_invalid", diagnostics[0]["error_category"])
        self.assertIsNone(diagnostics[0]["http_status"])
        self.assertNotIn("ghp_fixture", json.dumps(diagnostics))
        self.assertEqual(0, self.opener.calls)
        self.assertEqual({}, self.store.data)

    def test_brokered_release_body_supplies_rich_synthesis_evidence(self):
        self._import()
        published = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.opener.replies = {
            "https://api.github.com/repos/huggingface/transformers/releases?per_page=50&page=1":
                json.dumps([{"id": 17, "name": "Transformers release", "tag_name": "v17",
                             "published_at": published, "draft": False,
                             "html_url": "https://github.com/huggingface/transformers/releases/tag/v17",
                             "body": "Verified release notes. " * 35}]).encode(),
            "https://openai.com/news/rss.xml": b"<rss><channel/></rss>",
        }

        class Synthesizer:
            def complete_research(self, evidence):
                return json.dumps({"items": [{"why": "这是可核对的版本变更记录。",
                                              "how": "应结合原始发布说明评估适用范围。",
                                              "audience": "关注该库版本变化的开发者。"}]})

        capability = AIResearchCapability(
            Repository(self.db), ResearchConnection("user", "grant", "Asia/Shanghai"),
            transport=_research_transport(self.db, "user", "grant"),
            synthesizer=Synthesizer())
        reply = capability.ask("最近AI有什么更新？")
        self.assertEqual("items", reply.status)
        self.assertTrue(self.opener.authenticated_github)
        self.assertEqual("release_notes", reply.answer.items[0]["excerpt_kind"])
        self.assertIn("为什么值得学：这是可核对的版本变更记录。", reply.text)
        self.assertIn("https://github.com/huggingface/transformers/releases/tag/v17",
                      reply.text)
        self.assertNotIn("github_pat_fixture", reply.text)


if __name__ == "__main__":
    unittest.main()
