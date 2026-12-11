"""Daily briefing Agent Gateway; each read remains inside its own Harness binding."""

import json
import re

from runtime.core.contracts_v1 import (AgentInvocationV1, AgentOutcomeV1,
                                       NotificationProposalV1, VERSION)
from runtime.harness.service import Harness, HarnessContext, PlanCandidate
from runtime.workflows.definitions import PERSONAL_BRIEFING_ID, PERSONAL_BRIEFING_VERSION


class BriefingPlanner:
    def propose(self, context: HarnessContext) -> PlanCandidate:
        if context.tool_results:
            return PlanCandidate("finish")
        if len(context.capability_context) != 1:
            return PlanCandidate("needs_input", response="简报能力配置不完整。")
        info = context.capability_context[0]
        return PlanCandidate("tool", info.skill, info.tool_id)


SECTIONS = (
    ("calendar", "calendar.read", ("calendar.read",), "今天有什么安排？", "日历暂不可用，无法判断今天是否有安排。"),
    ("email", "gmail.read", ("gmail.read",), "最近有什么重要邮件？", "重要邮件暂不可用，无法判断是否有新邮件。"),
    ("research", "ai_research.search", ("ai_research.search", "ai_research.read"),
     "最近AI有什么更新？", "AI 研究来源暂不可用，无法生成可信摘要。"),
)


