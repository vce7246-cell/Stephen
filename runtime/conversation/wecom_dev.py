"""Opt-in loopback callback server for a single-user WeCom phone test."""

import argparse
import json
import logging
import os
import re
import tomllib
import urllib.request
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, make_server
from zoneinfo import ZoneInfo

from runtime.ai_research import AIResearchCapability, ResearchConnection
from runtime.ai_research.integration import ResearchGrantChecker
from runtime.ai_research.sources import PublicSourceHTTPTransport, SourceCatalog
from runtime.calendar.google_connect import client_binding_ref
from runtime.calendar.integration import CalendarCapability, CalendarConnection, CalendarGrantChecker
from runtime.calendar.write import CalendarWriteCapability, CalendarWriteConnection, CalendarWriteGrantChecker
from runtime.conversation import (WeComAPI,
                                  WeComAdapter, WeComCallbackApp, WeComCallbackService,
                                  WeComConfig, WeComDeliveryStore)
from runtime.conversation.business import BusinessGateway
from runtime.conversation.gateway import ConversationGateway
from runtime.conversation.store import ConversationStore
from runtime.conversation.wecom_api import _NoRedirect
from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.local_proxy_settings import PROXY_CONFIG, local_proxy_connection
from runtime.credentials.google_oauth import GoogleCodeExchange, GoogleIdentityVerifier, GoogleOAuthBroker
from runtime.credentials.google_oauth import CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE, OIDC_SCOPE
from runtime.credentials.contracts import CredentialUseV1
from runtime.credentials.github_public import (
    BrokerAuthorizedGitHubRead, GitHubPublicReadBroker, GITHUB_ACCOUNT, GITHUB_BINDING,
    GITHUB_CLIENT_BINDING, GITHUB_SCOPE,)
from runtime.credentials.gmail_transport import BrokerAuthorizedGmailRead
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import connect, require_schema
from runtime.database.repositories import Repository
from runtime.gmail.google_connect import client_binding_ref as gmail_client_binding_ref
from runtime.gmail.integration import GmailCapability, GmailConnection, GmailGrantChecker
from runtime.gmail.selection import resolve_selection
from runtime.gmail.body import GmailBodyAction
from runtime.gmail.attachment import GmailAttachmentAction
from runtime.harness import (Harness, HarnessGateway, HarnessStore, LLMClient,
                             LLMPlanner, OpenAICompatibleProvider)
from runtime.harness.provider_access import PlannerFallbackAccess, route_key
from runtime.conversation.model_binding import ConversationModelBinding
from runtime.harness.planner import ModelOnlyPlanner
from runtime.harness.response_access import PersonalResponseAccess, PersonalPlanningAccess, PersonalPrimaryAccess
from runtime.harness.service import PlanCandidate, TaskResult
from runtime.memory import MemoryContextBuilder, MemoryStore
from runtime.scope import ScopeStore
from runtime.release.instance import single_instance
from runtime.tasks.capability import TaskCapability, TaskConnection
from runtime.tasks.planner import TaskPlanner
from runtime.tool_adapters.google_gmail import GMAIL_BINDING, GMAIL_READ_SCOPE
from runtime.tool_adapters.calendar_brokered import CALENDAR_READ_SCOPE
from runtime.timing import configure_timing_log


PUBLIC_PAGES = {
    "/": Path(__file__).resolve().parents[1] / "release" / "public" / "index.html",
    "/privacy": Path(__file__).resolve().parents[1] / "release" / "public" / "privacy.html",
}


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        # Callback query strings contain signatures; do not write access logs.
        pass


def public_pages_app(callback_app):
    def app(environ, start_response):
        page = PUBLIC_PAGES.get(environ.get("PATH_INFO"))
        if page is None or environ.get("REQUEST_METHOD") != "GET":
            return callback_app(environ, start_response)
        body = page.read_bytes()
        start_response("200 OK", [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("X-Content-Type-Options", "nosniff"),
        ])
        return [body]
    return app


def model_client(model_name: str | None = None, *, settings=None, conversation_config=None,
                 credential_session=None, tokenizer=None) -> LLMClient:
    if conversation_config is not None:
        settings = {} if settings is None else settings
        endpoint = settings.get('STEPHEN_PRIMARY_ENDPOINT', '').strip()
        model = (model_name or '').strip()
        if not endpoint or not model:
            raise ValueError('explicit budgeted model endpoint and model required')
        from runtime.harness.assistant_instructions import get_process_snapshot
        return LLMClient(OpenAICompatibleProvider(endpoint, model, None,
            assistant_snapshot=get_process_snapshot(settings), conversation_config=conversation_config),
            timeout=60, max_output_tokens=1000, model_id=model,
            provider_id=conversation_config.transport.use.provider, conversation_budget_required=True)
    if credential_session is not None or tokenizer is not None:
        if settings is None:
            raise RuntimeError("explicit Canary model settings are required")
        return canary_model_client(settings, credential_session=credential_session, tokenizer=tokenizer)
    settings = load_model_settings() if settings is None else settings
    if any(key.startswith("CANARY_") for key in settings):
        return canary_model_client(settings, credential_session=credential_session, tokenizer=tokenizer)
    endpoint, key = local_proxy_connection(settings, PROXY_CONFIG)
    model = (model_name or "").strip()
    if not model:
        model = tomllib.loads((Path.home() / ".codex" / "config.toml").read_text(
            encoding="utf-8"))["model"]
    from runtime.harness.assistant_instructions import get_process_snapshot
    snapshot = get_process_snapshot(settings)
    return LLMClient(OpenAICompatibleProvider(endpoint, model, key, assistant_snapshot=snapshot),
                     timeout=60, max_output_tokens=1000,
                     model_id=model, provider_id="local-proxy", conversation_budget_required=True)


def canary_model_binding(config):
    from runtime.credentials.contracts import CredentialUseV1
    from runtime.credentials.model_transport import model_resource
    endpoint = config.endpoint + '/chat/completions' if config.provider_id == 'deepseek' else config.endpoint
    return endpoint, CredentialUseV1(
        config.credential_ref, config.local_user_ref,
        config.account_ref, config.provider_id, config.client_binding_ref,
        "openai-chat-completions/v1", ("model.complete",),
        model_resource(endpoint, config.model), "canary",
        config.model_grant_ref, config.expires_at,
    )


