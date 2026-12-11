"""Foreground model selection and read-only reporting from the existing ledger."""
from dataclasses import replace
from decimal import Decimal, InvalidOperation
import json
import re

from runtime.conversation.gateway import conversation_turn_id


_SWITCH = re.compile(r'(?:请(?:帮我)?\s*)?切(?:换)?(?:回|到|至|为)\s*(CLIProxyAPI|DeepSeek)[。！!]?$', re.I)


def requested_model(text):
    match = _SWITCH.fullmatch(text.strip())
    if match:
        return 'DeepSeek' if match[1].lower() == 'deepseek' else 'CLIProxyAPI'
    return None


def create_deepseek_client(settings, user, credential_session, tokenizer, assistant_root, *, flash_pricing=None):
    from runtime.conversation.wecom_dev import canary_model_client
    from runtime.harness.assistant_instructions import load_snapshot
    if (not isinstance(settings, dict) or settings.get('CANARY_PROVIDER_ID') != 'deepseek'
            or settings.get('CANARY_LOCAL_USER_REF') != user):
        raise ValueError('explicit DeepSeek binding for this CLI user required')
    client = canary_model_client(settings, credential_session=credential_session, tokenizer=tokenizer,
                                 assistant_snapshot=load_snapshot(assistant_root), flash_pricing=flash_pricing)
    return replace(client, require_verified_money_reply=True)


class DeepSeekTokenizerRequired(ValueError):
    pass


def create_standalone_deepseek_client(settings, user, db, db_path, secret_directory, tokenizer, assistant_root,
                                      *, tokenizer_path=None):
    from runtime.conversation.model_settings import load_canary_settings
    from runtime.conversation.wecom_dev import canary_model_binding
    from runtime.credentials.deepseek import deepseek_credential_session
    config = load_canary_settings(settings)
    if (settings.get('CANARY_PROVIDER_ID') != 'deepseek' or settings.get('CANARY_LOCAL_USER_REF') != user
            or not secret_directory.is_dir()):
        raise ValueError('explicit DeepSeek binding and existing Broker store required')
    _, use = canary_model_binding(config)
    session = deepseek_credential_session(db, db_path, secret_directory, use, config.binding_revision)
    if tokenizer_path is not None:
        from runtime.cli.deepseek_tokenizer import DeepSeekV4Tokenizer
        if config.tokenizer_version != DeepSeekV4Tokenizer.version:
            raise DeepSeekTokenizerRequired('CANARY_TOKENIZER_VERSION must match the pinned DeepSeek V4 tokenizer')
        try:
            tokenizer = DeepSeekV4Tokenizer(tokenizer_path)
        except (OSError, ValueError, ImportError):
            raise DeepSeekTokenizerRequired('cannot load the pinned DeepSeek V4 tokenizer file or dependency') from None
    if (not config.tokenizer_version or getattr(tokenizer, 'version', None) != config.tokenizer_version
            or not callable(getattr(tokenizer, 'count', None))):
        raise DeepSeekTokenizerRequired('DeepSeek requires an approved tokenizer matching CANARY_TOKENIZER_VERSION')
    from runtime.harness.deepseek_pricing import DeepSeekFlashPricing
    return create_deepseek_client(settings, user, session, tokenizer, assistant_root,
                                  flash_pricing=DeepSeekFlashPricing.from_settings(settings))


def turn_usage(db, user, sender, message_id):
    return turn_metering(db, user, sender, message_id)[0]


def turn_metering(db, user, sender, message_id):
    rows = db.execute("""SELECT call_stage, status, outcome, normalized_usage, actual_cost, currency
        FROM conversation_model_calls WHERE user_id=? AND turn_id=? AND dispatched_at IS NOT NULL
        ORDER BY call_ordinal""", (user, conversation_turn_id('cli', sender, message_id))).fetchall()
    if not rows:
        return '', None
    total = [0, 0]
    costs = []
    unknown = False
    lines = []

    def display(prompt, completion):
        return f'输入 {prompt} · 输出 {completion} · 共 {prompt + completion} Token'

    for row in rows:
        try:
            usage = json.loads(row['normalized_usage'] or '{}')
        except (ValueError, TypeError):
            usage = {}
        if not isinstance(usage, dict):
            usage = {}
        prompt, completion = usage.get('prompt_tokens'), usage.get('completion_tokens')
        stage = {'planner': 'Planner', 'answer': 'Answer'}.get(row['call_stage'], row['call_stage'])
        if (row['status'] == 'known' and row['outcome'] == 'completed'
                and type(prompt) is int and type(completion) is int and min(prompt, completion) >= 0
                and prompt + completion == usage.get('total_tokens')):
            lines.append(f'Usage {stage}：{display(prompt, completion)}')
            total[0] += prompt
            total[1] += completion
            if row['currency'] == 'USD' and row['actual_cost'] is not None:
                try:
                    amount = Decimal(row['actual_cost'])
                    if amount.is_finite() and amount >= 0:
                        costs.append(amount)
                except (InvalidOperation, ValueError):
                    pass
        else:
            lines.append(f'Usage {stage}：不可核验')
            unknown = True
    lines.append('本轮 Usage 合计：' + ('不可核验' if unknown else display(*total)))
    cost = float(sum(costs)) if len(costs) == len(rows) else None
    event = dict(type='usage_unknown') if unknown else dict(type='usage', inputTokens=total[0], outputTokens=total[1], cost=cost)
    return '\n'.join(lines), event