class PersonalBriefingGateway:
    def __init__(self, *, user_ref: str, workflow_grant_id: str,
                 calendar=None, gmail=None, ai_research=None,
                 response_model=None, store=None, tasks=None):
        self.user_ref, self.workflow_grant_id = user_ref, workflow_grant_id
        self.response_model = response_model
        self.capabilities = {"calendar.read": calendar, "gmail.read": gmail,
                             "ai_research.search": ai_research}
        self.store = store
        self.tasks = tasks

    def _read(self, request: AgentInvocationV1, key: str, tool: str,
              allowed: tuple[str, ...], prompt: str, unavailable: str) -> tuple[str, object]:
        capability = self.capabilities[tool]
        if capability is None:
            return unavailable, None
        if capability.connection.user_ref != self.user_ref:
            raise ValueError("briefing capability user mismatch")
        harness = Harness(BriefingPlanner(),
                          calendar=capability if key == "calendar" else None,
                          gmail=capability if key == "email" else None,
                          ai_research=capability if key == "research" else None,
                          store=self.store)
        session = harness.create_session(self.user_ref)
        task_id = harness.append_turn(
            session, self.user_ref, prompt,
            invocation_id=f"{request.invocation_id}:{key}",
            workflow_run_id=request.workflow_run_id, allowed_tools=allowed)
        result = harness.continue_task(session, self.user_ref, task_id)
        task = harness._task(task_id)
        if result.state == "completed":
            return result.text, task
        if (key == "research" and result.state == "blocked"
                and task.pending_status == "error" and task.observations
                and task.observations[-1].status == "error"):
            return result.text, task
        return unavailable, task

    @staticmethod
    def _fallback(sections: dict[str, str], task_summary: str | None = None) -> str:
        return ("每日简报\n日历：" + sections["calendar"] + "\n重要邮件：" + sections["email"]
                + "\nAI 研究：" + sections["research"]
                + "\n待办/提醒：" + (task_summary or "尚未接入待办来源，无法核实。"))

    def _task_summary(self) -> str | None:
        if self.tasks is None:
            return None
        if self.tasks.connection.user_ref != self.user_ref:
            raise ValueError("briefing task capability user mismatch")
        try:
            reply = self.tasks.ask("我还有什么待办？")
            if reply.status == "success":
                return re.sub(r"｜ID：[^\n]+", "", reply.text)
        except Exception:
            pass
        return "待办来源暂不可用，无法核实。"

    def _synthesize(self, sections: dict[str, str], task_summary: str | None = None) -> str:
        if not callable(getattr(self.response_model, "complete_briefing", None)):
            return self._fallback(sections, task_summary)
        try:
            evidence = {"calendar": sections["calendar"][:250],
                        "email": sections["email"][:250],
                        "research": self._research_excerpt(sections["research"])[:1200]}
            data = json.loads(self.response_model.complete_briefing(evidence))
            if set(data) != set(sections) or any(not isinstance(v, str) or not v.strip()
                                                 for v in data.values()):
                raise ValueError("invalid briefing model output")
            if any(data[key] not in evidence[key] for key in sections):
                raise ValueError("briefing must select verified evidence")
            for line in sections["research"].splitlines():
                if (line.startswith("本次发现 ") or "这次不推荐具体条目" in line) and line not in data["research"]:
                    raise ValueError("briefing omitted research coverage or recommendation reason")
            source_urls = set(re.findall(r"https?://[^\s）)]+", sections["research"]))
            response_urls = set(re.findall(r"https?://[^\s）)]+", data["research"]))
            source_numbers = set(re.findall(r"\d+(?:\.\d+)?", json.dumps(sections, ensure_ascii=False)))
            response_numbers = set(re.findall(r"\d+(?:\.\d+)?", json.dumps(data, ensure_ascii=False)))
            if (not response_urls <= source_urls or source_urls and not response_urls
                    or not response_numbers <= source_numbers):
                raise ValueError("unsupported briefing citation")
            if any(marker in sections[key] and marker not in data[key]
                   for key in sections for marker in
                   ("暂不可用", "授权", "不完整", "部分来源", "未找到", "未逐篇阅读")):
                raise ValueError("briefing omitted a coverage limitation")
            return self._fallback(data, task_summary)
        except Exception:
            return self._fallback(sections, task_summary)

    @staticmethod
    def _research_excerpt(research: str) -> str:
        lines = research.splitlines()
        kept = []
        kept.extend(line for line in lines if "这次不推荐具体条目" in line)
        for marker, limit in (("本次发现 ", 100),
                              ("核心判断（助手归纳）：", 160),
                              ("综合理解（非独立核验）：", 120),
                              ("检索说明：", 150),
                              ("原文证据：", 120),
                              ("要点：", 120), ("为什么值得学：", 100),
                              ("一句话结论：", 90), ("发生了什么：", 100),
                              ("为什么值得关注：", 65), ("怎么理解：", 65)):
            line = next((line for line in lines if line.startswith(marker)), None)
            if line:
                kept.append(line[:limit] + ("…" if len(line) > limit else ""))
        citation = next((line for line in lines if line.startswith(
            ("来源：", "原始来源和日期："))), None)
        if citation:
            kept.append(citation)
        if "部分来源暂不可用" in research:
            kept.insert(0, "部分来源暂不可用；仅总结已核实的内容。")
        elif "部分条目或正文仅取得摘录" in research:
            kept.insert(0, "部分内容仅有摘录；仅总结已获取的内容。")
        elif "不完整" in research:
            kept.insert(0, "来源覆盖不完整；仅总结已获取的内容。")
        return "\n".join(kept) if kept else research[:800]

    @staticmethod
    def _compact(sections: dict[str, str], task_summary: str | None = None) -> str:
        research = PersonalBriefingGateway._research_excerpt(sections["research"])
        return PersonalBriefingGateway._fallback({
            "calendar": sections["calendar"][:150],
            "email": sections["email"][:150],
            "research": research,
        }, task_summary[:200] + "…" if task_summary and len(task_summary) > 200 else task_summary)

    def invoke(self, request: AgentInvocationV1) -> AgentOutcomeV1:
        request = AgentInvocationV1.from_dict(request.to_dict())
        if ((request.workflow_id, request.workflow_version) !=
                (PERSONAL_BRIEFING_ID, PERSONAL_BRIEFING_VERSION)
                or request.allowed_capabilities or request.authorization_context["user_ref"] != self.user_ref
                or request.authorization_context.get("grant_id") != self.workflow_grant_id
                or request.notification_context["channel_candidates"] != ["wecom"]
                or request.trigger["event_type"] != "schedule.due"):
            raise ValueError("unapproved personal briefing invocation")
        sections, tasks = {}, []
        for key, tool, allowed, prompt, unavailable in SECTIONS:
            sections[key], task = self._read(request, key, tool, allowed, prompt, unavailable)
            if task is not None:
                tasks.append(task)
        task_summary = self._task_summary()
        message = self._synthesize(sections, task_summary)
        # WeCom's 2048-byte transport ceiling is checked again at the channel boundary.
        if len(message.encode("utf-8")) > 2048 or len(message) > request.notification_context["content_limit"]:
            message = self._compact(sections, task_summary)
        if (len(message.encode("utf-8")) > 2048
                or len(message) > request.notification_context["content_limit"]):
            raise ValueError("briefing exceeds WeCom message limit")
        proposal = NotificationProposalV1(
            VERSION, request.workflow_run_id, "personal-briefing", "normal", [],
            "reviewed daily read-only briefing", message)
        return AgentOutcomeV1(
            contract_version=VERSION, invocation_id=request.invocation_id,
            workflow_run_id=request.workflow_run_id, status="completed", meaningful=True,
            result_ref=f"briefing:{request.workflow_run_id}", summary="daily briefing prepared",
            selected_skills=sorted({skill for task in tasks for skill in
                                    ("calendar" if "calendar.read" in task.used_tools else
                                     "gmail" if "gmail.read" in task.used_tools else
                                     "ai_research" if "ai_research.search" in task.used_tools else "",)
                                    if skill}),
            tool_call_refs=[ref for task in tasks for ref in task.call_refs],
            observed_effects=sorted({effect for task in tasks for effect in task.observed_effects}),
            provenance_refs=list(dict.fromkeys(ref for task in tasks for ref in task.provenance_refs)),
            proposed_notification=proposal)
