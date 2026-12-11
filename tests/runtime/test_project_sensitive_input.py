"""Project proposal input: documentation is data; synthetic secrets stay local."""
import json
import unittest

from runtime.memory.service import _SENSITIVE
from tests.runtime import test_project_execution_budget as fixtures


SAFE = {
    "api_key_prose": "Configure an API Key before using the service.",
    "token_prose": "Token usage and token limits are documented here.",
    "password_prose": "Password settings are described in the manual.",
    "http_url": "Documentation: http://example.invalid/docs",
    "https_url": "Source: https://example.invalid/src/server/chatCore.ts",
    "ordinary_query": "https://example.invalid/docs?page=2&lang=zh",
    "placeholders": "API_KEY=YOUR_API_KEY\nTOKEN=${ACCESS_TOKEN}\nPassword: <YOUR_PASSWORD>",
    "chinese_placeholder": "OPENAI_API_KEY=你的 API Key",
    "bearer_prose": "The Authorization header uses the Bearer Token scheme.",
    "mixed_documentation": "API Key, Token, Password; https://example.invalid/docs",
}
SECRETS = {
    "api_key_assignment": "OPENAI_API_KEY=synthetic-only-private-value",
    "password_assignment": "password: synthetic-only-password",
    "short_password": "password=ab",
    "quoted_assignment": '"api_key": "synthetic-only-private-value"',
    "bearer": "Authorization: Bearer synthetic-only-bearer-value",
    "bearer_without_label": "Bearer synthetic-only-bearer-value",
    "provider_key": "sk-proj-" + "SyntheticNotReal12345" * 3,
    "github_key": "ghp_" + "SyntheticNotReal12345" * 2,
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.syntheticSignatureOnly123",
    "private_key": "-----BEGIN PRIVATE KEY-----\nsynthetic-only\n-----END PRIVATE KEY-----",
    "url_userinfo": "https://synthetic-user:synthetic-password@example.invalid/docs",
    "url_username": "http://synthetic-user@example.invalid/docs",
    "query_api_key": "https://example.invalid/?api_key=synthetic-only",
    "query_access_token": "https://example.invalid/?access_token=synthetic-only",
    "query_password": "https://example.invalid/?password=synthetic-only",
    "query_key": "https://example.invalid/?key=synthetic-only",
    "query_id_token": "https://example.invalid/?id_token=synthetic-only",
    "query_signature": "https://example.invalid/?X-Amz-Signature=synthetic-only",
    "encoded_query_key": "https://example.invalid/?%61pi%5fkey=synthetic-only",
    "fragment_token": "https://example.invalid/#access_token=synthetic-only",
    "mixed_secret": "Password documentation https://example.invalid/docs\nsecret=synthetic-only",
    "email": "synthetic@example.invalid",
    "phone": "13800000000",
    "verification_code": "验证码：123456",
}


class ProjectSensitiveInputTests(unittest.TestCase):
    def setUp(self):
        self.base = fixtures.ProjectBudgetContractTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def check_input(self, content, blocked):
        (self.base.f.root / "README.md").write_text(content, encoding="utf-8")
        if blocked:
            with self.assertRaisesRegex(ValueError, "sensitive input"):
                self.base.preview()
            self.assertEqual(0, self.base.db.execute("SELECT count(*) FROM project_task_model_budgets").fetchone()[0])
        else:
            self.assertEqual("pending", self.base.preview()["status"])
        self.assertEqual(0, self.base.provider.calls)

    def test_current_readme_reproduces_old_matches_and_can_preview(self):
        # Reproduce the pilot README's match profile with fixed public documentation.
        content = "\n".join(SAFE[key] for key in (
            "api_key_prose", "token_prose", "password_prose", "http_url", "https_url"))
        content += "\nSee the API Key documentation."
        matches = list(_SENSITIVE.finditer(content))
        urls = sum(m.group().lower().startswith(("http://", "https://")) for m in matches)
        self.assertEqual((5, 2), (len(matches) - urls, urls))
        self.check_input(content, False)

    def test_instruction_secret_blocks_whole_payload(self):
        self.base.request["instruction"] = "Explain documentation; password=synthetic-only"
        self.check_input("Safe project description", True)

    def test_structured_secret_field_blocks(self):
        from runtime.scope.sensitive_input import contains_sensitive_input
        self.assertTrue(contains_sensitive_input({"files": [], "context": {"api_key": "synthetic-only"}}))

    def test_structured_ordinary_docs_pass(self):
        from runtime.scope.sensitive_input import contains_sensitive_input
        self.assertFalse(contains_sensitive_input({"context": {"text": SAFE["mixed_documentation"]}}))

    def test_numeric_password_field_blocks(self):
        from runtime.scope.sensitive_input import contains_sensitive_input
        self.assertTrue(contains_sensitive_input({"context": {"password": 123456}}))

    def test_secret_introduced_after_budget_confirmation_blocks_before_provider(self):
        self.base.authorize()
        (self.base.f.root / "README.md").write_text("password=synthetic-only", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sensitive input"):
            self.base.prepare()
        self.assertEqual(0, self.base.provider.calls)
        self.assertEqual(0, self.base.db.execute("SELECT count(*) FROM goal_model_meter").fetchone()[0])

    def test_memory_policy_unchanged(self):
        self.assertIsNotNone(_SENSITIVE.search("API Key https://example.invalid"))


def add_case(name, content, blocked):
    def test(self):
        self.check_input(content, blocked)
    test.__name__ = "test_" + name
    setattr(ProjectSensitiveInputTests, test.__name__, test)


for name, content in SAFE.items():
    add_case("allows_" + name, content, False)
for name, content in SECRETS.items():
    add_case("blocks_" + name, content, True)
