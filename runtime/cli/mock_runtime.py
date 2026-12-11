"""Explicit local Mock Runtime assembly for the Phase 1A CLI prototype."""
import json
from datetime import datetime, timedelta, timezone

from runtime.core.model_dispatch import conversation_dispatch
from runtime.credentials.broker import MockCredentialBroker
from runtime.credentials.contracts import CredentialUseV1
from runtime.model_errors import LLMClientError

from runtime.conversation.orchestration import ChannelOrchestrationRuntime
from runtime.goals.execution import ProviderReply
from runtime.harness import Harness, HarnessGateway, LLMClient
from runtime.conversation.model_binding import ConversationModelBinding
from runtime.harness.planner import LLMPlanner
from runtime.harness.store import HarnessStore


class LocalMockClient(LLMClient):
    is_mock = True


class LocalMockProvider:
    is_mock = True
    provider_id = 'mock'
    account_ref = 'local-mock-account'
    binding_ref = 'local-fake/v1'

    def __init__(self, choice="CODEX"):
        self.choice = choice
        self.calls = []
        self.preflights = []
        self.endpoint = "fake-local"
        self.api_key = ""
        self.model = "budget-test"
        self._mock_binding = None

    def bind_mock(self, user):
        resource = f'{self.endpoint}/{self.model}'

        def only_admitted_dispatch(grant, local_user, account, model_resource):
            dispatch = conversation_dispatch.get()
            return bool(dispatch and dispatch.provider is self and dispatch.provider_id == self.provider_id
                        and (grant, local_user, account, model_resource) ==
                        (dispatch.call_id, user, self.account_ref, resource))

        broker = MockCredentialBroker(only_admitted_dispatch)
        metadata = broker.bind_mock(provider=self.provider_id, local_user_ref=user, account_ref=self.account_ref,
            client_binding_ref='phase1a-cli', provider_binding_ref=self.binding_ref,
            granted_scopes=('model.complete',), access_expires_at=broker.now() + timedelta(hours=2))
        self._mock_binding = broker, metadata, resource

    def _mock_lease(self, timeout):
        broker, meta, resource = self._mock_binding
        dispatch = conversation_dispatch.get()
        if not dispatch or (dispatch.user_ref, dispatch.provider_id) != (meta.local_user_ref, meta.provider):
            raise LLMClientError('Fake model requires committed conversation budget dispatch')
        dispatch.claim(self)
        use = CredentialUseV1(meta.credential_ref, meta.local_user_ref, meta.account_ref, meta.provider,
            meta.client_binding_ref, meta.provider_binding_ref, ('model.complete',), resource,
            dispatch.call_id, dispatch.call_id, datetime.now(timezone.utc) + timedelta(seconds=timeout))
        lease = broker.acquire(use)
        return broker, lease, use

    def preflight(self):
        self.preflights.append(True)

    def cost_bound(self, prompt, schema, *, max_output_tokens):
        return {"amount": "0.01", "currency": "USD", "basis": "local mock fixed bound"}

    def complete(self, prompt, schema, *, timeout, max_output_tokens):
        mock_lease = self._mock_lease(timeout) if self._mock_binding else None
        if mock_lease and not mock_lease[0].validate_lease(*mock_lease[1:]).valid:
            raise LLMClientError('Fake model lease unavailable')
        self.calls.append((dict(prompt), schema))
        data = self._scripted_data(prompt, schema)
        if mock_lease and not mock_lease[0].validate_lease(*mock_lease[1:]).valid:
            raise LLMClientError('Fake model lease changed')
        return ProviderReply(json.dumps(data, ensure_ascii=False), cost="0.01",
                             currency="USD", usage={"input_tokens": 10,
                             "output_tokens": 10, "total_tokens": 20})

    def _scripted_data(self, prompt, schema):
        if "candidate_capability" in schema.get("required", ()):
            request = str(prompt.get('current_user_message', ''))
            choice = self.choice
            if choice is None:
                # Synthetic scripts exercise the shared protocol. They do not infer real intent.
                if prompt.get('previous_tool_summaries'):
                    choice = 'finish'
                elif '修订要求：' in request or any(term in request for term in ('开发计划', '实现功能', '修改代码')):
                    choice = 'CODEX'
                elif any(term in request for term in ('信息不完整', '请先澄清')):
                    choice = 'CLARIFY'
                elif '未授权' in request:
                    choice = 'BLOCKED'
                elif '使用工具' in request:
                    choice = 'project.files' if '项目文件' in request else 'TOOL'
                else:
                    choice = 'DIRECT'
            data = {
                "user_intent": "LOCAL MOCK 决策：" + choice,
                "goal": {"CLARIFY": "请补充目标、范围和预期结果。",
                         "BLOCKED": "本地范围不允许该操作。"}.get(choice, request[:500] or "本地 Mock"),
                "candidate_capability": choice,
            }
        else:
            data = {"response": "已完成本地 Mock 回复；如需开发修改，请先核对并批准计划。"}
        return data


