"""Fixed-source user replies and the reviewed daily briefing Agent Gateway."""

import json
import re
from time import perf_counter
from uuid import uuid4
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from runtime.ai_research.skill import AIResearchSkill, ResearchAnswer, ResearchContext
from runtime.ai_research.provenance import ResearchSourceRefs
from runtime.ai_research.sources import (FEED_RICH_MIN_CHARS, PublicSourceHTTPTransport,
                                         SourceCatalog)
from runtime.core.clock import utc_now
from runtime.core.contracts_v1 import AgentInvocationV1, AgentOutcomeV1, NotificationProposalV1, VERSION
from runtime.database.repositories import Repository
from runtime.model_errors import LLMClientError
from runtime.tool_adapters import (AdapterDescriptor, ExternalToolExecutor,
                                   GrantDecision, ToolAdapterRegistry)
from runtime.tool_adapters.ai_research import (READ_BINDING, SEARCH_BINDING, ResearchProvider,
                                               ResearchReadSemantic, ResearchSearchSemantic,
                                               _ReadProvider, _SearchProvider)
from runtime.timing import log_model_attempt, stage
from runtime.workflows.definitions import AI_RESEARCH_BRIEFING_ID, AI_RESEARCH_BRIEFING_VERSION


@dataclass(frozen=True)
class ResearchConnection:
    user_ref: str
    grant_ref: str
    timezone: str


class ResearchGrantChecker:
    def __init__(self, repository: Repository, connection: ResearchConnection,
                 catalog: SourceCatalog, clock=utc_now):
        self.repository, self.connection, self.catalog, self.clock = (
            repository, connection, catalog, clock)

    def active(self) -> bool:
        c = self.connection
        grant = self.repository.one("automation_grants", "grant_id", c.grant_ref)
        if grant is None or grant["user_ref"] != c.user_ref or grant["timezone"] != c.timezone:
            return False
        try:
            scope = json.loads(grant["scope_json"])
        except (ValueError, TypeError):
            return False
        if (not isinstance(scope, dict) or
                not isinstance(scope.get("capabilities"), list) or
                not all(isinstance(item, str) for item in scope["capabilities"])):
            return False
        return (scope.get("source_catalog_version") == self.catalog.version
                and scope.get("sources") == [s.source_id for s in self.catalog.sources]
                and set(scope.get("capabilities", [])) >= {
                    "ai-research-search", "ai-research-read"}
                and self.repository.valid_grant(c.grant_ref, AI_RESEARCH_BRIEFING_ID,
                                                self.clock()))

    def check(self, invocation, binding) -> GrantDecision:
        call, c = invocation.tool_call, self.connection
        allowed = (call.authorization_context == {"user_ref": c.user_ref,
                                                   "grant_id": c.grant_ref}
                   and call.scope["resources"] == [s.source_id for s in self.catalog.sources]
                   and binding.binding_id in {SEARCH_BINDING, READ_BINDING}
                   and self.active())
        return GrantDecision(allowed, binding.binding_id if allowed else None)


@dataclass(frozen=True)
class ResearchUserReply:
    text: str
    status: str
    answer: ResearchAnswer | None = None
    source_health: tuple[dict, ...] = ()


