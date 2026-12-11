"""Project model input checks. Documentation labels and public URLs are not secrets."""
import re
from urllib.parse import parse_qsl, unquote, urlsplit


_PERSONAL = re.compile(r"(?i)(\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b1[3-9]\d{9}\b|"
                       r"\b\d{17}[\dxX]\b|身份证|银行卡|护照|家庭住址)")
_KEY = re.compile(r"(?i)\b(?:sk-(?:proj-)?[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9]{20,}|"
                  r"github_pat_[a-z0-9_]{20,}|AKIA[A-Z0-9]{16})\b|"
                  r"\beyJ[a-zA-Z0-9_-]{8,}\.[a-zA-Z0-9_-]{8,}\.[a-zA-Z0-9_-]{8,}\b|"
                  r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")
_LABEL = r"(?:[a-z0-9]+[_-])*(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|token|password|passwd|secret|client[_ -]?secret|密钥|密码|口令|验证码)"
_ASSIGNMENT = re.compile(r"(?i)(?<![\w])" + _LABEL + r"[\"'`]?\s*[:=：]\s*[\"'`]?([^\s\"'`,;]+)")
_BEARER = re.compile(r"(?i)\bbearer\s+([^\s\"'`,;]+)")
_URL = re.compile(r"(?i)https?://[^\s\"'`<>]+")
_SECRET_FIELDS = {"apikey", "accesstoken", "refreshtoken", "token", "password", "passwd", "secret", "clientsecret", "密钥", "密码", "口令", "验证码"}
_QUERY_FIELDS = _SECRET_FIELDS | {"key", "idtoken", "authtoken", "auth", "authorization", "signature", "sig", "credential", "code", "xamzsignature", "xamzcredential"}


def _field(name):
    return re.sub(r"[\W_]", "", name.lower())


def _placeholder(value):
    # Explicit documentation notation only; never an entropy/length exemption.
    return (not value or value in {"你的", "...", "…"}
            or bool(re.fullmatch(r"(?i)(?:YOUR_[A-Z0-9_]+|<YOUR_[A-Z0-9_]+>|\$\{[A-Z_][A-Z0-9_]*\})", value)))


def _text_sensitive(text):
    text = unquote(text)
    if _PERSONAL.search(text) or _KEY.search(text):
        return True
    for match in _ASSIGNMENT.finditer(text):
        if not _placeholder(match[1]):
            return True
    for match in _BEARER.finditer(text):
        if match[1].lower() != "token" and not _placeholder(match[1]):
            return True
    for match in _URL.finditer(text):
        try:
            url = urlsplit(match[0])
            if url.username is not None or url.password is not None:
                return True
            for name, value in parse_qsl(url.query, keep_blank_values=True) + parse_qsl(url.fragment, keep_blank_values=True):
                if _field(name) in _QUERY_FIELDS:
                    return True
        except ValueError:
            return True  # An ambiguous URL is not safe to send.
    return False


def contains_sensitive_input(value):
    """Inspect every payload leaf and credential field without logging its value."""
    if isinstance(value, str):
        return _text_sensitive(value)
    if isinstance(value, dict):
        for key, item in value.items():
            name = _field(str(key))
            if name in _SECRET_FIELDS or name.endswith(("apikey", "accesstoken", "refreshtoken")):
                if item is not None and item != "" and not (isinstance(item, str) and _placeholder(item)):
                    return True
            if contains_sensitive_input(item):
                return True
    elif isinstance(value, (list, tuple)):
        return any(contains_sensitive_input(item) for item in value)
    return False
