"""Ordinary dialogue uses Harness; scopes never share conversation turns."""
from uuid import NAMESPACE_URL, uuid5

from runtime.conversation.context_access import ConversationAccess, model_key
from runtime.conversation.control import ControlAgent
from runtime.harness import ContextBuilder, Harness, HarnessContext, HarnessGateway, LLMPlanner
from runtime.harness.planner import ModelOnlyPlanner, PlanValidationError
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.memory.service import _SENSITIVE
from runtime.scope.responder import ProjectResponder
from runtime.scope.store import ScopeStore


class DialogueAgent(ControlAgent):
    def __init__(self, db, user_ref, model):
        super().__init__(db)
        self.user_ref, self.model = user_ref, model

    def create_session(self, user_ref):
        if user_ref != self.user_ref:
            raise ValueError('authenticated identity does not match dialogue configuration')
        return super().create_session(user_ref)

    def allowed(self, user, model):
        return user == self.user_ref and PersonalPrimaryAccess(self.store.db).active(user, route_key(model))

    def conversation(self, session, user, project, model):
        self.turns(session, user)
        if user != self.user_ref:
            raise ValueError('dialogue identity mismatch')
        child = str(uuid5(NAMESPACE_URL, '\0'.join((session,user,project or 'personal',model_key(model)))))
        if self.store.session(child) is None:
            self.store.create_session(child,user)
        agent = self
        access = ConversationAccess(self.store.db)
        contextual = access.active(user, session, project, model)

        class Planner:
            def propose(self, context):
                raise PlanValidationError('ordinary dialogue has no tools')

            def respond(self, context):
                if not agent.allowed(user, model) or ScopeStore(agent.store.db).current(user) is not None:
                    raise PlanValidationError('primary authorization required')
                if contextual:
                    if not access.active(user,session,project,model) or any(
                            _SENSITIVE.search(t.text) for t in context.session_context):
                        raise PlanValidationError('conversation context unavailable')
                    result = LLMPlanner(model).respond(context)
                else:
                    result = ModelOnlyPlanner(model,model,lambda _:agent.allowed(user,model)).respond(context)
                if (not agent.allowed(user,model) or ScopeStore(agent.store.db).current(user) is not None
                        or (contextual and not access.active(user,session,project,model))):
                    raise PlanValidationError('authorization changed during response')
                return result

        harness = Harness(Planner(), store=self.store, model_only_user_ref=user,
                          model_only_allowed=lambda text: agent.allowed(user,model) and not _SENSITIVE.search(text))
        harness.restore_dialogue(child,user)
        return harness, child, contextual

    def interactive(self, session_id, user_ref, text):
        self.turns(session_id,user_ref)
        if self.model is None:
            return super().interactive(session_id,user_ref,text)
        if not self.allowed(user_ref,self.model):
            from runtime.harness.service import TaskResult
            from uuid import uuid4
            return TaskResult(str(uuid4()),'waiting_input','普通问答还未授权。可以先预览首选问答授权；本次没有发送内容。')
        harness, child, _ = self.conversation(session_id,user_ref,None,self.model)
        return HarnessGateway(harness).interactive(child,user_ref,text)

    def project_answer(self, session, user, project, model, question):
        harness, child, contextual = self.conversation(session,user,project,model)
        history = ContextBuilder().build(HarnessContext(
            question,harness.turns(child,user),(),()))['session_context'] if contextual else []
        answer = ProjectResponder(ScopeStore(self.store.db),model).answer(user,project,question,
                                                                       conversation_history=history,
                                                                       context_query='' if contextual else None)
        current = ScopeStore(self.store.db).current(user)
        if current is None or current.project_id != project:
            raise ValueError('project changed during response')
        if contextual and not ConversationAccess(self.store.db).active(user,session,project,model):
            raise ValueError('conversation authorization changed')
        harness.record_response(child,user,question,answer)
        return answer
