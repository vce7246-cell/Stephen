"""v1.2.0 HTTP request and input-bound characterizations (synthetic transport)."""

import json
from dataclasses import replace
from datetime import timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from runtime.credentials.model_transport import BrokerAuthorizedModelTransport, model_resource
from runtime.goals.execution import execution_scope
from runtime.harness import llm_client as llm
from runtime.scope.conversation_budget import ConversationBudget
from tests.runtime.baseline_support import FrozenDateTime, synthetic_assistant


# Captured from the v1.2.0 HTTP transport. Pretty-printing the fixture permits
# reviewing prompt and schema diffs. The original wire uses json.dumps defaults.
REQUESTS = json.loads(
    (Path(__file__).parent / "fixtures" / "v1_2_model_requests.json").read_text(encoding="utf-8")
)
ENDPOINT = "https://model.invalid/v1/chat/completions"
MODEL = "fixture-model"
MAX_OUTPUT = 73
OBJECT_CASES = ("plan", "response", "project_response", "project_plan",
                "project_execution", "project_file", "control_intent")
REPLY = b'{"choices":[{"message":{"content":"{}"}}]}'


def prompt_for(case):
    prompt = {"current_user_message": '合成 "A"？', "session_context": []}
    if case == "plan:decision_policy":
        prompt["decision_policy"] = ["DIRECT", "CLARIFY"]
    if case == "response:development_plan_sections":
        prompt["development_plan_sections"] = ["分析范围", "拟修改文件"]
    return prompt


def assert_wire_and_bound(case, provider, expected, effort="high"):
    method = case.partition(":")[0]
    schema = getattr(llm, method.upper() + "_SCHEMA")
    prompt = prompt_for(case)
    client = llm.LLMClient(provider, max_output_tokens=MAX_OUTPUT)
    expected_wire = json.dumps(expected).encode("utf-8")
    token = llm.response_reasoning_effort.set(effort)
    try:
        with patch("urllib.request.urlopen", return_value=BytesIO(REPLY)) as send:
            assert getattr(client, "complete_" + method)(prompt) == "{}"

        send.assert_called_once()
        outgoing = send.call_args.args[0]
        assert outgoing.full_url == ENDPOINT
        assert json.loads(outgoing.data) == expected
        assert outgoing.data == expected_wire
        assert provider.input_token_bound(prompt, schema, max_output_tokens=MAX_OUTPUT) == len(expected_wire)

        tokenizer = Mock()
        tokenizer.count.return_value = 157
        provider.tokenizer = tokenizer
        assert provider.input_token_bound(prompt, schema, max_output_tokens=MAX_OUTPUT) == 157
        tokenizer.count.assert_called_once_with(expected_wire)
    finally:
        llm.response_reasoning_effort.reset(token)


@pytest.mark.parametrize("case", REQUESTS)
def test_strict_request_and_full_wire_input_bound(case, synthetic_assistant):
    provider = llm.OpenAICompatibleProvider(ENDPOINT, MODEL, "synthetic", assistant_snapshot=synthetic_assistant)
    assert_wire_and_bound(case, provider, REQUESTS[case])


@pytest.mark.parametrize("case", OBJECT_CASES)
def test_json_object_request_and_full_wire_input_bound(case, synthetic_assistant):
    provider = llm.OpenAICompatibleProvider(
        ENDPOINT, MODEL, "synthetic", assistant_snapshot=synthetic_assistant,
        json_object_planning=True, json_object_response=True, json_object_project=True,
    )
    expected = REQUESTS[case].copy()
    expected["response_format"] = {"type": "json_object"}
    expected["max_tokens"] = expected.pop("max_completion_tokens")
    expected["thinking"] = {"type": "disabled"}
    assert_wire_and_bound(case, provider, expected)


def test_ordinary_reply_without_selected_reasoning_effort(synthetic_assistant):
    provider = llm.OpenAICompatibleProvider(ENDPOINT, MODEL, "synthetic", assistant_snapshot=synthetic_assistant)
    expected = REQUESTS["response"].copy()
    del expected["reasoning_effort"]
    assert_wire_and_bound("response", provider, expected, effort=None)


def test_restricted_json_object_planning_refuses_project_and_external_capabilities(synthetic_assistant):
    provider = llm.OpenAICompatibleProvider(
        ENDPOINT, MODEL, "synthetic", json_object_planning=True, assistant_snapshot=synthetic_assistant
    )
    client = llm.LLMClient(provider)
    with patch("urllib.request.urlopen") as send:
        for method in (client.complete_project_plan, client.complete_research, client.complete_gmail_selection):
            with pytest.raises(llm.LLMClientError, match="LLM provider failed"):
                method(prompt_for("plan"))
        send.assert_not_called()


