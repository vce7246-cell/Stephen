"""Assemble the persistent, model-only Harness for the real TUI entry."""

from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from dataclasses import replace
import sqlite3

from runtime.cli.__main__ import binding, windows_sid
from runtime.cli.agent_session import create_agent_session
from runtime.cli.proxy_catalog import discover_gpt_models
from runtime.cli.proxy_reply import current_reply_turn
from runtime.cli.tui_history import TuiHistoryStore
from runtime.conversation.model_settings import load_model_settings
from runtime.conversation.wecom_dev import model_client, planner_fallback_client
from runtime.database.connection import connect, require_schema
from runtime.harness import Harness, HarnessGateway, HarnessStore
from runtime.harness.llm_client import response_reasoning_effort
from runtime.harness.planner import ModelOnlyPlanner, PlanValidationError
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess, PersonalResponseAccess
from runtime.memory.service import _SENSITIVE
from runtime.scope.store import ScopeStore
from stephen_tui.agent import ReplyModels, SessionHistory
from stephen_tui.excerpt import HistoryExcerpt


@contextmanager
def open_real_session(database: Path, account_binding: Path, models_env: Path | None, task_settings=None):
    sid = windows_sid()
    user_ref = binding(account_binding, sid)
    if not database.is_file():
        raise ValueError("existing Harness database required")
    # RealAgentSession runs gateway.interactive on a worker thread.
    with closing(connect(database, check_same_thread=False)) as db, ExitStack() as lifetime:
        require_schema(db)
        project = None
        if task_settings is not None:
            from runtime.cli.tui_project import DailyAgentSession, DailyProjectRuntime
            project = DailyProjectRuntime(db, database.absolute(), user_ref, sid, task_settings, lifetime)
        settings = {}
        try:
            settings = load_model_settings(models_env)
            planning = model_client(settings.get("PLANNER_MODEL"), settings=settings)
            response = model_client(settings.get("RESPONSE_MODEL"), settings=settings)
        except (OSError, RuntimeError, ValueError, KeyError):
            if project is None or ScopeStore(db).current(user_ref) is None:
                raise
            # Local stop/status/review must remain available even with both models offline.
            planning = response = None
        primary = f"{response.provider_id}/{response.model_id}" if response else "未配置个人主回复模型"
        grants = {primary: (PersonalPrimaryAccess(db), route_key(response))} if response else {}
        try:
            independent = planner_fallback_client(response, settings=settings) if response else None
        except ValueError:
            # An incomplete optional route must not disable the configured primary.
            independent = None
        if independent is not None:
            grants[f"{independent.provider_id}/{independent.model_id}"] = (
                PersonalResponseAccess(db), route_key(independent))

        def in_personal_scope():
            try:
                return response is not None and ScopeStore(db).current(user_ref) is None
            except sqlite3.Error as exc:
                raise ValueError("无法读取回复路由授权。") from exc

        def granted(route):
            try:
                access, key = grants[route]
                return access.active(user_ref, key)
            except sqlite3.Error as exc:
                raise ValueError("无法读取回复路由授权。") from exc

        provider = response.provider if response else None
        local_catalog = response is not None and response.provider_id == "local-proxy" and getattr(provider, "conversation_config", None) is None
        catalog = {}

        def available():
            nonlocal catalog
            if not in_personal_scope():
                return ()
            routes = [route for route in grants if granted(route)]
            if local_catalog:
                try:
                    catalog = discover_gpt_models(provider.endpoint, provider.api_key)
                except ValueError:
                    catalog = {}
                    if not routes:
                        raise
                # An authorized primary already represents this exact local GPT.
                routes.extend(model for model in catalog if model not in grants
                              and not (model == response.model_id and primary in routes))
            return tuple(routes)

        def reply_route(message):
            turn = current_reply_turn.get()
            if not turn or not message.strip() or _SENSITIVE.search(message) or not in_personal_scope():
                return "denied"
            if turn.route in grants:
                if granted(turn.route):
                    return "primary" if turn.route == primary else "user_request"
                return "denied"
            return "proxy" if turn.route in catalog else "denied"

        def allowed(message):
            try:
                return reply_route(message) != "denied"
            except ValueError:
                return False

        history = TuiHistoryStore(db, user_ref)

        class UnavailablePlanner:
            def propose(self, context):
                raise PlanValidationError("personal response route unavailable")

        class ReplyPlanner(ModelOnlyPlanner):
            def respond(self, context):
                route = reply_route(context.current_user_message)
                turn = current_reply_turn.get()
                if route == "denied":
                    raise PlanValidationError("reply route unavailable")
                if route == "proxy":
                    return turn.complete(provider.endpoint, provider.api_key, context.current_user_message, turn.route)
                token = response_reasoning_effort.set(turn.effort if route == "primary" else None)
                try:
                    return super().respond(context)
                finally:
                    response_reasoning_effort.reset(token)

            def route_decision(self):
                turn = current_reply_turn.get()
                if turn and turn.route not in grants:
                    if turn.error:
                        return ("local-proxy", turn.route, "failed", "provider_unavailable")
                    return ("local-proxy", turn.route, "primary", None)
                return super().route_decision()

        def open_session(session_id=None, history_key=None):
            excerpt = HistoryExcerpt()

            def history_allowed(route):
                return (response is not None and history_key == route_key(response) and route == primary
                        and in_personal_scope() and granted(primary))

            def reply_history():
                turn = current_reply_turn.get()
                if not turn or not history_allowed(turn.route):
                    return ()
                turns = history.turns(session_id, recent=True)
                return tuple(replace(turn, text=text) for turn in turns
                             if (text := excerpt.text(turn.turn_id, turn.text)))

            if response is None:
                planner = UnavailablePlanner()
            else:
                planner = ReplyPlanner(
                    planning, response, allowed, reply_history=reply_history,
                    independent_response_model=independent,
                    response_route=lambda context: reply_route(context.current_user_message))
            gateway = HarnessGateway(Harness(planner, store=HarnessStore(db),
                                             model_only_user_ref=user_ref, model_only_allowed=allowed))
            if session_id is None:
                session_id = gateway.create_session(user_ref)
                db.execute("INSERT INTO tui_sessions VALUES (?)", (session_id,))
            initial = primary
            if in_personal_scope() and not granted(primary) and local_catalog:
                try:
                    routes = available()
                except ValueError:
                    routes = ()
                candidates = [route for route in routes if route not in grants]
                if candidates:
                    initial = response.model_id if response.model_id in candidates else candidates[0]

            def efforts(route):
                if route == primary:
                    return catalog.get(response.model_id, ())
                return () if route in grants else catalog.get(route, ())

            models = ReplyModels(initial, available, efforts=efforts)
            if project is None:
                session = create_agent_session(mock=False, gateway=gateway, session_id=session_id, user_ref=user_ref,
                                               reply_models=models)
            else:
                session = DailyAgentSession(gateway, session_id, user_ref, reply_models=models, project=project)

            def restore(target, share):
                nonlocal history_key
                if target not in history.sessions(session_id):
                    raise ValueError("历史会话不可用。")
                turns = history.turns(target, local_project=True)
                if share and not (in_personal_scope() and granted(primary)):
                    raise ValueError("主回复路由未获授权。")
                selected = open_session(target, route_key(response) if share else None)
                history_key = None
                return selected, tuple((t.role, t.text) for t in turns)

            session.history = SessionHistory(primary, lambda: history.sessions(session_id), restore)
            def compact(keyword):
                if not history_allowed(session.reply_models.current):
                    raise ValueError("当前主回复路由没有本会话的历史授权。")
                turns = history.turns(session_id, recent=True)
                return excerpt.select([(turn.turn_id, turn.text) for turn in turns], keyword)

            session.compact = compact
            return session

        yield open_session()
