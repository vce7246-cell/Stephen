"""Durable admission and metering for the shared (currently Fake-only) conversation path."""
import json
import sqlite3
from datetime import datetime, timedelta
from decimal import localcontext
from uuid import uuid4

from runtime.conversation.context_access import ConversationAccess
from runtime.conversation.gateway import decision_session
from runtime.core.clock import utc_text
from runtime.database.repositories import transaction
from runtime.goals.execution import amount, normalized_model_usage
from runtime.harness.provider_access import route_key
from runtime.harness.response_access import PersonalPrimaryAccess
from runtime.model_errors import LLMClientError
from runtime.scope.responder import model_route_identity, project_model_identity
from runtime.scope.store import ScopeStore


BUDGET_GRANT = 'conversation-model-budget'
SUBSCRIPTION_BATCH_GRANT = 'conversation-subscription-canary'
DEEPSEEK_RECOVERY_GRANT = 'conversation-deepseek-canary-recovery'
HISTORY_RECEIPT_GRANT = 'conversation-model-history-ack'
GMAIL_SELECTION_PURPOSE = 'wecom-gmail-selection'
MONEY = 'money'
SUBSCRIPTION_CALLS = 'subscription_calls'
_BATCH_TERMS = ('project_id', 'exact_model_identity', 'starts_at', 'expires_at', 'max_calls',
                'max_per_call_amount', 'max_total_amount', 'currency', 'metering_kind')
_TERMS = ('scope_type', 'project_id', 'exact_model_identity', 'starts_at', 'expires_at',
          'max_calls', 'max_per_call_amount', 'max_window_amount', 'currency', 'version')


def _money(value):
    value = amount(value)
    # Bound storage and arithmetic to an exact decimal domain, never SQLite REAL.
    parts = value.as_tuple()
    if len(parts.digits) > 30 or not -18 <= parts.exponent <= 18:
        raise ValueError('model amount outside supported precision')
    return value


def _currency(code):
    return isinstance(code, str) and len(code) == 3 and code.isascii() and code.isalpha() and code.isupper()


class CanaryBatchError(LLMClientError):
    """A durable Canary batch admission failure."""


def create_canary_batch(db, *, user_id, project_id, exact_model_identity, starts_at,
                        expires_at, max_calls, max_per_call_amount, max_total_amount,
                        currency, authorization_ref, batch_id=None, metering_kind=MONEY):
    """Create an explicit local or Owner-provisioned batch envelope."""
    if (not user_id or not exact_model_identity or not authorization_ref
            or type(max_calls) is not int or max_calls <= 0
            or starts_at.tzinfo is None or expires_at.tzinfo is None or starts_at >= expires_at):
        raise CanaryBatchError('invalid canary batch terms')
    if metering_kind == SUBSCRIPTION_CALLS:
        if (max_calls > 5 or (project_id is None and max_calls != 1)
                or (max_per_call_amount, max_total_amount, currency) != (None, None, None)):
            raise CanaryBatchError('invalid subscription batch terms')
        per_call = total = None
    elif metering_kind == MONEY and _currency(currency):
        per_call, total = _money(max_per_call_amount), _money(max_total_amount)
        if not 0 < per_call <= total:
            raise CanaryBatchError('invalid canary batch amount')
        per_call, total = format(per_call, 'f'), format(total, 'f')
    else:
        raise CanaryBatchError('invalid canary metering kind or currency')
    batch_id, stamp = batch_id or uuid4().hex, utc_text(starts_at)
    terms = dict(zip(_BATCH_TERMS, (project_id, exact_model_identity, stamp, utc_text(expires_at),
                                    max_calls, per_call, total, currency, metering_kind)))
    with transaction(db):
        _batch_acknowledgement(db, dict(terms, batch_id=batch_id, user_id=user_id,
            authorization_ref=authorization_ref), utc_text(datetime.now(starts_at.tzinfo)))
        db.execute(f"""INSERT INTO conversation_canary_batches
            (batch_id,user_id,{','.join(_BATCH_TERMS)},authorization_ref,status,created_at,updated_at)
            VALUES (?,?,{','.join('?' for _ in _BATCH_TERMS)},?,'active',?,?)""",
            (batch_id, user_id, *terms.values(), authorization_ref, stamp, stamp))
    return batch_id


