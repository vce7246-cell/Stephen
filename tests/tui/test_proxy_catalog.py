from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading

import pytest

from runtime.cli.proxy_catalog import discover_gpt_models, proxy_request


@pytest.fixture
def proxy():
    requests = []
    responses = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((self.command, self.path, self.headers, body))
            status, data = responses[self.path]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/redirect-target")
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions", responses, requests
        finally:
            server.shutdown()
            worker.join()


def test_discovery_reads_only_advertised_text_models_and_efforts(proxy, monkeypatch):
    endpoint, responses, requests = proxy
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    rows = [
        {"id": "work/gpt-6.2-sol", "reasoning_efforts": [{"value": "low"}, {"value": "max"},
             {"value": "low"}, None, {"value": "invalid\nvalue"}]},
        {"id": "gpt-6-chat-thinking"}, {"id": "work/gpt-6.2-sol"},
        {"id": "gpt-image-2"}, {"id": "gpt-4o-transcribe"}, {"id": "codex-auto-review"},
        {"id": "gpt-other", "supported_in_api": False}, {"id": "gpt-/invalid"},
        {"id": "gpt-6\x1b[2J"}, {"id": "gpt-" + "a" * 200}, None,
    ]
    responses["/v1/models"] = (200, json.dumps({"data": rows}).encode())
    assert discover_gpt_models(endpoint, "client-key") == {
        "gpt-6-chat-thinking": (), "work/gpt-6.2-sol": ("low", "max"),
    }
    [(method, path, headers, body)] = requests
    assert (method, path, body) == ("GET", "/v1/models", b"")
    assert headers["Authorization"] == "Bearer client-key"
    assert "grok-shell-compatible" in headers["User-Agent"]


def test_chat_posts_to_configured_path_and_exposes_socket_for_cancellation(proxy):
    endpoint, responses, requests = proxy
    responses["/v1/chat/completions"] = (200, b'{"choices":[]}')
    payload = {"model": "gpt-one", "reasoning_effort": "high", "messages": [{"content": "你好"}]}
    sockets = []
    assert proxy_request(endpoint, "client-key", payload=payload, on_connect=sockets.append) == {"choices": []}
    [(method, path, headers, body)] = requests
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert headers["Content-Type"] == "application/json" and json.loads(body) == payload
    assert len(sockets) == 1 and sockets[0].fileno() == -1


@pytest.mark.parametrize(("status", "body", "error"), [
    (302, b"", "HTTP 302"), (401, b"private server details", "HTTP 401"),
    (200, b"bad", "JSON"), (200, b"{}", "模型目录"),
])
def test_discovery_is_read_only_and_reports_http_and_schema_errors(proxy, status, body, error):
    endpoint, responses, requests = proxy
    responses["/v1/models"] = (status, body)
    with pytest.raises(ValueError, match=error):
        discover_gpt_models(endpoint, "client-key")
    assert [r[1] for r in requests] == ["/v1/models"]


@pytest.mark.parametrize("base", ["https://example.org", "http://user@localhost", "file://localhost"])
def test_discovery_requires_a_loopback_chat_endpoint(base):
    with pytest.raises(ValueError, match="本机"):
        discover_gpt_models(base + "/v1/chat/completions", "client-key")
