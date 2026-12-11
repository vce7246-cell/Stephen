"""AI research search/read semantics over the reviewed public-source catalog."""

import logging
import socket
import urllib.error
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolCallV1, ToolResultV1, VERSION
from runtime.tool_adapters.base import (AdapterDescriptor, GrantDecision, ProviderRequest,
                                        ProviderResponse)
from runtime.ai_research.sources import (GitHubRateLimited, GitHubReleaseAdapter, OfficialBlogAdapter,
                                         SourceCatalog, SourceItem, SourcePartial,
                                         article_text)


SEARCH_BINDING = "fixed-ai-research-search/v1"
READ_BINDING = "fixed-ai-research-read/v1"
logger = logging.getLogger(__name__)
READ_MAX_ITEMS = 24


def _reason(exc: Exception | None) -> str:
    if isinstance(exc, GitHubRateLimited):
        return "rate_limit"
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}" if exc.code in {401, 403, 404, 429, 500, 502, 503} else "http_error"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return "timeout"
    if isinstance(exc, (ValueError, ET.ParseError)):
        return "invalid_response"
    return "source_unavailable"


def search_window(args: dict, catalog: SourceCatalog):
    if set(args) != {"window_start", "window_end", "display_timezone",
                     "source_catalog_version", "source_kinds", "topic", "max_items"}:
        raise ValueError("invalid search arguments")
    start = datetime.fromisoformat(args["window_start"])
    end = datetime.fromisoformat(args["window_end"])
    if (start.tzinfo is None or end.tzinfo is None or start.utcoffset() is None
            or end.utcoffset() is None or not start < end or end - start > timedelta(days=7)
            or args["topic"] != "ai_research" or args["source_catalog_version"] != catalog.version
            or type(args["max_items"]) is not int or not 1 <= args["max_items"] <= 60
            or not isinstance(args["source_kinds"], list)
            or len(set(args["source_kinds"])) != len(args["source_kinds"])):
        raise ValueError("invalid search window or source selection")
    ZoneInfo(args["display_timezone"])
    sources = catalog.select(tuple(args["source_kinds"]))
    return start, end, sources


class ResearchSearchSemantic:
    def __init__(self, catalog: SourceCatalog):
        self.catalog = catalog

    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        _, _, sources = search_window(call.arguments, self.catalog)
        resources = tuple(source.source_id for source in sources)
        if (binding.binding_id != SEARCH_BINDING or set(call.scope["resources"]) != set(resources)
                or call.data_classification != "internal"):
            raise ValueError("unapproved source catalog")
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key, resources,
                               {**call.arguments, "user_ref": call.authorization_context["user_ref"],
                                "grant_ref": call.authorization_context["grant_id"]}, None)

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        return _normalize(call, response, "ai-research-search-result-v1")


class ResearchReadSemantic:
    def prepare(self, call: ToolCallV1, authorization: GrantDecision,
                binding: AdapterDescriptor, idempotency_key: str) -> ProviderRequest:
        args = call.arguments
        if (binding.binding_id != READ_BINDING
                or set(args) != {"search_call_ref", "item_refs", "max_chars_per_item"}
                or not isinstance(args["search_call_ref"], str) or not args["search_call_ref"]
                or not isinstance(args["item_refs"], list)
                or not 1 <= len(args["item_refs"]) <= READ_MAX_ITEMS
                or any(not isinstance(ref, str) or not ref for ref in args["item_refs"])
                or len(set(args["item_refs"])) != len(args["item_refs"])
                or type(args["max_chars_per_item"]) is not int
                or not 1 <= args["max_chars_per_item"] <= 24000
                or call.data_classification != "internal"):
            raise ValueError("invalid research read")
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               tuple(call.scope["resources"]),
                               {**args, "user_ref": call.authorization_context["user_ref"],
                                "grant_ref": call.authorization_context["grant_id"]}, None)

    def normalize(self, call: ToolCallV1, response: ProviderResponse) -> ToolResultV1:
        return _normalize(call, response, "ai-research-read-result-v1")


def _normalize(call: ToolCallV1, response: ProviderResponse, schema: str) -> ToolResultV1:
    if response.status in {"error", "denied"}:
        return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status, None,
                            list(response.observed_effects), [], [], {"adapter": "ai-research"},
                            {"code": response.error_code or "source_unavailable"})
    payload = response.payload
    if (response.status not in {"success", "partial"} or not isinstance(payload, dict)
            or type(payload.get("complete")) is not bool
            or (response.status == "success") != payload["complete"]
            or not isinstance(payload.get("items"), list)):
        raise ValueError("invalid research result")
    return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status,
                        {"schema": schema, **payload}, list(response.observed_effects),
                        [], list(response.provenance), {"adapter": "ai-research"})


