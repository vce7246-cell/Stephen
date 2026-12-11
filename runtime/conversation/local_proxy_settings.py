"""Connection shared by clients of the local CLIProxyAPI installation."""

from pathlib import Path
import tomllib
from urllib.parse import urlsplit


PROXY_CONFIG = Path.home() / ".stephen" / "cliproxyapi.toml"


def local_proxy_connection(settings, config_path: Path) -> tuple[str, str]:
    endpoint = settings.get("STEPHEN_PRIMARY_ENDPOINT", "").strip()
    key = settings.get("STEPHEN_PRIMARY_API_KEY", "").strip()
    if bool(endpoint) != bool(key):
        raise ValueError("complete primary model configuration required")
    if endpoint:
        target = urlsplit(endpoint)
        if (target.scheme not in ("http", "https") or
                target.hostname not in ("localhost", "127.0.0.1", "::1")):
            raise ValueError("primary model must use a loopback CPA endpoint")
        return endpoint, key
    try:
        proxy = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
        key = proxy["api-keys"][0]["key"]
        if not isinstance(key, str) or not key.strip():
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError, IndexError):
        raise RuntimeError("approved local CLIProxyAPI configuration unavailable") from None
    return "http://127.0.0.1:8317/v1/chat/completions", key
