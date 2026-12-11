"""WeCom self-built application outbound text API; no credential persistence."""

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from runtime.conversation.wecom import WeComConfig


class WeComDeliveryError(RuntimeError):
    def __init__(self, message: str, *, stage: str = "other", code: int | None = None,
                 category: str = "invalid_response", request_at: datetime | None = None,
                 http_status: int | None = None):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.category = category
        self.request_at = request_at
        self.http_status = http_status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise WeComDeliveryError("WeCom endpoint redirected")


class WeComAPI:
    _BASE = "https://qyapi.weixin.qq.com/cgi-bin"

    def __init__(self, config: WeComConfig, *, open_request=None, clock=time.monotonic,
                 before_send=None):
        self.config = config
        self._open = open_request or urllib.request.build_opener(
            _NoRedirect(), urllib.request.ProxyHandler({})).open
        self._clock = clock
        self._before_send = before_send
        self._lock = threading.Lock()
        self._token = None
        self._expires_at = 0.0

    def _request(self, request: urllib.request.Request, *, stage: str) -> tuple[dict, datetime, int | None]:
        request_at = datetime.now(timezone.utc)
        http_status = None
        if stage == "send" and self._before_send and not self._before_send():
            raise WeComDeliveryError("WeCom send deadline reached", stage="send", category="other")
        try:
            with self._open(request, timeout=10) as response:
                status = getattr(response, "status", None)
                http_status = status if type(status) is int and 100 <= status <= 599 else None
                raw = response.read(65537)
        except Exception as exc:
            status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            raise WeComDeliveryError("WeCom API unavailable or rejected request",
                                     stage=stage, category="transport", request_at=request_at,
                                     http_status=status if type(status) is int and 100 <= status <= 599
                                     else http_status) from None
        try:
            if len(raw) > 65536:
                raise ValueError("oversized response")
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise WeComDeliveryError("WeCom API unavailable or rejected request",
                                     stage=stage, request_at=request_at,
                                     http_status=http_status) from None
        code = data.get("errcode") if isinstance(data, dict) else None
        if code != 0 or type(code) is not int:
            raise WeComDeliveryError("WeCom API unavailable or rejected request",
                                     stage=stage, code=code if type(code) is int else None,
                                     category="rejected" if type(code) is int else "invalid_response",
                                     request_at=request_at, http_status=http_status)
        return data, request_at, http_status

    def _access_token(self) -> str:
        with self._lock:
            if self._token and self._clock() < self._expires_at:
                return self._token
            query = urllib.parse.urlencode({"corpid": self.config.corp_id,
                                            "corpsecret": self.config.corp_secret})
            data, request_at, http_status = self._request(urllib.request.Request(
                f"{self._BASE}/gettoken?{query}"), stage="gettoken")
            token, lifetime = data.get("access_token"), data.get("expires_in")
            if not isinstance(token, str) or not token or type(lifetime) is not int or lifetime <= 60:
                raise WeComDeliveryError("invalid WeCom access token response", stage="gettoken",
                                         request_at=request_at, http_status=http_status)
            self._token = token
            self._expires_at = self._clock() + lifetime - 60
            return token

    def send_text(self, sender_ref: str, text: str) -> None:
        if sender_ref not in self.config.sender_users or not isinstance(text, str) or not text:
            raise WeComDeliveryError("invalid WeCom recipient or text")
        if len(text.encode("utf-8")) > 2048:
            text = text.encode("utf-8")[:2045].decode("utf-8", "ignore") + "…"
        token = self._access_token()
        body = json.dumps({"touser": sender_ref, "msgtype": "text",
                           "agentid": self.config.agent_id, "text": {"content": text},
                           "safe": 0}, ensure_ascii=False).encode("utf-8")
        self._request(urllib.request.Request(
            f"{self._BASE}/message/send?access_token={urllib.parse.quote(token, safe='')}",
            data=body, headers={"Content-Type": "application/json"}), stage="send")