def canary_batch_capacity(db, batch_id, reserved, currency, now, *, dispatch_call_id=None,
                          metering_kind=MONEY):
    stamp = utc_text(now)
    row = db.execute("SELECT * FROM conversation_canary_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if (not row or row['status'] != 'active' or not row['starts_at'] <= stamp < row['expires_at']
            or row['metering_kind'] != metering_kind or row['currency'] != currency):
        raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
    if metering_kind == SUBSCRIPTION_CALLS:
        if reserved is not None:
            raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
    elif _money(reserved) > _money(row['max_per_call_amount']):
        raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
    acknowledged_calls = _batch_acknowledgement(db, row, stamp)
    calls = db.execute("SELECT call_id, reserved_amount, status, dispatched_at "
                       "FROM conversation_model_calls WHERE canary_batch_id=?",
                       (batch_id,)).fetchall()
    if dispatch_call_id is not None:
        admitted = next((call for call in calls if call['call_id'] == dispatch_call_id), None)
        if (admitted is None or admitted['status'] != 'reserved' or admitted['dispatched_at'] is not None
                or (metering_kind == MONEY and _money(admitted['reserved_amount']) > _money(row['max_per_call_amount']))):
            raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
    if len(calls) + (dispatch_call_id is None) > row['max_calls']:
        raise CanaryBatchError('CANARY_BATCH_CALL_LIMIT')
    if (metering_kind == MONEY and
            sum((_money(item['reserved_amount']) for item in calls), _money(reserved)) > _money(row['max_total_amount'])):
        raise CanaryBatchError('CANARY_BATCH_COST_LIMIT')
    return dict(row, acknowledged_unknown_call_ids=acknowledged_calls)


def _active_grant(db, authorization, user, terms, stamp, workflow):
    row = db.execute('SELECT * FROM automation_grants WHERE grant_id=?', (authorization,)).fetchone()
    if (row and row['workflow_id'] == workflow and row['user_ref'] == user
            and row['status'] == 'active' and row['confirmed_at'] and not row['revoked_at']
            and row['confirmed_at'] <= stamp and row['valid_from_at'] <= stamp < row['expires_at']
            and row['valid_from_at'] <= terms['starts_at'] < terms['expires_at'] <= row['expires_at']):
        return row
    return None


def _grant_matches(db, authorization, user, terms, stamp):
    row = _active_grant(db, authorization, user, terms, stamp, BUDGET_GRANT)
    return bool(row and json.loads(row['scope_json']) == terms)


def _original_proxy_grant(db, grant_id, user, original_revision, current_scope, dispatched_at):
    # Use the historical authorization as it stood at dispatch. An earlier
    # revocation still fails; same-second cleanup can follow a recorded dispatch.
    from runtime.credentials.local_proxy import MODEL_GRANT
    row = db.execute("""SELECT scope_json FROM automation_grants
        WHERE grant_id=:ref AND workflow_id=:flow AND user_ref=:user
          AND julianday(confirmed_at)<=julianday(:sent) AND julianday(valid_from_at)<=julianday(:sent)
          AND julianday(:sent)<julianday(expires_at)
          AND ((status='active' AND revoked_at IS NULL) OR
               (status='revoked' AND julianday(:sent)<=julianday(revoked_at)))""",
        dict(ref=grant_id, flow=MODEL_GRANT, user=user, sent=dispatched_at)).fetchone()
    original = json.loads(row[0]) if row else None
    return (isinstance(original, dict) and type(original.get('binding_revision')) is int
            and original == dict(current_scope, binding_revision=original_revision))


