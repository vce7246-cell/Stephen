"""A historical charge can only be acknowledged for the exact new grant."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from runtime.core.clock import utc_text
from runtime.cli.mock_runtime import LocalMockClient, LocalMockProvider
from runtime.model_errors import LLMClientError
from runtime.scope import conversation_budget as budget
from tests.runtime import test_subscription_cli as fixtures


class HistoryReceiptTests(TestCase):
    setUp = fixtures.SubscriptionCliTests.setUp
    grant = fixtures.SubscriptionCliTests.grant
    fund = fixtures.SubscriptionCliTests.fund

    def prepare(self, is_money):
        self.fund(subscription=False, legacy=True)
        self.kind = budget.MONEY if is_money else budget.SUBSCRIPTION_CALLS
        self.currency = 'USD' if is_money else None
        self.identity = ('deepseek-flash' if is_money else 'gpt-6-luna') + '|fixture-binding'
        self.source = self.project
        self.target = self.source if is_money else self.scope.create(self.user, 'New QA project').project_id
        if not is_money:
            self.db.execute("UPDATE projects SET status='archived' WHERE project_id=?", (self.source,))
        cost = '0.003' if is_money else None
        self.db.execute("""UPDATE conversation_canary_batches SET status='closed', exact_model_identity=?,
            metering_kind=?,currency=?,max_per_call_amount=?,max_total_amount=?""",
            (self.identity,self.kind,self.currency,cost,cost))
        old_stamp = utc_text(self.now-timedelta(days=1))
        self.db.execute("""UPDATE conversation_model_calls SET status='unknown',outcome='failed',normalized_usage=NULL,
            exact_model_identity=?,actual_cost=NULL,reserved_amount=?,metering_kind=?,currency=?,
            dispatched_at=?,settled_at=?""",(self.identity,cost,self.kind,self.currency,old_stamp,old_stamp))
        sample = dict(self.db.execute("SELECT * FROM conversation_model_calls").fetchone())
        calls = [sample['call_id']]
        for _ in range(2 if is_money else 1):
            other = dict(sample,call_id=uuid4().hex,turn_id=uuid4().hex)
            self.db.execute(f"INSERT INTO conversation_model_calls ({','.join(other)}) VALUES ({','.join('?' for _ in other)})",tuple(other.values()))
            calls.append(other['call_id'])
        self.starts=self.now-timedelta(seconds=1)
        self.expires=self.starts+timedelta(minutes=10)
        self.terms=dict(project_id=self.target,exact_model_identity=self.identity,starts_at=utc_text(self.starts),
                        expires_at=utc_text(self.expires),max_calls=2,max_per_call_amount='0.005' if is_money else None,
                        max_total_amount='0.01' if is_money else None,currency=self.currency,metering_kind=self.kind)
        self.target_batch=uuid4().hex
        outer=self.grant(budget.DEEPSEEK_RECOVERY_GRANT if is_money else budget.SUBSCRIPTION_BATCH_GRANT,{})
        self.outer=outer
        target=dict(self.terms,batch_id=self.target_batch)
        self.receipt_scopes=[dict(target,batch_grant_ref=outer,source_call_id=call,source_batch_id=self.batch,
                             source_project_id=self.source,source_reserved_amount=cost) for call in calls]
        self.refs=[self.grant(budget.HISTORY_RECEIPT_GRANT,scope) for scope in self.receipt_scopes]
        self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id=?",
                        (json.dumps(dict(target,historical_risk_receipts=self.refs)),outer))
        return tuple(calls)

    def admit(self):
        return budget.create_canary_batch(self.db,user_id=self.user,authorization_ref=self.outer,
                **dict(self.terms,starts_at=self.starts,expires_at=self.expires,batch_id=self.target_batch))

    def capacity(self):
        return budget.canary_batch_capacity(self.db,self.target_batch,'0.001' if self.kind==budget.MONEY else None,
                                            self.currency,self.now,metering_kind=self.kind)['acknowledged_unknown_call_ids']

    def test_three_independently_acknowledged_costs_stay_unknown(self):
        calls=self.prepare(True)
        original=[tuple(r) for r in self.db.execute('SELECT * FROM conversation_model_calls ORDER BY call_id')]
        self.admit()
        self.assertEqual(calls,self.capacity())
        self.assertEqual(original,[tuple(r) for r in self.db.execute('SELECT * FROM conversation_model_calls ORDER BY call_id')])
        self.target_batch=uuid4().hex
        with self.assertRaises(budget.CanaryBatchError):
            self.admit()

    def test_other_project_must_be_archived_and_each_receipt_stays_live(self):
        calls=self.prepare(False)
        self.admit()
        self.assertEqual(calls,self.capacity())
        self.db.execute("UPDATE projects SET status='active' WHERE project_id=?", (self.source,))
        with self.assertRaises(budget.CanaryBatchError):
            self.capacity()
        self.db.execute("UPDATE projects SET status='archived' WHERE project_id=?", (self.source,))
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (self.refs[0],))
        with self.assertRaises(budget.CanaryBatchError):
            self.capacity()

    def test_receipt_is_bound_to_exact_old_call_and_new_budget(self):
        self.prepare(True)
        self.admit()
        for key,value in (('source_reserved_amount','0'),('currency','EUR'),('source_call_id','missing'),
                          ('exact_model_identity','deepseek-flash|other'),('source_batch_id','other'),
                          ('source_project_id','other'),('batch_grant_ref','other'),('max_calls',3)):
            with self.subTest(key=key):
                self.db.execute("UPDATE automation_grants SET scope_json=? WHERE grant_id=?",
                                (json.dumps(dict(self.receipt_scopes[0],**{key:value})),self.refs[0]))
                with self.assertRaises(budget.CanaryBatchError):
                    self.capacity()
        self.db.execute("UPDATE automation_grants SET scope_json=?,user_ref=? WHERE grant_id=?",
                        (json.dumps(self.receipt_scopes[0]),'another-user',self.refs[0]))
        with self.assertRaises(budget.CanaryBatchError):
            self.capacity()

    def test_missing_receipt_new_unknown_and_inflight_still_block_dispatch(self):
        old_calls = self.prepare(True)
        self.admit()
        gate = budget.ConversationBudget(self.db, turn=SimpleNamespace(user_ref=self.user),
            session_id='current', project_id=self.target, batch_id=self.target_batch,
            model=LocalMockClient(LocalMockProvider()))
        gate.identity = self.identity
        with self.assertRaises(LLMClientError):
            gate._check_unresolved(old_calls[:-1])
        gate._check_unresolved(self.capacity())
        fresh = dict(self.db.execute('SELECT * FROM conversation_model_calls LIMIT 1').fetchone())
        fresh.update(call_id=uuid4().hex, turn_id=uuid4().hex, canary_batch_id=self.target_batch)
        self.db.execute(f"INSERT INTO conversation_model_calls ({','.join(fresh)}) VALUES ({','.join('?' for _ in fresh)})",
                        tuple(fresh.values()))
        with self.assertRaises(LLMClientError):
            gate._check_unresolved(self.capacity())
        self.db.execute("UPDATE conversation_model_calls SET status='reserved',settled_at=NULL,outcome=NULL WHERE call_id=?",
                        (fresh['call_id'],))
        with self.assertRaises(LLMClientError):
            gate._check_unresolved(self.capacity())

    def test_resumed_rotation_verifies_each_original_model_registration(self):
        from runtime.cli.proxy_runtime import _proxy_use
        from runtime.credentials.contracts import CredentialMetadataV1
        from runtime.credentials.local_proxy import MODEL_GRANT, PROXY_ENDPOINT
        from runtime.credentials.model_transport import model_resource
        from runtime.credentials.repository import CredentialMetadataRepository

        self.prepare(False)
        model = 'gpt-6-luna'
        settings = dict(credential_ref='sample',account_ref='sample-account',client_binding_ref='sample-client',
                        binding_revision=4,model=model,endpoint=PROXY_ENDPOINT,expires_at=utc_text(self.expires),
                        assistant_root=str(self.root))
        registration = dict(credential_ref='sample',account_ref='sample-account',client_binding_ref='sample-client',
                            binding_revision=4,provider='local-proxy',provider_binding_ref='openai-chat-completions/v1',
                            required_scopes=['model.complete'],resource_ref=model_resource(PROXY_ENDPOINT,model))
        settings['model_grant_ref'] = self.grant(MODEL_GRANT,registration)
        CredentialMetadataRepository(self.db).create(CredentialMetadataV1('sample','local-proxy',self.user,
            'sample-account','sample-client','openai-chat-completions/v1',('model.complete',),'active',
            self.expires,None,4,self.now,self.now))
        use = _proxy_use(settings,self.user)
        self.terms['exact_model_identity'] = budget._proxy_identity(use,4,model)
        session = self.db.execute('SELECT session_id FROM conversation_model_calls LIMIT 1').fetchone()[0]
        self.db.execute('INSERT INTO tui_sessions VALUES (?)',(session,))
        child = budget.decision_session(session, self.user, self.target)
        self.db.execute('INSERT INTO harness_sessions VALUES (?,?,?)',(child,self.user,utc_text(self.now)))
        target = dict(self.terms,batch_id=self.target_batch,resume_session_id=session,
                      successor_model_grant_ref=settings['model_grant_ref'],current_binding_revision=4)
        self.refs = []
        old = dict(self.db.execute('SELECT * FROM conversation_model_calls LIMIT 1').fetchone())
        batch = dict(self.db.execute('SELECT * FROM conversation_canary_batches WHERE batch_id=?',(self.batch,)).fetchone())
        self.db.execute('DELETE FROM conversation_model_calls')
        def insert(table,row):
            self.db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",tuple(row.values()))
        def save(ident,terms):
            self.db.execute('UPDATE automation_grants SET scope_json=? WHERE grant_id=?',(json.dumps(terms),ident))
        calls=[]
        receipts=[]
        grants=[]
        for idx,revision in enumerate((1,1,1,2)):
            ident=budget._proxy_identity(use,revision,model)
            old_grant=self.grant(MODEL_GRANT,dict(registration,binding_revision=revision))
            self.db.execute("UPDATE automation_grants SET confirmed_at=?,valid_from_at=?,expires_at=?,status='revoked',revoked_at=? WHERE grant_id=?",
                            (old['dispatched_at'],old['dispatched_at'],utc_text(self.starts),utc_text(self.starts),old_grant))
            row=dict(old,call_id=uuid4().hex,turn_id=uuid4().hex,exact_model_identity=ident,
                     project_id=self.target if idx==2 else self.source,session_id=child if idx==2 else session,
                     canary_batch_id=uuid4().hex)
            insert('conversation_canary_batches',dict(batch,batch_id=row['canary_batch_id'],project_id=row['project_id'],
                   exact_model_identity=ident,authorization_ref=uuid4().hex))
            insert('conversation_model_calls',row)
            src=dict(target,batch_grant_ref=self.outer,source_call_id=row['call_id'],source_project_id=row['project_id'],
                     source_batch_id=row['canary_batch_id'],source_reserved_amount=None,
                     source_model_grant_ref=old_grant,source_binding_revision=revision)
            self.refs.append(self.grant(budget.HISTORY_RECEIPT_GRANT,src))
            calls.append(row['call_id']);receipts.append(src);grants.append(old_grant)
        new=dict(target,historical_risk_receipts=self.refs)
        save(self.outer,new)
        self.admit()
        self.assertEqual(self.capacity(),tuple(calls))
        # Removing a known outstanding risk, changing the registered account, or
        # substituting a different original revision must fail before admission.
        for mutation in (dict(historical_risk_receipts=self.refs[:-1]),dict(current_binding_revision=3),
                         dict(resume_session_id='unregistered')):
            save(self.outer,dict(new,**mutation))
            with self.assertRaises(budget.CanaryBatchError): self.capacity()
        save(self.outer,new)
        for mutation in (dict(source_model_grant_ref=grants[-1]),dict(source_binding_revision=2),
                         dict(source_call_id=calls[1]),dict(source_project_id=self.target)):
            save(self.refs[0],dict(receipts[0],**mutation))
            with self.assertRaises(budget.CanaryBatchError): self.capacity()
        save(self.refs[0],receipts[0])
        self.db.execute("UPDATE automation_grants SET revoked_at='2000-01-01T00:00:00+00:00' WHERE grant_id=?",(grants[0],))
        with self.assertRaises(budget.CanaryBatchError): self.capacity()
