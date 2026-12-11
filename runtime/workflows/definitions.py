"""Reviewed workflow definitions only; external events cannot register workflows."""

from string import Formatter

from runtime.core.contracts_v1 import WorkflowDefinitionV1, VERSION


WORKFLOW_ID = "demo-daily-check"
WORKFLOW_VERSION = "1"
TRIGGER_TYPE = "schedule.due"
CALENDAR_BRIEFING_ID = "daily-calendar-briefing"
CALENDAR_BRIEFING_VERSION = "1"
AI_RESEARCH_BRIEFING_ID = "daily-ai-research-briefing"
AI_RESEARCH_BRIEFING_VERSION = "1"
PERSONAL_BRIEFING_ID = "daily-personal-briefing"
PERSONAL_BRIEFING_VERSION = "1"
TASK_REMINDER_ID = "personal-task-reminder"
TASK_REMINDER_VERSION = "1"
GOAL_REVIEW_ID = "goal-review"
GOAL_REVIEW_VERSION = "1"


class WorkflowRegistry:
    def __init__(self, definitions: tuple[WorkflowDefinitionV1, ...], goals: dict[str, str]):
        self._definitions = {}
        self._goals = dict(goals)
        for definition in definitions:
            checked = WorkflowDefinitionV1.from_dict(definition.to_dict())
            key = (checked.workflow_id, checked.version)
            if key in self._definitions:
                raise ValueError(f"duplicate workflow definition: {key}")
            if checked.goal_template_id not in self._goals:
                raise ValueError(f"missing goal template: {checked.goal_template_id}")
            for step in checked.steps:
                try:
                    tokens = list(Formatter().parse(step["idempotency_key_template"]))
                    fields = {field for _, field, _, _ in tokens if field is not None}
                except (KeyError, ValueError) as exc:
                    raise ValueError("unsupported idempotency key template") from exc
                if "run_id" not in fields or not fields <= {"run_id", "step_key"} or any(
                    conversion or format_spec for _, _, format_spec, conversion in tokens
                ):
                    raise ValueError("unsupported idempotency key template")
            self._definitions[key] = checked

    def load(self, workflow_id: str, version: str, event_type: str, source: str) -> WorkflowDefinitionV1:
        definition = self._definitions.get((workflow_id, version))
        if definition is None or not any(
            trigger["event_type"] == event_type and trigger["source"] == source
            for trigger in definition.triggers
        ):
            raise ValueError("unregistered workflow or event route")
        return WorkflowDefinitionV1.from_dict(definition.to_dict())

    def goal(self, definition: WorkflowDefinitionV1) -> str:
        return self._goals[definition.goal_template_id]