class AIResearchCapability:
    def __init__(self, repository: Repository, connection: ResearchConnection,
                 transport=None, catalog=None, clock=utc_now, synthesizer=None,
                 preference_topics=None):
        self.catalog = catalog or SourceCatalog.for_grant(repository, connection.grant_ref)
        self.connection, self.clock = connection, clock
        self.source_refs = ResearchSourceRefs(repository.db)
        self.grants = ResearchGrantChecker(repository, connection, self.catalog, clock)
        provider = ResearchProvider(self.catalog,
                                    transport or PublicSourceHTTPTransport(self.catalog), clock)
        self.provider = provider
        registry = ToolAdapterRegistry()
        registry.register(AdapterDescriptor("ai_research.search", "ai-research-search", ("1.0",),
                                            SEARCH_BINDING, "1.0", ("read-external",), True),
                          ResearchSearchSemantic(self.catalog), _SearchProvider(provider))
        registry.register(AdapterDescriptor("ai_research.read", "ai-research-read", ("1.0",),
                                            READ_BINDING, "1.0", ("read-external",), True),
                          ResearchReadSemantic(), _ReadProvider(provider))
        self.skill = AIResearchSkill(ExternalToolExecutor(registry, self.grants), self.catalog,
                                     synthesizer)
        self.synthesizer = synthesizer
        self.preference_topics = preference_topics
        self._recent_cache: tuple[datetime, ResearchUserReply] | None = None
        self._cached_topics: str | None = None

    def locate_source(self, provenance_ref: str):
        """Resolve an observed source identity only while its original grant is active.

        Location does not establish that the source is still available or accurate.
        """
        if not self.grants.active():
            return None
        row = self.source_refs.get(self.connection.user_ref, provenance_ref)
        if (row is None or row["grant_ref"] != self.connection.grant_ref
                or row["source_catalog_version"] != self.catalog.version):
            return None
        return row

    def recheck_source(self, provenance_ref: str) -> str:
        """Return available, indeterminate, or authorization_required.

        Missing search results cannot prove withdrawal: feeds and release listings have
        limited coverage. This method never invalidates Goal evidence by itself.
        """
        recorded = self.source_refs.get(self.connection.user_ref, provenance_ref)
        if recorded is not None and recorded["grant_ref"] != self.connection.grant_ref:
            return "authorization_required"
        if not self.grants.active():
            return "authorization_required"
        source = self.locate_source(provenance_ref)
        if source is None:
            return "indeterminate"
        published = datetime.fromisoformat(source["published_at"])
        context = ResearchContext(self.connection.user_ref, self.connection.grant_ref,
                                  f"source-recheck:{uuid4().hex}",
                                  f"source-recheck:{uuid4().hex}", "ai-research-agent")
        start, end = published - timedelta(minutes=1), published + timedelta(minutes=1)
        call = self.skill.build_search_call("最近AI领域有什么更新", start, end,
                                            "UTC", context, str(uuid4()))
        search = self.skill._invoke(call, context, "ai-research-search").result
        if search.status not in {"success", "partial"} or not isinstance(search.data, dict):
            return "indeterminate"
        match = next((item for item in search.data.get("items", [])
                      if item["source_id"] == source["source_id"]
                      and item["stable_id"] == source["stable_id"]
                      and item["canonical_url"] == source["canonical_url"]), None)
        if not self.grants.active():
            return "authorization_required"
        if match is None:
            return "indeterminate"
        read_call = self.skill._call("ai_research.read", "复核已记录来源", {
            "search_call_ref": call.call_id, "item_refs": [match["item_ref"]],
            "max_chars_per_item": 24000}, call.scope["resources"], context, str(uuid4()))
        read = self.skill._invoke(read_call, context, "ai-research-read").result
        if not self.grants.active():
            return "authorization_required"
        if (read.status == "success" and isinstance(read.data, dict)
                and read.data.get("complete") is True):
            return "available"
        return "indeterminate"

    def ask(self, text: str, *, workflow_run_id: str | None = None,
            agent_invocation_id: str | None = None,
            logical_day=None) -> ResearchUserReply:
        intent = self.skill.intent(text)
        if intent is None:
            return ResearchUserReply("目前只支持查询最近或今天的 AI 研究更新。", "unsupported")
        if not self.grants.active():
            return ResearchUserReply("AI 研究来源读取权限未获批准或已撤销。", "authorization_required")
        zone = ZoneInfo(self.connection.timezone)
        now = self.clock().astimezone(zone)
        refresh = bool(re.search(r"刷新|重新查|重新搜|最新|实时|fresh|refresh|latest|up.to.date",
                                 text.casefold()))
        topics = self.preference_topics() if self.preference_topics and logical_day is None else None
        if (intent == "recent" and workflow_run_id is None and logical_day is None and not refresh
                and self._recent_cache is not None
                and topics == self._cached_topics
                and now - self._recent_cache[0] < timedelta(minutes=15)):
            return self._recent_cache[1]
        if logical_day is not None:
            start = datetime.combine(logical_day, time.min, zone)
            end = datetime.combine(logical_day + timedelta(days=1), time.min, zone)
            label = f"{logical_day.isoformat()}（指定来源）"
        elif intent == "today":
            start = datetime.combine(now.date(), time.min, zone)
            end = now
            label = f"{now.date().isoformat()} 截至 {now.strftime('%H:%M')}（指定来源）"
        else:
            start, end = now - timedelta(days=7), now
            label = "最近 7 天（指定来源）"
        context = ResearchContext(self.connection.user_ref, self.connection.grant_ref,
                                  workflow_run_id or f"interactive:{id(self)}:{now.timestamp()}",
                                  agent_invocation_id or f"interactive:{now.timestamp()}",
                                  "ai-research-agent")
        answer = self.skill.research(text, start, end, zone.key, context)
        snapshot = self.provider.snapshots.get(answer.search.result.call_id)
        if not self.grants.active():
            return ResearchUserReply("AI 研究来源读取权限未获批准或已撤销。", "authorization_required")
        if workflow_run_id:
            self.source_refs.record_run(workflow_run_id, answer, self.connection, self.catalog, snapshot)
        else:
            self.source_refs.record(self.connection, self.catalog, answer.search.result, snapshot)
        if topics and answer.items:
            terms = [part.strip().casefold() for part in
                     re.split(r"[、，,/]|(?:和|及)", topics) if part.strip()]
            indexed = list(enumerate(answer.items))
            indexed.sort(key=lambda pair: (-sum(
                term in (pair[1]["title"] + " " + pair[1].get("excerpt", "")).casefold()
                for term in terms), pair[0]))
            answer = replace(answer, items=tuple(item for _, item in indexed))
        health = self.provider.health_snapshot()
        explanations, synthesis_issue = self._explanations(answer.items)
        overview = self._overview(answer.items, explanations)
        with stage("final_synthesis"):
            message = self._message(answer, label, health, explanations, overview, synthesis_issue)
        reply = ResearchUserReply(message, answer.status,
                                  answer, health)
        if intent == "recent" and workflow_run_id is None and logical_day is None and answer.complete:
            self._recent_cache = (now, reply)
            self._cached_topics = topics
        return reply

    def _explanations(self, items: tuple[dict, ...]) -> tuple[tuple[dict, ...], str | None]:
        if not items:
            return (), None
        if not callable(getattr(self.synthesizer, "complete_research", None)):
            return (), "综合模型不可用"
        rich = [(index, item) for index, item in enumerate(items[:3])
                if not item.get("truncated") and (
                    item.get("excerpt_kind") in {"article_body", "release_notes"}
                    and len(item.get("excerpt", "").strip()) >= 80
                    or item.get("excerpt_kind") == "feed_full_content"
                    and len(item.get("excerpt", "").strip()) >= FEED_RICH_MIN_CHARS)]
        if not rich:
            return (), None
        mapped = [{} for _ in items[:3]]
        started = perf_counter()
        failure_category = "none"
        failures = set()
        try:
            for index, item in rich:
                try:
                    source = {"title": item["title"], "source": item["source_id"],
                              "date": item["published_at"][:10],
                              "content": item["excerpt"]}
                    evidence = []
                    if len(source["content"]) > 8000:
                        source, evidence = self._read_long_source(source)
                    with stage("synthesis_model"):
                        raw = self.synthesizer.complete_research({"items": [source]})
                    rows = json.loads(raw)["items"]
                    if not isinstance(rows, list) or len(rows) != 1:
                        raise ValueError("invalid research explanation")
                    row = rows[0]
                    if (not isinstance(row, dict)
                            or set(row) not in ({"why", "how", "audience"},
                                                {"why", "how", "audience", "evidence"})
                            or any(not isinstance(row[key], str) or not 5 <= len(row[key]) <= 240
                                   for key in ("why", "how", "audience"))
                            or ("evidence" in row and (
                                not isinstance(row["evidence"], list)
                                or not 1 <= len(row["evidence"]) <= 2
                                or any(not isinstance(quote, str) or not 10 <= len(quote) <= 180
                                       or quote not in source["content"]
                                       for quote in row["evidence"])))
                            or any("http" in row[key].casefold()
                                   for key in ("why", "how", "audience"))
                            or any(marker in row["why"] + row["how"] for marker in (
                                "来源内容过少", "暂不能判断其重要性", "先阅读原文",
                                "当前摘录不足", "提供了追踪该主题变化的原始记录",
                                "先将其视为来源自身的说明", "insufficient evidence"))):
                        raise ValueError("invalid research explanation")
                    permitted = set(re.findall(r"\d+(?:\.\d+)?", json.dumps(source)))
                    if any(set(re.findall(r"\d+(?:\.\d+)?", row[key])) - permitted
                           for key in ("why", "how", "audience")):
                        raise ValueError("unsupported research explanation")
                    if evidence:
                        row["evidence"] = evidence
                    mapped[index] = row
                except Exception as exc:
                    failure_category = ("provider" if isinstance(exc, (LLMClientError, OSError)) else
                                        "schema" if isinstance(exc, (ValueError, TypeError, KeyError))
                                        else "internal")
                    failures.add(failure_category)
            issue = None
            if not any(mapped):
                issue = "综合模型不可用" if failures == {"provider"} else "综合模型未生成可核验的推荐理由"
            return tuple(mapped), issue
        finally:
            log_model_attempt("synthesis", getattr(self.synthesizer, "model_id", "unidentified"),
                              (perf_counter() - started) * 1000, failure_category)

    def _read_long_source(self, source: dict) -> tuple[dict, list[str]]:
        if not callable(getattr(self.synthesizer, "complete_research_chunk", None)):
            raise ValueError("long-form reading unavailable")
        notes, evidence = [], []
        content = source["content"]
        for offset in range(0, len(content), 6000):
            chunk = content[offset:offset + 6000]
            data = json.loads(self.synthesizer.complete_research_chunk({
                "title": source["title"], "content": chunk}))
            if (not isinstance(data, dict) or set(data) != {"evidence", "reading"}
                    or not isinstance(data["evidence"], list)
                    or not 1 <= len(data["evidence"]) <= 2
                    or any(not isinstance(quote, str) or not 10 <= len(quote) <= 400
                           or quote not in chunk for quote in data["evidence"])
                    or not isinstance(data["reading"], str)
                    or not 5 <= len(data["reading"]) <= 100
                    or "http" in data["reading"].casefold()):
                raise ValueError("invalid long-form evidence")
            permitted = set(re.findall(r"\d+(?:\.\d+)?", chunk))
            if set(re.findall(r"\d+(?:\.\d+)?", data["reading"])) - permitted:
                raise ValueError("unsupported long-form reading")
            data["evidence"] = [quote[:100].rstrip() for quote in data["evidence"]]
            notes.append(data)
            evidence.extend(data["evidence"])
        return {**source, "content": json.dumps(notes, ensure_ascii=False)}, evidence

    def _overview(self, items: tuple[dict, ...], explanations: tuple[dict, ...]) -> dict | None:
        if not callable(getattr(self.synthesizer, "complete_research_overview", None)):
            return None
        evidence = [{"title": item["title"], "source": item["source_id"],
                     "date": item["published_at"][:10],
                     "reading": explanations[index]}
                    for index, item in enumerate(items[:3]) if index < len(explanations)
                    and explanations[index]]
        if not evidence:
            return None
        started = perf_counter()
        failure_category = "none"
        try:
            with stage("synthesis_model"):
                data = json.loads(self.synthesizer.complete_research_overview({"items": evidence}))
            if (not isinstance(data, dict) or set(data) != {"core", "connection"}
                    or any(not isinstance(value, str) or not 5 <= len(value) <= 160
                           or "http" in value.casefold() for value in data.values())):
                raise ValueError("invalid research overview")
            permitted = set(re.findall(r"\d+(?:\.\d+)?", json.dumps(evidence)))
            if any(set(re.findall(r"\d+(?:\.\d+)?", value)) - permitted
                   for value in data.values()):
                raise ValueError("unsupported research overview")
            return data
        except Exception as exc:
            failure_category = ("provider" if isinstance(exc, LLMClientError) else
                                "schema" if isinstance(exc, (ValueError, TypeError, KeyError))
                                else "internal")
            return None
        finally:
            log_model_attempt("synthesis", getattr(self.synthesizer, "model_id", "unidentified"),
                              (perf_counter() - started) * 1000, failure_category)

    @staticmethod
    def _health_note(health: tuple[dict, ...]) -> str:
        affected = [source for source in health
                    if source["availability"] in {"unavailable", "degraded"}]
        return "；".join(
            f"{source['source_name']}："
            f"{'不可用' if source['availability'] == 'unavailable' else '覆盖受限'}"
            f"（{source['error_reason'] or '原因未知'}"
            + (f"，上次成功 {source['last_successful_fetch']}" if source['last_successful_fetch']
               else "") + "）" for source in affected)

    @staticmethod
    def _message(answer: ResearchAnswer, label: str,
                 health: tuple[dict, ...] = (),
                  explanations: tuple[dict, ...] = (),
                 overview: dict | None = None, synthesis_issue: str | None = None) -> str:
        if answer.status == "error":
            return f"{label}的来源不可用，暂时无法可靠推荐学习重点。"
        if answer.status == "empty":
            return f"{label}在本次覆盖的来源中未找到更新；这不代表整个 AI 领域没有新闻。"
        discovered = len(answer.search.result.data.get("items", []))
        reviewed = [(item, explanations[index]) for index, item in enumerate(answer.items[:3])
                    if index < len(explanations) and explanations[index]]
        counts = ""
        read = getattr(answer, "read", None)
        read_count = (len((read.result.data or {}).get("items", [])) if read else len(answer.items))
        reliability = getattr(answer, "reliability", ())
        reliable_count = (sum(item.get("reliable", False) for item in reliability)
                          if reliability else len(reviewed))
        if read:
            counts += (f"\n本次发现 {discovered} 条，已逐篇读取 {read_count} 条，"
                              f"其中可靠正文 {reliable_count} 条。")
        elif read_count < discovered:
            counts += (f"\n本次发现 {discovered} 条，读取原文 {read_count} 条。")
        if read and read_count < discovered:
            counts += "未逐篇读取其余条目。"
        elif not read and read_count < discovered:
            counts += "未逐篇阅读其余条目。"
        if not reviewed:
            reason = synthesis_issue or "已取得的正文不足以可靠判断哪些值得学习"
            message = (f"{label}检索到 {discovered} 条，{reason}。"
                       "这次不推荐具体条目。")
            if answer.status == "incomplete":
                message += "\n检索或正文获取不完整；不能据此判断没有其他更新。"
            return message + counts
        prefix = f"{label}值得关注的更新："
        if overview:
            prefix += (f"\n核心判断（助手归纳）：{overview['core']}"
                       f"\n综合理解（非独立核验）：{overview['connection']}")
        coverage_note = ""
        if answer.status == "incomplete":
            reasons = []
            names = {source["source_id"]: source["source_name"] for source in health}
            for source in answer.coverage:
                if source["status"] != "complete":
                    code = source.get("reason_code")
                    reason = ("订阅源窗口可能未覆盖全部文章" if code == "feed_window_limit"
                              else "仅检索了部分历史发布" if code == "page_limit"
                              else "原文无法读取" if code == "http_403"
                              else "部分内容未取得")
                    reasons.append(f"{names.get(source['source_id'], source['source_id'])}：{reason}")
            coverage_note = "\n检索说明：仅依据已核对的内容；" + "；".join(reasons or ["正文覆盖不完整"])
        reviewed_note = (f"\n已读 {len(answer.items)} 条中，{len(reviewed)} 条形成推荐；"
                         "其他已读条目未形成可靠推荐。"
                         if len(reviewed) < len(answer.items) else "")
        coverage_note += counts + reviewed_note
        entries = []
        for index, (item, explained) in enumerate(reviewed, 1):
            happened = "；".join(explained.get("evidence", [])[:2])
            entries.append((index, item["title"], happened, explained["why"],
                            explained["how"], item["source_id"],
                            item["published_at"][:10], item["canonical_url"]))

        def render(rows):
            lines = []
            for index, title, happened, why, how, source, date, url in rows:
                lines.append(
                    f"[{index}] {title}\n"
                    + (f"原文证据：{happened}\n" if happened else "")
                    + f"为什么值得学：{why}\n"
                    f"怎么理解：{how}\n"
                    f"来源：{source}，{date}，{url}")
            return prefix + "\n\n" + "\n\n".join(lines) + coverage_note

        full = render(entries)
        if len(full.encode("utf-8")) <= 1900:
            return full

        brief_coverage = ("\n检索覆盖不完整，不能据此断言没有其他更新。"
                          if answer.status == "incomplete" else "")
        brief_coverage += counts + reviewed_note
        heading = f"{label}值得关注的更新："
        if overview:
            heading += f"\n核心判断（助手归纳）：{overview['core']}"
        sections = [[f"[{index}] {title}", f"来源：{source}，{date}，{url}"]
                    for index, title, _, _, _, source, date, url in entries]

        def compact(note):
            return heading + "\n\n" + "\n\n".join("\n".join(section)
                                                    for section in sections) + note

        def add_line(section, line):
            section.insert(-1, line)
            if len(compact(brief_coverage).encode("utf-8")) > 1900:
                section.pop(-2)

        def first_sentence(value):
            ending = re.search(r"[。！？]|(?<!\d)\.(?=\s|$)", value)
            return value[:ending.end()] if ending else value

        for section, (_, _, _, why, _, _, _, _) in zip(sections, entries):
            add_line(section, f"学点：{first_sentence(why)}")
        first = entries[0]
        add_line(sections[0], f"怎么理解：{first_sentence(first[4])}")
        if first[2]:
            add_line(sections[0], f"原文证据：{first_sentence(first[2])}")
        if overview:
            connected = heading + f"\n综合理解（非独立核验）：{overview['connection']}"
            if len(compact(brief_coverage).encode("utf-8")) + len(
                    (connected[len(heading):]).encode("utf-8")) <= 1900:
                heading = connected
        if len(compact(coverage_note).encode("utf-8")) <= 1900:
            return compact(coverage_note)
        return compact(brief_coverage)