def _history_receipts(db, batch, grant, scope, stamp):
    """Each separately confirmed old charge is bound to one funded new batch."""
    error = 'CANARY_BATCH_NOT_ADMITTED'
    terms = {k: batch[k] for k in _BATCH_TERMS}
    money = batch['metering_kind'] == MONEY
    model = 'deepseek-flash' if money else 'gpt-6-luna'
    refs = scope['historical_risk_receipts']
    target = dict(terms, batch_id=batch['batch_id'])
    registered = None
    if not money and 'successor_model_grant_ref' in scope:
        from runtime.credentials.local_proxy import verified_successor_use
        revision = scope.get('current_binding_revision')
        parent = scope.get('resume_session_id')
        if (type(revision) is not int or revision < 2 or not isinstance(parent, str)
                or not db.execute("""SELECT 1 FROM tui_sessions JOIN harness_sessions USING(session_id)
                    WHERE session_id=? AND user_ref=?""", (parent, batch['user_id'])).fetchone()):
            raise CanaryBatchError(error)
        target.update(current_binding_revision=revision, successor_model_grant_ref=scope['successor_model_grant_ref'],
                      resume_session_id=parent)
        try:
            registered = verified_successor_use(db, scope['successor_model_grant_ref'], batch['user_id'],
                                                model, revision - 1, datetime.fromisoformat(stamp))
        except ValueError as exc:
            raise CanaryBatchError(error) from exc
        if _proxy_identity(registered, revision, model) != terms['exact_model_identity']:
            raise CanaryBatchError(error)
        current_scope = json.loads(db.execute('SELECT scope_json FROM automation_grants WHERE grant_id=?',
                                              (registered.grant_ref,)).fetchone()[0])
    limit = 4 if registered else (3 if money else 2)
    if (not batch['project_id'] or batch['max_calls'] > 2
            or batch['exact_model_identity'].partition('|')[0] != model
            or datetime.fromisoformat(terms['expires_at']) - datetime.fromisoformat(terms['starts_at']) > timedelta(minutes=10)
            or not isinstance(refs, list) or not 1 <= len(refs) <= limit
            or not all(isinstance(ref, str) and ref for ref in refs) or len(set(refs)) != len(refs)
            or scope != dict(target, historical_risk_receipts=refs)):
        raise CanaryBatchError(error)
    calls = []
    resumed_call = False
    for ref in refs:
        receipt = _active_grant(db, ref, batch['user_id'], terms, stamp, HISTORY_RECEIPT_GRANT)
        if not receipt or receipt['confirmed_at'] > grant['confirmed_at']:
            raise CanaryBatchError(error)
        source = json.loads(receipt['scope_json'])
        if not isinstance(source, dict) or not isinstance(source.get('source_call_id'), str):
            raise CanaryBatchError(error)
        source_identity = terms['exact_model_identity']
        proof = {}
        if registered:
            original = source.get('source_binding_revision')
            grant_id = source.get('source_model_grant_ref')
            if (type(original) is not int or not 1 <= original < revision or not isinstance(grant_id, str)
                    or not grant_id):
                raise CanaryBatchError(error)
            source_identity = _proxy_identity(registered, original, model)
            proof = dict(source_binding_revision=original, source_model_grant_ref=grant_id)
        old = db.execute("""SELECT c.project_id, c.canary_batch_id, c.reserved_amount, c.session_id, c.dispatched_at, c.outcome
              FROM conversation_model_calls c JOIN conversation_canary_batches b ON b.batch_id=c.canary_batch_id
              JOIN projects p ON p.project_id=c.project_id AND p.user_ref=c.user_id
              WHERE c.call_id=? AND c.user_id=? AND c.exact_model_identity=?
                AND c.metering_kind=? AND c.currency IS ? AND c.call_stage='planner'
                AND c.status='unknown' AND c.dispatched_at IS NOT NULL AND c.settled_at<=?
                AND c.actual_cost IS NULL AND c.normalized_usage IS NULL
                AND b.status='closed' AND b.batch_id<>? AND b.user_id=c.user_id
                AND b.project_id=c.project_id AND b.exact_model_identity=c.exact_model_identity
                AND b.metering_kind=c.metering_kind AND b.currency IS c.currency
                AND p.sensitivity='standard' AND (p.project_id=? OR p.status='archived')""",
                         (source['source_call_id'], batch['user_id'], source_identity,
                          terms['metering_kind'], terms['currency'], receipt['confirmed_at'],
                          batch['batch_id'], batch['project_id'])).fetchone()
        if (not old or source != dict(target, batch_grant_ref=batch['authorization_ref'],
                source_call_id=source['source_call_id'], source_batch_id=old['canary_batch_id'],
                source_project_id=old['project_id'], source_reserved_amount=old['reserved_amount'], **proof)
                or source['source_call_id'] in calls):
            raise CanaryBatchError(error)
        if registered:
            if old['outcome'] != 'failed' or not _original_proxy_grant(
                    db, grant_id, batch['user_id'], original, current_scope, old['dispatched_at']):
                raise CanaryBatchError(error)
            if (old['project_id'] == batch['project_id']
                    and old['session_id'] == decision_session(parent, batch['user_id'], batch['project_id'])):
                resumed_call = True
        calls.append(source['source_call_id'])
    if registered:
        outstanding = db.execute("SELECT call_id FROM conversation_model_calls WHERE metering_kind=? AND status='unknown'",
                                 (SUBSCRIPTION_CALLS,)).fetchall()
        if not resumed_call or set(calls) != {row[0] for row in outstanding}:
            raise CanaryBatchError(error)
    return tuple(calls)


def _batch_acknowledgement(db, batch, stamp):
    if batch['metering_kind'] == SUBSCRIPTION_CALLS:
        return _subscription_acknowledgement(db, batch, stamp)
    # Existing money batches need no recovery Grant and cannot skip unresolved calls.
    if not db.execute('SELECT 1 FROM automation_grants WHERE grant_id=? AND workflow_id=?',
                      (batch['authorization_ref'], DEEPSEEK_RECOVERY_GRANT)).fetchone():
        return ()
    terms = {k: batch[k] for k in _BATCH_TERMS}
    grant = _active_grant(db, batch['authorization_ref'], batch['user_id'], terms, stamp,
                          DEEPSEEK_RECOVERY_GRANT)
    if (grant and batch['project_id'] is not None and batch['currency'] == 'USD'
            and batch['max_calls'] <= 2):
        scope = json.loads(grant['scope_json'])
        if isinstance(scope, dict) and 'historical_risk_receipts' in scope:
            return _history_receipts(db, batch, grant, scope, stamp)
        old_call = scope.get('acknowledged_unknown_call_id') if isinstance(scope, dict) else None
        pair = scope.get('acknowledged_unknown_call_ids') if isinstance(scope, dict) else None
        if isinstance(old_call, str) and old_call and scope == dict(
                terms, batch_id=batch['batch_id'], acknowledged_unknown_call_id=old_call):
            call_ids = (old_call,)
        elif (isinstance(pair, list) and len(pair) == 2 and pair[0] != pair[1]
              and all(isinstance(i, str) and i for i in pair)
              and scope == dict(terms, batch_id=batch['batch_id'], acknowledged_unknown_call_ids=pair)):
            call_ids = tuple(pair)
        else:
            raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
        if all(db.execute("""SELECT 1 FROM conversation_model_calls c
                    JOIN conversation_canary_batches b ON b.batch_id=c.canary_batch_id
                    WHERE c.call_id=? AND c.user_id=? AND c.project_id=? AND c.exact_model_identity=?
                      AND c.metering_kind='money' AND c.currency='USD' AND c.status='unknown'
                      AND (? = 1 OR c.call_stage='planner')
                      AND c.dispatched_at IS NOT NULL AND c.settled_at<=?
                      AND b.status='closed' AND b.batch_id<>? AND b.metering_kind=c.metering_kind
                      AND b.user_id=c.user_id AND b.project_id=c.project_id
                      AND b.exact_model_identity=c.exact_model_identity AND b.currency=c.currency""",
                    (call_id, batch['user_id'], batch['project_id'], batch['exact_model_identity'],
                     len(call_ids), grant['confirmed_at'], batch['batch_id'])).fetchone() for call_id in call_ids):
            return call_ids
    raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')