DEMO_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=WORKFLOW_ID,
    version=WORKFLOW_VERSION,
    name="Demo daily check",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"}],
    precondition_ids=[],
    goal_template_id="demo-goal/1",
    memory_query_policy={"categories": [], "purpose": "mock-only"},
    allowed_capabilities=["mock.agent"],
    grant_requirements={"sources": ["scheduler"], "accounts": [],
                        "data_classes": ["internal"], "effects": [], "channels": ["mock"]},
    steps=[
        {"step_key": "mock-agent", "kind": "agent", "depends_on": [], "input_refs": [],
         "output_schema": "agent-outcome/1.0", "idempotency_key_template": "{run_id}:mock-agent",
         "retry_class": "non_retryable"},
        {"step_key": "mock-notification", "kind": "notification", "depends_on": ["mock-agent"],
         "input_refs": [], "output_schema": "mock-delivery/1", "idempotency_key_template": "{run_id}:mock",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="mock-notice/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 60, "step_seconds": 30},
    concurrency_policy="forbid-overlap",
)

CALENDAR_BRIEFING_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=CALENDAR_BRIEFING_ID,
    version=CALENDAR_BRIEFING_VERSION,
    name="Daily Calendar Briefing",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"}],
    precondition_ids=[],
    goal_template_id="calendar-briefing-goal/1",
    memory_query_policy={"categories": [], "purpose": "calendar-briefing"},
    allowed_capabilities=["calendar-read"],
    grant_requirements={"sources": ["scheduler"], "accounts": [],
                        "data_classes": ["internal"], "effects": ["read-external"],
                        "channels": ["mock"]},
    steps=[
        {"step_key": "calendar-agent", "kind": "agent", "depends_on": [], "input_refs": [],
         "output_schema": "agent-outcome/1.0",
         "idempotency_key_template": "{run_id}:calendar-agent", "retry_class": "non_retryable"},
        {"step_key": "calendar-notification", "kind": "notification",
         "depends_on": ["calendar-agent"], "input_refs": [],
         "output_schema": "mock-delivery/1",
         "idempotency_key_template": "{run_id}:calendar-notification",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="calendar-briefing-mock/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 60, "step_seconds": 30},
    concurrency_policy="forbid-overlap",
)

AI_RESEARCH_BRIEFING_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=AI_RESEARCH_BRIEFING_ID,
    version=AI_RESEARCH_BRIEFING_VERSION,
    name="Daily AI Research Briefing",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"}],
    precondition_ids=[],
    goal_template_id="ai-research-briefing-goal/1",
    memory_query_policy={"categories": [], "purpose": "ai-research-briefing"},
    allowed_capabilities=["ai-research-search", "ai-research-read"],
    grant_requirements={"sources": ["scheduler"], "accounts": [],
                        "data_classes": ["internal"], "effects": ["read-external"],
                        "channels": ["mock"]},
    steps=[
        {"step_key": "ai-research-agent", "kind": "agent", "depends_on": [],
         "input_refs": [], "output_schema": "agent-outcome/1.0",
         "idempotency_key_template": "{run_id}:ai-research-agent", "retry_class": "non_retryable"},
        {"step_key": "ai-research-notification", "kind": "notification",
         "depends_on": ["ai-research-agent"], "input_refs": [],
         "output_schema": "mock-delivery/1",
         "idempotency_key_template": "{run_id}:ai-research-notification",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="ai-research-briefing-mock/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 60, "step_seconds": 30},
    concurrency_policy="forbid-overlap",
)

PERSONAL_BRIEFING_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=PERSONAL_BRIEFING_ID,
    version=PERSONAL_BRIEFING_VERSION,
    name="Personal Daily Briefing",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"}],
    precondition_ids=[],
    goal_template_id="personal-briefing-goal/1",
    memory_query_policy={"categories": [], "purpose": "personal-briefing"},
    # Capability Grants are checked independently by each bound Capability.
    allowed_capabilities=[],
    grant_requirements={"sources": ["scheduler"], "accounts": [],
                        "data_classes": ["sensitive"], "effects": [], "channels": ["wecom"]},
    steps=[
        {"step_key": "briefing-agent", "kind": "agent", "depends_on": [], "input_refs": [],
         "output_schema": "agent-outcome/1.0",
         "idempotency_key_template": "{run_id}:briefing-agent", "retry_class": "non_retryable"},
        {"step_key": "briefing-notification", "kind": "notification",
         "depends_on": ["briefing-agent"], "input_refs": [],
         "output_schema": "wecom-delivery/1",
         "idempotency_key_template": "{run_id}:briefing-notification",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="personal-briefing-wecom/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 180, "step_seconds": 150},
    concurrency_policy="forbid-overlap",
)

TASK_REMINDER_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=TASK_REMINDER_ID,
    version=TASK_REMINDER_VERSION,
    name="Personal Task Reminder",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"}],
    precondition_ids=[],
    goal_template_id="task-reminder-goal/1",
    memory_query_policy={"categories": [], "purpose": "task-reminder"},
    allowed_capabilities=[],
    grant_requirements={"sources": ["scheduler"], "accounts": [],
                        "data_classes": ["sensitive"], "effects": ["read-local"],
                        "channels": ["wecom"]},
    steps=[
        {"step_key": "task-reminder-agent", "kind": "agent", "depends_on": [],
         "input_refs": [], "output_schema": "agent-outcome/1.0",
         "idempotency_key_template": "{run_id}:task-reminder-agent",
         "retry_class": "non_retryable"},
        {"step_key": "task-reminder-notification", "kind": "notification",
         "depends_on": ["task-reminder-agent"], "input_refs": [],
         "output_schema": "wecom-delivery/1",
         "idempotency_key_template": "{run_id}:task-reminder-notification",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="task-reminder-wecom/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 60, "step_seconds": 30},
    concurrency_policy="forbid-overlap",
)

GOAL_REVIEW_WORKFLOW = WorkflowDefinitionV1(
    contract_version=VERSION,
    workflow_id=GOAL_REVIEW_ID,
    version=GOAL_REVIEW_VERSION,
    name="Goal Review",
    triggers=[{"event_type": TRIGGER_TYPE, "source": "scheduler"},
              {"event_type": "goal.task.completed", "source": "goal-task"}],
    precondition_ids=[],
    goal_template_id="goal-review-goal/1",
    memory_query_policy={"categories": [], "purpose": "goal-review"},
    allowed_capabilities=["ai-research-search", "ai-research-read"],
    grant_requirements={"sources": ["scheduler", "goal-task"], "accounts": [],
                        "data_classes": ["sensitive"], "effects": ["read-external"],
                        "channels": ["wecom"]},
    steps=[
        {"step_key": "review-agent", "kind": "agent", "depends_on": [],
         "input_refs": [], "output_schema": "agent-outcome/1.0",
         "idempotency_key_template": "{run_id}:review-agent", "retry_class": "non_retryable"},
        {"step_key": "review-notification", "kind": "notification",
         "depends_on": ["review-agent"], "input_refs": [],
         "output_schema": "wecom-delivery/1",
         "idempotency_key_template": "{run_id}:review-notification",
         "retry_class": "non_retryable"},
    ],
    notification_policy_id="goal-review-wecom/1",
    retry_policy={"max_attempts": 0, "backoff": "none", "retryable_codes": []},
    timeout_policy={"run_seconds": 180, "step_seconds": 150},
    concurrency_policy="forbid-overlap",
)


DEFAULT_REGISTRY = WorkflowRegistry(
    (DEMO_WORKFLOW, CALENDAR_BRIEFING_WORKFLOW, AI_RESEARCH_BRIEFING_WORKFLOW,
     PERSONAL_BRIEFING_WORKFLOW, TASK_REMINDER_WORKFLOW, GOAL_REVIEW_WORKFLOW),
    {"demo-goal/1": "Run the approved local demo daily check",
     "calendar-briefing-goal/1": "Read today's approved calendar and send a brief summary",
     "ai-research-briefing-goal/1": "Summarize yesterday's approved public AI sources",
     "personal-briefing-goal/1": "Summarize today's calendar, important mail and AI updates for one WeCom message",
     "task-reminder-goal/1": "Deliver an approved, due personal task reminder",
     "goal-review-goal/1": "Review the approved personal goal against verified evidence"},
)
