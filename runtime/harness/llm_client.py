"""Provider-neutral structured completion with bounded input and transport failures."""

import json
import logging
import queue
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import localcontext
from typing import Protocol
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from runtime.core.model_dispatch import (
    ConversationDispatch as _ConversationDispatch,
    conversation_dispatch as _conversation_dispatch,
)
from runtime.harness import deepseek_pricing, model_requests
from runtime.harness.model_requests import (
    BRIEFING_SCHEMA, CONTROL_INTENT_SCHEMA, GMAIL_SELECTION_SCHEMA, PLAN_SCHEMA,
    PROJECT_EXECUTION_SCHEMA, PROJECT_FILE_SCHEMA, PROJECT_PLAN_SCHEMA, PROJECT_RESPONSE_SCHEMA,
    RESEARCH_CHUNK_SCHEMA, RESEARCH_OVERVIEW_SCHEMA, RESEARCH_SCHEMA, RESEARCH_SELECTION_SCHEMA,
    RESPONSE_SCHEMA, _PLAN_STATEMENT, _PLAN_TEXT_LIST,
)
from runtime.model_errors import LLMClientError, LLMInputError


response_reasoning_effort: ContextVar[str | None] = ContextVar('response_reasoning_effort', default=None)


@dataclass(frozen=True)
class ConversationProviderConfig:
    """Explicit deployment price terms; no inferred price or authorization issuance."""
    transport: object
    currency: str
    input_price_per_token: str
    output_price_per_token: str
    price_source: str
    pricing_authorization_ref: str
    starts_at: datetime
    expires_at: datetime
    max_input_tokens: int
    flash_pricing: deepseek_pricing.DeepSeekFlashPricing | None = None

    def validate(self):
        from runtime.credentials.model_transport import BrokerAuthorizedModelTransport
        from runtime.goals.execution import amount
        if (not isinstance(self.transport, BrokerAuthorizedModelTransport)
                or len(self.currency) != 3 or not self.currency.isascii()
                or not self.currency.isalpha() or not self.currency.isupper()
                or not self.price_source.strip() or not self.pricing_authorization_ref.strip()
                or self.starts_at.tzinfo is None or self.expires_at.tzinfo is None
                or not self.starts_at <= datetime.now(timezone.utc) < self.expires_at
                or type(self.max_input_tokens) is not int or not 1 <= self.max_input_tokens <= 1000000):
            raise LLMClientError('active exact model price and credential terms required')
        for rate in (self.input_price_per_token, self.output_price_per_token):
            value = amount(rate)
            if not isinstance(rate, str) or value <= 0 or len(value.as_tuple().digits) > 30 or not -18 <= value.as_tuple().exponent <= 18:
                raise LLMClientError('positive exact token rates required')
        if self.flash_pricing is not None and (
                self.currency != 'USD' or self.price_source != deepseek_pricing.PRICE_SOURCE
                or (amount(self.input_price_per_token), amount(self.output_price_per_token)) != deepseek_pricing.PEAK[1:]):
            raise LLMClientError('authorized DeepSeek Flash USD tariff and peak reservation rates required')

    def cost(self, input_tokens, output_tokens):
        from runtime.goals.execution import amount
        with localcontext() as ctx:
            ctx.prec = 80
            return amount(self.input_price_per_token)*input_tokens + amount(self.output_price_per_token)*output_tokens


@dataclass(frozen=True)
class ProxyCallCountConfig:
    """Broker terms for an explicitly configured local CLIProxyAPI batch."""
    transport: object

    def validate(self, endpoint):
        from runtime.credentials.model_transport import BrokerAuthorizedModelTransport
        parsed = urlsplit(endpoint)
        if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1')
                or not parsed.port or endpoint != f'http://{parsed.netloc}/v1/chat/completions'
                or not isinstance(self.transport, BrokerAuthorizedModelTransport)
                or self.transport.use.provider != 'local-proxy'
                or datetime.now(timezone.utc) >= self.transport.use.deadline_at):
            raise ValueError('active local CLIProxyAPI route and Broker binding required')


class _ProxyFailure(LLMClientError):
    pass


class LLMProvider(Protocol):
    def complete(self, prompt: dict, schema: dict, *, timeout: float,
                 max_output_tokens: int) -> str: ...


