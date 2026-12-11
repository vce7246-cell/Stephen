"""Optional local model settings for the WeCom development listener."""

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


MODEL_KEYS = frozenset({
    "STEPHEN_ASSISTANT_ROOT", "PLANNER_MODEL", "RESPONSE_MODEL", "STEPHEN_PRIMARY_ENDPOINT",
    "STEPHEN_PRIMARY_API_KEY", "STEPHEN_FALLBACK_PROVIDER_ID",
    "STEPHEN_FALLBACK_MODEL", "STEPHEN_FALLBACK_ENDPOINT",
    "STEPHEN_FALLBACK_API_KEY", "STEPHEN_FALLBACK_APPROVAL",
    "CANARY_PROVIDER_ID", "CANARY_MODEL", "CANARY_ENDPOINT",
    "CANARY_CREDENTIAL_REF", "CANARY_ACCOUNT_REF", "CANARY_CLIENT_BINDING_REF",
    "CANARY_LOCAL_USER_REF",
    "CANARY_BINDING_REVISION",
    "CANARY_MODEL_GRANT_REF", "CANARY_CURRENCY", "CANARY_INPUT_PRICE_PER_TOKEN",
    "CANARY_OUTPUT_PRICE_PER_TOKEN", "CANARY_PRICE_SOURCE",
    "CANARY_PRICING_AUTHORIZATION_REF", "CANARY_STARTS_AT", "CANARY_EXPIRES_AT",
    "CANARY_MAX_INPUT_TOKENS", "CANARY_MAX_OUTPUT_TOKENS",
    "CANARY_TOKENIZER_VERSION",
})


@dataclass(frozen=True)
class CanaryModelSettings:
    provider_id: str
    model: str
    endpoint: str
    credential_ref: str
    local_user_ref: str
    binding_revision: int
    account_ref: str
    client_binding_ref: str
    model_grant_ref: str
    currency: str
    input_price_per_token: str
    output_price_per_token: str
    price_source: str
    pricing_authorization_ref: str
    starts_at: datetime
    expires_at: datetime
    max_input_tokens: int
    max_output_tokens: int
    tokenizer_version: str = ""


_CANARY_FIELDS = (
    "CANARY_MODEL", "CANARY_ENDPOINT", "CANARY_CREDENTIAL_REF",
    "CANARY_ACCOUNT_REF", "CANARY_CLIENT_BINDING_REF", "CANARY_LOCAL_USER_REF", "CANARY_BINDING_REVISION", "CANARY_MODEL_GRANT_REF",
    "CANARY_CURRENCY", "CANARY_INPUT_PRICE_PER_TOKEN", "CANARY_OUTPUT_PRICE_PER_TOKEN",
    "CANARY_PRICE_SOURCE", "CANARY_PRICING_AUTHORIZATION_REF", "CANARY_STARTS_AT",
    "CANARY_EXPIRES_AT", "CANARY_MAX_INPUT_TOKENS", "CANARY_MAX_OUTPUT_TOKENS",
)


def _canary_time(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("valid canary time required") from exc
    if stamp.tzinfo is None:
        raise ValueError("canary time must include timezone")
    return stamp.astimezone(timezone.utc)


def load_canary_settings(values: dict[str, str]) -> CanaryModelSettings:
    """Parse one explicit binding. Only the provider selector defaults to CLIProxyAPI."""
    if not isinstance(values, dict) or not any(key in values for key in _CANARY_FIELDS):
        raise ValueError("explicit canary settings required")
    missing = [key for key in _CANARY_FIELDS if not str(values.get(key, "")).strip()]
    if missing:
        raise ValueError("complete canary settings required: " + ",".join(missing))
    provider = values.get("CANARY_PROVIDER_ID", "local-proxy").strip().lower()
    model, endpoint = values["CANARY_MODEL"].strip(), values["CANARY_ENDPOINT"].strip()
    if provider == "local-proxy":
        target = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1/chat/completions", endpoint)
        if target is None or int(target[1]) > 65535:
            raise ValueError("CLIProxyAPI requires an explicit IPv4 loopback Chat Completions endpoint")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
            raise ValueError("CLIProxyAPI requires one explicit model alias")
    elif provider == "deepseek":
        if model != "deepseek-flash":
            raise ValueError("canary model must be deepseek-flash")
        if endpoint != "https://api.deepseek.com":
            raise ValueError("canary endpoint must be the approved DeepSeek endpoint")
    else:
        raise ValueError("canary provider must be local-proxy or deepseek")
    currency = values["CANARY_CURRENCY"].strip()
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or not currency.isupper():
        raise ValueError("canary currency must be an uppercase ISO-like code")
    try:
        binding_revision = int(values["CANARY_BINDING_REVISION"])
        max_input = int(values["CANARY_MAX_INPUT_TOKENS"])
        max_output = int(values["CANARY_MAX_OUTPUT_TOKENS"])
    except (TypeError, ValueError) as exc:
        raise ValueError("canary token limits must be integers") from exc
    if binding_revision < 1 or max_input < 100 or max_output < 30:
        raise ValueError("canary token limits are too small")
    starts_at, expires_at = _canary_time(values["CANARY_STARTS_AT"]), _canary_time(values["CANARY_EXPIRES_AT"])
    if starts_at >= expires_at or expires_at <= datetime.now(timezone.utc):
        raise ValueError("canary authorization window must be active")
    return CanaryModelSettings(
        provider_id=provider, model=model, endpoint=endpoint,
        credential_ref=values["CANARY_CREDENTIAL_REF"].strip(),
        local_user_ref=values["CANARY_LOCAL_USER_REF"].strip(),
        binding_revision=binding_revision,
        account_ref=values["CANARY_ACCOUNT_REF"].strip(),
        client_binding_ref=values["CANARY_CLIENT_BINDING_REF"].strip(),
        model_grant_ref=values["CANARY_MODEL_GRANT_REF"].strip(), currency=currency,
        input_price_per_token=values["CANARY_INPUT_PRICE_PER_TOKEN"].strip(),
        output_price_per_token=values["CANARY_OUTPUT_PRICE_PER_TOKEN"].strip(),
        price_source=values["CANARY_PRICE_SOURCE"].strip(),
        pricing_authorization_ref=values["CANARY_PRICING_AUTHORIZATION_REF"].strip(),
        starts_at=starts_at, expires_at=expires_at,
        max_input_tokens=max_input, max_output_tokens=max_output,
        tokenizer_version=values.get("CANARY_TOKENIZER_VERSION", "").strip(),
    )


def model_settings_path() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "Stephen" / "models.env"


def load_model_settings(path: Path | None = None) -> dict[str, str]:
    """Read the user's file once at startup; explicit process values take precedence."""
    explicit = path is not None
    path = Path(path) if explicit else model_settings_path()
    if explicit and not path.is_file():
        raise ValueError("explicit model settings file unavailable")
    settings = {}
    if path.exists():
        for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([A-Z][A-Z0-9_]*)\s*=\s*(.*)", line)
            if not match or match[1] not in MODEL_KEYS or match[1] in settings:
                raise ValueError(f"invalid model setting at line {number}")
            value = match[2]
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif value.startswith(("\"", "'")) or value.endswith(("\"", "'")):
                raise ValueError(f"invalid model setting at line {number}")
            settings[match[1]] = value
    settings.update({key: os.environ[key] for key in MODEL_KEYS if key in os.environ})
    return settings
