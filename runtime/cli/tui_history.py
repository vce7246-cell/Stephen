"""Read completed ordinary dialogue from the Harness's retained checkpoints."""

import json

from runtime.conversation.gateway import decision_session
from runtime.harness.service import ConversationTurn
from runtime.memory.service import _SENSITIVE
from runtime.scope.store import ScopeStore


class TuiHistoryStore:
    def __init__(self, db, user_ref):
        self.db = db
        self.user_ref = user_ref

    def sessions(self, current):
        rows = self.db.execute("""
            SELECT h.session_id, h.created_at,
              (SELECT t.title FROM daily_task_context d
               JOIN personal_goal_tasks t ON t.task_id=d.task_id AND t.user_ref=d.user_ref
               JOIN user_mode m ON m.user_ref=d.user_ref AND m.project_id=d.project_id
               JOIN projects p ON p.project_id=m.project_id AND p.user_ref=m.user_ref
               WHERE d.session_id=h.session_id AND d.user_ref=h.user_ref
                 AND p.status='active' AND p.sensitivity='standard'
               ORDER BY d.rowid DESC LIMIT 1) AS task_title
            FROM tui_sessions AS s
            JOIN harness_sessions AS h USING (session_id)
            WHERE h.user_ref=? AND h.session_id<>?
              AND (EXISTS (SELECT 1 FROM harness_tasks AS t WHERE t.session_id=h.session_id)
                OR EXISTS (SELECT 1 FROM conversation_sessions c JOIN conversation_messages m
                           USING (channel, conversation_ref, sender_ref)
                           WHERE c.channel='cli' AND c.conversation_ref=h.session_id
                             AND c.harness_session_ref=h.session_id AND c.user_ref=h.user_ref
                             AND m.status='completed'))
            ORDER BY h.created_at DESC, h.session_id
        """, (self.user_ref, current))
        labels = {}
        for row in rows:
            title = " ".join((row["task_title"] or "").split())
            labels[row["session_id"]] = f'{row["created_at"][:19]} UTC · {title[:72] or row["session_id"]}'
        return labels

    def turns(self, session_id, *, recent=False, local_project=False):
        owner = self.db.execute("""
            SELECT 1 FROM tui_sessions JOIN harness_sessions USING (session_id)
            WHERE session_id=? AND user_ref=?
        """, (session_id, self.user_ref)).fetchone()
        if owner is None:
            raise ValueError("历史会话不可用。")
        # Project replies can be painted locally. Only personal turns feed shared model history.
        project = ScopeStore(self.db).current(self.user_ref) if local_project else None
        child = (decision_session(session_id, self.user_ref, project.project_id)
                 if project and project.sensitivity == "standard" else None)
        rows = self.db.execute("""
            SELECT t.task_id, t.payload_json FROM harness_tasks AS t
            JOIN harness_sessions AS h USING (session_id)
            WHERE h.user_ref=? AND t.state='completed' AND t.invocation_id IS NULL
              AND ((t.session_id=? AND EXISTS (
                    SELECT 1 FROM harness_trace_events AS e WHERE e.task_id=t.task_id
                    AND e.event_type='response.direct' AND e.status='completed'))
                OR (t.session_id=? AND EXISTS (
                    SELECT 1 FROM conversation_sessions c JOIN conversation_messages m
                    USING (channel, conversation_ref, sender_ref)
                    WHERE c.channel='cli' AND c.conversation_ref=? AND c.harness_session_ref=c.conversation_ref
                    AND c.user_ref=h.user_ref AND m.status='completed'
                    AND json_extract(m.response_json,'$.task_ref')=t.task_id
                    AND json_extract(m.response_json,'$.status')='completed'
                    AND json_extract(m.response_json,'$.execution_context.kind')='agent_decision'
                    AND json_extract(m.response_json,'$.execution_context.decision')='direct')))
            ORDER BY t.rowid DESC
        """, (self.user_ref, session_id, child, session_id))
        pairs = []
        for row in rows:
            data = json.loads(row["payload_json"])
            if (data["used_tools"] or data["observations"] or data["approval_id"]
                    or data["workflow_run_id"] or data["allowed_tools"] is not None):
                continue
            question, answer = data["current_message"], data["text"]
            if not question or not answer or _SENSITIVE.search(question) or _SENSITIVE.search(answer):
                continue
            task_id = row["task_id"]
            pairs.append((ConversationTurn(task_id + ":user", "user", question, task_id),
                          ConversationTurn(task_id + ":assistant", "assistant", answer, task_id)))
            if recent and len(pairs) == 4:
                break
        return tuple(turn for pair in reversed(pairs) for turn in pair)
