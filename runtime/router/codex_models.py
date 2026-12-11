"""Choose an execution model from the reviewed standalone Codex CLI's account catalog."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess


def _choices(models):
    # The CLI expands instructions in its output. Compare only selection fields.
    return sorted((item['priority'], item['slug'], item['visibility']) for item in models)


def _account_choices(executable, version):
    # 'debug models' may succeed with bundled defaults after a refresh failure.
    # Only a matching account catalog inside Codex's own five-minute TTL is usable.
    result = subprocess.run([str(executable), 'debug', 'models'], capture_output=True,
                            encoding='utf-8', timeout=10, check=True)
    choices = _choices(json.loads(result.stdout)['models'])
    codex_dir = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    with (codex_dir / 'models_cache.json').open(encoding='utf-8') as stream:
        receipt = json.load(stream)
    age = datetime.now(timezone.utc) - datetime.fromisoformat(receipt['fetched_at'])
    if (not receipt.get('identity') or receipt['client_version'] != version
            or choices != _choices(receipt['models'])
            or not timedelta(0) <= age <= timedelta(minutes=5)):
        raise ValueError('account catalog mismatch')
    return [slug for _, slug, visibility in choices if visibility == 'list'
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', slug)]


def resolve_execution_model(executable, preferred, *, version):
    # Desktop and standalone Codex share this cache. Allow one metadata refresh
    # if the other client replaced it between the command and the receipt read.
    for attempt in range(2):
        try:
            visible = _account_choices(executable, version)
            break
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as exc:
            if attempt:
                raise ValueError('无法核对独立 Codex 当前账户的模型目录。请检查 Codex 登录和连接后重新预览。') from exc
    if preferred is None and visible:
        return visible[0]
    if preferred in visible:
        return preferred
    raise ValueError('独立 Codex 账户目录中没有可选的执行模型，请核对 [task] execution_model 后重新预览。')