def _subscription_acknowledgement(db, batch, stamp):
    """Owner-confirmed exceptions for explicit historical calls and one new batch."""
    terms = {k: batch[k] for k in _BATCH_TERMS}
    grant = _active_grant(db, batch['authorization_ref'], batch['user_id'], terms, stamp,
                          SUBSCRIPTION_BATCH_GRANT)
    if grant:
        scope = json.loads(grant['scope_json'])
        if isinstance(scope, dict) and 'historical_risk_receipts' in scope:
            return _history_receipts(db, batch, grant, scope, stamp)
        if batch['project_id'] is None:
            if batch['max_calls'] == 1 and scope == dict(terms, purpose=GMAIL_SELECTION_PURPOSE):
                return ()
            raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
        if scope == terms:
            return ()
        if isinstance(scope, dict) and batch['max_calls'] <= 2:
            single = scope.get('acknowledged_unknown_call_id')
            listed = scope.get('acknowledged_unknown_call_ids')
            historical_identity = batch['exact_model_identity']
            if 'successor_model_grant_ref' in scope:
                revision = scope.get('previous_binding_revision')
                successor = scope['successor_model_grant_ref']
                if (scope != dict(terms, batch_id=batch['batch_id'], acknowledged_unknown_call_ids=listed,
                                  previous_binding_revision=revision, successor_model_grant_ref=successor)
                        or not isinstance(listed, list) or not listed
                        or not all(isinstance(i, str) and i for i in listed) or len(set(listed)) != len(listed)):
                    raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
                historical_identity = _previous_proxy_identity(db, batch, successor, revision, stamp)
                call_ids = tuple(listed)
            elif isinstance(single, str) and single and scope == dict(
                    terms, batch_id=batch['batch_id'], acknowledged_unknown_call_id=single):
                call_ids = (single,)
            elif (isinstance(listed, list) and len(listed) == 2
                    and all(isinstance(call_id, str) and call_id for call_id in listed)
                    and listed[0] != listed[1] and scope == dict(
                        terms, batch_id=batch['batch_id'], acknowledged_unknown_call_ids=listed)):
                call_ids = tuple(listed)
            else:
                raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
            if all(db.execute("""SELECT 1 FROM conversation_model_calls c
                    JOIN conversation_canary_batches b ON b.batch_id=c.canary_batch_id
                    WHERE c.call_id=? AND c.user_id=? AND c.project_id=? AND c.exact_model_identity=?
                      AND c.metering_kind=? AND c.status='unknown' AND c.dispatched_at IS NOT NULL
                      AND c.settled_at<=? AND b.status='closed' AND b.batch_id<>?
                      AND b.user_id=c.user_id AND b.project_id=c.project_id
                      AND b.exact_model_identity=c.exact_model_identity AND b.metering_kind=c.metering_kind""",
                    (call_id, batch['user_id'], batch['project_id'], historical_identity,
                     SUBSCRIPTION_CALLS, grant['confirmed_at'], batch['batch_id'])).fetchone()
                   for call_id in call_ids):
                return call_ids
    raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')


def _previous_proxy_identity(db, batch, successor, revision, stamp):
    from runtime.credentials.local_proxy import verified_successor_use

    model = batch['exact_model_identity'].rpartition('|')[0]
    try:
        use = verified_successor_use(db, successor, batch['user_id'], model, revision, datetime.fromisoformat(stamp))
    except ValueError as exc:
        raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED') from exc

    if not model or batch['exact_model_identity'] != _proxy_identity(use, revision + 1, model):
        raise CanaryBatchError('CANARY_BATCH_NOT_ADMITTED')
    return _proxy_identity(use, revision, model)


