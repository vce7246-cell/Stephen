"""Offline tests for bounded public GitHub repository discovery."""

import json
import io
import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from runtime.ai_research.repository_discovery import (
    GitHubDiscoveryTransport, GitHubRepositoryDiscovery,
)


NOW = datetime(2026, 10, 12, 3, tzinfo=timezone.utc)


def repository(**changes):
    item = {"id": 42, "full_name": "lab/agent-kit",
            "html_url": "https://github.com/lab/agent-kit", "private": False,
            "fork": False, "archived": False, "stargazers_count": 200,
            "description": "An AI agent toolkit", "created_at": "2026-10-01T00:00:00Z",
            "pushed_at": "2026-10-10T00:00:00Z"}
    return {**item, **changes}


class SearchTransport:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        query = parse_qs(urlsplit(url).query)["q"][0]
        response = self.responses.get(query, {"total_count": 0,
                                              "incomplete_results": False, "items": []})
        if isinstance(response, Exception):
            raise response
        return json.dumps(response).encode()


class RepositoryDiscoveryTests(unittest.TestCase):
    def test_fixed_queries_deduplicate_and_do_not_infer_growth(self):
        responses = {
            "topic:ai-agent created:>=2026-09-12 archived:false fork:false": {
                "total_count": 2, "incomplete_results": False,
                "items": [repository(), repository(id=43, fork=True)]},
            "topic:ai-agent pushed:>=2026-10-05 archived:false fork:false": {
                "total_count": 1, "incomplete_results": False, "items": [repository()]},
        }
        transport = SearchTransport(responses)
        result = GitHubRepositoryDiscovery(transport).discover(NOW)
        self.assertEqual(8, len(transport.calls))
        self.assertEqual(1, len(result.items))
        self.assertEqual(("new", "recently_pushed"), result.items[0]["signals"])
        self.assertEqual(200, result.items[0]["stars_total"])
        self.assertNotIn("stars_7d", result.items[0])
        self.assertEqual({"complete"}, {row["status"] for row in result.coverage})

    def test_partial_coverage_is_not_called_complete(self):
        responses = {
            "topic:llm created:>=2026-09-12 archived:false fork:false": {
                "total_count": 30, "incomplete_results": False, "items": [repository()]},
            "topic:ai-agent pushed:>=2026-10-05 archived:false fork:false": {
                "total_count": 0, "incomplete_results": True, "items": []},
            "topic:agent-skills pushed:>=2026-10-05 archived:false fork:false":
                OSError("private transport detail"),
        }
        result = GitHubRepositoryDiscovery(SearchTransport(responses)).discover(NOW)
        by_query = {(row["topic"], row["cohort"]): row for row in result.coverage}
        self.assertEqual("partial", by_query[("llm", "created")]["status"])
        self.assertEqual("page_limit", by_query[("llm", "created")]["reason"])
        self.assertEqual("partial", by_query[("ai-agent", "pushed")]["status"])
        self.assertEqual("error", by_query[("agent-skills", "pushed")]["status"])
        self.assertNotIn("private transport detail", str(result.coverage))

    def test_untrusted_repository_metadata_is_rejected(self):
        responses = {
            "topic:llm created:>=2026-09-12 archived:false fork:false": {
                "total_count": 3, "incomplete_results": False,
                "items": [repository(html_url="https://evil.example/repo"),
                          repository(full_name="lab/../escape", id=43),
                          repository(id=44, created_at="2026-10-13T00:00:00Z")]}}
        result = GitHubRepositoryDiscovery(SearchTransport(responses)).discover(NOW)
        self.assertEqual((), result.items)

    def test_transport_rejects_arbitrary_searches_without_network(self):
        transport = GitHubDiscoveryTransport()
        for url in (
            "https://api.github.com/repos/lab/agent-kit/readme",
            "https://github.com/search/repositories?q=agent",
            "https://api.github.com/search/repositories?q=secret",
            "https://api.github.com/search/repositories?q=topic%3Allm",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                transport.get(url)

        class OversizedOpener:
            def open(self, request, timeout):
                return io.BytesIO(b"x" * 750_001)

        transport._opener = OversizedOpener()
        valid_url = "https://api.github.com/search/repositories?" + (
            "q=topic%3Aagent-skills+created%3A%3E%3D2026-09-12+archived%3Afalse+fork%3Afalse"
            "&sort=stars&order=desc&per_page=20&page=1")
        with self.assertRaisesRegex(ValueError, "response too large"):
            transport.get(valid_url)


if __name__ == "__main__":
    unittest.main()
