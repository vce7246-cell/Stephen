"""Authenticated sessions and deterministic control commands without model/tool access."""

from uuid import uuid4

from runtime.harness.service import TaskResult
from runtime.harness.store import HarnessStore


class ControlAgent:
    def __init__(self, db):
        self.store = HarnessStore(db)
        self.harness = self

    def create_session(self, user_ref):
        session_id = str(uuid4())
        self.store.create_session(session_id, user_ref)
        return session_id

    def turns(self, session_id, user_ref):
        row = self.store.session(session_id)
        if row is None or row["user_ref"] != user_ref:
            raise ValueError("unknown session or user")
        return ()

    def interactive(self, session_id, user_ref, text):
        self.turns(session_id, user_ref)
        return TaskResult(str(uuid4()), "waiting_input",
                          "当前入口仅支持明确的模式、项目、Goal/Task、个人记忆与人工委派指令；请求未执行。")


def control_gateway(db, adapters, *, planner_model=None, planner_fallback=None, response_model=None, natural_only=False,
                    confirmed_command=None, user_ref=None, humanize=False,
                    codex_executor=None, codex_plans=None):
    from runtime.conversation.business import business_gateway
    return business_gateway(db,adapters,user_ref=user_ref,planner_model=planner_model,
        planner_fallback=planner_fallback,response_model=response_model,natural_only=natural_only,
        confirmed_command=confirmed_command,humanize=humanize,
        codex_executor=codex_executor,codex_plans=codex_plans)