def _proxy_identity(use, revision, model):
    from runtime.credentials.local_proxy import PROXY_ENDPOINT
    from runtime.credentials.model_transport import broker_binding_identity
    return model_route_identity(model, use.provider, PROXY_ENDPOINT, model, broker_binding_identity(use, revision))


def activate_budget(db, authorization_ref, now):
    """Materialize exact terms from an existing bounded authorization; never issue a Grant.

    There is deliberately no channel command to provision these authorizations.
    The local fixture supplies synthetic confirmed Grant records.
    """
    stamp = utc_text(now)
    with transaction(db):
        grant = db.execute('SELECT user_ref,scope_json FROM automation_grants WHERE grant_id=?',
                           (authorization_ref,)).fetchone()
        if not grant:
            raise ValueError('explicit conversation budget authorization required')
        user, terms = grant['user_ref'], json.loads(grant['scope_json'])
        mode = terms.get('metering_kind', MONEY) if isinstance(terms, dict) else None
        keys = _TERMS + ('metering_kind',) if mode == SUBSCRIPTION_CALLS else _TERMS
        if mode not in (MONEY, SUBSCRIPTION_CALLS) or not isinstance(terms, dict) or set(terms) != set(keys):
            raise ValueError('exact conversation budget terms required')
        project = terms['project_id']
        if (terms['scope_type'] != ('user' if project is None else 'project')
                or not isinstance(terms['exact_model_identity'], str) or not terms['exact_model_identity']
                or type(terms['max_calls']) is not int or terms['max_calls'] <= 0
                or type(terms['version']) is not int or terms['version'] <= 0):
            raise ValueError('invalid conversation budget terms')
        for key in ('starts_at', 'expires_at'):
            if utc_text(datetime.fromisoformat(terms[key])) != terms[key]:
                raise ValueError('canonical UTC budget window required')
        if mode == SUBSCRIPTION_CALLS:
            valid_limits = all(terms[k] is None for k in ('max_per_call_amount', 'max_window_amount', 'currency'))
        else:
            valid_limits = (_currency(terms['currency'])
                and all(terms[k] == format(_money(terms[k]), 'f') for k in ('max_per_call_amount', 'max_window_amount'))
                and 0 < _money(terms['max_per_call_amount']) <= _money(terms['max_window_amount']))
        if not valid_limits or not _grant_matches(db, authorization_ref, user, terms, stamp):
            raise ValueError('bounded active conversation budget authorization required')
        if project is not None and not db.execute(
                "SELECT 1 FROM projects WHERE project_id=? AND user_ref=? AND status='active'",
                (project, user)).fetchone():
            raise ValueError('active owned budget project required')
        if db.execute("""SELECT 1 FROM conversation_model_budgets WHERE user_id=? AND project_id IS ?
                         AND exact_model_identity=? AND starts_at<? AND expires_at>?""",
                      (user, project, terms['exact_model_identity'], terms['expires_at'], terms['starts_at'])).fetchone():
            raise ValueError('conversation budget window overlaps')
        budget_id = uuid4().hex
        db.execute(f"""INSERT INTO conversation_model_budgets
            (budget_id,user_id,{','.join(keys)},authorization_ref,status,created_at,updated_at)
            VALUES (?, ?, {','.join('?' for _ in keys)}, ?, 'active', ?, ?)""",
                   (budget_id, user, *(terms[k] for k in keys), authorization_ref, stamp, stamp))
        return budget_id


