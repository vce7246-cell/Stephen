"""Encrypted WeCom application callback and deferred text delivery checks."""

import base64
import hashlib
import io
import json
import os
import re
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from runtime.conversation import (ConversationGateway, ConversationStore,
                                  WeComAPI, WeComAdapter, WeComCallbackApp,
                                  WeComCallbackError, WeComCallbackService,
                                  WeComConfig, WeComDeliveryError, WeComDeliveryStore)
from runtime.conversation.contracts import ConversationResponse
from runtime.harness import HarnessGateway, HarnessStore, PlanCandidate
from tests.runtime import test_harness_mvp as harness_fixtures


def gmail_conditions(selection, **filters):
    return json.dumps({"selection": selection, "from_minute": "none", "before_minute": "none",
                       "subject_contains": "none", "sender_contains": "none", **filters})


class Outbound:
    def __init__(self):
        self.calls = []

    def send_text(self, sender_ref, text):
        self.calls.append((sender_ref, text))


class AnswerModel:
    """Record exactly what the consent and delivery layers pass to a model."""

    def __init__(self, provider_id, model_id, endpoint):
        self.provider_id, self.model_id = provider_id, model_id
        self.provider = SimpleNamespace(endpoint=endpoint, model=model_id, api_key="synthetic")
        self.prompts = []
        self.fail = False

    def complete_plan(self, prompt):
        raise AssertionError("independent answers must not plan")

    def complete_response(self, prompt):
        from runtime.model_errors import LLMClientError
        self.prompts.append(prompt)
        if self.fail:
            raise LLMClientError("synthetic provider unavailable")
        return json.dumps({"response": "合成回答"})