@dataclass(frozen=True)
class LLMClient:
    provider: LLMProvider
    timeout: float = 20.0
    max_input_tokens: int = 4000
    max_output_tokens: int = 300
    model_id: str = "unidentified"
    provider_id: str = "unidentified"
    conversation_budget_required: bool = False
    require_verified_money_reply: bool = False

    def __post_init__(self):
        if self.timeout <= 0 or self.max_input_tokens < 100 or self.max_output_tokens < 30:
            raise ValueError("invalid LLM limits")

    def complete_plan(self, input_data: dict) -> str:
        return self._complete(input_data, PLAN_SCHEMA)

    def complete_response(self, input_data: dict) -> str:
        return self._complete(input_data, RESPONSE_SCHEMA)

    def complete_project_response(self, input_data: dict) -> str:
        return self._complete(input_data, PROJECT_RESPONSE_SCHEMA)

    def complete_project_plan(self, input_data: dict) -> str:
        return self._complete(input_data, PROJECT_PLAN_SCHEMA)

    def complete_project_execution(self, input_data: dict) -> str:
        return self._complete(input_data, PROJECT_EXECUTION_SCHEMA)

    def complete_project_file(self, input_data: dict) -> str:
        return self._complete(input_data, PROJECT_FILE_SCHEMA)

    def complete_control_intent(self, input_data: dict) -> str:
        return self._complete(input_data, CONTROL_INTENT_SCHEMA)

    def complete_gmail_selection(self, input_data: dict) -> str:
        return self._complete(input_data, GMAIL_SELECTION_SCHEMA)

    def complete_research(self, input_data: dict) -> str:
        return self._complete(input_data, RESEARCH_SCHEMA)

    def complete_research_selection(self, input_data: dict) -> str:
        return self._complete(input_data, RESEARCH_SELECTION_SCHEMA)

    def complete_research_chunk(self, input_data: dict) -> str:
        return self._complete(input_data, RESEARCH_CHUNK_SCHEMA)

    def complete_research_overview(self, input_data: dict) -> str:
        return self._complete(input_data, RESEARCH_OVERVIEW_SCHEMA)

    def complete_briefing(self, input_data: dict) -> str:
        return self._complete(input_data, BRIEFING_SCHEMA)

    def _complete(self, input_data: dict, schema: dict) -> str:
        payload = json.dumps(input_data, ensure_ascii=False)
        # Conservative local estimate; provider usage limits remain authoritative.
        if len(payload) > self.max_input_tokens * 4:
            raise LLMInputError("LLM input exceeds token budget")
        from runtime.goals.execution import current_execution
        from runtime.conversation.gateway import current_turn
        execution = current_execution()
        call = None
        # A claimed channel turn is authoritative even for a client captured in
        # an older route callback instead of declared on the Planner object.
        budgeted = self.conversation_budget_required or current_turn.get() is not None
        if (budgeted and execution and execution[1] is not None
                and getattr(self.provider, 'conversation_config', None) is None):
            # The shared factory also serves existing engine-owned Goal/Task runs.
            # Only their concrete budget domains retain the original contract;
            # an ordinary channel cannot manufacture this execution scope.
            from runtime.goals.execution import GoalExecutionControl
            from runtime.scope.task_budget import ProjectTaskBudget
            if isinstance(execution[0], (GoalExecutionControl, ProjectTaskBudget)):
                budgeted = False
        if (isinstance(self.provider, OpenAICompatibleProvider)
                and self.provider.conversation_config is not None and not budgeted):
            raise LLMClientError('conversation provider requires durable budget admission')
        if execution and execution[1] is None and not budgeted:
            raise LLMClientError("bound conversation model required; alternate client denied")
        if budgeted:
            from runtime.scope.conversation_budget import ConversationBudget
            if (not execution or not isinstance(execution[0], ConversationBudget)
                    or execution[0].model is not self
                    or not (isinstance(self.provider, OpenAICompatibleProvider)
                            and self.provider.conversation_config is not None
                            or not isinstance(self.provider, OpenAICompatibleProvider)
                            and getattr(self.provider, 'is_mock', False))
                    or schema is not PLAN_SCHEMA and schema is not RESPONSE_SCHEMA
                    and schema is not GMAIL_SELECTION_SCHEMA):
                raise LLMClientError("bound conversation model budget required")
            control, _, token, clock = execution
            bound, currency = control.cost_bound(input_data, schema, self.max_output_tokens)
            uses_history = bool(input_data.get('session_context'))
            stage = ('gmail_selection' if schema is GMAIL_SELECTION_SCHEMA else
                     'answer' if schema is RESPONSE_SCHEMA else 'planner')
            run = (bound, currency, stage, uses_history)
            call = control.reserve_model(run, token, clock(), self.provider_id, self.model_id)
        preflight = getattr(self.provider, "preflight", None)
        if budgeted:
            try:
                if preflight is not None:
                    preflight()
                control.mark_dispatched(call, clock(), uses_history=uses_history)
            except Exception as exc:
                control.finish_model(call, None, None, clock(), outcome="dispatch_failed")
                raise LLMClientError("conversation model dispatch failed") from exc
        else:
            if preflight is not None:
                preflight()
            if execution:
                control, workflow_run, token, clock = execution
                call = control.reserve_model(workflow_run, token, clock(), self.provider_id, self.model_id)
        results = queue.Queue(maxsize=1)
        effort = response_reasoning_effort.get()

        def run():
            response_reasoning_effort.set(effort)
            dispatch = (_ConversationDispatch(self.provider, call, control.user, self.provider_id)
                        if budgeted else None)
            dispatch_token = _conversation_dispatch.set(dispatch)
            try:
                results.put((True, self.provider.complete(
                    input_data, schema, timeout=self.timeout,
                    max_output_tokens=self.max_output_tokens)))
            except Exception as exc:
                results.put((False, exc))
            finally:
                _conversation_dispatch.reset(dispatch_token)

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception:
            if budgeted:
                control.finish_model(call, None, None, clock(), outcome="dispatch_failed")
            raise
        try:
            ok, value = results.get(timeout=self.timeout)
        except queue.Empty as exc:
            if call:
                control.finish_model(call, None, None, clock(), outcome="timeout")
            if budgeted and control.proxy_call_count:
                control.proxy_failure = 'timeout'
            raise LLMClientError("LLM request timed out") from exc
        if (budgeted and self.require_verified_money_reply and ok
                and getattr(value, 'actual_cost', None) is None):
            ok, value = False, _ProxyFailure('unverified_reply')
        valid_output = ok and isinstance(value, str) and len(value) <= self.max_output_tokens * 8
        if budgeted and valid_output:
            try:
                fields = json.loads(value)
                valid_output = (isinstance(fields, dict) and set(fields) == set(schema['required'])
                                and all(isinstance(v, str) and v.strip() for v in fields.values()))
            except (ValueError, RecursionError):
                valid_output = False
        if call:
            control.finish_model(call, getattr(value, "actual_cost", None),
                                 getattr(value, "currency", None), clock(),
                                 usage=getattr(value, "usage", None),
                                 outcome="failed" if not ok else "completed" if valid_output else "invalid_output")
        if budgeted and (control.proxy_call_count or self.require_verified_money_reply) and not valid_output:
            control.proxy_failure = str(value) if isinstance(value, _ProxyFailure) else 'failed'
        if not ok:
            raise LLMClientError("LLM provider failed") from value
        if not valid_output:
            raise LLMClientError("invalid LLM output" if budgeted else "LLM output exceeds token budget")
        return value