def canary_model_client(settings, *, credential_session=None, assistant_snapshot=None, tokenizer=None,
                        flash_pricing=None) -> LLMClient:
    """Build an explicitly bound CLIProxyAPI or DeepSeek client.

    No credential session means fail closed. This function never reads a raw API key and
    never supplies a loopback or alternate endpoint.
    """
    from runtime.conversation.model_settings import load_canary_settings
    from runtime.credentials.model_transport import BrokerAuthorizedModelTransport
    from runtime.harness.llm_client import ConversationProviderConfig
    if credential_session is None:
        raise RuntimeError("Canary Broker credential session is required")
    config = load_canary_settings(settings)
    if (not config.tokenizer_version or getattr(tokenizer, "version", None) != config.tokenizer_version
            or not callable(getattr(tokenizer, "count", None))):
        raise RuntimeError("matching verified Canary tokenizer is required")
    deepseek = config.provider_id == "deepseek"
    if flash_pricing is not None and not deepseek:
        raise ValueError("Flash pricing requires the exact DeepSeek route")
    endpoint, use = canary_model_binding(config)
    now = datetime.now(timezone.utc)
    transport = BrokerAuthorizedModelTransport(credential_session, use, binding_revision=config.binding_revision)
    provider_config = ConversationProviderConfig(
        transport=transport, currency=config.currency,
        input_price_per_token=config.input_price_per_token,
        output_price_per_token=config.output_price_per_token,
        price_source=config.price_source,
        pricing_authorization_ref=config.pricing_authorization_ref,
        starts_at=config.starts_at if flash_pricing is not None else max(config.starts_at, now - timedelta(seconds=1)),
        expires_at=config.expires_at, max_input_tokens=config.max_input_tokens, flash_pricing=flash_pricing,
    )
    from runtime.harness.assistant_instructions import get_process_snapshot
    snapshot = assistant_snapshot if assistant_snapshot is not None else get_process_snapshot(settings)
    provider = OpenAICompatibleProvider(
        endpoint, config.model, None, json_object_planning=deepseek,
        json_object_response=deepseek, assistant_snapshot=snapshot,
        conversation_config=provider_config, tokenizer=tokenizer,
    )
    return LLMClient(
        provider, timeout=60, max_input_tokens=config.max_input_tokens,
        max_output_tokens=config.max_output_tokens, model_id=config.model,
        provider_id=config.provider_id, conversation_budget_required=True,
    )


