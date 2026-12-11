"""Bounded discovery of public AI repositories; not a recommendation or live tool."""

import json
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit


TOPICS = ("ai-agent", "llm", "mcp", "agent-skills")
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class GitHubDiscoveryTransport:
    def __init__(self):
        self._opener = urllib.request.build_opener(_NoRedirect)

    def get(self, url: str) -> bytes:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "api.github.com"
                or parsed.path != "/search/repositories" or parsed.fragment
                or not parsed.query):
            raise ValueError("unapproved GitHub discovery endpoint")
        parameters = parse_qs(parsed.query)
        if (set(parameters) != {"q", "sort", "order", "per_page", "page"}
                or any(len(values) != 1 for values in parameters.values())
                or parameters["order"] != ["desc"] or parameters["per_page"] != ["20"]
                or parameters["page"] != ["1"]):
            raise ValueError("unapproved GitHub discovery query")
        match = re.fullmatch(
            r"topic:(ai-agent|llm|mcp|agent-skills) "
            r"(created|pushed):>=\d{4}-\d{2}-\d{2} archived:false fork:false",
            parameters["q"][0])
        if not match or parameters["sort"] != ["stars" if match[2] == "created"
                                               else "updated"]:
            raise ValueError("unapproved GitHub discovery query")
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "personal-ai-research-discovery",
        })
        with self._opener.open(request, timeout=10) as response:
            payload = response.read(750_001)
        if len(payload) > 750_000:
            raise ValueError("GitHub discovery response too large")
        return payload


@dataclass(frozen=True)
class RepositoryDiscoveryResult:
    items: tuple[dict, ...]
    coverage: tuple[dict, ...]


class GitHubRepositoryDiscovery:
    """Search fixed topics only; recent activity is not a growth measurement."""

    def __init__(self, transport):
        self.transport = transport

    @staticmethod
    def _date(value: str) -> datetime:
        if not isinstance(value, str):
            raise ValueError("invalid repository date")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() is None:
            raise ValueError("repository date requires offset")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _item(raw: dict, start: datetime, activity_start: datetime,
              now: datetime) -> dict | None:
        if (not isinstance(raw, dict) or raw.get("private") is not False
                or raw.get("fork") is not False or raw.get("archived") is not False):
            return None
        name = raw.get("full_name")
        if (not isinstance(name, str) or not REPOSITORY_NAME.fullmatch(name)
                or any(part in {".", ".."} for part in name.split("/"))
                or raw.get("html_url") != f"https://github.com/{name}"
                or type(raw.get("id")) is not int or raw["id"] <= 0
                or type(raw.get("stargazers_count")) is not int
                or raw["stargazers_count"] < 0):
            return None
        try:
            created = GitHubRepositoryDiscovery._date(raw.get("created_at"))
            pushed = GitHubRepositoryDiscovery._date(raw.get("pushed_at"))
        except (ValueError, TypeError):
            return None
        if created > now or pushed > now or pushed < created:
            return None
        signals = tuple(signal for signal, eligible in (
            ("new", start <= created <= now),
            ("recently_pushed", activity_start <= pushed <= now))
            if eligible)
        if not signals:
            return None
        description = raw.get("description")
        return {"id": raw["id"], "full_name": name, "canonical_url": raw["html_url"],
                "description": description[:500] if isinstance(description, str) else "",
                "created_at": created.isoformat(), "pushed_at": pushed.isoformat(),
                "stars_total": raw["stargazers_count"], "signals": signals}

    def discover(self, now: datetime) -> RepositoryDiscoveryResult:
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("discovery time requires offset")
        now = now.astimezone(timezone.utc)
        created_since = now - timedelta(days=30)
        active_since = now - timedelta(days=7)
        items: dict[int, dict] = {}
        coverage = []
        for topic in TOPICS:
            for field, since in (("created", created_since), ("pushed", active_since)):
                query = f"topic:{topic} {field}:>={since.date()} archived:false fork:false"
                url = "https://api.github.com/search/repositories?" + urlencode({
                    "q": query, "sort": "stars" if field == "created" else "updated",
                    "order": "desc", "per_page": 20, "page": 1})
                try:
                    result = json.loads(self.transport.get(url))
                    if (not isinstance(result, dict)
                            or type(result.get("incomplete_results")) is not bool
                            or type(result.get("total_count")) is not int
                            or result["total_count"] < 0
                            or not isinstance(result.get("items"), list)
                            or len(result["items"]) > 20
                            or result["total_count"] < len(result["items"])):
                        raise ValueError("invalid repository search result")
                    for raw in result["items"]:
                        item = self._item(raw, created_since, active_since, now)
                        if item:
                            previous = items.get(item["id"])
                            if previous and previous["full_name"] != item["full_name"]:
                                continue
                            items[item["id"]] = item
                    reason = ("incomplete_results" if result["incomplete_results"] else
                              "page_limit" if result["total_count"] > len(result["items"])
                              else None)
                    coverage.append({"topic": topic, "cohort": field,
                                     "status": "partial" if reason else "complete",
                                     **({"reason": reason} if reason else {})})
                except (OSError, ValueError, TypeError, UnicodeError):
                    coverage.append({"topic": topic, "cohort": field, "status": "error"})
        return RepositoryDiscoveryResult(tuple(items.values()), tuple(coverage))
