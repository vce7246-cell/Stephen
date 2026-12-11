"""Trusted adapters between Harness tool selection and registered capabilities."""

import re
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple

from runtime.ai_research.integration import AIResearchCapability
from runtime.calendar.integration import CalendarCapability
from runtime.gmail.integration import GmailCapability
from runtime.tasks.capability import TaskCapability
from runtime.timing import stage
from runtime.tool_adapters.service import ExternalToolExecutor


PRIVATE_READ_PLACEHOLDER = "已按确认读取邮件正文；内容不保留。"

_RESEARCH_ONLY = re.compile(
    r"\s*(?:请)?(?:帮我)?(?:查|看|看看|了解)?(?:一下)?(?:最近|近期|今天|今日)"
    r"(?:的)?(?:AI|人工智能)(?:领域)?(?:有(?:什么|哪些|无))?(?:新)?"
    r"(?:更新|新闻|动态|进展)(?:吗|呢)?[？?。！!]*\s*", re.I)


@dataclass(frozen=True)
class CapabilityInfo:
    skill: str
    tool_id: str
    capability: str


@dataclass(frozen=True)
class ToolObservation:
    tool_id: str
    status: str
    text: str
    call_id: str | None = None
    result_status: str | None = None
    effect_certainty: str | None = None


class ToolBinding(NamedTuple):
    info: CapabilityInfo
    capability: object

    def matches(self, text: str) -> bool:
        if self.info.tool_id == "project.files":
            return "项目文件" in text and any(word in text for word in ("查看", "列出", "查询"))
        if self.info.skill == "calendar":
            return self.capability.skill.matches_intent(text)
        if self.info.skill == "task-reminder":
            return self.capability.skill.intent(text) == self.info.tool_id
        if callable(getattr(self.capability, "matches", None)):
            return self.capability.matches(text)
        return self.capability.skill.intent(text) is not None

    @property
    def tool_ids(self) -> tuple[str, ...]:
        """Ordered tool slots reserved before invoking the capability."""
        if self.info.skill == "ai_research":
            return self.info.tool_id, "ai_research.read"
        return (self.info.tool_id,)

    def call_arguments(self, workflow_run_id, invocation_id, logical_day) -> dict:
        arguments = {}
        if workflow_run_id and self.info.skill != "gmail":
            arguments["workflow_run_id"] = workflow_run_id
            arguments["agent_invocation_id"] = invocation_id
        if logical_day and self.info.skill == "ai_research":
            arguments["logical_day"] = date.fromisoformat(logical_day)
        if workflow_run_id and self.info.skill == "calendar":
            arguments["workflow_step_key"] = "calendar-agent"
            arguments["call_id"] = f"{workflow_run_id}:calendar-read"
        return arguments

    def invoke(self, context, arguments):
        return self.capability.ask(context.current_user_message, **arguments)

    def needs_input(self, reply) -> bool:
        return self.info.skill == "task-reminder" and reply.status == "needs_input"

    def outcomes(self, reply):
        if self.info.skill == "ai_research" and reply.answer:
            outcomes = [reply.answer.search]
            if reply.answer.read:
                outcomes.append(reply.answer.read)
            return outcomes
        return [reply.answer.outcome] if getattr(reply, "answer", None) else []

    def observation(self, reply, outcomes) -> ToolObservation:
        result = outcomes[0].result if outcomes else None
        return ToolObservation(
            self.info.tool_id, reply.status, reply.text,
            result.call_id if result else None,
            result.status if result else None,
            "unknown" if any(o.effect_certainty == "unknown" for o in outcomes)
            else outcomes[0].effect_certainty if outcomes else None)

    def resolved_reply(self, reply, outcomes, *, single_interactive_call, message,
                       observations) -> tuple[str, str] | None:
        if (self.info.skill == "task-reminder" and reply.status == "success"
                and len(outcomes) == 1 and outcomes[0].result.status == "success"
                and outcomes[0].effect_certainty in {"observed", "no_effect"}):
            return reply.text, "task_resolved"
        if (self.info.skill == "ai_research" and single_interactive_call
                and _RESEARCH_ONLY.fullmatch(message)
                and reply.answer is not None and reply.answer.read is not None
                and reply.status in {"items", "incomplete"}
                and reply.answer.status == reply.status and reply.answer.reliability
                and len(outcomes) == 2
                and all(o.result.status in {"success", "partial"}
                        and o.effect_certainty == "no_effect" for o in outcomes)):
            with stage("final_synthesis"):
                return "\n".join(observation.text for observation in observations), "research_resolved"
        return None


class ProjectFilesBinding(ToolBinding):
    def invoke(self, context, arguments):
        return ToolObservation(self.info.tool_id, "success", self.capability(context))


def bind_project_files(listing, agent_decisions, model_only_user_ref):
    if not agent_decisions or not model_only_user_ref or not callable(listing):
        raise ValueError("scoped interactive project listing required")
    return ProjectFilesBinding(CapabilityInfo("project", "project.files", "project-files-read"), listing)


def contains_private_read(used_tools):
    return "gmail.read" in used_tools


