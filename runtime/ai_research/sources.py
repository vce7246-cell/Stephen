"""Fixed public research sources and bounded, read-only source adapters."""

import html
import json
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urlsplit


FEED_RICH_MIN_CHARS = 500
GITHUB_MAX_PAGES = 8


@dataclass(frozen=True)
class Source:
    source_id: str
    name: str
    kind: str
    endpoint: str
    article_prefix: str


class SourceCatalog:
    """Code-reviewed entries, never populated from a ToolCall or fetched content."""

    def __init__(self, version: str = "1"):
        if version not in {"1", "2"}:
            raise ValueError("unregistered source catalog version")
        self.version = version
        original = (
            Source("github-transformers", "GitHub Transformers Releases", "github",
                   "https://api.github.com/repos/huggingface/transformers/releases",
                   "https://github.com/huggingface/transformers/releases/"),
            Source("blog-openai", "OpenAI 官方博客", "official_blog", "https://openai.com/news/rss.xml",
                   "https://openai.com/"),
        )
        self.sources = original if version == "1" else (
            original[0],
            Source("blog-huggingface", "Hugging Face Blog", "official_blog",
                   "https://huggingface.co/blog/feed.xml", "https://huggingface.co/blog/"),
            Source("blog-pytorch", "PyTorch Blog", "official_blog",
                   "https://pytorch.org/blog/feed/", "https://pytorch.org/blog/"),
        )

    @classmethod
    def for_grant(cls, repository, grant_ref: str) -> "SourceCatalog":
        grant = repository.one("automation_grants", "grant_id", grant_ref)
        if grant is None:
            return cls()
        try:
            version = json.loads(grant["scope_json"]).get("source_catalog_version")
        except (TypeError, ValueError, AttributeError):
            return cls()
        return cls("2" if version == "2" else "1")

    def select(self, kinds: tuple[str, ...]) -> tuple[Source, ...]:
        if not kinds or not set(kinds) <= {"github", "official_blog"}:
            raise ValueError("unregistered source kind")
        return tuple(source for source in self.sources if source.kind in kinds)


class SourceTransport(Protocol):
    def get(self, url: str) -> bytes: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class GitHubRateLimited(Exception):
    pass


class PublicSourceHTTPTransport:
    """Fixed HTTPS endpoints; optional brokered GitHub auth, no redirects."""

    def __init__(self, catalog: SourceCatalog, github_auth=None, clock=time.time):
        self._catalog = catalog
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._articles: dict[str, tuple[float, frozenset[str]]] = {}
        self._github_auth = github_auth
        self._clock = clock
        self._github_remaining: int | None = None
        self._github_limit: int | None = None
        self._github_reset_at: int | None = None
        self._github_reason: str | None = None
        self._github_blocked_until = 0.0
        self.last_http_status: int | None = None
        self.last_content_type: str | None = None

    def github_rate_limit(self) -> dict:
        return {"limit": self._github_limit, "remaining": self._github_remaining,
                "reset_at": self._github_reset_at,
                "reason": self._github_reason}

    def _record_github_rate(self, headers, error: urllib.error.HTTPError | None = None):
        remaining = headers.get("X-RateLimit-Remaining")
        limit = headers.get("X-RateLimit-Limit")
        reset = headers.get("X-RateLimit-Reset")
        retry = headers.get("Retry-After")
        self._github_remaining = int(remaining) if remaining and remaining.isdecimal() else None
        self._github_limit = int(limit) if limit and limit.isdecimal() else None
        self._github_reset_at = int(reset) if reset and reset.isdecimal() else None
        if error is None:
            self._github_reason = None
            if self._github_remaining == 0 and self._github_reset_at is not None:
                self._github_blocked_until = max(self._github_blocked_until,
                                                 self._github_reset_at)
        elif error.code in {403, 429}:
            body = error.read(4096).lower()
            primary = self._github_remaining == 0
            secondary = bool(retry) or b"rate limit" in body or b"rate_limit" in body
            if primary:
                self._github_reason = "primary_rate_limit"
                self._github_blocked_until = max(self._github_blocked_until,
                                                 self._github_reset_at or self._clock() + 60)
            elif secondary:
                self._github_reason = "secondary_rate_limit"
                wait = int(retry) if retry and retry.isdecimal() else 60
                self._github_blocked_until = max(self._github_blocked_until,
                                                 self._clock() + wait)
            else:
                self._github_reason = "http_" + str(error.code)
        else:
            self._github_reason = "http_" + str(error.code)

    def approve_articles(self, search_ref: str, urls: tuple[str, ...]) -> None:
        approved = set()
        for url in urls:
            allowed = False
            for source in self._catalog.sources:
                if source.kind != "official_blog":
                    continue
                try:
                    allowed = url == _url(url, source.article_prefix)
                except ValueError:
                    continue
                if allowed:
                    break
            if not allowed:
                raise ValueError("unapproved article URL")
            approved.add(url)
        now = time.monotonic()
        self._articles = {ref: entry for ref, entry in self._articles.items()
                          if entry[0] > now}
        self._articles[search_ref] = (now + 300, frozenset(approved))

    def get_article(self, search_ref: str, url: str) -> bytes:
        expiry, urls = self._articles.get(search_ref, (0, frozenset()))
        if time.monotonic() >= expiry or url not in urls:
            raise ValueError("article was not discovered by search")
        return self._fetch(url, article=True)

    def get(self, url: str) -> bytes:
        allowed = any(
            url == source.endpoint or
            source.kind == "github" and url in {
                f"{source.endpoint}?per_page=50&page={page}"
                for page in range(1, GITHUB_MAX_PAGES + 1)}
            for source in self._catalog.sources)
        if not allowed:
            raise ValueError("unapproved source endpoint")
        return self._fetch(url)

    def _fetch(self, url: str, *, article: bool = False) -> bytes:
        if urlsplit(url).scheme != "https":
            raise ValueError("HTTPS source required")
        github = urlsplit(url).hostname == "api.github.com"
        if github and self._clock() < self._github_blocked_until:
            raise GitHubRateLimited(self._github_reason or "rate_limit")
        headers = {
            "User-Agent": "PersonalAssistantResearch/1.0",
            "Accept": "text/html, application/xhtml+xml" if article else
                      "application/json, application/atom+xml, application/rss+xml"}
        if (github and self._github_auth is not None
                and urlsplit(url).path.startswith(
                    "/repos/huggingface/transformers/releases")):
            headers["Authorization"] = self._github_auth.bearer()
        request = urllib.request.Request(url, headers=headers)
        for attempt in range(2):
            try:
                with self._opener.open(request, timeout=10) as response:
                    response_headers = getattr(response, "headers", {})
                    self.last_http_status = getattr(response, "status", None)
                    self.last_content_type = response_headers.get("Content-Type", "").split(";", 1)[0].lower() or None
                    if github:
                        self._record_github_rate(response_headers)
                    content = response.read(1_000_001)
                    if len(content) > 1_000_000:
                        raise ValueError("source response too large")
                    return content
            except urllib.error.HTTPError as error:
                self.last_http_status = error.code
                self.last_content_type = (error.headers.get("Content-Type", "").split(";", 1)[0].lower()
                                          if error.headers else None) or None
                if github:
                    self._record_github_rate(error.headers, error)
                    if self._github_reason in {"primary_rate_limit", "secondary_rate_limit"}:
                        raise GitHubRateLimited(self._github_reason) from None
                raise
            except (TimeoutError, urllib.error.URLError):
                if attempt:
                    raise