class ConversationBudget:
    """One authenticated claimed turn; owns the caller connection, never the Provider thread."""
    def __init__(self, db, *, turn, session_id, project_id, model, batch_id=None):
        self.db, self.turn, self.session_id, self.project_id, self.model = db, turn, session_id, project_id, model
        self.batch_id = batch_id
        from runtime.harness.llm_client import OpenAICompatibleProvider, ProxyCallCountConfig
        self.proxy_call_count = (type(model.provider) is OpenAICompatibleProvider
                                 and type(model.provider.conversation_config) is ProxyCallCountConfig)
        self.proxy_failure = None
        self.metering_kind = (SUBSCRIPTION_CALLS if self.proxy_call_count
                              or getattr(model.provider, 'subscription_mock', False) else MONEY)
        self.user = turn.user_ref
        self.identity = project_model_identity(model)
        self.ordinal = 0
        self.denied = False

    def _deny(self, reason):
        self.denied = True
        raise LLMClientError(reason)

    def cost_bound(self, prompt, schema, max_output_tokens):
        if self.metering_kind == SUBSCRIPTION_CALLS:
            from runtime.cli.mock_runtime import SubscriptionMockProvider
            if ((not self.proxy_call_count and type(self.model.provider) is not SubscriptionMockProvider)
                    or self.model.provider_id != 'local-proxy' or not self.batch_id
                    or not self.model.conversation_budget_required):
                self._deny('SUBSCRIPTION_BOUND_CLI_REQUIRED')
            from runtime.harness.llm_client import GMAIL_SELECTION_SCHEMA
            self._check_subscription_stage(schema is GMAIL_SELECTION_SCHEMA)
            if self.proxy_call_count:
                try:
                    self.model.provider.conversation_config.validate(self.model.provider.endpoint)
                except ValueError:
                    self._deny('SUBSCRIPTION_ROUTE_INACTIVE')
            return None, None
        # Amount-based clients still require a positive quote.
        quote = getattr(self.model.provider, 'cost_bound', None)
        try:
            bound = quote(prompt, schema, max_output_tokens=max_output_tokens) if callable(quote) else None
            if (not isinstance(bound, dict) or set(bound) != {'amount', 'currency', 'basis'}
                    or not _currency(bound['currency']) or not isinstance(bound['basis'], str)
                    or not bound['basis'].strip() or not (0 < _money(bound['amount']))):
                raise ValueError('positive bounded cost required')
            return _money(bound['amount']), bound['currency']
        except Exception:
            self._deny('MODEL_COST_BOUND_REQUIRED')

    def _check_subscription_stage(self, gmail_selection):
        if gmail_selection:
            from runtime.credentials.local_proxy import PROXY_ENDPOINT
            if (self.proxy_call_count and self.project_id is None and self.turn.channel == 'wecom'
                    and self.model.provider.endpoint == PROXY_ENDPOINT and self.model.model_id == 'gpt-6-luna'
                    and self.model.provider.conversation_config.transport.use.account_ref == 'cliproxyapi-8317-shared-pool'):
                return
        elif self.project_id is not None and (not self.proxy_call_count or self.turn.channel == 'cli'):
            return
        self._deny('SUBSCRIPTION_BOUND_CLI_REQUIRED')

    def _check_identity(self, *, uses_history):
        turn = self.turn
        if self.session_id != decision_session(turn.session_id, self.user, self.project_id):
            self._deny('CONVERSATION_IDENTITY_CHANGED')
        if not self.db.execute("""SELECT 1 FROM conversation_messages m
                JOIN conversation_sessions s USING(channel,conversation_ref,sender_ref)
                JOIN harness_sessions h ON h.session_id=? AND h.user_ref=s.user_ref
                WHERE m.channel=? AND m.sender_ref=? AND m.conversation_ref=? AND m.message_id=?
                  AND m.status='processing' AND s.harness_session_ref=? AND s.user_ref=?""",
                (self.session_id, turn.channel, turn.sender_ref, turn.conversation_ref,
                 turn.message_id, turn.session_id, self.user)).fetchone():
            self._deny('CONVERSATION_IDENTITY_CHANGED')
        scope = ScopeStore(self.db)
        project = scope.current(self.user)
        if ((project.project_id if project else None) != self.project_id
                or project_model_identity(self.model) != self.identity):
            self._deny('MODEL_SCOPE_CHANGED')
        if project:
            if not scope.model_access_active(self.user, self.project_id, self.identity):
                self._deny('PROJECT_MODEL_ACCESS_REQUIRED')
        elif not PersonalPrimaryAccess(self.db).active(self.user, route_key(self.model)):
            self._deny('PERSONAL_MODEL_ACCESS_REQUIRED')
        if uses_history and not ConversationAccess(self.db).active(
                self.user, turn.session_id, self.project_id, self.model):
            self._deny('CONVERSATION_HISTORY_ACCESS_REQUIRED')

    def _policy(self, project, stamp):
        rows = self.db.execute("""SELECT * FROM conversation_model_budgets WHERE user_id=?
            AND project_id IS ? AND exact_model_identity=? AND starts_at<=? AND expires_at>?
            AND status='active'""", (self.user, project, self.identity, stamp, stamp)).fetchall()
        keys = _TERMS + ('metering_kind',) if self.metering_kind == SUBSCRIPTION_CALLS else _TERMS
        if (len(rows) != 1 or rows[0]['metering_kind'] != self.metering_kind or not _grant_matches(
                self.db, rows[0]['authorization_ref'], self.user, {k: rows[0][k] for k in keys}, stamp)):
            self._deny('ACTIVE_CONVERSATION_BUDGET_REQUIRED')
        return rows[0]

    def _check_capacity(self, policy, reserved, currency, *, project=False):
        if (currency != policy['currency']
                or (self.metering_kind == MONEY and reserved > _money(policy['max_per_call_amount']))):
            self._deny('MODEL_CALL_COST_LIMIT')
        column = 'project_budget_id' if project else 'user_budget_id'
        rows = self.db.execute(f'SELECT actual_cost FROM conversation_model_calls WHERE {column}=?',
                               (policy['budget_id'],)).fetchall()
        with localcontext() as ctx:
            ctx.prec = 80
            if (len(rows) >= policy['max_calls'] or
                    (self.metering_kind == MONEY and
                     sum((_money(r['actual_cost']) for r in rows), reserved) > _money(policy['max_window_amount']))):
                self._deny('MODEL_WINDOW_LIMIT')

    def _check_unresolved(self, acknowledged_calls=(), dispatch_call=None):
        # Still check across all budget windows and projects for the exact model.
        excluded = (*acknowledged_calls, dispatch_call) if dispatch_call is not None else acknowledged_calls
        exclusions = ' AND (call_id IS NULL OR call_id NOT IN (SELECT value FROM json_each(?)))'
        encoded_ids = json.dumps(excluded)
        for row in self.db.execute(f"""SELECT status,actual_cost,reserved_amount,metering_kind
                FROM conversation_model_calls WHERE user_id=? AND exact_model_identity=?{exclusions}""",
                (self.user, self.identity, encoded_ids)):
            if (row['status'] != 'known' or row['metering_kind'] != self.metering_kind or
                    (self.metering_kind == MONEY and _money(row['actual_cost']) > _money(row['reserved_amount']))):
                self._deny('MODEL_COST_UNRESOLVED_OR_BOUND_BREACH')
        if self.metering_kind == SUBSCRIPTION_CALLS and self.db.execute(f"""SELECT 1
                FROM conversation_model_calls WHERE metering_kind=? AND status<>'known'{exclusions} LIMIT 1""",
                (SUBSCRIPTION_CALLS, encoded_ids)).fetchone():
            self._deny('SUBSCRIPTION_UNRESOLVED_CALL')

    def _check_recovery_turn(self, acknowledged_calls, stage):
        if self.metering_kind == SUBSCRIPTION_CALLS:
            from runtime.credentials.local_proxy import PROXY_ENDPOINT
            if (not self.proxy_call_count or self.turn.channel != 'cli'
                    or self.model.provider.endpoint != PROXY_ENDPOINT):
                self._deny('SUBSCRIPTION_ACKNOWLEDGEMENT_ROUTE_MISMATCH')
            single_turn_required = 'SUBSCRIPTION_ACKNOWLEDGEMENT_SINGLE_TURN_REQUIRED'
            grant = self.db.execute("""SELECT g.scope_json FROM conversation_canary_batches b
                JOIN automation_grants g ON g.grant_id=b.authorization_ref WHERE b.batch_id=?""",
                                    (self.batch_id,)).fetchone()
            if grant:
                parent = json.loads(grant[0]).get('resume_session_id')
                if parent is not None and parent != self.turn.session_id:
                    self._deny(single_turn_required)
        else:
            from runtime.credentials.deepseek import ENDPOINT, MODEL
            config = getattr(self.model.provider, 'conversation_config', None)
            if (self.turn.channel != 'cli' or self.model.provider_id != 'deepseek'
                    or self.model.model_id != MODEL or self.model.provider.endpoint != ENDPOINT
                    or getattr(config, 'flash_pricing', None) is None):
                self._deny('DEEPSEEK_ACKNOWLEDGEMENT_ROUTE_MISMATCH')
            single_turn_required = 'DEEPSEEK_ACKNOWLEDGEMENT_SINGLE_TURN_REQUIRED'
        old_turn = any(self.db.execute('SELECT 1 FROM conversation_model_calls WHERE call_id=? AND turn_id=?',
                                       (call_id, self.turn.turn_id)).fetchone() for call_id in acknowledged_calls)
        prior = self.db.execute("""SELECT turn_id,call_stage,status FROM conversation_model_calls
            WHERE canary_batch_id=?""", (self.batch_id,)).fetchall()
        expected = [] if stage == 'planner' else [(self.turn.turn_id, 'planner', 'known')]
        if stage not in ('planner', 'answer') or old_turn or [tuple(row) for row in prior] != expected:
            self._deny(single_turn_required)

    def _batch(self, reserved, currency, now, *, dispatch_call_id=None):
        batch = canary_batch_capacity(self.db, self.batch_id, reserved, currency, now,
                                      dispatch_call_id=dispatch_call_id, metering_kind=self.metering_kind)
        if (batch['user_id'], batch['project_id'], batch['exact_model_identity']) != (
                self.user, self.project_id, self.identity):
            self._deny('CANARY_BATCH_IDENTITY_CHANGED')
        return batch

    def reserve_model(self, run, token, now, provider_id, model_id):
        if self.db.in_transaction or (provider_id, model_id) != (self.model.provider_id, self.model.model_id):
            self._deny('MODEL_BUDGET_CONTEXT_INVALID')
        reserved, currency, stage, uses_history = run
        stamp = utc_text(now)
        self.ordinal += 1
        call = uuid4().hex
        try:
            with transaction(self.db):
                self._check_identity(uses_history=uses_history)
                user = self._policy(None, stamp)
                project = self._policy(self.project_id, stamp) if self.project_id is not None else None
                acknowledged_calls = ()
                if self.batch_id is not None:
                    if self.metering_kind == SUBSCRIPTION_CALLS:
                        self._check_subscription_stage(stage == 'gmail_selection')
                    acknowledged_calls = self._batch(reserved, currency, now)['acknowledged_unknown_call_ids']
                    if acknowledged_calls:
                        self._check_recovery_turn(acknowledged_calls, stage)
                self._check_unresolved(acknowledged_calls)
                self._check_capacity(user, reserved, currency)
                if project is not None:
                    self._check_capacity(project, reserved, currency, project=True)
                self.db.execute("""INSERT INTO conversation_model_calls
                    (call_id,user_budget_id,project_budget_id,user_id,project_id,session_id,turn_id,call_ordinal,
                     call_stage,exact_model_identity,reserved_amount,currency,status,created_at,reserved_at,canary_batch_id,metering_kind)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'reserved',?,?,?,?)""",
                    (call, user['budget_id'], project['budget_id'] if project else None, self.user,
                     self.project_id, self.session_id, self.turn.turn_id, self.ordinal,
                     stage, self.identity, None if reserved is None else format(reserved, 'f'),
                     currency, stamp, stamp, self.batch_id, self.metering_kind))
        except CanaryBatchError:
            if self.proxy_call_count:
                self.denied = True
            raise
        except sqlite3.Error:
            self._deny('MODEL_BUDGET_RESERVATION_FAILED')
        return call

    def mark_dispatched(self, call, now, *, uses_history):
        if self.db.in_transaction:
            self._deny('MODEL_BUDGET_CONTEXT_INVALID')
        stamp = utc_text(now)
        with transaction(self.db):
            self._check_identity(uses_history=uses_history)
            user = self._policy(None, stamp)
            project = self._policy(self.project_id, stamp) if self.project_id is not None else None
            if self.batch_id is not None:
                batch = self._batch('0' if self.metering_kind == MONEY else None, user['currency'], now,
                                    dispatch_call_id=call)
                self._check_unresolved(batch['acknowledged_unknown_call_ids'], call)
            if self.db.execute("""UPDATE conversation_model_calls SET dispatched_at=? WHERE call_id=?
                    AND user_budget_id=? AND project_budget_id IS ? AND status='reserved' AND dispatched_at IS NULL""",
                    (stamp, call, user['budget_id'], project['budget_id'] if project else None)).rowcount != 1:
                self._deny('MODEL_CALL_NOT_RESERVED')

    def finish_model(self, call_id, cost, currency, now, *, usage=None, outcome='unknown'):
        with transaction(self.db):
            row = self.db.execute("SELECT currency,metering_kind,dispatched_at FROM conversation_model_calls WHERE call_id=? AND status='reserved'",
                                  (call_id,)).fetchone()
            if not row:
                return
            if row['metering_kind'] == SUBSCRIPTION_CALLS:
                actual = None
                usage_json = json.dumps(usage) if valid_subscription_usage(usage) else None
                known = bool(row['dispatched_at'] and outcome == 'completed' and usage_json
                             and cost is None and currency is None)
            else:
                try:
                    actual = str(_money(cost)) if currency == row['currency'] and outcome != 'timeout' else None
                except (ValueError, ArithmeticError):
                    actual = None
                known, usage_json = actual is not None, normalized_model_usage(usage)
            self.db.execute("""UPDATE conversation_model_calls SET status=?,actual_cost=?,normalized_usage=?,
                outcome=?,settled_at=? WHERE call_id=?""", ('known' if known else 'unknown', actual,
                usage_json, outcome, utc_text(now), call_id))


