"""Explicit AI-news intent and two read-only ToolCalls."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from runtime.core.contracts_v1 import ToolCallV1, VERSION
from runtime.tool_adapters.base import RuntimeToolInvocationV1, RuntimeToolOutcomeV1
from runtime.tool_adapters.service import ExternalToolExecutor
from runtime.ai_research.sources import FEED_RICH_MIN_CHARS, SourceCatalog
from runtime.model_errors import LLMClientError
from runtime.timing import stage


READ_MAX_ITEMS = 24
RELIABLE_MIN_CHARS = 80


@dataclass(frozen=True)
class ResearchContext:
    user_ref: str
    grant_ref: str
    workflow_run_id: str
    agent_invocation_id: str
    workflow_step_key: str


@dataclass(frozen=True)
class ResearchAnswer:
    search: RuntimeToolOutcomeV1
    read: RuntimeToolOutcomeV1 | None
    status: str
    items: tuple[dict, ...]
    coverage: tuple[dict, ...]
    complete: bool
    reliability: tuple[dict, ...] = ()


class AIResearchSkill:
    def __init__(self, executor: ExternalToolExecutor, catalog: SourceCatalog,
                 selector=None):
        self.executor, self.catalog, self.selector = executor, catalog, selector

    @staticmethod
    def intent(text: str) -> str | None:
        if not isinstance(text, str):
            return None
        query = text.casefold()
        if ("ai" not in query and "人工智能" not in query):
            return None
        if "今天" in query or "今日" in query or "today" in query:
            return "today"
        if "最近" in query or "近期" in query or "recent" in query:
            return "recent"
        return None

    def _call(self, tool_id: str, text: str, arguments: dict, resources: list[str],
              context: ResearchContext, call_id: str) -> ToolCallV1:
        return ToolCallV1(
            VERSION, call_id, tool_id, "ai_research", text, arguments,
            {"resources": resources}, "internal", "low", ["read-external"],
            {"user_ref": context.user_ref, "grant_id": context.grant_ref})

    def build_search_call(self, text: str, start: datetime, end: datetime,
                          display_timezone: str, context: ResearchContext,
                          call_id: str) -> ToolCallV1:
        if self.intent(text) is None or start.tzinfo is None or end.tzinfo is None or not start < end:
            raise ValueError("unsupported research intent or window")
        if end - start > timedelta(days=7):
            raise ValueError("research window exceeds seven days")
        ZoneInfo(display_timezone)
        kinds = ["github", "official_blog"]
        return self._call("ai_research.search", text, {
            "window_start": start.isoformat(), "window_end": end.isoformat(),
            "display_timezone": display_timezone,
            "source_catalog_version": self.catalog.version,
            "source_kinds": kinds, "topic": "ai_research", "max_items": 60},
            [source.source_id for source in self.catalog.select(tuple(kinds))], context, call_id)

    def _invoke(self, call: ToolCallV1, context: ResearchContext, capability: str):
        invocation = RuntimeToolInvocationV1(
            VERSION, context.workflow_run_id, context.agent_invocation_id,
            context.workflow_step_key, f"{context.workflow_run_id}:{call.call_id}", call)
        return self.executor.invoke(invocation, capability=capability, tool_version="1.0")

    def research(self, text: str, start: datetime, end: datetime,
                 display_timezone: str, context: ResearchContext) -> ResearchAnswer:
        search_call = self.build_search_call(text, start, end, display_timezone,
                                             context, str(uuid4()))
        with stage("tool_fetch_search"):
            search = self._invoke(search_call, context, "ai-research-search")
        result = search.result
        if result.status not in {"success", "partial"} or not isinstance(result.data, dict):
            return ResearchAnswer(search, None, "error", (), (), False, ())
        entries = result.data.get("items", [])
        coverage = tuple(result.data.get("coverage", []))
        complete = result.status == "success" and result.data.get("complete") is True
        if not entries:
            return ResearchAnswer(search, None, "empty" if complete else "incomplete",
                                  (), coverage, complete, ())
        candidates = []
        seen_sources = set()
        for entry in entries:
            if entry["source_id"] not in seen_sources:
                candidates.append(entry)
                seen_sources.add(entry["source_id"])
        candidates.extend(entry for entry in entries if entry not in candidates)
        candidates = candidates[:READ_MAX_ITEMS]
        read_call = self._call("ai_research.read", text, {
            "search_call_ref": search_call.call_id,
            "item_refs": [entry["item_ref"] for entry in candidates],
            "max_chars_per_item": 24000}, search_call.scope["resources"], context, str(uuid4()))
        with stage("tool_fetch_read"):
            read = self._invoke(read_call, context, "ai-research-read")
        if read.result.status not in {"success", "partial"} or not isinstance(read.result.data, dict):
            return ResearchAnswer(search, read, "incomplete", (), coverage, False, ())
        read_items = tuple(read.result.data.get("items", []))
        reliability = tuple(self._reliability(item) for item in read_items)
        reliable_refs = {item["item_ref"] for item in reliability if item["reliable"]}
        available = {entry["item_ref"]: entry for entry in read_items
                     if entry["item_ref"] in reliable_refs}
        selected = list(available.values())[:3]
        if available and callable(getattr(self.selector, "complete_research_selection", None)):
            try:
                response = json.loads(self.selector.complete_research_selection({
                    "question": text[:200],
                    "items": [{key: entry[key] for key in
                               ("item_ref", "source_id", "title", "published_at", "item_type")}
                              for entry in available.values()]}))
                refs = response["item_refs"]
                if (set(response) != {"item_refs"} or not isinstance(refs, list)
                        or not 1 <= len(refs) <= 3 or len(refs) != len(set(refs))
                        or any(ref not in available for ref in refs)):
                    raise ValueError("invalid research selection")
                selected = [available[ref] for ref in refs]
            except (KeyError, TypeError, ValueError, LLMClientError, OSError):
                pass
        items = tuple(selected)
        complete &= len(read_items) == len(entries)
        complete &= read.result.status == "success" and read.result.data.get("complete") is True
        return ResearchAnswer(search, read, "items" if complete else "incomplete",
                              items, coverage, complete, reliability)

    @staticmethod
    def _reliability(item: dict) -> dict:
        kind = item.get("excerpt_kind")
        content = item.get("excerpt", "")
        reason = None
        if item.get("truncated"):
            reason = "truncated"
        elif kind not in {"article_body", "release_notes", "feed_full_content"}:
            reason = "excerpt_only"
        elif len(content.strip()) < (FEED_RICH_MIN_CHARS if kind == "feed_full_content"
                                     else RELIABLE_MIN_CHARS):
            reason = "too_short"
        return {"item_ref": item.get("item_ref"), "reliable": reason is None,
                **({"reason": reason} if reason else {})}