def _date(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("missing source date")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("source date requires offset")
    return parsed.astimezone(timezone.utc)


def _text(value: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid source text")
    value = re.sub(r"<[^>]*>", " ", value)
    value = html.unescape(value)
    value = re.sub(r"<[^>]*>", " ", value)
    value = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", " ", value)
    return " ".join(value.split())[:limit]


def _url(value: str, prefix: str) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ValueError("invalid citation URL")
    parts, expected = urlsplit(value), urlsplit(prefix)
    if (parts.scheme != "https" or parts.netloc != expected.netloc
            or not parts.path.startswith(expected.path) or parts.username or parts.password
            or any(part in {".", ".."} for part in parts.path.split("/"))
            or re.search(r"%2e|%2f|%5c", parts.path, re.IGNORECASE)):
        raise ValueError("unapproved citation URL")
    return value.split("#", 1)[0].split("?", 1)[0]


@dataclass(frozen=True)
class SourceItem:
    source_id: str
    source_kind: str
    stable_id: str
    canonical_url: str
    title: str
    published_at: str
    updated_at: str | None
    excerpt: str
    excerpt_kind: str
    excerpt_truncated: bool
    content: str | None = None
    content_truncated: bool = False


class _ArticleText(HTMLParser):
    """Prefer article/main text while excluding page furniture and scripts."""

    _SKIP = frozenset({"script", "style", "nav", "footer", "header", "aside", "noscript"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.main: list[str] = []
        self.body: list[str] = []
        self.length = 0

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)
        if self.length and tag in {"p", "li", "h1", "h2", "h3"}:
            self.handle_data(". ")

    def handle_endtag(self, tag):
        if tag in self.stack:
            self.stack = self.stack[:len(self.stack) - 1 - self.stack[::-1].index(tag)]

    def handle_data(self, data):
        if (self.length >= 30000 or not self.stack
                or any(tag in self._SKIP for tag in self.stack)):
            return
        value = data[:30000 - self.length]
        self.length += len(value)
        if "body" in self.stack:
            self.body.append(value)
        if "article" in self.stack or "main" in self.stack:
            self.main.append(value)


def article_text(raw: bytes, limit: int = 24000) -> tuple[str, bool]:
    parser = _ArticleText()
    parser.feed(raw.decode("utf-8", "replace"))
    preferred = _text(" ".join(parser.main), 30001)
    fallback = _text(" ".join(parser.body), 30001)
    content = preferred if len(preferred) >= 100 else fallback
    return content[:limit], len(content) > limit or parser.length >= 30000


class SourceAdapter(Protocol):
    def search(self, source: Source, start: datetime, end: datetime,
               transport: SourceTransport) -> tuple[list[SourceItem], bool]: ...


class SourcePartial(Exception):
    def __init__(self, items: list[SourceItem]):
        self.items = items


class GitHubReleaseAdapter:
    def search(self, source: Source, start: datetime, end: datetime,
               transport: SourceTransport) -> tuple[list[SourceItem], bool]:
        items = []
        for page in range(1, GITHUB_MAX_PAGES + 1):
            try:
                response = json.loads(transport.get(f"{source.endpoint}?per_page=50&page={page}"))
            except Exception as exc:
                if items:
                    raise SourcePartial(items) from exc
                raise
            if not isinstance(response, list) or len(response) > 50:
                raise ValueError("invalid release listing")
            for release in response:
                if not isinstance(release, dict) or release.get("draft") is True:
                    continue
                published = _date(release.get("published_at"))
                if not start <= published < end:
                    continue
                stable_id = release.get("id")
                if type(stable_id) is not int or stable_id <= 0:
                    raise ValueError("invalid release ID")
                body = release.get("body") or ""
                full_body = _text(body, 24001)
                items.append(SourceItem(
                    source.source_id, source.kind, str(stable_id),
                    _url(release.get("html_url"), source.article_prefix),
                    _text(release.get("name") or release.get("tag_name"), 160),
                    published.isoformat(),
                    _date(release["updated_at"]).isoformat() if release.get("updated_at") else None,
                    full_body[:4000], "release_notes", len(full_body) > 4000,
                    full_body[:24000], len(full_body) > 24000))
            if len(response) < 50:
                return items, True
        return items, False


class OfficialBlogAdapter:
    def search(self, source: Source, start: datetime, end: datetime,
               transport: SourceTransport) -> tuple[list[SourceItem], bool]:
        root = ET.fromstring(transport.get(source.endpoint))
        entries = root.findall("./channel/item")
        atom = False
        if not entries:
            entries = root.findall("{http://www.w3.org/2005/Atom}entry")
            atom = True
        if not entries and root.tag not in {"rss", "{http://www.w3.org/2005/Atom}feed"}:
            raise ValueError("invalid official feed")
        items = []
        for entry in entries[:100]:
            if atom:
                ns = "{http://www.w3.org/2005/Atom}"
                link = next((node.get("href") for node in entry.findall(ns + "link")
                             if node.get("rel", "alternate") == "alternate"), None)
                date = entry.findtext(ns + "published") or entry.findtext(ns + "updated")
                title = entry.findtext(ns + "title")
                excerpt = entry.findtext(ns + "summary") or ""
                full = entry.findtext(ns + "content") or ""
            else:
                link = entry.findtext("link")
                date = entry.findtext("pubDate")
                title = entry.findtext("title")
                excerpt = entry.findtext("description") or ""
                full = entry.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            if not atom:
                from email.utils import parsedate_to_datetime
                published = parsedate_to_datetime(date).astimezone(timezone.utc)
            else:
                published = _date(date)
            if not start <= published < end:
                continue
            canonical = _url(link, source.article_prefix)
            full_text, full_cut = (article_text(("<body>" + full + "</body>").encode(), 24000)
                                   if full else ("", False))
            summary, summary_cut = (article_text(("<body>" + excerpt + "</body>").encode(), 24000)
                                    if excerpt else ("", False))
            evidence = full_text if len(full_text) >= FEED_RICH_MIN_CHARS else summary
            evidence_cut = full_cut if evidence == full_text else summary_cut
            rich = len(evidence) >= FEED_RICH_MIN_CHARS
            items.append(SourceItem(source.source_id, source.kind, canonical, canonical,
                                    _text(title, 160), published.isoformat(), None,
                                    evidence[:4000], "feed_full_content" if rich else "feed_excerpt",
                                    evidence_cut or len(evidence) > 4000,
                                    evidence if rich else None, evidence_cut if rich else False))
        complete = True
        for entry in entries[100:]:
            try:
                if atom:
                    ns = "{http://www.w3.org/2005/Atom}"
                    date = entry.findtext(ns + "published") or entry.findtext(ns + "updated")
                    published = _date(date)
                else:
                    from email.utils import parsedate_to_datetime
                    published = parsedate_to_datetime(entry.findtext("pubDate")).astimezone(timezone.utc)
            except (TypeError, ValueError):
                complete = False
                break
            if start <= published < end:
                complete = False
                break
        if source.source_id == "blog-pytorch" and len(entries) >= 10 and len(items) == len(entries):
            complete = False
        return items, complete