def valid_subscription_usage(usage):
    """Validated Chat Completions Usage for a subscription proxy batch."""
    return subscription_usage_failure(usage) is None


def subscription_usage_failure(usage):
    """Return the first failed rule without including any response values."""
    totals = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    cache_write_aliases = ('cache_write_tokens', 'cached_creation_tokens')
    details = {'prompt_tokens_details': ('cached_tokens', 'prompt_tokens', cache_write_aliases),
               'completion_tokens_details': ('reasoning_tokens', 'completion_tokens', ())}
    if usage is None:
        return 'missing'
    if not isinstance(usage, dict):
        return 'not_object'
    for field in totals:
        if field not in usage:
            return 'missing_' + field
    if not usage.keys() <= set(totals) | details.keys():
        return 'extra_fields'
    for field in totals:
        if type(usage[field]) is not int or usage[field] < 0:
            return 'invalid_' + field
    if usage['total_tokens'] != usage['prompt_tokens'] + usage['completion_tokens']:
        return 'total_mismatch'
    for field, (required, parent, optional) in details.items():
        if field in usage:
            data = usage[field]
            if not isinstance(data, dict):
                return 'not_object_' + field
            if required not in data:
                return 'missing_' + required
            counters = (required, *optional)
            if not data.keys() <= set(counters):
                return 'extra_fields_' + field
            for counter in counters:
                if counter in data and (type(data[counter]) is not int or not 0 <= data[counter] <= usage[parent]):
                    return 'invalid_' + counter
            # CLIProxyAPI's Codex translator emits two names for one cache write count.
            if optional and all(alias in data for alias in optional) and data[optional[0]] != data[optional[1]]:
                return 'cache_write_alias_mismatch'
    return None