def planner_fallback_client(primary: LLMClient, *, settings=None) -> LLMClient | None:
    """Configured independent HTTPS client; each usage role needs separate user consent."""
    settings = settings if settings is not None else os.environ
    keys = ("STEPHEN_FALLBACK_PROVIDER_ID", "STEPHEN_FALLBACK_MODEL",
            "STEPHEN_FALLBACK_ENDPOINT", "STEPHEN_FALLBACK_API_KEY",
            "STEPHEN_FALLBACK_APPROVAL")
    values = [settings.get(key, "").strip() for key in keys]
    if not any(values):
        return None
    if getattr(primary.provider, 'conversation_config', None) is not None:
        raise ValueError('budgeted conversation cannot fall back to a raw-key model')
    provider_id, model, endpoint, api_key, approval = values
    if (not all(values) or approval != "personal-context" or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", provider_id) or
            provider_id == primary.provider_id or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", model)):
        raise ValueError("complete approved independent planner fallback required")
    source = urlsplit(primary.provider.endpoint)
    target = urlsplit(endpoint)
    if (target.scheme != "https" or
            (target.scheme, target.hostname, target.port) ==
            (source.scheme, source.hostname, source.port)):
        raise ValueError("planner fallback requires a distinct HTTPS origin")
    deepseek = provider_id.lower() == "deepseek"
    if deepseek and (target.hostname != "api.deepseek.com" or
                     target.path not in {"/chat/completions", "/v1/chat/completions"} or
                     target.query or target.fragment):
        raise ValueError("DeepSeek planner requires its official Chat Completions endpoint")
    return LLMClient(OpenAICompatibleProvider(
        endpoint, model, api_key, json_object_planning=deepseek,
        json_object_response=deepseek, json_object_project=deepseek,
        assistant_snapshot=primary.provider.assistant_snapshot),
                     timeout=60, max_output_tokens=1000,
                     model_id=model, provider_id=provider_id, conversation_budget_required=True)


def _personal_fallback_context(context, request) -> bool:
    from runtime.memory.service import _SENSITIVE
    # Private/sensitive turns, tool observations and retrieved memory stay local.
    return (not _SENSITIVE.search(context.current_user_message)
            and not any(turn.private or _SENSITIVE.search(turn.text)
                        for turn in context.session_context)
            and not context.tool_results and not request.get("retrieved_memory"))


def _personal_fallback_allowed(db, user_ref, alternate, context, request) -> bool:
    return (_personal_fallback_context(context, request)
            and ScopeStore(db).current(user_ref) is None
            and PlannerFallbackAccess(db).active(user_ref, route_key(alternate)))


def _research_transport(db, user_ref: str, grant_id: str):
    catalog = SourceCatalog.for_grant(Repository(db), grant_id)
    anonymous = PublicSourceHTTPTransport(catalog)
    refs = db.execute(
        """SELECT credential_ref FROM credential_metadata
           WHERE provider='github' AND local_user_ref=? AND account_ref=?
             AND client_binding_ref=? AND provider_binding_ref=? AND status='active'""",
        (user_ref, GITHUB_ACCOUNT, GITHUB_CLIENT_BINDING, GITHUB_BINDING)).fetchall()
    if len(refs) != 1:
        return anonymous
    repository = CredentialMetadataRepository(db)
    metadata = repository.read(refs[0]["credential_ref"])
    if (metadata is None or metadata.granted_scopes != (GITHUB_SCOPE,)
            or metadata.access_expires_at is None
            or metadata.access_expires_at <= datetime.now(timezone.utc)):
        return anonymous
    store = WindowsDPAPISecretStore()
    try:
        if not store.has(metadata.credential_ref, metadata.binding_revision):
            return anonymous
    except (OSError, ValueError):
        return anonymous
    checker = ResearchGrantChecker(
        Repository(db), ResearchConnection(user_ref, grant_id, "Asia/Shanghai"), catalog)

    def grant_active(ref, user, account, resource):
        return ((ref, user, account, resource) ==
                (grant_id, user_ref, GITHUB_ACCOUNT, "github-transformers")
                and checker.active())

    broker = GitHubPublicReadBroker(repository, store, grant_active)
    auth = BrokerAuthorizedGitHubRead(broker, store, metadata, grant_id)
    return PublicSourceHTTPTransport(catalog, github_auth=auth)


_CALENDAR_DAY_QUERY = re.compile(
    r"查询\s*[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|年[0-9]{1,2}月[0-9]{1,2}日)\s*的日程[?？]?")


def _calendar_day_query(db, calendar, user_ref, command):
    if not _CALENDAR_DAY_QUERY.fullmatch(command):
        return None
    task_id = str(uuid4())
    if ScopeStore(db).current(user_ref) is not None:
        return TaskResult(task_id, "blocked", "请返回个人模式后查询日程。")
    if calendar is None or calendar.connection.user_ref != user_ref:
        return TaskResult(task_id, "blocked", "此入口未获日历读取授权。")
    reply = calendar.ask(command, call_id=task_id)
    state = {"events": "completed", "empty": "completed", "needs_input": "waiting_input"}
    return TaskResult(task_id, state.get(reply.status, "blocked"), reply.text)


def _calendar_capability(db, user_ref: str, grant_id: str, client_id: str,
                         refresh: bool = False, require_current_access: bool = False):
    binding = client_binding_ref(client_id)
    repository = CredentialMetadataRepository(db)
    refs = db.execute(
        """SELECT credential_ref FROM credential_metadata
           WHERE provider='google' AND local_user_ref=? AND client_binding_ref=?
             AND provider_binding_ref='google-calendar-events-list/v3' AND status='active'""",
        (user_ref, binding)).fetchall()
    now = datetime.now(timezone.utc)
    credentials = [repository.read(row["credential_ref"]) for row in refs]
    credentials = [item for item in credentials if item.access_expires_at]
    if not credentials or len({item.account_ref for item in credentials}) != 1:
        raise ValueError("one active Google Calendar credential required")
    metadata = max(credentials, key=lambda item: item.created_at)
    store = WindowsDPAPISecretStore()
    if not store.has(metadata.credential_ref, metadata.binding_revision):
        raise ValueError("Google Calendar credential unavailable for this Windows user")
    connection = CalendarConnection(
        user_ref, metadata.account_ref, "primary", "primary", grant_id,
        binding, "Asia/Shanghai", metadata.credential_ref)
    checker = CalendarGrantChecker(Repository(db), connection)
    if not checker.active_for(grant_id, user_ref, metadata.account_ref, "primary"):
        raise ValueError("active Calendar Grant for bound account required")
    broker = GoogleOAuthBroker(repository, store, checker.active_for,
                               GoogleCodeExchange(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET"), client_id),
                               GoogleIdentityVerifier(), binding)
    if not broker._secret_present(metadata.credential_ref):
        raise ValueError("Google Calendar refresh authorization unavailable")
    if refresh:
        broker.acquire(CredentialUseV1(metadata.credential_ref, user_ref,
                       metadata.account_ref, "google", binding,
                       metadata.provider_binding_ref, (CALENDAR_READ_SCOPE,), "primary",
                       "startup-refresh", grant_id, now + timedelta(minutes=10)))
    elif require_current_access and metadata.access_expires_at <= now:
        raise ValueError("Google Calendar access expired; startup refresh required")
    return CalendarCapability(broker, store, connection, checker)


def _calendar_write_capabilities(db, user_ref: str, grant_id: str, client_id: str,
                                 read_capability=None, task_capability=None, refresh=False,
                                 require_current_access=False, disable_default_reminders=False):
    binding = client_binding_ref(client_id)
    repository = CredentialMetadataRepository(db)
    refs = db.execute(
        """SELECT credential_ref FROM credential_metadata
           WHERE provider='google' AND local_user_ref=? AND client_binding_ref=?
             AND provider_binding_ref=? AND status='active'""",
        (user_ref, binding, CALENDAR_WRITE_BINDING)).fetchall()
    now = datetime.now(timezone.utc)
    credentials = [repository.read(row["credential_ref"]) for row in refs]
    credentials = [item for item in credentials if item.access_expires_at
                   and set(item.granted_scopes) == {CALENDAR_WRITE_SCOPE, OIDC_SCOPE}]
    if not credentials or len({item.account_ref for item in credentials}) != 1:
        raise ValueError("one active Google Calendar write credential required")
    metadata = max(credentials, key=lambda item: item.created_at)
    store = WindowsDPAPISecretStore()
    if not store.has(metadata.credential_ref, metadata.binding_revision):
        raise ValueError("Google Calendar write credential unavailable for this Windows user")
    connection = CalendarWriteConnection(
        user_ref, metadata.account_ref, "primary", "primary", grant_id,
        binding, "Asia/Shanghai", metadata.credential_ref)
    checker = CalendarWriteGrantChecker(Repository(db), connection,
                                        lambda: datetime.now(timezone.utc))
    if not checker.active_for(grant_id, user_ref, metadata.account_ref, "primary"):
        raise ValueError("active Calendar write Grant for bound account required")
    broker = GoogleOAuthBroker(repository, store, checker.active_for,
                               GoogleCodeExchange(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET"), client_id),
                               GoogleIdentityVerifier(), binding)
    if not broker._secret_present(metadata.credential_ref):
        raise ValueError("Google Calendar write refresh authorization unavailable")
    if refresh:
        broker.acquire(CredentialUseV1(metadata.credential_ref, user_ref,
                       metadata.account_ref, "google", binding,
                       metadata.provider_binding_ref, (CALENDAR_WRITE_SCOPE,), "primary",
                       "startup-refresh", grant_id, now + timedelta(minutes=10)))
    elif require_current_access and metadata.access_expires_at <= now:
        raise ValueError("Google Calendar write access expired; startup refresh required")
    return tuple(CalendarWriteCapability(
        broker, store, Repository(db), connection, tool_id=tool_id,
        read_capability=read_capability, task_capability=task_capability,
        disable_default_reminders=disable_default_reminders)
        for tool_id in ("calendar.create", "calendar.update"))


def _calendar_read_write_capabilities(db, user_ref, read_grant, write_grant, client_id):
    calendar = _calendar_capability(db, user_ref, read_grant, client_id)
    writes = _calendar_write_capabilities(db, user_ref, write_grant, client_id,
                                         read_capability=calendar, disable_default_reminders=True)
    if writes[0].connection.account_ref != calendar.connection.account_ref:
        raise ValueError("Calendar read and write Grants must bind the same Google account")
    return calendar, writes


def _calendar_read_write_gateway(db, adapter, user_ref, calendar, writes):
    class CalendarPlanner:
        def propose(self, context):
            for action in writes:
                if action.matches(context.current_user_message):
                    return PlanCandidate("tool", action.skill, action.tool_id)
            return PlanCandidate("needs_input", response="此入口仅支持日程查询和日程审批操作。")

    class CalendarGateway(HarnessGateway):
        def interactive(self, session_id, user_ref, text):
            if ScopeStore(db).current(user_ref) is not None:
                return TaskResult(str(uuid4()), "blocked", "请返回个人模式后操作日程。")
            text = text.strip()
            result = _calendar_day_query(db, calendar, user_ref, text)
            if result is not None:
                return result
            if re.fullmatch(r"(?:确认|同意|执行|取消|不执行)\s+[0-9a-fA-F-]{36}", text):
                return TaskResult(str(uuid4()), "waiting_input", "请直接回复「确认」或「取消」。")
            result = super().interactive(session_id, user_ref, text)
            reply = result.text
            if reply.startswith("请确认：准备") and "\n编号：" in reply:
                summary = reply.split("\n编号：", 1)[0].removeprefix("请确认：准备")
                summary = summary.removeprefix("创建日程：").removeprefix("修改日程：")
                reply = summary.removesuffix("（Asia/Shanghai）") + "（北京时间）。\n回复「确认」或「取消」。"
            elif reply.startswith("有多项待确认操作，"):
                reply = "有多项操作待确认，本次未处理。请等它们过期后，每次只提交一项。"
            elif reply.startswith(("日程已创建：", "已取消：准备", "已执行：准备修改日程：")):
                reply = (reply.replace("已取消：准备", "已取消", 1) if reply.startswith("已取消：准备")
                         else reply.removesuffix("\n未请求企业微信主动提醒。"))
                if reply.endswith("（Asia/Shanghai）"):
                    reply = reply.removesuffix("（Asia/Shanghai）") + "（北京时间）"
            return replace(result, text=reply) if reply != result.text else result

    agent = CalendarGateway(Harness(CalendarPlanner(), approval_actions=writes, store=HarnessStore(db)))
    gateway = BusinessGateway(ConversationGateway(agent, ConversationStore(db), (adapter,)),
                              user_ref=user_ref, humanize=False)
    gateway.owns_connection = True
    return gateway


def _gmail_proxy_model_factory(database_path, config_path, secret_store):
    from runtime.cli.proxy_runtime import create_standalone_proxy_client
    from runtime.credentials.local_proxy import PROXY_ENDPOINT

    settings = json.loads(config_path.read_text(encoding="utf-8"))
    if (not isinstance(settings, dict) or settings.get("endpoint") != PROXY_ENDPOINT
            or settings.get("model") != "gpt-6-luna"
            or settings.get("account_ref") != "cliproxyapi-8317-shared-pool"):
        raise ValueError("Gmail selection requires the explicit 8317 shared-pool binding for gpt-6-luna")
    path = database_path.resolve(strict=True)
    if not path.is_file() or not secret_store.is_dir():
        raise ValueError("Gmail selection requires an existing database and Broker store")
    store = secret_store.resolve(strict=True)
    return lambda db, user_ref: create_standalone_proxy_client(settings, user_ref, db, path, store)


def _gmail_read_only_gateway(db, adapter, user_ref, gmail, *, selection_model=None, selection_batch_id=None):
    selection_log = logging.getLogger("runtime.conversation.wecom_dev.gmail_selection")
    chosen = None

    body = GmailBodyAction(gmail, conversational=True,
                          selected_mail=(lambda: chosen) if selection_model is not None else None)
    help_text = "可以查询最近未读邮件，也可以用收件时间、发件人或主题里的几个字找一封邮件。"

    class GmailPlanner:
        def propose(self, context):
            if chosen is not None or (selection_model is None and body.matches(context.current_user_message)):
                return PlanCandidate("tool", body.skill, body.tool_id)
            return PlanCandidate("needs_input", response=help_text)

    class GmailGateway(HarnessGateway):
        latest_list = None
        preview = None

        @staticmethod
        def was_sent(origin, turn):
            return (origin is not None and turn is not None
                    and (origin.session_id, origin.sender_ref) == (turn.session_id, turn.sender_ref)
                    and db.execute("SELECT 1 FROM wecom_deliveries WHERE message_id=? AND sender_ref=? "
                                   "AND status='sent'", (origin.message_id, origin.sender_ref)).fetchone())

        def model_choice(self, session_id, user_ref, text, messages):
            from runtime.conversation.gateway import current_turn, decision_session
            from runtime.goals.execution import execution_scope
            from runtime.scope.conversation_budget import ConversationBudget

            turn = current_turn.get()
            connection = gmail.connection
            if (len(text) > 700 or not turn or (turn.user_ref, turn.session_id) != (user_ref, session_id)
                    or not body.grants.active_for(connection.grant_ref, user_ref,
                                                  connection.account_ref, connection.mailbox_ref)):
                return None, "selection_precondition_failed"
            scope_session = decision_session(session_id, user_ref, None)
            store = HarnessStore(db)
            if store.session(scope_session) is None:
                store.create_session(scope_session, user_ref)
            control = ConversationBudget(db, turn=turn, session_id=scope_session, project_id=None,
                                         model=selection_model, batch_id=selection_batch_id)
            candidates = {str(i): message for i, message in enumerate(messages, 1)}
            summaries = [{"key": key, "received_at": datetime.fromisoformat(item["received_at"])
                          .replace(tzinfo=None).isoformat(timespec="minutes"), "subject": item["subject"],
                          "sender": item["sender_display"] if "@" not in item["sender_display"] else ""}
                         for key, item in candidates.items()]
            local_now = gmail.clock().astimezone(ZoneInfo(connection.timezone)).isoformat(timespec="minutes")
            with execution_scope(control, None, None, lambda: datetime.now(timezone.utc)):
                value = selection_model.complete_gmail_selection(
                    {"request": text, "local_now": local_now, "displayed_candidates": summaries})
            key, reason = resolve_selection(value, summaries)
            return candidates.get(key), reason

        def interactive(self, session_id, user_ref, text):
            nonlocal chosen
            if ScopeStore(db).current(user_ref) is not None:
                return TaskResult(str(uuid4()), "blocked", "请返回个人模式后查阅邮件。")
            from runtime.conversation.gateway import current_turn
            from runtime.model_errors import LLMClientError

            text = text.strip()
            turn = current_turn.get()
            recent = self.latest_list
            has_list = (recent and self.was_sent(recent[0], turn) and recent[2]
                        and gmail.clock() < recent[1] + timedelta(minutes=10))
            if (text == "查询最近未读邮件" or
                    (not has_list and not body.matches(text) and "邮件" in text
                     and ("未读" in text or "没读" in text)
                     and not any(word in text for word in ("正文", "全文", "下载", "附件", "发送", "标记", "标为", "删除")))):
                reply = gmail.ask("查询未读邮件")
                if selection_model is not None:
                    self.preview = self.latest_list = None
                    if reply.status == "messages" and reply.answer.complete:
                        messages = reply.answer.messages
                        shown = sum(line[:1].isdigit() for line in gmail._mail_lines(messages, 1700))
                        self.latest_list = (turn, gmail.clock(), messages[:shown])
                state = "completed" if reply.status in {"messages", "empty", "incomplete"} else "blocked"
                return TaskResult(str(uuid4()), state,
                                  re.sub(r"(?m)^\d+\. ", "", reply.text), transient=True)
            if text in {"确认", "取消"}:
                preview = self.preview
                if preview and turn and preview[0].session_id == turn.session_id:
                    self.preview = None
                pending = self.harness.approval_store.pending(user_ref, session_id)
                if len(pending) > 1:
                    return TaskResult(str(uuid4()), "waiting_input", "有多项操作待确认，本次未读取正文。")
                if pending and (pending[0]["action_name"] != body.tool_id or not
                                pending[0]["summary"].startswith(body.selection_summary_prefix)):
                    return TaskResult(str(uuid4()), "blocked", "没有此入口可确认的邮件。")
                if selection_model is not None:
                    if (not pending or not preview or pending[0]["task_id"] != preview[1]
                            or not self.was_sent(preview[0], turn)):
                        return TaskResult(str(uuid4()), "waiting_input", "没有待确认的邮件，未读取正文。")
                    chosen = preview[2]
                decision = "approved" if text == "确认" else "rejected"
                try:
                    result = self.harness.decide_approval(
                        session_id, user_ref, decision, pending[0]["approval_id"] if pending else None)
                finally:
                    chosen = None
                if result.text.startswith("已取消："):
                    return replace(result, text="已取消，没有读取正文。")
                return result
            if selection_model is None and not body.matches(text):
                return TaskResult(str(uuid4()), "waiting_input", help_text)
            if self.preview and turn and self.preview[0].session_id == turn.session_id:
                self.preview = None
            for pending in self.harness.approval_store.pending(user_ref, session_id):
                if (pending["action_name"] == body.tool_id
                        and pending["summary"].startswith(body.selection_summary_prefix)):
                    self.harness.approval_store.decide(pending["approval_id"], "rejected")
            if selection_model is not None:
                if not has_list:
                    return TaskResult(str(uuid4()), "waiting_input", "请先查询最近未读邮件，再告诉我想看哪一封。")
                try:
                    chosen, reason = self.model_choice(session_id, user_ref, text, recent[2])
                except LLMClientError:
                    selection_log.warning("gmail_selection reason=model_unavailable")
                    return TaskResult(str(uuid4()), "blocked", "暂时无法使用模型定位邮件，未读取正文。")
                if chosen is None:
                    selection_log.warning("gmail_selection reason=%s", reason)
                    if reason == "ambiguous":
                        return TaskResult(str(uuid4()), "waiting_input", "有多封邮件符合，请再告诉我收件时间、发件人或主题片段。")
                    return TaskResult(str(uuid4()), "waiting_input", "还不能确定是哪一封，请补充刚才列表里的线索。")
            selected = chosen
            try:
                result = super().interactive(session_id, user_ref,
                                             "预览已选邮件" if selected is not None else text)
            finally:
                chosen = None
            if result.text.startswith("请确认：" + body.selection_summary_prefix):
                if selected is not None:
                    self.preview = (turn, result.task_id, selected)
                summary = result.text.split("\n编号：", 1)[0].removeprefix("请确认：")
                return replace(result, text=summary + "\n回复「确认」读取，或回复「取消」。")
            return result

    agent = GmailGateway(Harness(GmailPlanner(), approval_actions=(body,), store=HarnessStore(db)))
    gateway = BusinessGateway(ConversationGateway(agent, ConversationStore(db), (adapter,)),
                              user_ref=user_ref, humanize=False)
    gateway.owns_connection = True
    return gateway


def _gmail_capability(db, user_ref: str, grant_id: str, client_id: str,
                      refresh: bool = False, require_current_access: bool = False):
    binding = gmail_client_binding_ref(client_id)
    repository = CredentialMetadataRepository(db)
    refs = db.execute(
        """SELECT credential_ref FROM credential_metadata
           WHERE provider='google' AND local_user_ref=? AND client_binding_ref=?
             AND provider_binding_ref=? AND status='active'""",
        (user_ref, binding, GMAIL_BINDING)).fetchall()
    now = datetime.now(timezone.utc)
    credentials = [repository.read(row["credential_ref"]) for row in refs]
    credentials = [item for item in credentials
                   if item.access_expires_at
                   and set(item.granted_scopes) == {GMAIL_READ_SCOPE, "openid"}]
    if not credentials or len({item.account_ref for item in credentials}) != 1:
        raise ValueError("one active Gmail credential for one account required")
    metadata = max(credentials, key=lambda item: item.created_at)
    store = WindowsDPAPISecretStore()
    if not store.has(metadata.credential_ref, metadata.binding_revision):
        raise ValueError("Gmail credential unavailable for this Windows user")
    connection = GmailConnection(user_ref, metadata.account_ref, "inbox", grant_id,
                                 binding, "Asia/Shanghai", metadata.credential_ref)

    def active_for(ref, user, account, mailbox):
        row = Repository(db).one("automation_grants", "grant_id", ref)
        if (row is None or row["workflow_id"] != "interactive-gmail-read" or row["user_ref"] != user_ref
                or row["status"] != "active" or not row["confirmed_at"]
                or not datetime.fromisoformat(row["valid_from_at"]) <=
                   datetime.now(timezone.utc) < datetime.fromisoformat(row["expires_at"])):
            return False
        return (ref, user, account, mailbox) == (
            grant_id, user_ref, metadata.account_ref, "inbox") and json.loads(
                row["scope_json"]) == {"version": 1, "capabilities": ["gmail-read"],
                                       "accounts": [metadata.account_ref],
                                       "mailboxes": ["inbox"]}

    checker = GmailGrantChecker(connection, active_for)
    if not active_for(grant_id, user_ref, metadata.account_ref, "inbox"):
        raise ValueError("active Gmail Grant for bound account required")
    broker = GoogleOAuthBroker(repository, store, active_for,
                               GoogleCodeExchange(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET"), client_id),
                               GoogleIdentityVerifier(), binding)
    if not broker._secret_present(metadata.credential_ref):
        raise ValueError("Gmail refresh authorization unavailable")
    if refresh:
        broker.acquire(CredentialUseV1(metadata.credential_ref, user_ref,
                       metadata.account_ref, "google", binding, GMAIL_BINDING,
                       (GMAIL_READ_SCOPE,), "inbox", "startup-refresh", grant_id,
                       now + timedelta(minutes=10)))
    elif require_current_access and metadata.access_expires_at <= now:
        raise ValueError("Gmail access expired; startup refresh required")
    transport = BrokerAuthorizedGmailRead(
        broker, store, {(metadata.account_ref, "inbox"): True})
    return GmailCapability(broker, transport, connection, checker)


def local_wecom_startup_config() -> WeComConfig:
    """Opt-in reuse of the current Windows user's encrypted startup config."""
    from runtime.release.runner_startup import load
    values = load()
    return WeComConfig(values["WECOM_CORP_ID"], int(values["WECOM_AGENT_ID"]),
                       values["WECOM_CALLBACK_TOKEN"], values["WECOM_ENCODING_AES_KEY"],
                       values["WECOM_CORP_SECRET"],
                       json.loads(values["WECOM_SENDER_USERS_JSON"]))


def create_app(database_path: Path, grant_id: str | None,
               calendar_grant_id: str | None = None,
               gmail_grant_id: str | None = None,
               task_grant_id: str | None = None,
               calendar_write_grant_id: str | None = None,
               *, control_only: bool = False, model_only: bool = False, models_path: Path | None = None,
               calendar_read_only: bool = False, calendar_read_write: bool = False,
               gmail_read_only: bool = False, gmail_selection_model_factory=None, gmail_selection_batch_id=None,
               wecom_config: WeComConfig | None = None, admission=None):
    if gmail_selection_model_factory is not None and (not gmail_read_only
            or not callable(gmail_selection_model_factory)):
        raise ValueError("Gmail selection requires an explicit model factory in Gmail read-only mode")
    if gmail_selection_batch_id is not None and (not gmail_selection_batch_id.strip()
                                                or gmail_selection_model_factory is None):
        raise ValueError("Gmail selection batch requires an explicit model factory")
    grants = (grant_id, calendar_grant_id, gmail_grant_id,
              task_grant_id, calendar_write_grant_id)
    if gmail_read_only and (not gmail_grant_id or control_only or model_only or models_path
                           or calendar_read_only or calendar_read_write or admission is not None
                           or any((grant_id, calendar_grant_id, task_grant_id, calendar_write_grant_id))):
        raise ValueError("Gmail read-only listener requires only a Gmail read Grant and no model settings")
    if calendar_read_write and (not calendar_grant_id or not calendar_write_grant_id or control_only
                                or calendar_read_only or model_only or models_path or admission is not None
                                or any((grant_id, gmail_grant_id, task_grant_id))):
        raise ValueError("Calendar read/write listener requires only Calendar read and write Grants")
    if calendar_read_only and (not calendar_grant_id or control_only or model_only or models_path
                               or any((grant_id, gmail_grant_id, task_grant_id, calendar_write_grant_id))):
        raise ValueError("Calendar read-only listener requires only a Calendar read Grant and no model settings")
    if admission is not None and (not control_only or model_only or any(grants) or models_path):
        raise ValueError("Task acceptance requires control-only without model settings or Grants")
    if control_only and (model_only or any(grants)):
        raise ValueError("control-only listener cannot accept Capability Grants or model access")
    if model_only and any(grants):
        raise ValueError("model-only listener cannot accept tool Capability Grants")
    if not control_only and not model_only and not any(grants):
        raise ValueError("a Capability Grant is required")
    config = wecom_config if wecom_config is not None else WeComConfig.from_environment()
    users = set(config.sender_users.values())
    if len(users) != 1:
        raise ValueError("development listener requires one local user binding")
    user_ref = users.pop()
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if control_only or calendar_read_only or calendar_read_write or gmail_read_only:
        with closing(connect(database_path)) as db:
            require_schema(db)
            if calendar_read_write:
                _calendar_read_write_capabilities(db, user_ref, calendar_grant_id, calendar_write_grant_id, client_id)
            elif calendar_read_only:
                _calendar_capability(db, user_ref, calendar_grant_id, client_id)
            elif gmail_read_only:
                _gmail_capability(db, user_ref, gmail_grant_id, client_id)
        control_settings = load_model_settings(models_path) if models_path else None
        response_client = (model_client(control_settings.get("RESPONSE_MODEL"),
                                        settings=control_settings) if control_settings else None)
        outbound_open = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()).open
        adapter = WeComAdapter(config, WeComAPI(config, open_request=outbound_open,
            before_send=admission.send_allowed if admission is not None else None))

        def gateway_factory():
            db = connect(database_path)  # Worker owns this connection for its lifetime.
            if calendar_read_write:
                try:
                    calendar, writes = _calendar_read_write_capabilities(
                        db, user_ref, calendar_grant_id, calendar_write_grant_id, client_id)
                    return _calendar_read_write_gateway(db, adapter, user_ref, calendar, writes)
                except Exception:
                    db.close()
                    raise
            if gmail_read_only:
                try:
                    gmail = _gmail_capability(db, user_ref, gmail_grant_id, client_id)
                    selector = None
                    if gmail_selection_model_factory is not None:
                        selector = gmail_selection_model_factory(db, user_ref)
                        if not isinstance(selector, LLMClient):
                            raise ValueError("Gmail selection requires the shared LLMClient")
                    return _gmail_read_only_gateway(db, adapter, user_ref, gmail, selection_model=selector,
                                                   selection_batch_id=gmail_selection_batch_id)
                except Exception:
                    db.close()
                    raise
            from runtime.conversation.business import business_gateway
            calendar = (_calendar_capability(db, user_ref, calendar_grant_id, client_id)
                        if calendar_read_only else None)
            return business_gateway(db, (adapter,), user_ref=user_ref, response_model=response_client,
                                    enabled=frozenset({"calendar"}) if calendar_read_only else None,
                                    calendar_query=partial(_calendar_day_query, db, calendar))

        service = WeComCallbackService(adapter, WeComDeliveryStore(database_path), gateway_factory,
                                       admission=admission)
        return public_pages_app(WeComCallbackApp(service)), service
    settings = load_model_settings(models_path)
    planner_name = settings.get("PLANNER_MODEL", "").strip()
    planner_client = model_client(planner_name, settings=settings)
    response_client = model_client(settings.get("RESPONSE_MODEL"), settings=settings)
    fallback_client = None if model_only else planner_fallback_client(planner_client, settings=settings)
    with closing(connect(database_path)) as db:
        require_schema(db)
        if model_only and not PersonalPrimaryAccess(db).active(user_ref, route_key(response_client)):
            raise ValueError("active personal primary response authorization required")
        if grant_id:
            research = AIResearchCapability(
                Repository(db), ResearchConnection(user_ref, grant_id, "Asia/Shanghai"))
            if not research.grants.active():
                raise ValueError("active AI Research Grant for bound user required")
        if calendar_grant_id:
            _calendar_capability(db, user_ref, calendar_grant_id, client_id)
        if calendar_write_grant_id:
            _calendar_write_capabilities(db, user_ref, calendar_write_grant_id, client_id)
        if gmail_grant_id:
            _gmail_capability(db, user_ref, gmail_grant_id, client_id)
        if task_grant_id:
            grant = Repository(db).one("automation_grants", "grant_id", task_grant_id)
            if not grant or not TaskCapability(
                    Repository(db), TaskConnection(user_ref, task_grant_id,
                                                   grant["timezone"])).grant_active():
                raise ValueError("active minimum-scope Task Grant for bound user required")
    # The local Codex proxy has a shared egress IP that WeCom rejects (60020).
    # Use this Windows machine's direct outbound path for WeCom only.
    outbound_open = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()).open
    adapter = WeComAdapter(config, WeComAPI(config, open_request=outbound_open))

    def gateway_factory():
        db = connect(database_path)  # Worker owns this connection for its lifetime.
        memory_store = MemoryStore(db)
        research = (AIResearchCapability(
            Repository(db), ResearchConnection(user_ref, grant_id, "Asia/Shanghai"),
            transport=_research_transport(db, user_ref, grant_id),
            synthesizer=response_client,
            preference_topics=lambda: (
                record.value if (record := memory_store.by_key(
                    user_ref, "Preference", "ai_briefing.topics")) else None))
            if grant_id else None)
        calendar = (_calendar_capability(db, user_ref, calendar_grant_id, client_id)
                    if calendar_grant_id else None)
        gmail = (_gmail_capability(db, user_ref, gmail_grant_id, client_id)
                 if gmail_grant_id else None)
        task_capability = None
        if task_grant_id:
            task_grant = Repository(db).one("automation_grants", "grant_id", task_grant_id)
            task_capability = TaskCapability(
                Repository(db), TaskConnection(user_ref, task_grant_id,
                                               task_grant["timezone"]))
        calendar_writes = (_calendar_write_capabilities(
            db, user_ref, calendar_write_grant_id, client_id, calendar, task_capability)
            if calendar_write_grant_id else ())
        from runtime.memory.service import _SENSITIVE
        def response_route(context):
            if fallback_client is None or ScopeStore(db).current(user_ref) is not None:
                return "denied" if context.current_user_message.startswith("用独立模型回答：") else "primary"
            text = context.current_user_message
            explicit = text.startswith("用独立模型回答：")
            question = text.removeprefix("用独立模型回答：").strip()
            access = PersonalResponseAccess(db)
            allowed = (access.active(user_ref, route_key(fallback_client))
                       and question and not _SENSITIVE.search(question))
            if explicit:
                return "user_request" if allowed else "denied"
            return ("user_default" if allowed and
                    access.default(user_ref, route_key(fallback_client)) == "independent"
                    else "primary")
        def response_fallback_allowed(context):
            return (fallback_client is not None
                    and ScopeStore(db).current(user_ref) is None
                    and not _SENSITIVE.search(context.current_user_message)
                    and PersonalResponseAccess(db).active(
                        user_ref, route_key(fallback_client)))
        def planning_route(context, request):
            explicit = context.current_user_message.startswith("用独立模型规划：")
            if fallback_client is None or ScopeStore(db).current(user_ref) is not None:
                return "denied" if explicit else "primary"
            access = PersonalPlanningAccess(db)
            key = route_key(fallback_client)
            if explicit and not access.active(user_ref, key):
                return "denied"
            if not explicit and access.default(user_ref, key) != "independent":
                return "primary"
            if (_SENSITIVE.search(context.current_user_message)
                    or any(turn.private or _SENSITIVE.search(turn.text)
                           for turn in context.session_context)
                    or context.tool_results):
                return "denied" if explicit else "primary_scope"
            return "user_request" if explicit else "user_default"
        def model_only_allowed(message):
            return (ScopeStore(db).current(user_ref) is None
                    and not _SENSITIVE.search(message)
                    and PersonalPrimaryAccess(db).active(
                        user_ref, route_key(response_client)))
        models = ConversationModelBinding()
        planning, response, alternate = map(models.bind, (planner_client, response_client, fallback_client))
        if model_only:
            planner = ModelOnlyPlanner(planning, response, model_only_allowed)
        else:
            planner = LLMPlanner(planning, response_model=response,
                             fallback_model=alternate,
                             independent_response_model=alternate,
                             response_route=response_route,
                             response_fallback_allowed=response_fallback_allowed,
                             planning_route=planning_route,
                             fallback_context_allowed=lambda context, request: (
                                 fallback_client is not None and _personal_fallback_allowed(
                                     db, user_ref, fallback_client, context, request)),
                             context_builder=MemoryContextBuilder(
                                 memory_store, user_ref, private_gmail=bool(gmail_grant_id)))
        if task_capability:
            planner = TaskPlanner(planner)
        harness = Harness(planner, ai_research=research, calendar=calendar, gmail=gmail,
                          tasks=task_capability,
                          approval_actions=(*calendar_writes, *((GmailBodyAction(gmail), GmailAttachmentAction(gmail)) if gmail else ())),
                          store=HarnessStore(db),
                          model_only_user_ref=user_ref if model_only else None,
                          model_only_allowed=model_only_allowed if model_only else None)
        enabled = frozenset(name for name, capability in (
            ("calendar", calendar), ("gmail", gmail),
            ("research", research), ("tasks", task_capability),
            ("calendar_write", calendar_writes)) if capability)
        from runtime.conversation.business import business_gateway
        return business_gateway(db,(adapter,),user_ref=user_ref,agent=HarnessGateway(harness),
                                enabled=enabled,research=research,planner_model=planning,
                                planner_fallback=alternate,response_model=response,
                                project_enabled=not model_only,
                                calendar_query=partial(_calendar_day_query, db, calendar))

    service = WeComCallbackService(adapter, WeComDeliveryStore(database_path), gateway_factory)
    return public_pages_app(WeComCallbackApp(service)), service


def main():
    parser = argparse.ArgumentParser(description="Loopback-only WeCom callback test server")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--grant-id")
    parser.add_argument("--calendar-grant-id")
    parser.add_argument("--calendar-read-only", action="store_true",
                        help="explicit date queries with only a Calendar read Grant; no models or writes")
    parser.add_argument("--calendar-read-write", action="store_true",
                        help="Calendar only: explicit date queries and approved writes; no models")
    parser.add_argument("--calendar-write-grant-id")
    parser.add_argument("--gmail-grant-id")
    parser.add_argument("--gmail-read-only", action="store_true",
                        help="Gmail only: unread summaries and approved single-message body")
    parser.add_argument("--gmail-selection-proxy-config", type=Path,
                        help="explicit nonsecret 8317 route and Broker metadata for Gmail selection only")
    parser.add_argument("--gmail-selection-batch-id", help="existing one-dispatch Gmail selection batch")
    parser.add_argument("--gmail-selection-proxy-secret-store", type=Path,
                        help="existing approved local proxy DPAPI directory")
    parser.add_argument("--task-grant-id")
    parser.add_argument("--models-env", type=Path,
                        help="explicit model settings file; defaults to LocalAppData")
    parser.add_argument("--wecom-startup-config", action="store_true",
                        help="read current Windows user DPAPI startup config, instead of WeCom environment")
    parser.add_argument("--model-only", action="store_true",
                        help="only consented personal ordinary answers; no tools")
    parser.add_argument("--control-only", action="store_true",
                        help="authenticated Goal/Task control without models or tools")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timing-log", type=Path)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    gmail_proxy = (args.gmail_selection_proxy_config, args.gmail_selection_batch_id,
                   args.gmail_selection_proxy_secret_store)
    gmail_factory = None
    if any(value is not None for value in gmail_proxy):
        if not args.gmail_read_only or not all(gmail_proxy) or not args.gmail_selection_batch_id.strip():
            parser.error("Gmail selection requires --gmail-read-only and all three Gmail selection options")
        try:
            gmail_factory = _gmail_proxy_model_factory(args.db, gmail_proxy[0], gmail_proxy[2])
        except (OSError, ValueError):
            parser.error("invalid Gmail selection database, 8317 binding or Broker store")
    error_log = args.db.parent / ".release" / "wecom_errors.log"
    error_log.parent.mkdir(parents=True, exist_ok=True)
    error_handler = logging.FileHandler(error_log, encoding="utf-8")
    error_handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
    selection_logger = "runtime.conversation.wecom_dev.gmail_selection"
    for name in ("runtime.conversation.gateway", "runtime.conversation.wecom_callback", selection_logger):
        logger = logging.getLogger(name)
        logger.addHandler(error_handler)
        logger.setLevel(logging.WARNING if name == selection_logger else logging.ERROR)
        logger.propagate = False
    if args.timing_log:
        configure_timing_log(args.timing_log)
    app, service = create_app(args.db, args.grant_id, args.calendar_grant_id,
                              args.gmail_grant_id, args.task_grant_id,
                              args.calendar_write_grant_id, control_only=args.control_only, model_only=args.model_only,
                              models_path=args.models_env, calendar_read_only=args.calendar_read_only,
                              calendar_read_write=args.calendar_read_write, gmail_read_only=args.gmail_read_only,
                              gmail_selection_model_factory=gmail_factory,
                              gmail_selection_batch_id=args.gmail_selection_batch_id,
                              wecom_config=local_wecom_startup_config()
                              if args.wecom_startup_config else None)
    with single_instance(args.db.parent / ".release" / "listener.lock"), make_server(
            "127.0.0.1", args.port, app, handler_class=QuietHandler) as server:
        service.start()
        print(f"WeCom callback listening on http://127.0.0.1:{args.port}/wecom/callback")
        try:
            server.serve_forever()
        finally:
            service.stop()


if __name__ == "__main__":
    main()