class AIResearchBriefingGateway:
    def __init__(self, capability: AIResearchCapability):
        self.capability = capability

    @staticmethod
    def _notification_summary(reply: ResearchUserReply, heading: str, limit: int) -> str:
        if "这次不推荐具体条目" in reply.text:
            return f"{heading}\n{reply.text}"[:limit]
        linked = set(re.findall(r"https?://[^\s）)]+", reply.text))
        first = (next((item for item in reply.answer.items
                       if item["canonical_url"] in linked), reply.answer.items[0])
                 if reply.answer and reply.answer.items else None)
        if first is None:
            return f"{heading}：暂无可确认的更新。"[:limit]
        citation = (f"{first['title']}｜{first['source_id']}，{first['published_at'][:10]}，"
                    f"{first['canonical_url']}")
        core = next((line for line in reply.text.splitlines()
                     if line.startswith("核心判断（助手归纳）：")), "")
        coverage = next((line for line in reply.text.splitlines()
                         if line.startswith("本次发现 ")), "")
        candidates = (f"{heading}\n{reply.text}",
                      f"{heading}\n{coverage}\n{core}\n原始来源和日期：{citation}"
                      if core else "",
                      f"{heading}\n原始来源和日期：{citation}",
                      f"{heading}：{len(reply.answer.items)} 条；"
                      f"{first['source_id']}：{first['title']}")
        return next((text for text in candidates if text and len(text) <= limit
                     and len(text.encode("utf-8")) <= 2048), candidates[-1][:min(limit, 120)])

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        request = AgentInvocationV1.from_dict(request.to_dict())
        c = self.capability.connection
        if (request.workflow_id != AI_RESEARCH_BRIEFING_ID
                or request.workflow_version != AI_RESEARCH_BRIEFING_VERSION
                or request.allowed_capabilities != ["ai-research-search", "ai-research-read"]
                or request.authorization_context["user_ref"] != c.user_ref
                or request.authorization_context.get("grant_id") != c.grant_ref):
            raise ValueError("unapproved research briefing invocation")
        zone = ZoneInfo(c.timezone)
        # Runner's schedule.due summary ends in the durable local logical date.
        if not request.trigger["summary"].startswith("schedule.due:"):
            raise ValueError("invalid research schedule trigger")
        trigger_day = date.fromisoformat(request.trigger["summary"].rsplit(":", 1)[-1])
        reply = self.capability.ask("今天AI领域有什么更新", workflow_run_id=request.workflow_run_id,
                                    agent_invocation_id=request.invocation_id,
                                    logical_day=trigger_day - timedelta(days=1))
        heading = f"{trigger_day - timedelta(days=1)} AI 研究简报"
        if reply.status == "incomplete":
            heading += "（来源不完整）"
        elif reply.status not in {"items", "empty"}:
            heading += "（来源不可用）"
        safe_summary = self._notification_summary(
            reply, heading, request.notification_context["content_limit"])
        proposal = NotificationProposalV1(
            VERSION, request.workflow_run_id, "ai-research-briefing", "normal", [],
            "reviewed daily fixed-source research briefing", safe_summary)
        results = ([reply.answer.search.result] +
                   ([reply.answer.read.result] if reply.answer.read else [])) if reply.answer else []
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id, status="completed", meaningful=True,
            result_ref=f"ai-research-briefing:{request.workflow_run_id}", summary=safe_summary,
            selected_skills=["ai_research"] if results else [],
            tool_call_refs=[result.call_id for result in results],
            observed_effects=sorted(set(effect for result in results
                                        for effect in result.observed_effects)),
            provenance_refs=list(dict.fromkeys(ref for result in results
                                                for ref in result.provenance)),
            proposed_notification=proposal)