class SubscriptionMockProvider(LocalMockProvider):
    """In-process Fake for the prototype's Chat Completions boundary; never opens a socket."""
    subscription_mock = True
    provider_id = 'local-proxy'
    account_ref = 'synthetic-chatgpt-subscription'
    binding_ref = 'openai-chat-completions/v1'
    path = '/v1/chat/completions'

    def __init__(self, choice=None):
        super().__init__(choice)
        self.endpoint = 'http://127.0.0.1:1' + self.path
        self.model = 'stephen-fake-bound-model'

    def cost_bound(self, prompt, schema, *, max_output_tokens):
        raise LLMClientError('subscription is available only via count admission')

    def complete(self, prompt, schema, *, timeout, max_output_tokens):
        from runtime.scope.conversation_budget import valid_subscription_usage

        if self._mock_binding is None:
            raise LLMClientError('subscription needs a synthetic Broker binding')
        broker, lease, use = self._mock_lease(timeout)
        if not broker.validate_lease(lease, use).valid:
            raise LLMClientError('subscription Fake lease unavailable')
        body = json.dumps({'model': self.model,
            'messages': [{'role': 'system', 'content': 'Return JSON.'},
                         {'role': 'user', 'content': json.dumps(prompt, ensure_ascii=False)}],
            'response_format': {'type': 'json_schema', 'json_schema': {
                'name': 'harness_plan' if 'candidate_capability' in schema['required'] else 'harness_response',
                'strict': True, 'schema': schema}}}, ensure_ascii=False)
        reply = self._fake_upstream(self.path, body)
        if not broker.validate_lease(lease, use).valid:
            raise LLMClientError('subscription Fake lease changed')
        if not isinstance(reply, dict) or reply.get('model') != self.model or not valid_subscription_usage(reply.get('usage')):
            raise LLMClientError('subscription Fake identity or Usage is unverified')
        choices = reply.get('choices')
        if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                or choices[0].get('finish_reason') != 'stop'):
            raise LLMClientError('subscription Fake completion is unverified')
        return ProviderReply(choices[0]['message']['content'], usage=reply['usage'])

    def _fake_upstream(self, path, body):
        request = json.loads(body)
        if path != self.path or request['model'] != self.model or set(request) != {'model', 'messages', 'response_format'}:
            raise LLMClientError('unexpected subscription Fake request')
        prompt = json.loads(request['messages'][1]['content'])
        schema = request['response_format']['json_schema']['schema']
        data = self._scripted_data(prompt, schema)
        return {'model': self.model, 'choices': [{'finish_reason': 'stop',
            'message': {'content': json.dumps(data, ensure_ascii=False)}}],
            'usage': {'prompt_tokens': 12, 'completion_tokens': 6, 'total_tokens': 18,
                      'prompt_tokens_details': {'cached_tokens': 2},
                      'completion_tokens_details': {'reasoning_tokens': 1}}}


class LocalMockExecutor:
    """Guard executor for the CLI prototype; execution is disabled by the runtime."""
    is_mock = True
    def __init__(self):
        self.calls = []

    def run(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise RuntimeError("Phase 1A mock CLI never starts Codex")



def create_local_mock_runtime(database_path, user_ref, executor, *, provider=None, client=None, plans=None, batch_id=None, subscription=False):
    """Create the existing ChannelOrchestrationRuntime with an explicit Fake Provider."""
    if subscription and (not batch_id or any(value is not None for value in (provider, client, plans))):
        raise ValueError('subscription requires the built-in standalone Mock with a batch')
    provider = (SubscriptionMockProvider() if subscription else
                provider or LocalMockProvider(choice=None if batch_id else "CODEX"))
    if batch_id:
        expected = SubscriptionMockProvider if subscription else LocalMockProvider
        if type(provider) is not expected or client is not None:
            raise ValueError('standalone Mock budget runtime requires its built-in Fake Provider')
        provider.bind_mock(user_ref)
    client = client or LocalMockClient(provider, provider_id="local-proxy" if subscription else "mock", model_id=provider.model,
                       conversation_budget_required=True, max_output_tokens=300)

    return create_plan_only_runtime(database_path, user_ref, executor, client, batch_id, plans=plans)


def create_plan_only_runtime(database_path, user_ref, executor, client, batch_id, *, plans=None):
    client = ConversationModelBinding().bind(client)

    def agent_factory(db):
        planner = LLMPlanner(client, response_model=client, agent_decisions=True)
        listing = None
        if batch_id:
            from runtime.conversation.plan_preview import PlanPreview
            preview = PlanPreview(db, client, batch_id)
            listing = lambda context: preview.list_project_files(user_ref, context)
        harness = Harness(planner, store=HarnessStore(db), project_file_listing=listing,
                          model_only_user_ref=user_ref,
                          model_only_allowed=lambda *args: True,
                          agent_decisions=True)
        return HarnessGateway(harness)

    return ChannelOrchestrationRuntime(database_path, executor, agent_factory,
                                       plans or (lambda *args: None), canary_batch_id=batch_id,
                                       execution_enabled=False, mock_plan_preview=batch_id is not None)