@pytest.mark.parametrize("with_tokenizer", (False, True), ids=("utf8-bound", "tokenizer-bound"))
def test_monetary_quote_uses_full_wire_and_output_limit(with_tokenizer, synthetic_assistant, monkeypatch):
    monkeypatch.setattr(llm, "datetime", FrozenDateTime)
    stamp = FrozenDateTime.now(timezone.utc)
    transport = Mock(spec=BrokerAuthorizedModelTransport)
    transport.use.resource_ref = model_resource(ENDPOINT, MODEL)
    tokenizer = Mock() if with_tokenizer else None
    if with_tokenizer:
        tokenizer.count.return_value = 157
    expected_wire = json.dumps(REQUESTS["plan"]).encode("utf-8")
    expected_input = 157 if with_tokenizer else len(expected_wire)
    terms = llm.ConversationProviderConfig(
        transport, "USD", "0.000001", "0.000002", "synthetic-tariff", "synthetic-grant",
        stamp - timedelta(days=1), stamp + timedelta(days=1), expected_input,
    )
    provider = llm.OpenAICompatibleProvider(
        ENDPOINT, MODEL, None, conversation_config=terms,
        assistant_snapshot=synthetic_assistant, tokenizer=tokenizer,
    )
    quote = provider.cost_bound(prompt_for("plan"), llm.PLAN_SCHEMA, max_output_tokens=MAX_OUTPUT)
    expected_micros = expected_input + 2 * MAX_OUTPUT
    assert quote == {"amount": f"0.{expected_micros:06d}", "currency": "USD", "basis": "synthetic-tariff"}
    if with_tokenizer:
        tokenizer.count.assert_called_once_with(expected_wire)
    below_bound = llm.OpenAICompatibleProvider(
        ENDPOINT, MODEL, None, assistant_snapshot=synthetic_assistant, tokenizer=tokenizer,
        conversation_config=replace(terms, max_input_tokens=expected_input - 1),
    )
    with pytest.raises(llm.LLMClientError, match="configured model input bound exceeded"):
        below_bound.cost_bound(prompt_for("plan"), llm.PLAN_SCHEMA, max_output_tokens=MAX_OUTPUT)
    transport.complete.assert_not_called()


def test_call_counted_transport_omits_output_limit(synthetic_assistant, monkeypatch):
    monkeypatch.setattr(llm, "datetime", FrozenDateTime)
    stamp = FrozenDateTime.now(timezone.utc)
    endpoint = "http://127.0.0.1:8317/v1/chat/completions"
    transport = Mock(spec=BrokerAuthorizedModelTransport)
    transport.use.resource_ref = model_resource(endpoint, MODEL)
    transport.use.provider = "local-proxy"
    transport.use.deadline_at = stamp + timedelta(days=1)
    transport.complete.return_value = {
        "model": MODEL, "choices": [{"message": {"content": '{"response":"ok"}'}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }
    provider = llm.OpenAICompatibleProvider(
        endpoint, MODEL, None, assistant_snapshot=synthetic_assistant,
        conversation_config=llm.ProxyCallCountConfig(transport),
    )
    client = llm.LLMClient(provider, model_id=MODEL, provider_id="local-proxy",
                           max_output_tokens=MAX_OUTPUT, conversation_budget_required=True)
    # The ledger is a test double here. This case observes the actual body
    # passed by the admitted provider to its Broker transport.
    budget = Mock(spec=ConversationBudget)
    budget.model, budget.user, budget.proxy_call_count = client, "user-fixed", True
    budget.cost_bound.return_value = (None, None)
    budget.reserve_model.return_value = "call-fixed"
    expected = REQUESTS["response"].copy()
    del expected["reasoning_effort"]
    del expected["max_completion_tokens"]
    expected_wire = json.dumps(expected).encode("utf-8")
    with execution_scope(budget, None, "turn-fixed", lambda: stamp):
        assert client.complete_response(prompt_for("response")) == '{"response":"ok"}'
    transport.complete.assert_called_once_with(
        endpoint, MODEL, expected_wire, call_id="call-fixed", user_ref="user-fixed",
        provider_id="local-proxy", timeout=client.timeout,
    )
