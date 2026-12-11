"""Session-scoped dialogue consent using the existing approval and Grant records."""
import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from runtime.database.repositories import Repository, transaction
from runtime.scope.responder import project_model_identity


WORKFLOW = 'conversation-context'


def model_key(model):
    return hashlib.sha256(project_model_identity(model).encode()).hexdigest()


class ConversationAccess:
    def __init__(self, db):
        self.db = db

    def scope(self, session, project, model):
        return {'version': 1, 'capabilities': [], 'session_id': session,
                'project_id': project, 'model_key': model_key(model)}

    def active(self, user, session, project, model):
        now = datetime.now(timezone.utc)
        expected = self.scope(session, project, model)
        return any(json.loads(row['scope_json']) == expected and
                   Repository(self.db).valid_grant(row['grant_id'], WORKFLOW, now)
                   for row in self.db.execute('SELECT * FROM automation_grants WHERE user_ref=? AND workflow_id=?',
                                              (user, WORKFLOW)))

    def apply(self, user, session, project, model, command):
        approval = self.db.execute(
            "SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=? "
            "AND project_id IS ? AND command=? AND status='consumed'", (session,user,project,command)).fetchone()
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if not approval or approval['expires_at'] <= now:
            raise ValueError('current conversation approval required')
        with transaction(self.db):
            self.disable(user, session, project)
            self.db.execute('INSERT INTO automation_grants '
                '(grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,status,'
                'valid_from_at,expires_at,confirmed_at,created_at,updated_at) '
                "VALUES (?,?,?,?,?,'Asia/Shanghai','active',?,?,?,?,?)",
                (uuid4().hex,WORKFLOW,user,json.dumps(self.scope(session,project,model)),
                 json.dumps({'version':1,'channels':[]}),now,approval['expires_at'],now,now,now))

    def disable(self, user, session, project):
        now = datetime.now(timezone.utc).isoformat()
        for row in self.db.execute('SELECT * FROM automation_grants WHERE user_ref=? AND workflow_id=?', (user,WORKFLOW)).fetchall():
            scope = json.loads(row['scope_json'])
            if scope.get('session_id') == session and scope.get('project_id') == project:
                self.db.execute("UPDATE automation_grants SET status='revoked',revoked_at=?,updated_at=? "
                                "WHERE grant_id=? AND status='active'", (now,now,row['grant_id']))
