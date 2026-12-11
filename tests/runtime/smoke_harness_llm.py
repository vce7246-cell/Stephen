"""Opt-in live model smoke test using the existing public AI Research fixture.

Only public research fixture content is sent to the configured model endpoint.
"""

import json
import os
import tomllib
from pathlib import Path

from runtime.conversation.local_proxy_settings import PROXY_CONFIG
from runtime.harness import (HarnessGateway, HarnessStore, LLMClient, LLMPlanner,
                             OpenAICompatibleProvider)
from tests.runtime.test_harness_mvp import HarnessTests


class RecordingModel:
    def __init__(self, client):
        self.client = client
        self.choices = []

    def complete_plan(self, context):
        raw = self.client.complete_plan(context)
        data = json.loads(raw)
        if set(data) != {"user_intent", "goal", "candidate_capability"}:
            raise AssertionError("model returned fields outside the planning schema")
        self.choices.append(data["candidate_capability"])
        return raw


def main():
    if PROXY_CONFIG.is_file():
        local = tomllib.loads(PROXY_CONFIG.read_text(encoding="utf-8-sig"))
        key = local["api-keys"][0]["key"]
        endpoint = "http://127.0.0.1:8317/v1/chat/completions"
    else:
        key = os.environ.get("OPENAI_API_KEY")
        endpoint = "https://api.openai.com/v1/chat/completions"
    if not key:
        raise SystemExit("an approved local proxy or OPENAI_API_KEY is required")
    config = tomllib.loads((Path.home() / ".codex" / "config.toml").read_text())
    model_name = config["model"]
    fixture = HarnessTests("test_research_loop_context_trace_and_adapter")
    fixture.setUp()
    try:
        client = LLMClient(OpenAICompatibleProvider(
            endpoint, model_name, key),
            timeout=60, max_output_tokens=1000)
        model = RecordingModel(client)
        harness = fixture.harness(LLMPlanner(model), store=HarnessStore(fixture.db))
        gateway = HarnessGateway(harness)
        session = gateway.create_session("user")
        reply = gateway.interactive(session, "user", "今天AI领域有什么更新")
        trace = harness.trace(session, "user", reply.task_id)
        assert reply.state == "completed", (reply.state, model.choices,
                                              trace[-1].reason_code)
        assert model.choices == ["ai_research.search", "finish"], model.choices
        assert len(fixture.public.calls) == 2, fixture.public.calls
        assert "Library update" in reply.text
        assert any(item.event_type == "tool.completed" and item.tool_id == "ai_research.search"
                   for item in trace)
        print(f"PASS: model={model_name}, choices={model.choices}, "
              f"public_tool_calls={len(fixture.public.calls)}, final_state={reply.state}")
    finally:
        fixture.tearDown()


if __name__ == "__main__":
    main()