class WeComTests(unittest.TestCase):
    def setUp(self):
        self.fixture = harness_fixtures.HarnessTests("test_research_loop_context_trace_and_adapter")
        self.fixture.setUp()
        self.config = WeComConfig(
            "corp-fixture", 42, os.urandom(16).hex(),
            base64.b64encode(os.urandom(32)).decode().rstrip("="),
            os.urandom(16).hex(), {"alice": "user", "bob": "user"})
        self.outbound = Outbound()
        self.adapter = WeComAdapter(self.config, self.outbound)
        self.delivery = WeComDeliveryStore(self.fixture.db.execute(
            "PRAGMA database_list").fetchone()["file"])

    def tearDown(self):
        self.fixture.tearDown()

    def confirm_goal_write(self, app, service):
        """Explicit synthetic approval through the encrypted callback protocol."""
        response = self.outbound.calls[-1][1]
        if response.startswith("影响预览：") and "尚未执行；请在本会话回复" in response:
            # The same encrypted session confirms naturally; codes stay in the backend.
            query, body = self.callback(msg_id=os.urandom(16).hex(), text="确认")
            self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
        return self.outbound.calls[-1][1]

    def encrypted(self, payload: bytes, *, receiver_id=None) -> tuple[str, dict[str, str]]:
        key = base64.b64decode(self.config.encoding_aes_key + "=")
        plain = (os.urandom(16) + struct.pack("!I", len(payload)) + payload
                 + (receiver_id or self.config.corp_id).encode())
        pad = 32 - len(plain) % 32
        plain += bytes([pad]) * pad
        encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
        encrypted = base64.b64encode(encryptor.update(plain) + encryptor.finalize()).decode()
        timestamp, nonce = str(int(time.time())), "nonce-fixture"
        digest = hashlib.sha1("".join(sorted((self.config.callback_token, timestamp,
                                               nonce, encrypted))).encode()).hexdigest()
        return encrypted, {"msg_signature": digest, "timestamp": timestamp, "nonce": nonce}

    def callback(self, *, sender="alice", msg_id="wecom-m1", text="今天AI领域有什么更新",
                 msg_type="text"):
        xml = (f"<xml><ToUserName>{self.config.corp_id}</ToUserName>"
               f"<FromUserName>{sender}</FromUserName>"
               f"<CreateTime>{int(time.time())}</CreateTime><MsgType>{msg_type}</MsgType>"
               f"<Content>{text}</Content><MsgId>{msg_id}</MsgId>"
               f"<AgentID>{self.config.agent_id}</AgentID></xml>").encode()
        encrypted, query = self.encrypted(xml)
        body = (f"<xml><ToUserName>{self.config.corp_id}</ToUserName>"
                f"<Encrypt>{encrypted}</Encrypt></xml>").encode()
        return query, body

    def service(self, planner=None, gateway_factory=None):
        if gateway_factory is None:
            harness = self.fixture.harness(planner, store=HarnessStore(self.fixture.db))
            gateway = ConversationGateway(HarnessGateway(harness),
                                          ConversationStore(self.fixture.db),
                                          (self.adapter,))
            gateway_factory = lambda: gateway
        return WeComCallbackService(self.adapter, self.delivery, gateway_factory)

    @staticmethod
    def call_app(app, method, query, body=b""):
        result = []
        def respond(status, headers):
            result.append(status)
        output = b"".join(app({"PATH_INFO": "/wecom/callback", "REQUEST_METHOD": method,
                               "QUERY_STRING": urllib.parse.urlencode(query),
                               "CONTENT_LENGTH": str(len(body)),
                               "wsgi.input": io.BytesIO(body)}, respond))
        return result[0], output

    def test_callback_url_verification(self):
        encrypted, query = self.encrypted(b"verified-echo")
        app = WeComCallbackApp(self.service(harness_fixtures.SequencePlanner()))
        status, body = self.call_app(app, "GET", {**query, "echostr": encrypted})
        self.assertEqual("200 OK", status)
        self.assertEqual(b"verified-echo", body)
        self.assertEqual(0, self.fixture.db.execute(
            "SELECT COUNT(*) FROM conversation_sessions").fetchone()[0])

    def test_callback_app_exposes_no_other_path(self):
        app = WeComCallbackApp(self.service(harness_fixtures.SequencePlanner()))
        statuses = []
        body = b"".join(app({"PATH_INFO": "/", "REQUEST_METHOD": "GET"},
                            lambda status, headers: statuses.append(status)))
        self.assertEqual(["404 Not Found"], statuses)
        self.assertEqual(b"", body)

    def test_public_pages_preserve_callback_boundary(self):
        from runtime.conversation.wecom_dev import public_pages_app
        app = public_pages_app(WeComCallbackApp(
            self.service(harness_fixtures.SequencePlanner())))
        for path, expected in (("/", "stephen assistant"), ("/privacy", "隐私政策")):
            response = []
            body = b"".join(app({"PATH_INFO": path, "REQUEST_METHOD": "GET"},
                                lambda status, headers: response.append((status, headers))))
            self.assertEqual("200 OK", response[0][0])
            self.assertIn(expected, body.decode("utf-8"))
            self.assertIn(("X-Content-Type-Options", "nosniff"), response[0][1])
        response = []
        app({"PATH_INFO": "/wecom/callback", "REQUEST_METHOD": "GET",
             "QUERY_STRING": ""}, lambda status, headers: response.append(status))
        self.assertEqual(["401 Unauthorized"], response)
        response = []
        app({"PATH_INFO": "/", "REQUEST_METHOD": "POST"},
            lambda status, headers: response.append(status))
        self.assertEqual(["404 Not Found"], response)

    def test_signed_mode_paraphrases_share_local_control_without_model(self):
        from runtime.conversation.control import control_gateway
        from runtime.scope.store import ScopeStore

        scopes = ScopeStore(self.fixture.db)
        project = scopes.create("user", "Stephen")
        scopes.select("user", project.project_id)
        service = self.service(gateway_factory=lambda: control_gateway(
            self.fixture.db, (self.adapter,), natural_only=True))
        app = WeComCallbackApp(service)
        for number, text in enumerate(("目前我处于哪个项目？", "我目前在哪个项目？"), 1):
            message_id = f"mode-paraphrase-{number}"
            query, body = self.callback(msg_id=message_id, text=text)
            self.assertEqual(("200 OK", b""), self.call_app(app, "POST", query, body))
            self.assertTrue(service.process_one())
            self.assertIn("当前模式：项目｜Stephen", self.outbound.calls[-1][1])
            self.assertEqual("sent", self.fixture.db.execute(
                "SELECT status FROM wecom_deliveries WHERE message_id=?",
                (message_id,)).fetchone()[0])

    def test_encrypted_text_invokes_conversation_gateway_then_sends_reply(self):
        planner = harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish"))
        service = self.service(planner)
        query, body = self.callback()
        status, ack = self.call_app(WeComCallbackApp(service), "POST", query, body)
        self.assertEqual(("200 OK", b""), (status, ack))
        self.assertEqual([], self.outbound.calls)
        self.assertTrue(service.process_one())
        self.assertEqual(1, len(self.outbound.calls))
        self.assertEqual("alice", self.outbound.calls[0][0])
        self.assertIn("不足以可靠判断哪些值得学习", self.outbound.calls[0][1])
        self.assertEqual(2, len(self.fixture.public.calls))
        self.assertEqual("sent", self.fixture.db.execute(
            "SELECT status FROM wecom_deliveries WHERE message_id='wecom-m1'").fetchone()[0])
        cached = self.fixture.db.execute(
            "SELECT response_json FROM conversation_messages WHERE message_id='wecom-m1'").fetchone()[0]
        self.assertIsNone(json.loads(cached)["trace_ref"])

    def test_invalid_signature_and_wrong_corp_are_rejected(self):
        query, body = self.callback()
        app = WeComCallbackApp(self.service(harness_fixtures.SequencePlanner()))
        status, _ = self.call_app(app, "POST", {**query, "msg_signature": "0" * 40}, body)
        self.assertEqual("401 Unauthorized", status)
        wrong, wrong_query = self.encrypted(b"echo", receiver_id="other-corp")
        with self.assertRaises(WeComCallbackError):
            self.adapter.crypto.decrypt(wrong_query["msg_signature"],
                                        wrong_query["timestamp"], wrong_query["nonce"],
                                        wrong)
        self.assertEqual(0, self.fixture.db.execute(
            "SELECT COUNT(*) FROM wecom_deliveries").fetchone()[0])

    def test_identity_isolation_and_unverified_body_rejection(self):
        planner = harness_fixtures.SequencePlanner(
            PlanCandidate("needs_input", response="请补充。"),
            PlanCandidate("needs_input", response="请补充。"))
        service = self.service(planner)
        for sender, msg_id in (("alice", "wecom-a"), ("bob", "wecom-b")):
            query, body = self.callback(sender=sender, msg_id=msg_id)
            service.accept(query, body)
            service.process_one()
        self.assertEqual(2, self.fixture.db.execute(
            "SELECT COUNT(DISTINCT harness_session_ref) FROM conversation_sessions").fetchone()[0])
        self.assertEqual(["alice", "bob"], [call[0] for call in self.outbound.calls])
        unknown_query, unknown_body = self.callback(sender="outsider", msg_id="wecom-c")
        with self.assertRaises(WeComCallbackError):
            service.accept(unknown_query, unknown_body)
        with self.assertRaises(WeComCallbackError):
            self.adapter.normalize({"sender_ref": "alice", "text": "forged"})

    def test_non_text_callback_is_not_queued(self):
        service = self.service(harness_fixtures.SequencePlanner())
        query, body = self.callback(msg_type="image")
        status, _ = self.call_app(WeComCallbackApp(service), "POST", query, body)
        self.assertEqual("200 OK", status)
        self.assertFalse(service.process_one())

    def test_duplicate_callback_does_not_repeat_agent_or_delivery(self):
        planner = harness_fixtures.SequencePlanner(
            PlanCandidate("tool", "ai_research", "ai_research.search"),
            PlanCandidate("finish"))
        service = self.service(planner)
        query, body = self.callback()
        service.accept(query, body)
        service.accept(query, body)
        self.assertTrue(service.process_one())
        self.assertFalse(service.process_one())
        self.assertEqual(1, len(self.outbound.calls))
        self.assertEqual(2, len(self.fixture.public.calls))
        restarted = self.service(harness_fixtures.SequencePlanner())
        restarted.accept(query, body)
        self.assertFalse(restarted.process_one())

    def test_agent_failure_sends_generic_text(self):
        class AgentFailure:
            def create_session(self, user_ref):
                return self_agent.create_session(user_ref)

            def interactive(self, session_id, user_ref, text):
                raise RuntimeError("private provider diagnostic")

        self_agent = HarnessGateway(self.fixture.harness(
            harness_fixtures.SequencePlanner(), store=HarnessStore(self.fixture.db)))
        gateway = ConversationGateway(AgentFailure(), ConversationStore(self.fixture.db),
                                      (self.adapter,))
        service = self.service(gateway_factory=lambda: gateway)
        query, body = self.callback()
        service.accept(query, body)
        service.process_one()
        self.assertEqual(1, len(self.outbound.calls))
        self.assertNotIn("private", self.outbound.calls[0][1])
        self.assertIn("暂时无法处理", self.outbound.calls[0][1])

    def test_gateway_initialization_failure_logs_only_error_type(self):
        def failing_factory():
            raise ValueError("private credential diagnostic")

        service = self.service(gateway_factory=failing_factory)
        query, body = self.callback()
        service.accept(query, body)
        with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR') as captured:
            service.process_one()
        self.assertIn('ValueError', captured.output[0])
        self.assertNotIn('private', captured.output[0])
        self.assertIn('暂时无法处理', self.outbound.calls[0][1])

    def test_outbound_failure_is_unknown_without_duplicate_send(self):
        class FailingOutbound:
            def __init__(self):
                self.calls = 0

            def send_text(self, sender_ref, text):
                self.calls += 1
                raise OSError("network outcome unknown")

        failed = FailingOutbound()
        self.adapter.outbound = failed
        service = self.service(harness_fixtures.SequencePlanner(
            PlanCandidate("needs_input", response="请补充。")))
        query, body = self.callback()
        service.accept(query, body)
        with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR') as captured:
            service.process_one()
        self.assertIn('stage=send type=OSError', captured.output[0])
        self.assertNotIn('network outcome unknown', captured.output[0])
        self.assertEqual("unknown", self.fixture.db.execute(
            "SELECT status FROM wecom_deliveries WHERE message_id='wecom-m1'").fetchone()[0])
        service.accept(query, body)
        self.assertFalse(service.process_one())
        self.assertEqual(1, failed.calls)

    def test_outbound_rejection_logs_only_safe_code(self):
        class RejectedOutbound:
            calls = 0

            def send_text(self, sender_ref, text):
                self.calls += 1
                raise WeComDeliveryError('private token and response', stage='send', code=60020)

        rejected = RejectedOutbound()
        self.adapter.outbound = rejected
        service = self.service(harness_fixtures.SequencePlanner(
            PlanCandidate('needs_input', response='help')))
        query, body = self.callback()
        service.accept(query, body)
        with self.assertLogs('runtime.conversation.wecom_callback', level='ERROR') as captured:
            service.process_one()
        self.assertIn('stage=send category=invalid_response code=60020', captured.output[0])
        self.assertNotIn('private', captured.output[0])
        self.assertEqual(('unknown', 'send', 'invalid_response', 60020), tuple(
            self.fixture.db.execute(
                "SELECT status,error_stage,error_category,error_code "
                "FROM wecom_deliveries WHERE message_id='wecom-m1'").fetchone()))
        service.accept(query, body)
        self.assertFalse(service.process_one())
        self.assertEqual(1, rejected.calls)

    def test_default_wecom_api_does_not_inherit_machine_proxy(self):
        with patch.dict(os.environ, {"https_proxy": "http://127.0.0.1:9999"}):
            api = WeComAPI(self.config)
        handlers = api._open.__self__.handlers
        self.assertFalse(any(isinstance(handler, urllib.request.ProxyHandler)
                             for handler in handlers))

    def test_wecom_api_rejections_expose_only_stage_and_numeric_code(self):
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        for failing_stage in ('gettoken', 'send'):
            with self.subTest(stage=failing_stage):
                def open_request(request, timeout):
                    stage = 'gettoken' if '/gettoken?' in request.full_url else 'send'
                    if stage == failing_stage:
                        return Response(b'{"errcode":60020,"errmsg":"private token"}')
                    return Response(b'{"errcode":0,"access_token":"private token",'
                                    b'"expires_in":7200}')

                api = WeComAPI(self.config, open_request=open_request)
                with self.assertRaises(WeComDeliveryError) as captured:
                    api.send_text('alice', 'hello')
                self.assertEqual((failing_stage, 'rejected', 60020),
                                 (captured.exception.stage, captured.exception.category,
                                  captured.exception.code))
                self.assertIsInstance(captured.exception.request_at, datetime)
                self.assertIsNone(captured.exception.http_status)
                self.assertNotIn('private', str(captured.exception))

    def test_wecom_api_transport_does_not_expose_credential_url(self):
        def open_request(request, timeout):
            raise OSError('private credential URL')

        api = WeComAPI(self.config, open_request=open_request)
        with self.assertRaises(WeComDeliveryError) as captured:
            api.send_text('alice', 'hello')
        self.assertEqual(('gettoken', 'transport', None),
                         (captured.exception.stage, captured.exception.category,
                          captured.exception.code))
        self.assertNotIn('private', str(captured.exception))

    def test_wecom_api_diagnostic_captures_http_status_without_response_body(self):
        class Response(io.BytesIO):
            status = 200

            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        def rejected(request, timeout):
            if '/gettoken?' in request.full_url:
                return Response(b'{"errcode":0,"access_token":"private token","expires_in":7200}')
            return Response(b'{"errcode":60020,"errmsg":"private response"}')

        with self.assertRaises(WeComDeliveryError) as captured:
            WeComAPI(self.config, open_request=rejected).send_text('alice', 'hello')
        self.assertEqual(('send', 'rejected', 200, 60020),
                         (captured.exception.stage, captured.exception.category,
                          captured.exception.http_status, captured.exception.code))
        self.assertIsInstance(captured.exception.request_at, datetime)
        self.assertNotIn('private', str(captured.exception))

        def http_error(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, 'private response', {}, None)

        with self.assertRaises(WeComDeliveryError) as captured:
            WeComAPI(self.config, open_request=http_error).send_text('alice', 'hello')
        self.assertEqual(('gettoken', 'transport', 403, None),
                         (captured.exception.stage, captured.exception.category,
                          captured.exception.http_status, captured.exception.code))
        self.assertIsInstance(captured.exception.request_at, datetime)
        self.assertNotIn('private', str(captured.exception))

    def test_callback_ack_precedes_slow_agent(self):
        entered, release = threading.Event(), threading.Event()
        class SlowGateway:
            def receive(self, channel, message):
                entered.set()
                release.wait(5)
                return ConversationResponse(message.sender_ref, "完成", "completed", None, None)

        service = self.service(gateway_factory=lambda: SlowGateway())
        service.start()
        try:
            query, body = self.callback()
            started = time.monotonic()
            status, ack = self.call_app(WeComCallbackApp(service), "POST", query, body)
            self.assertEqual(("200 OK", b""), (status, ack))
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(entered.wait(2))
            self.assertEqual([], self.outbound.calls)
            release.set()
            service._queue.join()
            self.assertEqual([("alice", "完成")], self.outbound.calls)
        finally:
            release.set()
            service.stop()

    def test_outbound_api_uses_application_text_message_only(self):
        requests = []
        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        def open_request(request, timeout):
            requests.append(request)
            if "gettoken" in request.full_url:
                return Response(json.dumps({"errcode": 0, "access_token": "test-token",
                                            "expires_in": 7200}).encode())
            return Response(b'{"errcode":0,"errmsg":"ok"}')

        api = WeComAPI(self.config, open_request=open_request)
        api.send_text("alice", "完成")
        api.send_text("bob", "完成")
        self.assertEqual(3, len(requests))
        body = json.loads(requests[1].data)
        self.assertEqual({"touser": "alice", "msgtype": "text", "agentid": 42,
                          "text": {"content": "完成"}, "safe": 0}, body)
        self.assertNotIn("corp_secret", str(body))

    def test_token_diagnostic_never_prints_credential_error(self):
        from runtime.conversation.check_wecom_token import main

        class FailingOpener:
            def open(self, request, timeout):
                raise RuntimeError("private URL and credential")

        output = io.StringIO()
        with patch("runtime.conversation.check_wecom_token.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.check_wecom_token.urllib.request.build_opener",
                       return_value=FailingOpener()), redirect_stdout(output):
            main([])
        self.assertEqual("WeCom gettoken transport_failed", output.getvalue().strip())

    def test_token_diagnostic_defaults_to_direct_route(self):
        from runtime.conversation.check_wecom_token import main

        class Opener:
            def open(self, request, timeout):
                raise OSError("private credential")

        handlers = []
        def make_opener(*items):
            handlers.extend(items)
            return Opener()
        output = io.StringIO()
        with patch("runtime.conversation.check_wecom_token.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.check_wecom_token.urllib.request.build_opener",
                       side_effect=make_opener), redirect_stdout(output):
            main([])
        self.assertTrue(any(isinstance(item, urllib.request.ProxyHandler)
                            and item.proxies == {} for item in handlers))
        self.assertEqual("WeCom gettoken transport_failed", output.getvalue().strip())

    def test_startup_config_diagnostic_failure_does_not_call_api(self):
        from runtime.conversation.check_wecom_token import main
        from runtime.release.runner_startup import StartupConfigError

        output = io.StringIO()
        with patch("runtime.conversation.wecom_dev.local_wecom_startup_config",
                   side_effect=StartupConfigError("startup_config_missing")), patch(
                       "runtime.conversation.check_wecom_token.urllib.request.build_opener"
                   ) as opener, redirect_stdout(output):
            main(["--wecom-startup-config", "--send-probe"])
        opener.assert_not_called()
        self.assertEqual("WeCom startup config: startup_config_missing",
                         output.getvalue().strip())

    def test_send_probe_reports_only_safe_result_fields(self):
        from runtime.conversation.check_wecom_token import main

        class Response(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *args): self.close()

        class Opener:
            def open(self, request, timeout):
                if "gettoken" in request.full_url:
                    return Response(b'{"errcode":0,"access_token":"secret-token"}')
                self_request = json.loads(request.data)
                if self_request["touser"] != "alice":
                    raise AssertionError("wrong probe recipient")
                return Response(b'{"errcode":60020,"errmsg":"not allow to access from your ip, from ip: 203.0.113.7, secret-token","invaliduser":"alice"}')

        # The probe intentionally requires a single mapped recipient.
        config = WeComConfig(self.config.corp_id, self.config.agent_id,
                             self.config.callback_token, self.config.encoding_aes_key,
                             self.config.corp_secret, {"alice": "user"})
        output = io.StringIO()
        handler_lists = []
        def make_opener(*handlers):
            handler_lists.append(handlers)
            return Opener()
        with patch("runtime.conversation.wecom_dev.local_wecom_startup_config",
                   return_value=config), patch(
                       "runtime.conversation.check_wecom_token.urllib.request.build_opener",
                       side_effect=make_opener), redirect_stdout(output):
            main(["--send-probe", "--wecom-startup-config"])
        self.assertTrue(any(isinstance(item, urllib.request.ProxyHandler)
                            and item.proxies == {} for item in handler_lists[0]))
        self.assertIn("WeCom send errcode: 60020", output.getvalue())
        self.assertIn("WeCom reported source IP: 203.0.113.7", output.getvalue())
        self.assertIn("WeCom invaliduser present: True", output.getvalue())
        self.assertNotIn("secret-token", output.getvalue())

    def test_development_listener_wires_real_gateway_with_current_grant(self):
        from runtime.conversation.wecom_dev import create_app

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?, expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))
        class Model:
            calls = 0
            def complete_plan(self, context):
                self.calls += 1
                return json.dumps({"user_intent": "查询最近 AI 更新", "goal": "提供来源摘要",
                                   "candidate_capability": "ai_research.search" if self.calls == 1 else "finish"})

        model = Model()
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client", return_value=model), patch(
                           "runtime.ai_research.sources.PublicSourceHTTPTransport.get",
                           side_effect=self.fixture.public.get):
            app, service = create_app(self.delivery.database_path, "grant")
            proxy_handlers = [handler for handler in service.adapter.outbound._open.__self__.handlers
                              if isinstance(handler, urllib.request.ProxyHandler)]
            self.assertEqual([], proxy_handlers)
            service.adapter.outbound = self.outbound
            query, body = self.callback(text="最近AI有什么更新？")
            status, ack = self.call_app(app, "POST", query, body)
            self.assertEqual(("200 OK", b""), (status, ack))
            try:
                with self.assertLogs("runtime.conversation.timing", level="INFO") as timings:
                    self.assertTrue(service.process_one())
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()
        self.assertIn("outbound_response", {record.stage for record in timings.records
                                           if hasattr(record, "stage")})
        summary = next(record for record in timings.records
                       if record.msg == "conversation.turn_latency")
        self.assertTrue({"inbound_callback", "conversation_gateway", "outbound_response"}
                        <= set(summary.stages_ms))
        self.assertGreaterEqual(summary.total_server_ms, 0)
        self.assertNotIn("最近AI", str(summary.__dict__))
        self.assertEqual(2, model.calls)
        self.assertEqual(2, len(self.fixture.public.calls))
        self.assertEqual("alice", self.outbound.calls[0][0])
        self.assertEqual("sent", self.fixture.db.execute(
            "SELECT status FROM wecom_deliveries WHERE message_id='wecom-m1'").fetchone()[0])

    def test_calendar_day_read_only_callback(self):
        from runtime.calendar.google_connect import client_binding_ref
        from runtime.conversation.wecom_dev import create_app
        from runtime.credentials import CredentialMetadataRepository, CredentialMetadataV1
        from runtime.credentials.google_oauth import CALENDAR_SCOPE, OIDC_SCOPE
        from runtime.scope.store import ScopeStore
        from runtime.tool_adapters.google_calendar import GOOGLE_BINDING
        from runtime.workflows.definitions import CALENDAR_BRIEFING_ID
        from tests.runtime.test_calendar_capability import SecretStore

        db = self.fixture.db
        now = datetime.now(timezone.utc)
        client, grant, account = "calendar-fixture-client", "calendar-fixture-grant", "google-fixture"
        CredentialMetadataRepository(db).create(CredentialMetadataV1(
            "credential-1", "google", "user", account, client_binding_ref(client),
            GOOGLE_BINDING, (CALENDAR_SCOPE, OIDC_SCOPE), "active",
            now + timedelta(hours=1), None, 2, now, now))
        db.execute("""INSERT INTO automation_grants
                   (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                    status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
                   (grant, CALENDAR_BRIEFING_ID, "user", json.dumps({
                       "version": 1, "capabilities": ["calendar-read"],
                       "accounts": [account], "calendars": ["primary"]}),
                    json.dumps({"version": 1, "channels": ["wecom"]}), "Asia/Shanghai",
                    (now - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat(),
                    now.isoformat(), now.isoformat(), now.isoformat()))
        sample_event = {"id": "fixture", "summary": "合成日程",
                        "start": {"dateTime": "2026-11-24T09:30:00+08:00"},
                        "end": {"dateTime": "2026-11-24T10:30:00+08:00"}}
        with (patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": client}),
              patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=SecretStore()),
              patch("runtime.conversation.wecom_dev.model_client") as model,
              patch("runtime.conversation.wecom_dev._calendar_write_capabilities") as write_capability,
              patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected HTTP")) as http,
              patch("runtime.credentials.calendar_transport._read_google", side_effect=[
                  (200, {"accessRole": "owner", "items": [sample_event]}),
                  (200, {"accessRole": "owner", "items": []})]) as read):
            for invalid_options in ({}, {"calendar_grant_id": grant, "calendar_write_grant_id": "other"},
                                    {"calendar_grant_id": grant, "models_path": Path("unused.env")}):
                with self.assertRaisesRegex(ValueError, "Calendar read-only"):
                    create_app(self.delivery.database_path, None, calendar_read_only=True,
                               wecom_config=self.config, **invalid_options)
            read.assert_not_called()
            app, service = create_app(self.delivery.database_path, None, calendar_grant_id=grant,
                                      calendar_read_only=True, wecom_config=self.config)
            service.adapter.outbound = self.outbound

            def ask(message_id, text="查询 2026-11-24 的日程"):
                query, body = self.callback(msg_id=message_id, text=text)
                self.assertEqual(("200 OK", b""), self.call_app(app, "POST", query, body))
                self.assertTrue(service.process_one())
                return self.outbound.calls[-1][1]

            try:
                self.assertIn("09:30 合成日程", ask("calendar-events"))
                self.assertIn("2026-11-24 未找到日程", ask("calendar-empty"))
                self.assertIn("日期无效", ask("calendar-invalid-day", "查询 2026-02-30 的日程"))
                scope = ScopeStore(db)
                project = scope.create("user", "隔离项目")
                scope.select("user", project.project_id)
                self.assertIn("个人模式", ask("calendar-project-mode"))
                scope.select("user", None)
                db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id=?", (grant,))
                self.assertIn("未获批准或已撤销", ask("calendar-revoked"))
            finally:
                service._gateway_local.gateway.store.db.close()

            self.assertEqual(2, read.call_count)
            for call in read.call_args_list:
                url = urllib.parse.urlsplit(call.args[0])
                self.assertTrue(url.path.endswith("/calendars/primary/events"))
                params = urllib.parse.parse_qs(url.query)
                self.assertEqual(["2026-11-24T00:00:00+08:00"], params["timeMin"])
                self.assertEqual(["2026-11-25T00:00:00+08:00"], params["timeMax"])
            model.assert_not_called()
            write_capability.assert_not_called()
            http.assert_not_called()

    def test_gmail_read_only_callback_limits_requests_and_binds_confirmation(self):
        self._gmail_read_only_callback()

    def test_gmail_model_selection_callback_binds_delivered_list_and_preview(self):
        self._gmail_read_only_callback(semantic=True)

    def test_gmail_proxy_selection_uses_one_durable_dispatch(self):
        self._gmail_read_only_callback(subscription="known")

    def test_gmail_proxy_unverifiable_usage_never_reads_body_or_replays(self):
        self._gmail_read_only_callback(subscription="unknown")

    def _gmail_read_only_callback(self, *, semantic=False, subscription=None):
        from zoneinfo import ZoneInfo

        from runtime.conversation.wecom_dev import create_app
        from runtime.credentials import CredentialMetadataRepository, CredentialMetadataV1
        from runtime.gmail.google_connect import client_binding_ref
        from runtime.tool_adapters.google_gmail import (GMAIL_BINDING, GMAIL_READ_SCOPE,
            GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS, GET_FIELDS, LIST_FIELDS)
        from tests.runtime.test_calendar_capability import SecretStore

        db = self.fixture.db
        now = datetime.now(timezone.utc)
        received = now - timedelta(minutes=1)
        stamp = received.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
        client, account, grant = "gmail-fixture-client", "google-fixture", "gmail-fixture-grant"
        secret_store = SecretStore()
        secret_store.records[("gmail-fixture", 2)] = "fake-gmail-access"
        CredentialMetadataRepository(db).create(CredentialMetadataV1(
            "gmail-fixture", "google", "user", account, client_binding_ref(client), GMAIL_BINDING,
            (GMAIL_READ_SCOPE, "openid"), "active", now + timedelta(hours=1), None, 2, now, now))
        db.execute("""INSERT INTO automation_grants
                   (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                    status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
                   (grant, "interactive-gmail-read", "user", json.dumps({"version": 1,
                       "capabilities": ["gmail-read"], "accounts": [account], "mailboxes": ["inbox"]}),
                    json.dumps({"version": 1, "channels": []}), "Asia/Shanghai",
                    (now - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat(),
                    now.isoformat(), now.isoformat(), now.isoformat()))
        selector = provider = None
        if semantic:
            from runtime.core.clock import utc_text
            from runtime.harness.llm_client import LLMClient
            from runtime.harness.provider_access import route_key
            from runtime.harness.response_access import PersonalPrimaryAccess
            from runtime.scope.conversation_budget import BUDGET_GRANT, activate_budget
            from runtime.scope.responder import project_model_identity
            from tests.runtime.test_conversation_model_budget import FakeProvider

            provider = FakeProvider()
            selector = LLMClient(provider, provider_id="mock", model_id=provider.model)
            access = PersonalPrimaryAccess(db)
            key = route_key(selector)
            self.assertTrue(access.confirm("user", key, access.preview("user", key)))
            start, end = utc_text(now - timedelta(minutes=1)), utc_text(now + timedelta(minutes=10))
            terms = dict(scope_type="user", project_id=None, exact_model_identity=project_model_identity(selector),
                         starts_at=start, expires_at=end, max_calls=10, max_per_call_amount="0.04",
                         max_window_amount="1", currency="USD", version=1)
            db.execute("""INSERT INTO automation_grants
                       (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                        status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                       VALUES ('semantic-budget',?,'user',?,'{}','Asia/Shanghai','active',?,?,?,?,?)""",
                       (BUDGET_GRANT, json.dumps(terms), start, end, *((utc_text(now),) * 3)))
            activate_budget(db, "semantic-budget", now)
        if subscription:
            from runtime.cli.proxy_runtime import create_proxy_client
            from runtime.conversation import wecom_dev
            from runtime.core.clock import utc_text
            from runtime.credentials.local_proxy import MODEL_GRANT, PROXY_ENDPOINT
            from runtime.credentials.model_transport import model_resource
            from runtime.harness.assistant_instructions import CHAPTERS
            from runtime.harness.provider_access import route_key
            from runtime.harness.response_access import PersonalPrimaryAccess
            from runtime.scope import conversation_budget as budget
            from runtime.scope.responder import project_model_identity

            root = Path(self.fixture.temp.name)
            (root / "ASSISTANT.md").write_text("".join(f"## {chapter}\nSynthetic.\n" for chapter in CHAPTERS),
                                               encoding="utf-8")
            store_dir, config_file = root / "proxy-store", root / "proxy.json"
            store_dir.mkdir()
            start, end = now - timedelta(minutes=1), now + timedelta(minutes=10)
            start_text, end_text = utc_text(start), utc_text(end)
            proxy_config = dict(endpoint=PROXY_ENDPOINT, model="gpt-6-luna",
                                credential_ref="proxy-fixture", account_ref="cliproxyapi-8317-shared-pool",
                                client_binding_ref="proxy-test-client", binding_revision=1,
                                expires_at=end_text, assistant_root=str(root), model_grant_ref="proxy-grant")
            config_file.write_text(json.dumps(proxy_config), encoding="utf-8")

            def grant_terms(ref, workflow, scope):
                db.execute("""INSERT INTO automation_grants
                    (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                     status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                    VALUES (?,?,'user',?,'{}','Asia/Shanghai','active',?,?,?,?,?)""",
                    (ref, workflow, json.dumps(scope), start_text, end_text, *([utc_text(now)] * 3)))

            grant_terms("proxy-grant", MODEL_GRANT, dict(
                provider="local-proxy", provider_binding_ref="openai-chat-completions/v1",
                required_scopes=["model.complete"], resource_ref=model_resource(PROXY_ENDPOINT, "gpt-6-luna"),
                **{k: proxy_config[k] for k in ("credential_ref", "account_ref", "client_binding_ref", "binding_revision")}))
            CredentialMetadataRepository(db).create(CredentialMetadataV1(
                "proxy-fixture", "local-proxy", "user", proxy_config["account_ref"],
                proxy_config["client_binding_ref"], "openai-chat-completions/v1", ("model.complete",),
                "active", end, None, 1, now, now))
            secret_store.records[("proxy-fixture", 1)] = "fake-model-access"
            proxy = create_proxy_client(proxy_config, "user", lambda: None)
            access = PersonalPrimaryAccess(db)
            key = route_key(proxy)
            self.assertTrue(access.confirm("user", key, access.preview("user", key)))
            shared = dict(project_id=None, exact_model_identity=project_model_identity(proxy),
                          max_calls=1, max_per_call_amount=None, currency=None,
                          metering_kind=budget.SUBSCRIPTION_CALLS)
            grant_terms("gmail-budget", budget.BUDGET_GRANT,
                        dict(shared, starts_at=start_text, expires_at=end_text,
                             scope_type="user", max_window_amount=None, version=1))
            budget.activate_budget(db, "gmail-budget", now)
            batch_terms = dict(shared, max_total_amount=None)
            grant_terms("gmail-batch-grant", budget.SUBSCRIPTION_BATCH_GRANT,
                        dict(batch_terms, starts_at=start_text, expires_at=end_text,
                             purpose=budget.GMAIL_SELECTION_PURPOSE))
            batch_id = budget.create_canary_batch(db, user_id="user", **batch_terms, starts_at=start,
                                                 expires_at=end, authorization_ref="gmail-batch-grant")
            wire_calls = []

            def make_listener(batch):
                import logging
                from unittest.mock import MagicMock

                capture = []

                def capture_app(*args, **kwargs):
                    result = create_app(*args, **kwargs)
                    capture.append(result)
                    return result

                argv = ["wecom_dev", "--db", str(self.delivery.database_path), "--gmail-read-only",
                        "--gmail-grant-id", grant, "--wecom-startup-config",
                        "--gmail-selection-proxy-config", str(config_file),
                        "--gmail-selection-proxy-secret-store", str(store_dir),
                        "--gmail-selection-batch-id", batch]
                with (patch("sys.argv", argv), patch.object(wecom_dev, "create_app", side_effect=capture_app),
                      patch.object(wecom_dev, "local_wecom_startup_config", return_value=self.config),
                      patch.object(wecom_dev, "make_server", return_value=MagicMock()),
                      patch.object(WeComCallbackService, "start"), patch.object(WeComCallbackService, "stop"),
                      patch.object(logging, "FileHandler", return_value=logging.NullHandler()),
                      redirect_stdout(io.StringIO())):
                    wecom_dev.main()
                return capture[0]
        subjects = {"m1": "验收邮件甲", "m2": "验收邮件甲" if subscription else "验收邮件甲的另一封"}
        private_body = "这是仅在确认后返回的测试正文。"
        requests = []
        base = "/gmail/v1/users/me/messages"

        def google(request, *, timeout):
            url = urllib.parse.urlsplit(request.full_url)
            if subscription and request.full_url == PROXY_ENDPOINT:
                self.assertEqual("POST", request.get_method())
                self.assertEqual("Bearer fake-model-access", request.get_header("Authorization"))
                payload = json.loads(request.data)
                self.assertEqual("gpt-6-luna", payload["model"])
                self.assertEqual("gmail_selection", payload["response_format"]["json_schema"]["name"])
                instruction = payload["messages"][0]
                self.assertEqual("system", instruction["role"])
                self.assertIn("已看到的未读邮件列表", instruction["content"])
                example = json.dumps(json.loads(gmail_conditions("latest")), separators=(",", ":"))
                self.assertIn(example, instruction["content"])
                wire_calls.append(json.loads(payload["messages"][1]["content"]))
                reply = {"model": "gpt-6-luna", "choices": [{"message": {"content": gmail_conditions("latest")}}]}
                if subscription == "known":
                    reply["usage"] = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}
                return io.BytesIO(json.dumps(reply).encode())
            self.assertEqual(("GET", "https", "gmail.googleapis.com"),
                             (request.get_method(), url.scheme, url.netloc))
            self.assertEqual("Bearer fake-gmail-access", request.get_header("Authorization"))
            fields = urllib.parse.parse_qs(url.query)["fields"][0]
            message = url.path.removeprefix(base + "/") if url.path != base else None
            requests.append((message, fields))
            if message is None:
                self.assertEqual(LIST_FIELDS, fields)
                payload = {"messages": [{"id": item} for item in subjects]}
            elif fields == GET_FIELDS:
                payload = {"id": message, "internalDate": str(int((received - timedelta(minutes=1 if message == "m2" else 0)).timestamp() * 1000)),
                           "labelIds": ["INBOX", "UNREAD"], "payload": {"headers": [
                               {"name": "From", "value": "Fixture <mail@example.com>"},
                               {"name": "Subject", "value": subjects[message]}]}}
            else:
                self.assertIn(fields, (GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS))
                part = {"mimeType": "text/plain", "filename": ""}
                if fields == GET_BODY_TEXT_FIELDS:
                    part["body"] = {"data": base64.urlsafe_b64encode(private_body.encode()).decode()}
                payload = {"id": message, "payload": part}
            response = io.BytesIO(json.dumps(payload).encode())
            response.status, response.headers = 200, {}
            return response

        with (patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": client}),
              patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=secret_store),
              patch("runtime.credentials.local_proxy.WindowsDPAPISecretStore", return_value=secret_store),
              patch("runtime.conversation.wecom_dev.load_model_settings") as settings,
              patch("runtime.conversation.wecom_dev.model_client") as model,
              patch("runtime.conversation.wecom_dev.GmailAttachmentAction") as attachments,
              patch("urllib.request.OpenerDirector.open", side_effect=google)):
            for options in ({"model_only": True}, {"calendar_grant_id": "other"}):
                with self.assertRaisesRegex(ValueError, "Gmail read-only"):
                    create_app(self.delivery.database_path, None, gmail_grant_id=grant,
                               gmail_read_only=True, wecom_config=self.config, **options)
            if subscription:
                app, service = make_listener(batch_id)
            else:
                app, service = create_app(self.delivery.database_path, None, gmail_grant_id=grant,
                                          gmail_read_only=True, wecom_config=self.config,
                                          gmail_selection_model_factory=(lambda *_: selector) if semantic else None)
            service.adapter.outbound = self.outbound

            def ask(message_id, text, *, sender="alice"):
                query, body = self.callback(msg_id=message_id, text=text, sender=sender)
                self.assertEqual(("200 OK", b""), self.call_app(app, "POST", query, body))
                self.assertTrue(service.process_one())
                return self.outbound.calls[-1][1] if self.outbound.calls else None

            try:
                if subscription:
                    self.assertIn("验收邮件甲", ask("list-unread", "查询最近未读邮件"))
                    self.assertEqual([], wire_calls)
                    if subscription == "known":
                        scope_sql = "UPDATE automation_grants SET scope_json={} WHERE grant_id='gmail-batch-grant'"
                        db.execute(scope_sql.format("json_remove(scope_json,'$.purpose')"))
                        self.assertIn("未读取正文", ask("wrong-purpose", "打开最新那一封"))
                        self.assertEqual([], wire_calls)
                        db.execute(scope_sql.format("json_set(scope_json,'$.purpose',?)"),
                                   (budget.GMAIL_SELECTION_PURPOSE,))
                    natural = "帮我查看一下最新的一封未读邮件"
                    reply = ask("natural", natural)
                    self.assertEqual(1, len(wire_calls))
                    self.assertEqual(natural, wire_calls[0]["request"])
                    self.assertEqual({"request", "local_now", "displayed_candidates"}, wire_calls[0].keys())
                    self.assertEqual({"key", "received_at", "subject", "sender"},
                                     wire_calls[0]["displayed_candidates"][0].keys())
                    self.assertNotIn(private_body, str(wire_calls))
                    self.assertLessEqual({fields for _, fields in requests}, {LIST_FIELDS, GET_FIELDS})
                    if subscription == "known":
                        stamp = received.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
                        self.assertEqual(f"邮件正文：验收邮件甲\n{stamp} · Fixture\n回复「确认」读取，或回复「取消」。", reply)
                        self.assertIn(private_body, ask("confirm", "确认"))
                        self.assertIn("没有待确认", ask("repeat-confirm", "确认"))
                        self.assertEqual([("m1", GET_BODY_STRUCTURE_FIELDS), ("m1", GET_BODY_TEXT_FIELDS)],
                                         [(msg, f) for msg, f in requests if f not in {LIST_FIELDS, GET_FIELDS}])
                    else:
                        self.assertIn("未读取正文", reply)
                        self.assertIn("没有待确认", ask("confirm", "确认"))
                        self.assertLessEqual({fields for _, fields in requests}, {LIST_FIELDS, GET_FIELDS})
                    service._gateway_local.gateway.close()
                    app, service = make_listener(batch_id)
                    service.adapter.outbound = self.outbound
                    ask("list-after-restart", "查询最近未读邮件")
                    self.assertIn("未读取正文", ask("again", "我想看第一封"))
                    self.assertEqual(1, len(wire_calls))
                    row, = db.execute("SELECT * FROM conversation_model_calls WHERE canary_batch_id=?",
                                      (batch_id,)).fetchall()
                    self.assertEqual((subscription, "gmail_selection", None, None, None, None),
                                     tuple(row[key] for key in ("status", "call_stage", "project_id",
                                           "reserved_amount", "actual_cost", "currency")))
                    self.assertIsNotNone(row["dispatched_at"])
                    if subscription == "known":
                        self.assertEqual(16, json.loads(row["normalized_usage"])["total_tokens"])
                    else:
                        self.assertIsNone(row["normalized_usage"])
                    attachments.assert_not_called()
                    model.assert_not_called()
                    return
                if semantic:
                    self._assert_model_gmail_selection(
                        ask, provider, received.astimezone(ZoneInfo("Asia/Shanghai")), requests, private_body)
                    settings.assert_not_called()
                    model.assert_not_called()
                    attachments.assert_not_called()
                    self.assertNotIn(private_body, str(list(db.iterdump())))
                    return
                draft = "读取主题为【验收邮件甲】的邮件正文"
                listing = ask("list-unread", "这几天有什么没读的邮件？")
                self.assertIn("验收邮件甲", listing)
                self.assertNotIn(private_body, listing)
                self.assertTrue(requests)
                self.assertLessEqual({fields for _, fields in requests}, {LIST_FIELDS, GET_FIELDS})
                subjects["m3"] = subjects["m1"]
                self.assertIn("多封邮件", ask("nonunique", draft))
                self.assertEqual(0, db.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0])
                del subjects["m3"]
                preview = f"邮件正文：验收邮件甲\n{stamp} · Fixture\n回复「确认」读取，或回复「取消」。"
                self.assertEqual(preview, ask("time-only", f"打开{stamp}那封邮件"))
                self.assertIn("没有找到", ask("no-match", "帮我看看完全不匹配那封邮件的正文"))
                self.assertIn("没有待确认", ask("no-stale-confirm", "确认"))
                self.assertIn("多封邮件", ask("ambiguous-fragment", "帮我打开邮件甲那封"))
                self.assertIn("没有找到", ask("subject-not-sender", "查看主题为Fixture那封邮件的正文"))
                self.assertEqual(preview, ask("pre-cancel", f"帮我打开{stamp[-5:]} 邮件甲那封"))
                self.assertIn("没有读取正文", ask("cancel", "取消"))
                pasted = f"读取{stamp} Fixture：{subjects['m1']}这一封邮件的正文"
                self.assertEqual(preview, ask("pre-confirm", pasted))
                self.assertLessEqual({fields for _, fields in requests}, {LIST_FIELDS, GET_FIELDS})
                approved = ask("confirm", "确认")
                self.assertIn(private_body, approved)
                self.assertEqual([("m1", GET_BODY_STRUCTURE_FIELDS), ("m1", GET_BODY_TEXT_FIELDS)],
                                 [(msg, f) for msg, f in requests if f not in {LIST_FIELDS, GET_FIELDS}])
                before = len(requests)
                self.assertIn("没有待确认", ask("confirm-again", "确认"))
                for index, text in enumerate(("下载附件", "发送邮件", "标为已读")):
                    self.assertIn("查询最近未读邮件", ask(f"outside-{index}", text))
                self.assertEqual(before, len(requests))
                settings.assert_not_called()
                model.assert_not_called()
                attachments.assert_not_called()
                self.assertNotIn(private_body, str(list(db.iterdump())))
            finally:
                gateway = getattr(service._gateway_local, "gateway", None)
                if gateway:
                    gateway.close()

    def _assert_model_gmail_selection(self, ask, provider, received, requests, private_body):
        from runtime.harness.llm_client import GMAIL_SELECTION_SCHEMA
        from runtime.tool_adapters.google_gmail import GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS

        db = self.fixture.db
        with patch.object(self.outbound, "send_text", side_effect=OSError("fixture delivery failed")):
            ask("failed-list", "查询最近未读邮件")
        self.assertIn("先查询", ask("before-list", "帮我查看最近的一封"))
        self.assertEqual([], provider.calls)
        listing = ask("list-unread", "查询最近未读邮件")
        self.assertIn("验收邮件甲", listing)
        self.assertIn("先查询", ask("another-session", "帮我查看最近的一封", sender="bob"))
        self.assertEqual([], provider.calls)
        metadata_requests = list(requests)
        logger = "runtime.conversation.wecom_dev.gmail_selection"
        for i, (output, expected, reason) in enumerate((
                (gmail_conditions("none"), "还不能确定", "model_abstained"),
                (gmail_conditions("match", subject_contains="未显示的测试邮件"), "还不能确定", "no_match"),
                (gmail_conditions("match", subject_contains="验收邮件甲"), "有多封邮件符合", "ambiguous"),
                (gmail_conditions("match", from_minute="not-a-date"), "还不能确定", "invalid_conditions"),
                (gmail_conditions("latest", message_ref="m1"), "暂时无法使用模型", "model_unavailable"))):
            provider.output = output
            with self.assertLogs(logger, level="WARNING") as diagnostics:
                self.assertIn(expected, ask(f"unresolved-{i}", "我想看看测试相关的那封"))
            self.assertEqual([f"WARNING:{logger}:gmail_selection reason={reason}"], diagnostics.output)
        self.assertEqual(0, db.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0])
        provider.output = gmail_conditions("latest")
        stamp = received.strftime("%m-%d %H:%M")
        expected = f"邮件正文：验收邮件甲\n{stamp} · Fixture\n回复「确认」读取，或回复「取消」。"
        self.assertEqual(expected, ask("relative", "帮我查看一下最新的一封未读邮件"))
        self.assertIn("没有待确认", ask("other-confirm", "确认", sender="bob"))
        self.assertIn("没有读取正文", ask("cancel", "取消"))
        self.assertIn("没有待确认", ask("late-confirm", "确认"))
        older = received - timedelta(minutes=1)
        provider.output = gmail_conditions("match", from_minute=older.strftime("%Y-%m-%dT%H:%M"),
                                           before_minute=received.strftime("%Y-%m-%dT%H:%M"))
        self.assertIn("邮件正文：验收邮件甲的另一封",
                      ask("time", f"我指的是 {older:%H点%M分} 进来的那条"))
        self.assertIn("没有读取正文", ask("cancel-time", "取消"))
        provider.output = gmail_conditions("latest", sender_contains="fixture")
        with patch.object(self.outbound, "send_text", side_effect=OSError("fixture delivery failed")):
            ask("failed-preview", "Fixture 发我的，最后到的那条想打开看看")
        self.assertIn("没有待确认", ask("undelivered-confirm", "确认"))
        provider.output = gmail_conditions("match", subject_contains="另一封")
        self.assertIn("邮件正文：验收邮件甲的另一封", ask("fragment", "打开写着‘另一封’的那个"))
        self.assertEqual(metadata_requests, requests)
        self.assertIn(private_body, ask("confirmed", "确认"))
        body_fields = {GET_BODY_STRUCTURE_FIELDS, GET_BODY_TEXT_FIELDS}
        self.assertEqual([("m2", GET_BODY_STRUCTURE_FIELDS), ("m2", GET_BODY_TEXT_FIELDS)],
                         [(item, fields) for item, fields in requests if fields in body_fields])
        after_confirm = list(requests)
        self.assertIn("没有待确认", ask("repeat", "确认"))
        self.assertEqual(after_confirm, requests)
        self.assertEqual(9, len(provider.calls))
        for schema, prompt in provider.calls:
            self.assertIs(GMAIL_SELECTION_SCHEMA, schema)
            self.assertEqual({"request", "local_now", "displayed_candidates"}, set(prompt))
            self.assertEqual(["1", "2"], [item["key"] for item in prompt["displayed_candidates"]])
            for item in prompt["displayed_candidates"]:
                self.assertEqual({"key", "received_at", "subject", "sender"}, set(item))
            self.assertNotIn(private_body, str(prompt))
            self.assertNotIn("fake-gmail-access", str(prompt))
        self.assertEqual(9, db.execute("SELECT COUNT(*) FROM conversation_model_calls "
                                       "WHERE call_stage='gmail_selection' AND status='known'").fetchone()[0])
        db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='semantic-budget'")
        self.assertIn("暂时无法使用模型", ask("budget-revoked", "想看早一点收到的那封"))
        self.assertEqual(9, len(provider.calls))
        self.assertEqual(after_confirm, requests)

    def test_gmail_selection_does_not_guess_between_tied_displayed_times(self):
        from runtime.gmail.selection import resolve_selection

        summaries = [{"key": str(i), "received_at": "2026-11-24T10:23",
                      "subject": f"Fixture {i}", "sender": "Fixture"} for i in (1, 2)]
        self.assertEqual((None, "ambiguous"), resolve_selection(gmail_conditions("latest"), summaries))
        self.assertEqual(("2", None), resolve_selection(
            gmail_conditions("latest", subject_contains="Fixture 2"), summaries))
        self.assertEqual(("2", None), resolve_selection(gmail_conditions("2"), summaries))
        self.assertEqual((None, "no_match"), resolve_selection(gmail_conditions("3"), summaries))
        self.assertEqual((None, "invalid_conditions"), resolve_selection(gmail_conditions("match"), summaries))

    def test_calendar_read_write_callback_uses_only_primary_and_approval(self):
        from zoneinfo import ZoneInfo

        from runtime.calendar.google_connect import client_binding_ref
        from runtime.calendar.write import WORKFLOW_ID
        from runtime.conversation.wecom_dev import create_app
        from runtime.credentials import CredentialMetadataRepository, CredentialMetadataV1
        from runtime.credentials.google_oauth import CALENDAR_SCOPE, CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE, OIDC_SCOPE
        from runtime.scope.store import ScopeStore
        from runtime.tool_adapters.google_calendar import GOOGLE_BINDING
        from runtime.workflows.definitions import CALENDAR_BRIEFING_ID
        from tests.runtime.test_calendar_capability import SecretStore

        db = self.fixture.db
        now = datetime.now(timezone.utc)
        beijing = ZoneInfo("Asia/Shanghai")
        tomorrow = now.astimezone(beijing).date() + timedelta(days=1)
        client, account = "calendar-fixture-client", "google-fixture"
        read_grant, write_grant = "calendar-read-fixture", "calendar-write-fixture"
        secret_store = SecretStore()
        for ref, grant, workflow, binding, scope, capabilities, channels in (
                ("credential-1", read_grant, CALENDAR_BRIEFING_ID, GOOGLE_BINDING, CALENDAR_SCOPE,
                 ["calendar-read"], ["wecom"]),
                ("credential-2", write_grant, WORKFLOW_ID, CALENDAR_WRITE_BINDING, CALENDAR_WRITE_SCOPE,
                 ["calendar-create", "calendar-update"], [])):
            secret_store.records[(ref, 2)] = f"fake-access-{ref}"
            CredentialMetadataRepository(db).create(CredentialMetadataV1(
                ref, "google", "user", account, client_binding_ref(client), binding,
                (scope, OIDC_SCOPE), "active", now + timedelta(hours=1), None, 2, now, now))
            db.execute("""INSERT INTO automation_grants
                       (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                        status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
                       (grant, workflow, "user", json.dumps({"version": 1, "capabilities": capabilities,
                           "accounts": [account], "calendars": ["primary"]}),
                        json.dumps({"version": 1, "channels": channels}), "Asia/Shanghai",
                        (now - timedelta(days=1)).isoformat(), (now + timedelta(days=1)).isoformat(),
                        now.isoformat(), now.isoformat(), now.isoformat()))

        events = []

        def google(request, *, timeout):
            url = urllib.parse.urlsplit(request.full_url)
            self.assertEqual(("https", "www.googleapis.com", "/calendar/v3/calendars/primary/events"),
                             (url.scheme, url.netloc, url.path))
            method, params = request.get_method(), urllib.parse.parse_qs(url.query)
            if method == "POST":
                self.assertEqual(["none"], params["sendUpdates"])
                self.assertEqual("Bearer fake-access-credential-2", request.get_header("Authorization"))
                event = json.loads(request.data)
                self.assertEqual({"id", "summary", "start", "end", "reminders"}, set(event))
                self.assertEqual({"useDefault": False, "overrides": []}, event["reminders"])
                self.assertEqual("Stephen验收创建", event["summary"])
                self.assertEqual(f"{tomorrow}T15:30:00+08:00", event["start"]["dateTime"])
                self.assertEqual(f"{tomorrow}T15:45:00+08:00", event["end"]["dateTime"])
                payload = {**event, "status": "confirmed", "etag": '"fixture-etag"'}
                events.append(payload)
            else:
                self.assertEqual("GET", method)
                self.assertEqual("Bearer fake-access-credential-1", request.get_header("Authorization"))
                self.assertEqual([f"{tomorrow}T00:00:00+08:00"], params["timeMin"])
                self.assertEqual([f"{tomorrow + timedelta(days=1)}T00:00:00+08:00"], params["timeMax"])
                items = [{k: v for k, v in event.items() if k != "reminders"} for event in events]
                payload = {"accessRole": "owner", "items": items}
            response = io.BytesIO(json.dumps(payload).encode())
            response.status = 201 if method == "POST" else 200
            return response

        with (patch.dict(os.environ, {"GOOGLE_OAUTH_CLIENT_ID": client}),
              patch("runtime.conversation.wecom_dev.WindowsDPAPISecretStore", return_value=secret_store),
              patch("runtime.conversation.wecom_dev.load_model_settings") as settings,
              patch("runtime.conversation.wecom_dev.model_client") as model,
              patch("urllib.request.OpenerDirector.open", side_effect=google) as http):
            for options in ({}, {"calendar_write_grant_id": write_grant, "model_only": True},
                            {"calendar_write_grant_id": write_grant, "gmail_grant_id": "unused"},
                            {"calendar_write_grant_id": write_grant, "calendar_read_only": True}):
                with self.assertRaisesRegex(ValueError, "Calendar read/write"):
                    create_app(self.delivery.database_path, None, calendar_grant_id=read_grant,
                               calendar_read_write=True, wecom_config=self.config, **options)
            app, service = create_app(self.delivery.database_path, None, calendar_grant_id=read_grant,
                                      calendar_write_grant_id=write_grant, calendar_read_write=True,
                                      wecom_config=self.config)
            service.adapter.outbound = self.outbound

            def ask(message_id, text):
                query, body = self.callback(msg_id=message_id, text=text)
                self.assertEqual(("200 OK", b""), self.call_app(app, "POST", query, body))
                self.assertTrue(service.process_one())
                return self.outbound.calls[-1][1]

            try:
                self.assertIn("仅支持日程", ask("unsupported", "查看我的邮件"))
                self.assertEqual(f"Stephen验收拒绝，{tomorrow} 15:00–15:15（北京时间）。\n回复「确认」或「取消」。",
                                 ask("draft-reject", "明天下午3点帮我安排Stephen验收拒绝，15分钟"))
                self.assertEqual(f"已取消创建日程：Stephen验收拒绝，{tomorrow} 15:00–15:15（北京时间）",
                                 ask("reject", "取消"))
                self.assertEqual(f"Stephen验收创建，{tomorrow} 15:30–15:45（北京时间）。\n回复「确认」或「取消」。",
                                 ask("draft-approve", "明天下午3点30分帮我安排Stephen验收创建，15分钟"))
                scope_store = ScopeStore(db)
                project = scope_store.create("user", "隔离项目")
                scope_store.select("user", project.project_id)
                self.assertIn("个人模式", ask("confirm-in-project", "确认"))
                scope_store.select("user", None)
                http.assert_not_called()
                self.assertEqual(f"日程已创建：Stephen验收创建，{tomorrow} 15:30–15:45（北京时间）",
                                 ask("approve", "确认"))
                self.assertIn("没有待确认操作", ask("approve-again", "确认"))
                reply = ask("read-back", f"查询 {tomorrow} 的日程")
                self.assertIn("15:30 Stephen验收创建", reply)
                self.assertNotIn("Stephen验收拒绝", reply)

                self.assertIn("Stephen待办", ask("draft-create", "明天下午4点帮我安排Stephen待办，15分钟"))
                self.assertEqual(f"Stephen验收创建，{tomorrow} 15:30 → {tomorrow} 17:00（北京时间）。\n"
                                 "回复「确认」或「取消」。",
                                 ask("draft-update", "把明天下午3点30分的Stephen验收创建改到下午5点"))
                for operation in ("确认", "取消"):
                    self.assertEqual("有多项操作待确认，本次未处理。请等它们过期后，每次只提交一项。",
                                     ask(f"ambiguous-{operation}", operation))
                prior_id = db.execute("SELECT approval_id FROM approval_requests WHERE status='pending' "
                                      "AND action_name='calendar.create'").fetchone()[0]
                self.assertEqual("请直接回复「确认」或「取消」。",
                                 ask("numbered-confirmation", f"确认 {prior_id}"))
            finally:
                service._gateway_local.gateway.close()

            self.assertEqual(["POST", "GET", "GET"], [call.args[0].get_method() for call in http.call_args_list])
            self.assertEqual(1, len(events))
            self.assertEqual([("rejected", "not_started"), ("approved", "completed"),
                              ("pending", "not_started"), ("pending", "not_started")],
                             [tuple(row) for row in db.execute(
                                 "SELECT status, execution_status FROM approval_requests ORDER BY rowid")])
            settings.assert_not_called()
            model.assert_not_called()

    def test_control_only_wecom_research_grant_requires_user_confirmation(self):
        from runtime.ai_research.grants import ResearchSourceAccess
        from runtime.conversation.wecom_dev import create_app

        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       side_effect=AssertionError("control-only must not call a model")):
            app, service = create_app(self.delivery.database_path, None, control_only=True)
            service.adapter.outbound = self.outbound
            try:
                def send(command, key):
                    query, body = self.callback(msg_id=key, text=command)
                    self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                    self.assertTrue(service.process_one())
                    return self.outbound.calls[-1][1]

                preview = send("预览研究来源授权", "research-preview")
                code = re.search(r"确认研究来源授权 ([0-9a-f]{8})", preview)[1]
                self.assertFalse(ResearchSourceAccess(self.fixture.db).active("user"))
                self.assertIn("Grant ID", send(f"确认研究来源授权 {code}", "research-confirm"))
                self.assertEqual(1, len(ResearchSourceAccess(self.fixture.db).active("user")))
                self.assertIn("已停用", send("停用研究来源授权", "research-disable"))
                self.assertFalse(ResearchSourceAccess(self.fixture.db).active("user"))
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()

    def test_opt_in_dpapi_wecom_config_does_not_require_process_secrets(self):
        from runtime.conversation.wecom_dev import create_app, local_wecom_startup_config
        values = {
            "WECOM_CORP_ID": self.config.corp_id,
            "WECOM_AGENT_ID": str(self.config.agent_id),
            "WECOM_CALLBACK_TOKEN": self.config.callback_token,
            "WECOM_ENCODING_AES_KEY": self.config.encoding_aes_key,
            "WECOM_CORP_SECRET": self.config.corp_secret,
            "WECOM_SENDER_USERS_JSON": json.dumps(dict(self.config.sender_users)),
        }
        with patch("runtime.release.runner_startup.load", return_value=values), patch(
                "runtime.conversation.wecom_dev.WeComConfig.from_environment",
                side_effect=AssertionError("WeCom environment must not be used")):
            config = local_wecom_startup_config()
            app, service = create_app(self.delivery.database_path, None,
                                      control_only=True, wecom_config=config)
            service.adapter.outbound = self.outbound
            try:
                query, body = self.callback(msg_id="dpapi-config", text="当前模式")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.assertIn("个人", self.outbound.calls[-1][1])
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()

    def test_control_only_wecom_and_cli_share_goal_task_without_model(self):
        from runtime.conversation.wecom_dev import create_app
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        from runtime.goals.store import GoalStore
        from runtime.goals.tasks import GoalTaskStore

        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       side_effect=AssertionError("model must not be configured")):
            app, service = create_app(self.delivery.database_path, None, control_only=True)
            service.adapter.outbound = self.outbound
            try:
                query, body = self.callback(msg_id="control-goal", text="创建目标：整理资料")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.confirm_goal_write(app, service)
                goal = GoalStore(self.fixture.db).list("user")[0]
                sid = "S-1-5-21-123-456-789-1001"
                def cli(command, key):
                    return execute(self.fixture.db, "user", sid, command, key, command,
                                   expected_mode="personal",
                                   expected_state=control_revision(self.fixture.db, "user"))[0]
                self.assertIn("整理资料", execute(self.fixture.db, "user", sid,
                                              "列出目标", None, None)[0].text)
                for index, field in enumerate(("完成标准：有检查结果", "期限：本周", "复查节奏：手动")):
                    self.assertEqual("completed", cli(
                        f"设置目标 {goal.goal_id[:8]} {field}", f"control-set-{index}").status)
                self.assertEqual("completed", cli(
                    f"确认目标 {goal.goal_id[:8]}", "control-confirm").status)
                stale_state = control_revision(self.fixture.db, "user")
                command = f"创建目标任务 {goal.goal_id[:8]}：校对；完成标准：记录确认"
                query, body = self.callback(msg_id="control-task", text=command)
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.confirm_goal_write(app, service)
                self.assertEqual(1, len(GoalTaskStore(self.fixture.db).list_for_goal(
                    "user", goal.goal_id[:8])))
                with self.assertRaisesRegex(ValueError, "control state changed"):
                    execute(self.fixture.db, "user", sid, f"暂停目标 {goal.goal_id[:8]}",
                            "stale-pause", f"暂停目标 {goal.goal_id[:8]}",
                            expected_mode="personal", expected_state=stale_state)
                memory_state = control_revision(self.fixture.db, "user")
                query, body = self.callback(msg_id="control-memory", text="以后用中文回复")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.assertIn("中文", execute(self.fixture.db, "user", sid,
                                             "列出我的记忆", None, None)[0].text)
                with self.assertRaisesRegex(ValueError, "control state changed"):
                    execute(self.fixture.db, "user", sid, "创建目标：旧状态",
                            "stale-memory-control", "创建目标：旧状态",
                            expected_mode="personal", expected_state=memory_state)
                query, body = self.callback(msg_id="control-free-text", text="帮我查邮件")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.assertIn("请求未执行", self.outbound.calls[-1][1])
                self.assertEqual([], self.fixture.public.calls)
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config):
            with self.assertRaisesRegex(ValueError, "cannot accept Capability Grants"):
                create_app(self.delivery.database_path, "grant", control_only=True)
    def test_cli_wecom_web_share_project_goal_and_reject_stale_confirmation(self):
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        from runtime.conversation.wecom_dev import create_app
        from runtime.goals.store import GoalStore
        from runtime.goals.tasks import GoalTaskStore
        from runtime.scope.store import ScopeStore
        from runtime.web.__main__ import WebControlApp

        db, user, sid = self.fixture.db, "user", "S-1-5-21-123-456-789-1001"
        def cli(command, key):
            project = ScopeStore(db).current(user)
            return execute(db, user, sid, command, key, command,
                           expected_mode=project.project_id if project else "personal",
                           expected_state=control_revision(db, user))[0]

        self.assertEqual("completed", cli("创建项目：A", "e2e-project-a").status)
        project_a = ScopeStore(db).projects(user)[0]
        self.assertEqual("completed", cli(
            f"进入项目 {project_a.project_id[:8]}", "e2e-enter-a").status)
        salt = b"test-salt-value-12345"
        web = WebControlApp(self.delivery.database_path, {
            "user_ref": user, "password_salt": salt.hex(),
            "password_hash": hashlib.pbkdf2_hmac("sha256", b"correct", salt, 200000).hex(),
            "session_key": (b"secret-key-value-1234567890-1234567890").hex(),
        })
        def request(path, method="GET", form=None, cookie=""):
            payload = urllib.parse.urlencode(form or {}).encode()
            headers = []
            def respond(status, values):
                headers.extend((status, dict(values)))
            page = b"".join(web({"PATH_INFO": path, "REQUEST_METHOD": method,
                                  "CONTENT_TYPE": "application/x-www-form-urlencoded",
                                  "CONTENT_LENGTH": str(len(payload)),
                                  "wsgi.input": io.BytesIO(payload), "HTTP_COOKIE": cookie},
                                 respond)).decode()
            return headers[0], headers[1], page
        def hidden(page):
            return dict(re.findall(r"<input type='hidden' name='([^']+)' value='([^']*)'>", page))
        def wecom(app, service, command, message_id):
            query, body = self.callback(text=command, msg_id=message_id)
            self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
            self.confirm_goal_write(app, service)
            return query, body

        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       side_effect=AssertionError("control-only must not call a model")):
            app, service = create_app(self.delivery.database_path, None, control_only=True)
            service.adapter.outbound = self.outbound
            try:
                query, body = wecom(app, service, "创建目标：项目交付", "e2e-goal")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertFalse(service.process_one())
                goals = GoalStore(db, project_a.project_id).list(user)
                self.assertEqual(1, len(goals))
                goal = goals[0]
                for index, field in enumerate(("完成标准：结果已审阅", "期限：本周", "复查节奏：手动")):
                    self.assertEqual("completed", cli(
                        f"设置目标 {goal.goal_id[:8]} {field}", f"e2e-field-{index}").status)
                self.assertEqual("completed", cli(
                    f"确认目标 {goal.goal_id[:8]}", "e2e-confirm").status)
                wecom(app, service, f"创建目标任务 {goal.goal_id[:8]}：校对；完成标准：审阅记录",
                      "e2e-task")
                task = GoalTaskStore(db, GoalStore(db, project_a.project_id)).list_for_goal(
                    user, goal.goal_id[:8])[0]
                status, headers, _ = request("/login", "POST", {"password": "correct"})
                self.assertEqual("200 OK", status)
                cookie = headers["Set-Cookie"].split(";", 1)[0]
                _, _, page = request("/", cookie=cookie)
                self.assertIn("项目｜A", page)
                self.assertIn("项目交付", page)
                self.assertIn("校对", page)
                self.assertIn("证据 0 条", page)
                self.assertIn("项目自动复查未启用", page)
                self.assertIn("项目自动复查未启用", cli(f"目标详情 {goal.goal_id[:8]}", "e2e-detail").text)
                wecom(app, service, f"目标详情 {goal.goal_id[:8]}", "e2e-detail-wecom")
                self.assertIn("项目自动复查未启用", self.outbound.calls[-1][1])
                csrf = hidden(page)["csrf"]
                command = f"暂停目标 {goal.goal_id[:8]}"
                preview = hidden(request("/preview", "POST", {
                    "csrf": csrf, "command": command}, cookie)[2])
                self.assertEqual("completed", cli(
                    f"开始目标任务 {task.task_id[:8]}", "e2e-start").status)
                self.assertEqual("completed", cli(
                    f"记录任务证据 {task.task_id[:8]} 用户确认：已检查交付内容",
                    "e2e-evidence").status)
                self.assertEqual("409 Conflict", request(
                    "/execute", "POST", preview, cookie)[0])
                self.assertEqual("confirmed", GoalStore(db, project_a.project_id).get(
                    user, goal.goal_id[:8]).status)
                fresh = hidden(request("/preview", "POST", {
                    "csrf": csrf, "command": command}, cookie)[2])
                self.assertEqual("200 OK", request("/execute", "POST", fresh, cookie)[0])
                self.assertEqual("paused", GoalStore(db, project_a.project_id).get(
                    user, goal.goal_id[:8]).status)
                _, _, page = request("/", cookie=cookie)
                self.assertIn("已暂停", page)
                self.assertIn("校对", page)
                self.assertIn("证据 1 条", page)
                wecom(app, service, f"目标任务详情 {task.task_id[:8]}", "e2e-evidence-read")
                self.assertIn("已检查交付内容", self.outbound.calls[-1][1])
                goal_updated = db.execute("SELECT updated_at FROM personal_goals WHERE goal_id=?",
                                          (goal.goal_id,)).fetchone()[0]
                task_updated = db.execute("SELECT updated_at FROM personal_goal_tasks WHERE task_id=?",
                                          (task.task_id,)).fetchone()[0]
                for visible in (f"更新：{goal_updated}", f"更新：{task_updated}"):
                    self.assertIn(visible, page)
                self.assertIn(f"更新：{goal_updated}",
                              cli(f"目标详情 {goal.goal_id[:8]}", "e2e-updated-goal").text)
                self.assertIn(f"更新：{task_updated}",
                              cli(f"目标任务详情 {task.task_id[:8]}", "e2e-updated-task").text)
                wecom(app, service, f"目标详情 {goal.goal_id[:8]}", "e2e-goal-updated-wecom")
                self.assertIn(f"更新：{goal_updated}", self.outbound.calls[-1][1])
                wecom(app, service, f"目标任务详情 {task.task_id[:8]}", "e2e-task-updated-wecom")
                self.assertIn(f"更新：{task_updated}", self.outbound.calls[-1][1])
                self.assertEqual("completed", cli("创建项目：B", "e2e-project-b").status)
                project_b = next(p for p in ScopeStore(db).projects(user) if p.name == "B")
                wecom(app, service, f"进入项目{project_b.project_id[:8]}", "e2e-enter-b")
                _, _, page = request("/", cookie=cookie)
                self.assertIn("项目｜B", page)
                self.assertNotIn("项目交付", page)
                with self.assertRaisesRegex(ValueError, "mode changed"):
                    execute(db, user, sid, "创建目标：旧项目误写", "e2e-stale",
                            "创建目标：旧项目误写", expected_mode=project_a.project_id,
                            expected_state=control_revision(db, user))
                wecom(app, service, f"进入项目 {project_a.project_id[:8]}", "e2e-return-a")
                _, _, page = request("/", cookie=cookie)
                self.assertIn("项目交付", page)
                self.assertIn("校对", page)
                self.assertEqual("completed", cli("标记当前项目敏感", "e2e-sensitive").status)
                wecom(app, service, "当前模式", "e2e-sensitive-read")
                self.assertIn("敏感", self.outbound.calls[-1][1])
                _, _, page = request("/", cookie=cookie)
                self.assertIn("敏感", page)
                self.assertIn("恢复当前项目普通", page)
                csrf = hidden(page)["csrf"]
                restore = hidden(request("/preview", "POST", {
                    "csrf": csrf, "command": "恢复当前项目普通"}, cookie)[2])
                self.assertEqual("200 OK", request("/execute", "POST", restore, cookie)[0])
                self.assertEqual("standard", ScopeStore(db).current(user).sensitivity)
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()
    def test_personal_goal_review_reason_shared_after_restart_and_pause(self):
        from runtime.__main__ import tick
        from runtime.cli.__main__ import execute
        from runtime.conversation.wecom_dev import create_app
        from runtime.database.connection import connect, require_schema
        from runtime.database.repositories import Repository
        from runtime.goals.reviews import GoalReviewStore
        from runtime.goals.store import GoalStore
        from runtime.notifications.channels.wecom import wecom_channel_registry
        from runtime.web.__main__ import WebControlApp
        from tests.runtime.test_goal_review_workflow import ReviewedAgent

        db_path = self.delivery.database_path
        db = self.fixture.db
        now = datetime.now(timezone.utc)
        db.execute("UPDATE automation_grants SET valid_from_at=?,expires_at=? WHERE grant_id='grant'",
                   ((now - timedelta(days=1)).isoformat(timespec="seconds"),
                    (now + timedelta(days=90)).isoformat(timespec="seconds")))
        self.config = WeComConfig(self.config.corp_id, self.config.agent_id,
            self.config.callback_token, self.config.encoding_aes_key,
            self.config.corp_secret, {"alice": "user"})
        salt = b"test-salt-value-12345"
        web = WebControlApp(db_path, {
            "user_ref": "user", "password_salt": salt.hex(),
            "password_hash": hashlib.pbkdf2_hmac("sha256", b"correct", salt, 200000).hex(),
            "session_key": (b"secret-key-value-1234567890-1234567890").hex(),
        })
        def page(cookie):
            headers = []
            def respond(status, values):
                headers.extend((status, dict(values)))
            body = b"".join(web({"PATH_INFO": "/", "REQUEST_METHOD": "GET",
                                  "HTTP_COOKIE": cookie}, respond)).decode()
            self.assertEqual("200 OK", headers[0])
            return body
        login_body = urllib.parse.urlencode({"password": "correct"}).encode()
        headers = []
        web({"PATH_INFO": "/login", "REQUEST_METHOD": "POST",
             "CONTENT_TYPE": "application/x-www-form-urlencoded",
             "CONTENT_LENGTH": str(len(login_body)), "wsgi.input": io.BytesIO(login_body)},
            lambda status, values: headers.extend((status, dict(values))))
        self.assertEqual("200 OK", headers[0])
        cookie = headers[1]["Set-Cookie"].split(";", 1)[0]
        def wecom(app, service, command, message_id):
            query, body = self.callback(text=command, msg_id=message_id)
            self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
            return self.confirm_goal_write(app, service)

        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client",
                       side_effect=AssertionError("control-only must not call a model")):
            app, service = create_app(db_path, None, control_only=True)
            service.adapter.outbound = self.outbound
            try:
                wecom(app, service, "创建目标：每周研究跟踪", "review-goal")
                goal = GoalStore(db).list("user")[0]
                short = goal.goal_id[:8]
                for index, field in enumerate(("完成标准：有来源的周报", "期限：无期限",
                                                "复查节奏：每天复查")):
                    wecom(app, service, f"设置目标 {short} {field}", f"review-field-{index}")
                wecom(app, service, f"确认目标 {short}", "review-confirm")
                wecom(app, service, f"申请启用目标复查 {short} 每天 09:00 Asia/Shanghai",
                      "review-schedule")
                preview = wecom(app, service, f"预览目标复查授权 {short}", "review-preview")
                approval = re.search(r"确认目标复查授权 ([0-9a-f]{8})", preview)
                self.assertIsNotNone(approval)
                wecom(app, service, f"确认目标复查授权 {approval[1]}", "review-authorize")
                authorization = GoalReviewStore(db).authorization("user", short)
                self.assertEqual("active", authorization["status"])
                schedule_id = authorization["schedule_id"]
                agent = ReviewedAgent()
                from runtime.ai_research.grants import ResearchSourceAccess
                source_access = ResearchSourceAccess(db)
                source_grant = source_access.confirm("user", source_access.preview("user"))
                source_url = "https://example.org/verified-research-source"
                db.execute("INSERT INTO ai_research_source_refs "
                           "(provenance_ref,user_ref,grant_ref,search_call_ref,"
                           "source_catalog_version,source_id,stable_id,canonical_url,"
                           "published_at,observed_at,source_version) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (agent.source_ref, "user", source_grant, "research-search", "2",
                            "github-transformers", "article-1", source_url,
                            now.isoformat(), now.isoformat(), "body:" + "a" * 64))
                channels = wecom_channel_registry(self.config, self.outbound)
                due = datetime.fromisoformat(Repository(db).one(
                    "schedules", "schedule_id", schedule_id)["next_run_at"])
                self.assertEqual("succeeded", tick(Repository(db), due, agent=agent,
                    channels=channels)["processed"][0]["outcome"])
                first_page = page(cookie)
                self.assertIn("最近自动复查通知：本次复查变化已通知", first_page)
                detail = execute(db, "user", "S-1-5-21-123-456-789-1001",
                                 f"目标详情 {short}", None, None)[0].text
                for visible in (agent.safe_summary, "Tool 来源可追溯", source_url,
                                "下一步：自动复查按已授权周期进行", "本次复查变化已通知"):
                    self.assertIn(visible, first_page)
                    self.assertIn(visible, detail)
                self.assertEqual(1, len(agent.calls))
                service._gateway_local.gateway.agent.harness.store.db.close()
                self.fixture.db.close()
                self.fixture.db = db = connect(db_path)
                require_schema(db)
                app, service = create_app(db_path, None, control_only=True)
                service.adapter.outbound = self.outbound
                self.assertEqual([], tick(Repository(db), due, agent=agent,
                    channels=channels)["processed"])
                due = datetime.fromisoformat(Repository(db).one(
                    "schedules", "schedule_id", schedule_id)["next_run_at"])
                self.assertEqual("succeeded_silent", tick(Repository(db), due,
                    agent=agent, channels=channels)["processed"][0]["outcome"])
                second_page = page(cookie)
                second_detail = execute(db, "user", "S-1-5-21-123-456-789-1001",
                                        f"目标详情 {short}", None, None)[0].text
                wecom_detail = wecom(app, service, f"目标详情 {short}", "review-detail")
                for visible in (agent.safe_summary, "Tool 来源可追溯", source_url,
                                "下一步：自动复查按已授权周期进行",
                                "本次内容无实质变化，未重复发送"):
                    for surface in (second_page, second_detail, wecom_detail):
                        self.assertIn(visible, surface)
                self.assertEqual(2, len(agent.calls))
                delivered = db.execute("SELECT count(*) FROM notification_deliveries "
                                       "WHERE status='delivered'").fetchone()[0]
                self.assertEqual(1, delivered)
                wecom(app, service, f"暂停目标 {short}", "review-pause")
                self.assertIn("已暂停", page(cookie))
                due = datetime.fromisoformat(Repository(db).one(
                    "schedules", "schedule_id", schedule_id)["next_run_at"])
                self.assertEqual([], tick(Repository(db), due, agent=agent,
                    channels=channels)["processed"])
                self.assertEqual(1, db.execute("SELECT count(*) FROM notification_deliveries "
                                               "WHERE status='delivered'").fetchone()[0])
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()
    def test_development_listener_routes_goal_without_model_or_tool(self):
        from runtime.conversation.wecom_dev import create_app
        from runtime.goals import GoalStore

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?, expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))

        class NoModel:
            def complete_plan(self, context):
                raise AssertionError("Goal management must not call a model")

        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                       "runtime.conversation.wecom_dev.model_client", return_value=NoModel()):
            app, service = create_app(self.delivery.database_path, "grant")
            service.adapter.outbound = self.outbound
            query, body = self.callback(text="创建目标：整理发布资料")
            self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
            try:
                self.assertTrue(service.process_one())
                self.assertEqual((), GoalStore(self.fixture.db).list("user"))
                self.assertIn("影响预览", self.outbound.calls[-1][1])
                self.confirm_goal_write(app, service)
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()
        goals = GoalStore(self.fixture.db).list("user")
        self.assertEqual(1, len(goals))
        self.assertEqual("draft", goals[0].status)
        self.assertIn("尚未执行或通知", self.outbound.calls[-1][1])
        self.assertEqual([], self.fixture.public.calls)
        self.assertEqual(0, self.fixture.db.execute(
            "SELECT count(*) FROM notification_intents").fetchone()[0])
    def test_model_client_role_override_preserves_default(self):
        from runtime.conversation.wecom_dev import model_client

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            proxy = home / "proxy.toml"
            proxy.write_text('[[api-keys]]\nkey = "test-key"\n', encoding="utf-8")
            (home / ".codex").mkdir()
            (home / ".codex" / "config.toml").write_text(
                'model = "gpt-6-sol"\n', encoding="utf-8")
            with patch("runtime.conversation.wecom_dev.PROXY_CONFIG", proxy), patch(
                    "runtime.conversation.wecom_dev.Path.home", return_value=home):
                self.assertEqual("gpt-6-sol", model_client().provider.model)
                self.assertEqual("gpt-6-luna", model_client(" gpt-6-luna ").provider.model)
                self.assertEqual("gpt-6-sol", model_client(" ").provider.model)

    def test_planner_fallback_requires_explicit_distinct_approved_origin(self):
        from runtime.conversation.wecom_dev import planner_fallback_client
        from runtime.harness import LLMClient, OpenAICompatibleProvider

        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "first", "key"),
            model_id="first", provider_id="local-proxy")
        keys = {key: "" for key in (
            "STEPHEN_FALLBACK_PROVIDER_ID", "STEPHEN_FALLBACK_MODEL",
            "STEPHEN_FALLBACK_ENDPOINT", "STEPHEN_FALLBACK_API_KEY",
            "STEPHEN_FALLBACK_APPROVAL")}
        with patch.dict(os.environ, keys):
            self.assertIsNone(planner_fallback_client(primary))
            values = {"STEPHEN_FALLBACK_PROVIDER_ID": "other-provider",
                      "STEPHEN_FALLBACK_MODEL": "second",
                      "STEPHEN_FALLBACK_ENDPOINT": "https://other.example/v1/chat/completions",
                      "STEPHEN_FALLBACK_API_KEY": "secret",
                      "STEPHEN_FALLBACK_APPROVAL": "personal-context"}
            with patch.dict(os.environ, values):
                alternate = planner_fallback_client(primary)
                self.assertEqual("other-provider", alternate.provider_id)
                self.assertEqual("second", alternate.model_id)
            for change in ({"STEPHEN_FALLBACK_APPROVAL": ""},
                           {"STEPHEN_FALLBACK_ENDPOINT":
                            "http://127.0.0.1:8317/another-path"},
                           {"STEPHEN_FALLBACK_PROVIDER_ID": "local-proxy"}):
                with patch.dict(os.environ, values | change), self.assertRaises(ValueError):
                    planner_fallback_client(primary)

    def test_development_fallback_stays_off_until_user_confirms_and_revokes(self):
        from runtime.conversation.wecom_dev import create_app
        from runtime.harness import (ConversationTurn, HarnessContext, LLMClient,
                                     OpenAICompatibleProvider)

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?,expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))
        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "first", "key"),
            model_id="first", provider_id="local-proxy")
        alternate = LLMClient(OpenAICompatibleProvider(
            "https://other.example/v1/chat/completions", "second", "secret"),
            model_id="second", provider_id="other-provider")
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                "runtime.conversation.wecom_dev.model_client", return_value=primary), patch(
                "runtime.conversation.wecom_dev.planner_fallback_client",
                return_value=alternate):
            _, service = create_app(self.delivery.database_path, "grant")
            gateway = service.gateway_factory()
            try:
                scope = gateway.agent
                planner = scope.harness.planner
                session = scope.create_session("user")
                context = HarnessContext(
                    "hello", (ConversationTurn("a", "user", "hello", "t"),), (), ())
                allowed = lambda: planner.fallback_context_allowed(
                    context, {"current_user_message": "hello"})
                self.assertIs(alternate.provider, planner.fallback_model.provider)
                self.assertEqual((alternate.provider_id, alternate.model_id),
                                 (planner.fallback_model.provider_id, planner.fallback_model.model_id))
                self.assertTrue(planner.fallback_model.conversation_budget_required)
                self.assertFalse(allowed())
                preview = scope.interactive(session, "user", "预览规划备用模型")
                code = preview.text.rsplit("确认规划备用模型 ", 1)[1][:8]
                self.assertFalse(allowed())
                scope.interactive(session, "user", f"确认规划备用模型 {code}")
                self.assertTrue(allowed())
                scope.interactive(session, "user", "停用规划备用模型")
                self.assertFalse(allowed())
                self.assertEqual("primary", planner.planning_route(context, {}))
                preview = scope.interactive(session, "user", "预览独立规划授权")
                code = preview.text.rsplit("确认独立规划授权 ", 1)[1][:8]
                scope.interactive(session, "user", f"确认独立规划授权 {code}")
                explicit = HarnessContext("用独立模型规划：hello", (), (), ())
                self.assertEqual("user_request", planner.planning_route(explicit, {}))
                scope.interactive(session, "user", "默认规划模型 独立")
                self.assertEqual("user_default", planner.planning_route(context, {}))
                sensitive = HarnessContext("我的密码是abc", (), (), ())
                self.assertEqual("primary_scope", planner.planning_route(sensitive, {}))
                private = HarnessContext("hello", (ConversationTurn(
                    "a", "user", "private", "t", private=True),), (), ())
                self.assertEqual("primary_scope", planner.planning_route(private, {}))
                sensitive_request = HarnessContext("用独立模型规划：我的密码是abc", (), (), ())
                private_request = HarnessContext("用独立模型规划：hello", private.session_context, (), ())
                self.assertEqual("denied", planner.planning_route(sensitive_request, {}))
                self.assertEqual("denied", planner.planning_route(private_request, {}))
                from runtime.harness.planner import PlanValidationError
                with self.assertRaises(PlanValidationError):
                    planner.propose(sensitive_request)
                scope.interactive(session, "user", "停用独立规划模型")
                self.assertEqual("primary", planner.planning_route(context, {}))
                self.assertEqual("denied", planner.planning_route(explicit, {}))
                code = scope.interactive(session, "user", "预览独立回答授权").text.rsplit(
                    "确认独立回答授权 ", 1)[1][:8]
                self.assertIn("已授权", scope.interactive(session, "user", f"确认独立回答授权 {code}").text)
                with patch.object(OpenAICompatibleProvider, "complete") as transport:
                    self.assertEqual("blocked", scope.interactive(session, "user", "用独立模型回答：解释排序").state)
                    transport.assert_not_called()
            finally:
                scope.harness.store.db.close()

    def test_wecom_callback_independent_reply_is_granted_and_deduplicated(self):
        from runtime.conversation.wecom_dev import create_app

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?,expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))
        primary = AnswerModel("local-proxy", "local", "http://127.0.0.1:8317/v1/chat/completions")
        alternate = AnswerModel("other-provider", "remote", "https://other.example/chat/completions")
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                "runtime.conversation.wecom_dev.model_client", return_value=primary), patch(
                "runtime.conversation.wecom_dev.planner_fallback_client",
                return_value=alternate):
            app, service = create_app(self.delivery.database_path, "grant")
            service.adapter.outbound = self.outbound
            try:
                def send(command, key):
                    query, body = self.callback(msg_id=key, text=command)
                    self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                    self.assertTrue(service.process_one())
                    return query, body, self.outbound.calls[-1][1]
                _, _, preview = send("预览独立回答授权", "answer-preview")
                code = re.search(r"确认独立回答授权 ([0-9a-f]{8})", preview)[1]
                send(f"确认独立回答授权 {code}", "answer-confirm")
                query, body, answer = send("用独立模型回答：解释哈希表", "answer-once")
                self.assertIn("other-provider/remote", answer)
                self.assertEqual("解释哈希表", alternate.prompts[0]["current_user_message"])
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertFalse(service.process_one())
                self.assertEqual(1, len(alternate.prompts))
                send("停用独立回答模型", "answer-disable")
                self.assertIn("仅本人已授权", send(
                    "用独立模型回答：解释哈希表", "answer-denied")[2])
                self.assertEqual(1, len(alternate.prompts))
            finally:
                service._gateway_local.gateway.agent.harness.store.db.close()

    def test_independent_answer_requires_distinct_consent_and_sends_only_current_question(self):
        from runtime.conversation.wecom_dev import create_app
        from runtime.harness.response_access import PersonalResponseAccess
        from runtime.harness.provider_access import route_key
        from runtime.scope.store import ScopeStore

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?,expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))
        local = AnswerModel("local-proxy", "local", "http://127.0.0.1:8317/v1/chat/completions")
        remote = AnswerModel("other-provider", "remote", "https://other.example/chat/completions")
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                   return_value=self.config), patch(
                "runtime.conversation.wecom_dev.model_client", return_value=local), patch(
                "runtime.conversation.wecom_dev.planner_fallback_client",
                return_value=remote):
            _, service = create_app(self.delivery.database_path, "grant")
            gateway = service.gateway_factory()
            try:
                scope = gateway.agent
                session = scope.create_session("user")
                denied = scope.interactive(session, "user", "用独立模型回答：解释排序")
                self.assertEqual("waiting_input", denied.state)
                self.assertFalse(remote.prompts)
                code = scope.interactive(session, "user", "预览独立回答授权").text.rsplit(
                    "确认独立回答授权 ", 1)[1][:8]
                self.assertFalse(remote.prompts)
                self.assertIn("已授权", scope.interactive(
                    session, "user", f"确认独立回答授权 {code}").text)
                reply = scope.interactive(session, "user", "用独立模型回答：解释排序")
                self.assertEqual("completed", reply.state)
                self.assertIn("other-provider/remote", reply.text)
                self.assertEqual("解释排序", remote.prompts[-1]["current_user_message"])
                self.assertEqual([], remote.prompts[-1]["session_context"])
                self.assertNotIn("retrieved_memory", remote.prompts[-1])
                self.assertEqual("waiting_input", scope.interactive(
                    session, "user", "用独立模型回答：查我的邮件").state)
                self.assertEqual(1, len(remote.prompts))
                self.assertIn("独立模型", scope.interactive(
                    session, "user", "默认回答模型 独立").text)
                scope.interactive(session, "user", "解释队列")
                self.assertEqual("解释队列", remote.prompts[-1]["current_user_message"])
                scope.interactive(session, "user", "默认回答模型 本地")
                local.fail = True
                scope.interactive(session, "user", "解释堆栈")
                self.assertEqual("解释堆栈", local.prompts[-1]["current_user_message"])
                self.assertEqual("解释堆栈", remote.prompts[-1]["current_user_message"])
                self.assertEqual([], remote.prompts[-1]["session_context"])
                remote_count = len(remote.prompts)
                self.assertEqual("blocked", scope.interactive(
                    session, "user", "请解释我的身份证号").state)
                self.assertEqual(remote_count, len(remote.prompts))
                scope.interactive(session, "user", "停用独立回答模型")
                self.assertFalse(PersonalResponseAccess(scope.store.db).active(
                    "user", route_key(remote)))
                remote_count = len(remote.prompts)
                self.assertEqual("blocked", scope.interactive(
                    session, "user", "解释队列").state)
                self.assertEqual(remote_count, len(remote.prompts))
                self.assertEqual("waiting_input", scope.interactive(
                    session, "user", "用独立模型回答：解释排序").state)
                project = ScopeStore(scope.store.db).create("user", "Restricted")
                ScopeStore(scope.store.db).select("user", project.project_id)
                self.assertEqual("waiting_input", scope.interactive(
                    session, "user", "用独立模型回答：解释排序").state)
            finally:
                scope.harness.store.db.close()

    def test_model_only_listener_requires_separate_personal_response_consent(self):
        from types import SimpleNamespace
        from runtime.conversation.wecom_dev import create_app
        from runtime.harness.response_access import PersonalPrimaryAccess
        from runtime.harness.provider_access import route_key
        from runtime.scope.store import ScopeStore

        class Model:
            provider_id = "local-proxy"
            model_id = "local-answer"
            provider = SimpleNamespace(endpoint="http://127.0.0.1:8317/v1/chat/completions",
                                       api_key="synthetic")
            def __init__(self):
                self.prompts = []
            def complete_plan(self, request):
                raise AssertionError("model-only must not plan")
            def complete_response(self, request):
                self.prompts.append(request)
                return json.dumps({"response": "回答"})

        model = Model()
        settings = {"PLANNER_MODEL": "local-answer", "RESPONSE_MODEL": "local-answer"}
        configured = patch("runtime.conversation.wecom_dev.WeComConfig.from_environment",
                           return_value=self.config)
        with configured, patch("runtime.conversation.wecom_dev.load_model_settings",
                               return_value=settings), patch(
                                   "runtime.conversation.wecom_dev.model_client",
                                   return_value=model):
            with self.assertRaisesRegex(ValueError, "primary response authorization"):
                create_app(self.delivery.database_path, None, model_only=True)
            with self.assertRaisesRegex(ValueError, "cannot accept tool"):
                create_app(self.delivery.database_path, "grant", model_only=True)
            _, control_service = create_app(self.delivery.database_path, None,
                                            control_only=True, models_path=Path("synthetic"))
            scope = control_service.gateway_factory().agent
            session = scope.create_session("user")
            code = scope.interactive(session, "user", "预览首选问答授权").text.rsplit(
                "确认首选问答授权 ", 1)[1][:8]
            self.assertFalse(PersonalPrimaryAccess(self.fixture.db).active("user", route_key(model)))
            self.assertIn("已单独授权", scope.interactive(
                session, "user", f"确认首选问答授权 {code}").text)
            model.provider.api_key = "rotated"
            with self.assertRaisesRegex(ValueError, "primary response authorization"):
                create_app(self.delivery.database_path, None, model_only=True)
            model.provider.api_key = "synthetic"
            app, service = create_app(self.delivery.database_path, None, model_only=True)
            gateway = service.gateway_factory()
            try:
                agent = gateway.agent
                conversation = agent.create_session("user")
                self.assertEqual("completed", agent.interactive(
                    conversation, "user", "解释排序").state)
                self.assertEqual("解释排序", model.prompts[-1]["current_user_message"])
                self.assertEqual([], model.prompts[-1]["session_context"])
                self.assertNotIn("retrieved_memory", model.prompts[-1])
                self.assertEqual("blocked", agent.interactive(
                    conversation, "user", "查我的邮件").state)
                self.assertEqual(1, len(model.prompts))
                ScopeStore(agent.store.db).create("user", "B")
                project = ScopeStore(agent.store.db).projects("user")[0]
                ScopeStore(agent.store.db).select("user", project.project_id)
                self.assertEqual("waiting_input", agent.interactive(
                    conversation, "user", "解释排序").state)
                self.assertEqual(1, len(model.prompts))
                ScopeStore(agent.store.db).select("user", None)
                scope.interactive(session, "user", "停用首选问答授权")
                self.assertEqual("blocked", agent.interactive(
                    conversation, "user", "解释队列").state)
                self.assertEqual(1, len(model.prompts))
                code = scope.interactive(session, "user", "预览首选问答授权").text.rsplit(
                    "确认首选问答授权 ", 1)[1][:8]
                scope.interactive(session, "user", f"确认首选问答授权 {code}")
                service.adapter.outbound = self.outbound
                queued_query, queued_body = self.callback(
                    msg_id="model-only-revoked-before-processing", text="解释队列")
                self.assertEqual("200 OK", self.call_app(
                    app, "POST", queued_query, queued_body)[0])
                scope.interactive(session, "user", "停用首选问答授权")
                self.assertTrue(service.process_one())
                self.assertEqual(1, len(model.prompts))
                self.assertIn("没有有效的首选普通问答授权", self.outbound.calls[-1][1])
                self.assertEqual("sent", self.fixture.db.execute(
                    "SELECT status FROM wecom_deliveries WHERE message_id=?",
                    ("model-only-revoked-before-processing",)).fetchone()[0])
                code = scope.interactive(session, "user", "预览首选问答授权").text.rsplit(
                    "确认首选问答授权 ", 1)[1][:8]
                scope.interactive(session, "user", f"确认首选问答授权 {code}")
                query, body = self.callback(msg_id="model-only-1", text="解释队列")
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertTrue(service.process_one())
                self.assertIn("回答", self.outbound.calls[-1][1])
                self.assertEqual(2, len(model.prompts))
                self.assertEqual("200 OK", self.call_app(app, "POST", query, body)[0])
                self.assertEqual(2, len(model.prompts))
            finally:
                if hasattr(service._gateway_local, "gateway"):
                    service._gateway_local.gateway.agent.harness.store.db.close()
                agent.harness.store.db.close()
                scope.harness.store.db.close()

    def test_development_listener_assigns_separate_model_roles(self):
        from runtime.conversation.wecom_dev import create_app

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?, expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))

        class PlanOnly:
            def complete_plan(self, request):
                return json.dumps({"user_intent": "research", "goal": "learn",
                                   "candidate_capability": "ai_research.search"})

        class ResponseOnly:
            def complete_plan(self, request):
                return json.dumps({"user_intent": "research", "goal": "learn",
                                   "candidate_capability": "ai_research.search"})

            def complete_response(self, request):
                return json.dumps({"response": "你好"})

            def complete_research(self, request):
                return json.dumps({"items": []})

        plan_model, response_model = PlanOnly(), ResponseOnly()
        names = []

        def configured_model(name, *, settings):
            names.append(name)
            return {"gpt-6-luna": plan_model, "gpt-6-sol": response_model}[name]

        with patch.dict(os.environ, {"PLANNER_MODEL": "gpt-6-luna",
                                  "RESPONSE_MODEL": "gpt-6-sol",
                                  "STEPHEN_FALLBACK_PROVIDER_ID": "",
                                  "STEPHEN_FALLBACK_MODEL": "",
                                  "STEPHEN_FALLBACK_ENDPOINT": "",
                                  "STEPHEN_FALLBACK_API_KEY": "",
                                  "STEPHEN_FALLBACK_APPROVAL": ""}), patch(
                "runtime.conversation.wecom_dev.WeComConfig.from_environment",
                return_value=self.config), patch(
                    "runtime.conversation.wecom_dev.model_client",
                    side_effect=configured_model):
            _, service = create_app(self.delivery.database_path, "grant")
            gateway = service.gateway_factory()
            try:
                harness = gateway.agent.harness
                self.assertIs(plan_model, harness.planner.model)
                self.assertIs(response_model, harness.planner.response_model)
                self.assertIsNone(harness.planner.fallback_model)
                self.assertIs(response_model,
                              harness._bindings["ai_research.search"][1].synthesizer)
            finally:
                harness.store.db.close()
        self.assertEqual(["gpt-6-luna", "gpt-6-sol"], names)


    def test_development_listener_loads_model_file(self):
        from runtime.conversation.wecom_dev import create_app

        now = datetime.now(timezone.utc)
        self.fixture.db.execute(
            "UPDATE automation_grants SET valid_from_at=?,expires_at=? WHERE grant_id='grant'",
            ((now - timedelta(days=1)).isoformat(timespec="seconds"),
             (now + timedelta(days=1)).isoformat(timespec="seconds")))
        with tempfile.TemporaryDirectory() as directory:
            model_file = Path(directory) / "models.env"
            model_file.write_text(
                "PLANNER_MODEL=plan\nRESPONSE_MODEL=reply\n"
                "STEPHEN_PRIMARY_ENDPOINT=http://127.0.0.1:8317/v1/chat/completions\n"
                "STEPHEN_PRIMARY_API_KEY=local-secret\n"
                "STEPHEN_FALLBACK_PROVIDER_ID=independent\n"
                "STEPHEN_FALLBACK_MODEL=second\n"
                "STEPHEN_FALLBACK_ENDPOINT=https://other.example/v1/chat/completions\n"
                "STEPHEN_FALLBACK_API_KEY=private\n"
                "STEPHEN_FALLBACK_APPROVAL=personal-context\n", encoding="utf-8")
            from runtime.conversation.model_settings import MODEL_KEYS
            clean_env = {key: value for key, value in os.environ.items()
                         if key not in MODEL_KEYS}
            with patch.dict(os.environ, clean_env, clear=True), patch(
                    "runtime.conversation.wecom_dev.WeComConfig.from_environment",
                    return_value=self.config), patch(
                    "runtime.conversation.wecom_dev.PROXY_CONFIG",
                    Path(directory) / "missing-proxy"):
                _, service = create_app(self.delivery.database_path, "grant",
                                        models_path=model_file)
                gateway = service.gateway_factory()
                try:
                    planner = gateway.agent.harness.planner
                    self.assertEqual("plan", planner.model.model_id)
                    self.assertEqual("reply", planner.response_model.model_id)
                    self.assertEqual("independent", planner.fallback_model.provider_id)
                    self.assertEqual("local-secret", planner.model.provider.api_key)
                finally:
                    gateway.agent.harness.store.db.close()


if __name__ == "__main__":
    unittest.main()