def register_tools(calendar, gmail, ai_research, tasks, *, project_file_listing, agent_decisions,
                   model_only_user_ref, approval_actions):
    bindings = {}
    actions = {}
    owners = set()
    for capability, expected_type, info in (
        (calendar, CalendarCapability, CapabilityInfo("calendar", "calendar.read", "calendar-read")),
        (gmail, GmailCapability, CapabilityInfo("gmail", "gmail.read", "gmail-read")),
        (ai_research, AIResearchCapability, CapabilityInfo(
            "ai_research", "ai_research.search", "ai-research-search")),
    ):
        if capability is None:
            continue
        if type(capability) is not expected_type:
            raise TypeError("only existing Capability implementations may be bound")
        owners.add(capability.connection.user_ref)
        capability.skill.executor.registry.resolve(info.tool_id, info.capability, "1.0")
        if info.skill == "ai_research":
            capability.skill.executor.registry.resolve(
                "ai_research.read", "ai-research-read", "1.0")
        bindings[info.tool_id] = ToolBinding(info, capability)
    if project_file_listing is not None:
        binding = bind_project_files(project_file_listing, agent_decisions, model_only_user_ref)
        bindings[binding.info.tool_id] = binding
    if tasks is not None:
        if type(tasks) is not TaskCapability:
            raise TypeError("only TaskCapability may be bound")
        owners.add(tasks.connection.user_ref)
        for action in ("create", "list", "complete", "cancel", "defer"):
            tool_id = f"task.{action}"
            bindings[tool_id] = ToolBinding(
                CapabilityInfo("task-reminder", tool_id, f"task-{action}"), tasks)
    for action in approval_actions:
        if (not all(isinstance(getattr(action, name, None), str) and getattr(action, name)
                    for name in ("tool_id", "skill", "capability", "tool_version", "user_ref"))
                or action.tool_id in bindings
                or not all(callable(getattr(action, name, None)) for name in
                           ("matches", "propose", "authorized", "build_invocation"))
                or not isinstance(getattr(action, "executor", None), ExternalToolExecutor)):
            raise ValueError("invalid registered approval action")
        descriptor = action.executor.registry.resolve(
            action.tool_id, action.capability, action.tool_version).descriptor
        from runtime.gmail.body import GmailBodyAction
        from runtime.gmail.attachment import GmailAttachmentAction
        approved_read = (type(action) in {GmailBodyAction, GmailAttachmentAction} and descriptor.read_only
                         and descriptor.effects == ("read-external",))
        approved_write = (not descriptor.read_only
                          and bool(set(descriptor.effects) - {"read-local", "read-external"}))
        if not (approved_read or approved_write):
            raise ValueError("approval action must have a registered effect")
        owners.add(action.user_ref)
        actions[action.tool_id] = action
        bindings[action.tool_id] = ToolBinding(
            CapabilityInfo(action.skill, action.tool_id, action.capability), action)
    return bindings, actions, owners


def allows_model_only(bindings):
    return bindings.keys() <= {"project.files"}


def private_tool_candidate(bindings, message, candidate, candidate_type):
    for tool_id in ("gmail.attachment", "gmail.body"):
        binding = bindings.get(tool_id)
        if (binding and binding.matches(message) and isinstance(candidate, candidate_type)
                and candidate.kind in {"tool", "finish"}):
            candidate = candidate_type("tool", "gmail", tool_id)
            break
    read = bindings.get("gmail.read")
    if (read and isinstance(candidate, candidate_type)
            and read.capability.skill.without_negated_details(message) != message
            and any(word in message for word in ("未读", "邮件列表", "列出邮件", "列出我的邮件"))
            and read.matches(message)
            and (candidate.kind != "tool" or candidate.tool_id in {"gmail.body", "gmail.attachment"})):
        candidate = candidate_type("tool", "gmail", "gmail.read")
    return candidate


def preview_needs_input(error):
    from runtime.calendar.write import CalendarNeedsInput
    from runtime.gmail.body import GmailNeedsInput
    return isinstance(error, (CalendarNeedsInput, GmailNeedsInput))


def private_approval_text(tool_id, outcome):
    result = outcome.result
    if (tool_id in {"gmail.body", "gmail.attachment"} and result.status == "success"
            and outcome.effect_certainty == "no_effect" and isinstance(result.data, dict)
            and isinstance(result.data.get("text"), str)):
        return result.data["text"]
    return None


def approval_followup(tool_id, action, proposal):
    if tool_id == "calendar.create":
        try:
            text, complete = action.post_success(proposal)
        except Exception:
            text, complete = "企业微信提醒建立结果未确认；请人工检查，不要重复创建日程。", False
        return text, complete
    return None


def observed_approval_reply(summary, followup):
    if followup is None:
        return "completed", "已执行：" + summary, "approval_executed"
    reminder, complete = followup
    text = "日程已创建：" + summary.split("\n")[0].removeprefix("准备创建日程：")
    text += "\n" + (reminder or "未请求企业微信主动提醒。")
    return ("completed" if complete else "blocked", text,
            "approval_executed" if complete else "reminder_partial")


def denied_approval_text(tool_id):
    if tool_id == "gmail.attachment":
        return "附件未能安全读取：格式、大小或内容不支持，或文件已变化。"
    return "操作未获准执行。"