@dataclass
class _SearchSnapshot:
    user_ref: str
    grant_ref: str
    resources: tuple[str, ...]
    expires_at: datetime
    items: dict[str, SourceItem]


@dataclass(frozen=True)
class SourceHealth:
    source_id: str
    source_name: str
    last_successful_fetch: str | None = None
    availability: str = "unknown"
    error_reason: str | None = None


class ResearchProvider:
    """Shared in-process search/read snapshot; no arbitrary URL or document fetch."""

    def __init__(self, catalog: SourceCatalog, transport, clock):
        self.catalog, self.transport, self.clock = catalog, transport, clock
        self.adapters = {"github": GitHubReleaseAdapter(),
                         "official_blog": OfficialBlogAdapter()}
        self.snapshots: dict[str, _SearchSnapshot] = {}
        self._health = {source.source_id: SourceHealth(source.source_id, source.name)
                        for source in catalog.sources}

    def health_snapshot(self) -> tuple[dict, ...]:
        rows = []
        for source in self.catalog.sources:
            row = asdict(self._health[source.source_id])
            if source.kind == "github":
                snapshot = getattr(self.transport, "github_rate_limit", None)
                if callable(snapshot):
                    row["rate_limit"] = snapshot()
            rows.append(row)
        return tuple(rows)

    def _record(self, source, availability: str, reason: str | None = None,
                preserve_coverage: bool = False) -> None:
        previous = self._health[source.source_id]
        if (preserve_coverage and availability == "available"
                and previous.error_reason in {"page_limit", "feed_window_limit"}):
            return
        self._health[source.source_id] = SourceHealth(
            source.source_id, source.name,
            self.clock().astimezone(timezone.utc).isoformat() if availability == "available"
            else previous.last_successful_fetch,
            availability, reason)

    def execute_search(self, request: ProviderRequest) -> ProviderResponse:
        if request.binding_id != SEARCH_BINDING:
            raise ValueError("invalid search binding")
        args = {key: value for key, value in request.arguments.items()
                if key not in {"user_ref", "grant_ref"}}
        start, end, sources = search_window(args, self.catalog)
        if request.resources != tuple(source.source_id for source in sources):
            raise ValueError("source mismatch")
        coverage, collected = [], {}
        for source in sources:
            logger.info("ai_research.source_fetch.start", extra={
                "source_id": source.source_id, "tool_call_id": request.call_id})
            try:
                found, complete = self.adapters[source.kind].search(
                    source, start, end, self.transport)
                reason = (None if complete else "feed_window_limit" if source.kind == "official_blog"
                          else "page_limit")
                availability = "available" if complete else "degraded"
                self._record(source, availability, reason)
                logger.info("ai_research.source_fetch.success" if complete else
                            "ai_research.source_fetch.failure", extra={
                                "source_id": source.source_id, "tool_call_id": request.call_id,
                                "availability": availability, "reason_code": reason})
                coverage.append({"source_id": source.source_id,
                                 "status": "complete" if complete else "partial",
                                 **({"reason_code": reason} if reason else {})})
                for item in found:
                    collected[(item.source_id, item.stable_id)] = item
            except SourcePartial as partial:
                reason = _reason(partial.__cause__)
                self._record(source, "degraded", reason)
                logger.warning("ai_research.source_fetch.failure", extra={
                    "source_id": source.source_id, "tool_call_id": request.call_id,
                    "availability": "degraded", "reason_code": reason})
                coverage.append({"source_id": source.source_id, "status": "partial",
                                 "reason_code": reason})
                for item in partial.items:
                    collected[(item.source_id, item.stable_id)] = item
            except Exception as exc:
                reason = _reason(exc)
                self._record(source, "unavailable", reason)
                logger.warning("ai_research.source_fetch.failure", extra={
                    "source_id": source.source_id, "tool_call_id": request.call_id,
                    "availability": "unavailable", "reason_code": reason})
                coverage.append({"source_id": source.source_id, "status": "error",
                                 "reason_code": reason})
        if all(entry["status"] == "error" for entry in coverage):
            return ProviderResponse("error", None, ("read-external",), (), (), "no_effect",
                                    error_code="source_unavailable")
        ordered = sorted(collected.values(), key=lambda item: item.published_at, reverse=True)
        limit = args["max_items"]
        selected = ordered[:limit]
        snapshot_items = {uuid4().hex: item for item in selected}
        self.snapshots[request.call_id] = _SearchSnapshot(
            request.arguments["user_ref"], request.arguments["grant_ref"], request.resources,
            self.clock() + timedelta(minutes=5), snapshot_items)
        approve = getattr(self.transport, "approve_articles", None)
        if callable(approve):
            approve(request.call_id, tuple(item.canonical_url for item in selected
                                           if item.source_kind == "official_blog"))
        rows = [{"item_ref": ref, "source_id": item.source_id,
                 "stable_id": item.stable_id, "source_kind": item.source_kind, "canonical_url": item.canonical_url,
                 "title": item.title, "published_at": item.published_at,
                 "updated_at": item.updated_at, "item_type": (
                     "release" if item.source_kind == "github" else "blog_post"),
                 "provenance_ref": ref} for ref, item in snapshot_items.items()]
        complete = all(entry["status"] == "complete" for entry in coverage) and len(ordered) <= limit
        payload = {"window_start": args["window_start"], "window_end": args["window_end"],
                   "observed_at": self.clock().astimezone(timezone.utc).isoformat(),
                   "source_catalog_version": self.catalog.version, "items": rows,
                   "coverage": coverage, "source_health": self.health_snapshot(),
                   "complete": complete}
        if not complete:
            payload["incomplete_reason"] = "item_limit" if len(ordered) > limit else "source_partial"
        return ProviderResponse("success" if complete else "partial", payload,
                                ("read-external",), (), tuple(snapshot_items), "no_effect")

    def execute_read(self, request: ProviderRequest) -> ProviderResponse:
        if request.binding_id != READ_BINDING:
            raise ValueError("invalid read binding")
        args = request.arguments
        snapshot = self.snapshots.get(args["search_call_ref"])
        if (snapshot is None or self.clock() >= snapshot.expires_at
                or snapshot.resources != request.resources
                or (snapshot.user_ref, snapshot.grant_ref) !=
                   (args["user_ref"], args["grant_ref"])):
            return ProviderResponse("denied", None, (), (), (), "no_effect",
                                    error_code="search_snapshot_unavailable")
        if not set(args["item_refs"]) <= set(snapshot.items):
            return ProviderResponse("denied", None, (), (), (), "no_effect",
                                    error_code="unapproved_item")
        rows, failures = [], []
        truncated = False
        for ref in args["item_refs"]:
            item = snapshot.items[ref]
            content = item.content if item.source_kind == "github" else None
            kind = item.excerpt_kind
            if item.source_kind == "official_blog":
                source = next((source for source in self.catalog.sources
                               if source.source_id == item.source_id), None)
                if source is None or source.kind != "official_blog":
                    return ProviderResponse("denied", None, (), (), (), "no_effect",
                                            error_code="unapproved_source")
                if (item.excerpt_kind == "feed_full_content" and item.content
                        and not item.content_truncated):
                    content, content_cut = item.content, False
                    self._record(source, "available", preserve_coverage=True)
                else:
                    try:
                        get_article = getattr(self.transport, "get_article", None)
                        raw = (get_article(args["search_call_ref"], item.canonical_url)
                               if callable(get_article) else self.transport.get(item.canonical_url))
                        content, content_cut = article_text(raw)
                        if not content:
                            raise ValueError("empty article")
                        kind = "article_body"
                        self._record(source, "available", preserve_coverage=True)
                    except Exception as exc:
                        failures.append({"item_ref": ref, "reason_code": _reason(exc)})
                        self._record(source, "degraded", _reason(exc))
                        content, content_cut, kind = (item.content or item.excerpt,
                                                       item.content_truncated if item.content
                                                       else item.excerpt_truncated,
                                                       item.excerpt_kind)
            else:
                content_cut = item.content_truncated
            content = content or item.excerpt
            excerpt = content[:args["max_chars_per_item"]]
            was_cut = content_cut or len(excerpt) < len(content)
            truncated |= was_cut
            rows.append({"item_ref": ref, "source_id": item.source_id,
                         "canonical_url": item.canonical_url, "title": item.title,
                         "published_at": item.published_at, "excerpt": excerpt,
                         "excerpt_kind": kind, "provenance_ref": ref,
                         "item_type": "release" if item.source_kind == "github" else "blog_post",
                         "truncated": was_cut})
        complete = not truncated and not failures
        payload = {"items": rows, "failures": failures, "complete": complete}
        if not complete:
            payload["incomplete_reason"] = "article_unavailable" if failures else "excerpt_limit"
        return ProviderResponse("success" if complete else "partial", payload,
                                ("read-external",), (), tuple(args["item_refs"]), "no_effect")


class _SearchProvider:
    def __init__(self, shared: ResearchProvider):
        self.shared = shared

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        return self.shared.execute_search(request)


class _ReadProvider:
    def __init__(self, shared: ResearchProvider):
        self.shared = shared

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        return self.shared.execute_read(request)
