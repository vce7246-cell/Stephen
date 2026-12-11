"""Read the local CLIProxyAPI model catalog and send chat requests to the same proxy."""

from collections.abc import Callable
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import re
from socket import socket
from urllib.parse import urlsplit


_MAX_BYTES = 1024 * 1024
_GPT = re.compile(r"(?:[a-z0-9][a-z0-9._-]*/)?gpt-[a-z0-9][a-z0-9._-]*", re.I | re.ASCII)
_SPECIALIZED = re.compile(r"(?:^|-)(?:image|realtime|audio|tts|transcribe|transcription)(?:-|$)", re.I)


def proxy_request(endpoint: str, api_key: str, *, payload: dict | None = None, timeout: float = 3.0,
                  on_connect: Callable[[socket], None] | None = None) -> dict:
    """GET the catalog or POST one chat completion. Connect directly and never follow redirects."""
    url = urlsplit(endpoint)
    if (url.scheme not in ("http", "https") or url.hostname not in ("localhost", "127.0.0.1", "::1")
            or url.username is not None or url.query or url.fragment
            or not url.path.endswith("/chat/completions")):
        raise ValueError("CLIProxyAPI 需要本机 Chat Completions 地址。")
    if not api_key or any(not 33 <= ord(char) <= 126 for char in api_key):
        raise ValueError("CLIProxyAPI 客户端密钥无效。")
    headers = {"Authorization": "Bearer " + api_key, "Accept": "application/json"}
    path = url.path
    body = None
    if payload is None:
        path = path.removesuffix("/chat/completions") + "/models"
        # CLIProxyAPI adds per-model reasoning_efforts for this catalog format.
        headers["User-Agent"] = "Stephen grok-shell-compatible"
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    try:
        with closing(connection(url.hostname, url.port, timeout=min(timeout, 3.0))) as conn:
            conn.connect()
            conn.sock.settimeout(timeout)
            if on_connect is not None:
                on_connect(conn.sock)
            conn.request("GET" if payload is None else "POST", path, body=body, headers=headers)
            with conn.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise ValueError(f"CLIProxyAPI 返回 HTTP {response.status}。")
                raw = response.read(_MAX_BYTES + 1)
    except (OSError, HTTPException) as exc:
        raise ValueError("无法从本机 CLIProxyAPI 读取响应。") from exc
    if len(raw) > _MAX_BYTES:
        raise ValueError("CLIProxyAPI 响应过长。")
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("CLIProxyAPI 返回了无效的 JSON。") from None
    if not isinstance(data, dict):
        raise ValueError("CLIProxyAPI 返回了无效的响应。")
    return data


def discover_gpt_models(endpoint: str, api_key: str) -> dict[str, tuple[str, ...]]:
    rows = proxy_request(endpoint, api_key).get("data")
    if not isinstance(rows, list):
        raise ValueError("CLIProxyAPI 返回了无效的模型目录。")
    models = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("supported_in_api") is False:
            continue
        model = row.get("id")
        if (not isinstance(model, str) or len(model) > 128 or not _GPT.fullmatch(model)
                or _SPECIALIZED.search(model.rsplit("/", 1)[-1]) or model in models):
            continue
        efforts = []
        advertised = row.get("reasoning_efforts")
        if isinstance(advertised, list):
            for entry in advertised:
                value = entry.get("value") if isinstance(entry, dict) else None
                if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", value) and value not in efforts:
                    efforts.append(value)
        models[model] = tuple(efforts)
    return dict(sorted(models.items()))