class OpenAICompatibleProvider:
    """Chat completions adapter with validated JSON object roles."""

    def __init__(self, endpoint: str, model: str, api_key: str | None, *, json_object_planning: bool = False,
                 json_object_response: bool = False, json_object_project: bool = False,
                 assistant_snapshot=None, conversation_config=None, tokenizer=None):
        parsed = urlsplit(endpoint)
        local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if ((parsed.scheme != "https" and not local_http) or not model
                or not api_key and conversation_config is None):
            raise ValueError("HTTPS or loopback endpoint, model and API key required")
        if conversation_config is not None:
            from runtime.credentials.model_transport import model_resource
            if (not isinstance(conversation_config, (ConversationProviderConfig, ProxyCallCountConfig)) or api_key
                    or parsed.username or parsed.password or parsed.fragment):
                raise ValueError('Broker-bound configuration must not carry a raw API key')
            if type(conversation_config) is ProxyCallCountConfig:
                conversation_config.validate(endpoint)
            else:
                conversation_config.validate()
            if conversation_config.transport.use.resource_ref != model_resource(endpoint, model):
                raise ValueError('credential must be bound to the exact model endpoint')
            api_key = conversation_config.transport.binding_identity
        self._conversation_config = conversation_config
        self.tokenizer = tokenizer
        self.endpoint, self.model, self.api_key = endpoint, model, api_key
        self.json_object_planning = json_object_planning
        self.json_object_response = json_object_response
        self.json_object_project = json_object_project
        from runtime.harness.assistant_instructions import get_process_snapshot
        self.assistant_snapshot = (assistant_snapshot if assistant_snapshot is not None
                                   else get_process_snapshot())

    @property
    def conversation_config(self):
        return self._conversation_config

    def preflight(self):
        self.assistant_snapshot.require_ready()

    def _request_body(self, prompt: dict, schema: dict, max_output_tokens: int):
        self.preflight()
        effort = response_reasoning_effort.get() if schema is RESPONSE_SCHEMA else None
        return model_requests.build_request_body(
            prompt, schema, max_output_tokens, model=self.model,
            json_object_planning=self.json_object_planning,
            json_object_response=self.json_object_response,
            json_object_project=self.json_object_project,
            assistant_snapshot=self.assistant_snapshot, reasoning_effort=effort,
            omit_output_limit=type(self.conversation_config) is ProxyCallCountConfig,
        )

    def input_token_bound(self, prompt, schema, *, max_output_tokens):
        # Same byte upper-bound policy as ASSISTANT loading. Count the full wire
        # body, including system instructions, schema and message envelopes.
        # This is deliberately stricter than the payload-only character estimate.
        wire = model_requests.serialize_request_body(self._request_body(prompt, schema, max_output_tokens))
        if self.tokenizer is not None:
            count = self.tokenizer.count(wire)
            if type(count) is not int or count < 0:
                raise LLMInputError("invalid tokenizer result")
            return count
        return len(wire)

    def cost_bound(self, prompt, schema, *, max_output_tokens):
        if not isinstance(self.conversation_config, ConversationProviderConfig):
            raise LLMClientError('explicit conversation price configuration required')
        config = self.conversation_config
        config.validate()
        # Reuse the existing full-wire UTF-8 byte upper-bound policy. A real pilot
        # must explicitly establish that this bound holds for its exact tokenizer.
        input_bound = self.input_token_bound(prompt, schema, max_output_tokens=max_output_tokens)
        if input_bound > config.max_input_tokens:
            raise LLMClientError('configured model input bound exceeded')
        return dict(amount=format(config.cost(input_bound, max_output_tokens), 'f'),
                    currency=config.currency, basis=config.price_source)

    def _conversation_complete(self, prompt, schema, timeout, max_output_tokens):
        dispatch = _conversation_dispatch.get()
        if not isinstance(dispatch, _ConversationDispatch):
            raise LLMClientError('committed conversation budget dispatch required')
        dispatch.claim(self)
        config = self.conversation_config
        counted = type(config) is ProxyCallCountConfig
        flash = None if counted else config.flash_pricing
        try:
            if counted:
                config.validate(self.endpoint)
            else:
                config.validate()
            body = model_requests.serialize_request_body(self._request_body(prompt, schema, max_output_tokens))
            if flash is not None:
                sent = deepseek_pricing.utc_now()
            data = config.transport.complete(self.endpoint, self.model, body,
                call_id=dispatch.call_id, user_ref=dispatch.user_ref,
                provider_id=dispatch.provider_id, timeout=timeout)
            usage = data.get('usage')
            from runtime.goals.execution import ProviderReply
            if counted:
                from runtime.scope.conversation_budget import subscription_usage_failure
                returned_model = data.get('model')
                usage_failure = subscription_usage_failure(usage)
                if returned_model != self.model or usage_failure:
                    if urlsplit(self.endpoint).port == 8317:
                        if returned_model is None or returned_model == '':
                            model_label, model_rule = '<missing>', 'missing'
                        else:
                            model_rule = 'ok' if returned_model == self.model else 'mismatch'
                            model_label = '<redacted>'
                            if (isinstance(returned_model, str)
                                    and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}', returned_model)
                                    and (model_rule == 'ok' or returned_model.startswith(('gpt-', 'chatgpt-', 'codex-')))):
                                model_label = returned_model
                        logging.getLogger(__name__).warning('CLIProxyAPI reply rejected: model=%s model_rule=%s usage_rule=%s',
                                                            model_label, model_rule, usage_failure or 'ok')
                    raise _ProxyFailure('unverified_reply')
                return ProviderReply(data['choices'][0]['message']['content'], usage=usage)
            cost = None
            if flash is not None:
                returned_model = data.get('model')
                if returned_model is None or returned_model == '':
                    rule = 'response_model_missing'
                elif returned_model != self.model:
                    rule = 'response_model_mismatch'
                elif data.get('currency', 'USD') != 'USD':
                    rule = 'response_currency_mismatch'
                else:
                    received = deepseek_pricing.utc_now()
                    cost, rule = flash.settle(data, sent, received, config.starts_at,
                                              config.expires_at, config.max_input_tokens, max_output_tokens)
                if rule:
                    label = '<redacted>'
                    if rule == 'response_model_missing':
                        label = '<missing>'
                    elif isinstance(returned_model, str) and re.fullmatch(
                            r'deepseek-[a-z0-9][a-z0-9._-]{0,54}', returned_model, re.IGNORECASE | re.ASCII):
                        label = returned_model
                    diagnostic = 'DeepSeek reply rejected: model=%s rule=%s'
                    details = (label, rule)
                    if rule == 'response_created_outside_request':
                        created = data['created']  # settle() has already checked the type.
                        # Compare the same whole seconds as settle(); bound provider-controlled output.
                        deltas = tuple(max(-3600, min(3600, created - int(stamp.timestamp())))
                                       for stamp in (sent, received))
                        diagnostic += ' created_minus_sent_s=%d created_minus_received_s=%d'
                        details += deltas
                    logging.getLogger(__name__).warning(diagnostic, *details)
                return ProviderReply(data['choices'][0]['message']['content'],
                                     cost=format(cost, 'f') if cost is not None else None,
                                     currency='USD' if cost is not None else None, usage=usage)
            # This contract prices only exact, uncached input/output token totals.
            # Missing/extra counters or another returned model are not a reliable bill.
            totals = {'prompt_tokens', 'completion_tokens', 'total_tokens'}
            detail_keys = {
                'prompt_tokens_details': {'cached_tokens', 'audio_tokens'},
                'completion_tokens_details': {'reasoning_tokens', 'audio_tokens',
                                             'accepted_prediction_tokens', 'rejected_prediction_tokens'},
            }
            known_usage = (isinstance(usage, dict) and totals <= usage.keys()
                and usage.keys() <= totals | detail_keys.keys()
                and all(type(usage[k]) is int and usage[k] >= 0 for k in totals)
                and all(isinstance(usage[k], dict) and usage[k].keys() <= detail_keys[k]
                        and all(type(v) is int and v == 0 for v in usage[k].values())
                        for k in detail_keys if k in usage))
            if (data.get('model') == self.model and data.get('currency', config.currency) == config.currency
                    and known_usage
                    and usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens']):
                config.validate()
                cost = format(config.cost(usage['prompt_tokens'], usage['completion_tokens']), 'f')
            return ProviderReply(data['choices'][0]['message']['content'], cost=cost,
                                 currency=config.currency if cost is not None else None, usage=usage)
        except Exception as exc:
            if counted:
                if isinstance(exc, _ProxyFailure):
                    raise
                if isinstance(exc, HTTPError):
                    code = {402: 'quota', 429: 'rate_limit'}.get(exc.code, 'failed')
                    exc.close()
                elif isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
                    code = 'timeout'
                else:
                    code = 'failed'
                raise _ProxyFailure(code) from None
            # Raw HTTP errors may carry credentials or sensitive provider bodies.
            raise LLMClientError('budgeted model response unavailable or uncertain') from None

    def complete(self, prompt: dict, schema: dict, *, timeout: float,
                 max_output_tokens: int) -> str:
        if self.conversation_config is not None:
            return self._conversation_complete(prompt, schema, timeout, max_output_tokens)
        body = model_requests.serialize_request_body(self._request_body(prompt, schema, max_output_tokens))
        http_request = request.Request(self.endpoint, body, {
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        if urlsplit(self.endpoint).scheme == "http":
            open_request = request.build_opener(request.ProxyHandler({})).open
        else:
            open_request = request.urlopen
        with open_request(http_request, timeout=timeout) as response:
            data = json.load(response)
        from runtime.goals.execution import ProviderReply
        # Token counters do not prove a charge. No tariff or fee is inferred.
        return ProviderReply(data["choices"][0]["message"]["content"], usage=data.get("usage"))
