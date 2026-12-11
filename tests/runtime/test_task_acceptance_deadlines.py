"""Deterministic post-observation and actual dispatch/send deadline checks."""
import json
import unittest
from unittest.mock import patch

from tests.runtime import test_task_acceptance_supervisor as fixtures
from runtime.conversation.wecom_api import WeComAPI


class TaskDeadlineTests(unittest.TestCase):
    setUp = fixtures.TaskAcceptanceTests.setUp
    phone_before_gate = fixtures.TaskAcceptanceTests.phone_before_gate
    callback = fixtures.TaskAcceptanceTests.callback
    count = fixtures.TaskAcceptanceTests.count
    preview = fixtures.TaskAcceptanceTests.preview
    events = fixtures.TaskAcceptanceTests.events

    def preview_observation(self, end):
        for i, text in enumerate(self.m.INPUTS[:2]):
            self.clock.elapsed = 10 + i * 10
            self.callback(text)
        original_send = self.trial.before_send
        original_observe = self.trial.observe

        def slow_observe():
            state = original_observe()
            self.clock.elapsed = end
            return state

        def send(message, response):
            self.clock.elapsed = 179
            with patch.object(self.trial, 'observe', side_effect=slow_observe):
                return original_send(message, response)

        with patch.object(self.trial, 'before_send', side_effect=send):
            self.callback(self.m.INPUTS[2])

    def confirmation_observation(self, end):
        self.preview()
        approval = self.f.f.approval()
        original_observe = self.trial.observe

        def slow_observe():
            state = original_observe()
            self.clock.elapsed = end
            return state

        self.clock.elapsed = 239
        gateway = self.service._gateway_local.gateway
        with patch.object(self.trial, 'observe', side_effect=slow_observe), \
                patch.object(gateway, 'receive', wraps=gateway.receive) as dispatch:
            self.callback('确认')
        self.dispatch_count = dispatch.call_count
        return approval

    def assert_not_dispatched(self, approval):
        self.assertEqual(0, self.count())
        self.assertEqual(0, self.dispatch_count)
        self.assertEqual(approval, self.f.f.approval())
        self.assertEqual(3, len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)

    def test_preview_observe_179_to_181_does_not_send(self):
        self.preview_observation(181)
        self.assertEqual(2, len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)
        self.assertEqual('pending', self.f.f.approval()['status'])
        self.assertEqual(0, self.count())

    def test_preview_observe_exactly_180_does_not_send(self):
        self.preview_observation(180)
        self.assertEqual(2, len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)

    def test_preview_observe_just_before_180_can_send(self):
        self.preview_observation(179.999)
        self.assertEqual(3, len(self.f.f.outbound.calls))
        self.assertEqual(3, self.trial.phase)
        self.assertFalse(self.trial.stopped)

    def test_confirm_observe_239_to_241_does_not_dispatch_or_consume(self):
        self.assert_not_dispatched(self.confirmation_observation(241))

    def test_confirm_observe_exactly_240_does_not_dispatch_or_consume(self):
        self.assert_not_dispatched(self.confirmation_observation(240))

    def test_confirm_observe_just_before_240_can_dispatch_once(self):
        self.confirmation_observation(239.999)
        self.assertEqual(1, self.count())
        self.assertEqual(1, self.dispatch_count)
        self.assertEqual('consumed', self.f.f.approval()['status'])
        self.assertTrue(self.trial.complete)

    def test_gateway_initialization_crossing_240_cannot_consume(self):
        self.preview()
        approval = self.f.f.approval()
        original_factory = self.service.gateway_factory
        dispatched = []

        def slow_factory():
            gateway = original_factory()
            original = gateway.receive
            def receive(*args):
                dispatched.append(True)
                return original(*args)
            gateway.receive = receive
            self.clock.elapsed = 241
            return gateway

        del self.service._gateway_local.gateway
        self.clock.elapsed = 239
        with patch.object(self.service, 'gateway_factory', side_effect=slow_factory):
            self.callback('确认')
        self.dispatch_count = len(dispatched)
        self.assert_not_dispatched(approval)

    def test_delivery_claim_crossing_180_does_not_send(self):
        for text in self.m.INPUTS[:2]:
            self.callback(text)
        original_send = self.trial.before_send
        original_claim = self.service.deliveries.mark_sending

        def send(message, response):
            result = original_send(message, response)
            self.clock.elapsed = 179
            return result

        def slow_claim(message_id):
            result = original_claim(message_id)
            self.clock.elapsed = 181
            return result

        with patch.object(self.trial, 'before_send', side_effect=send), \
                patch.object(self.service.deliveries, 'mark_sending', side_effect=slow_claim):
            self.callback(self.m.INPUTS[2], mid='late-claim')
        self.assertEqual(2, len(self.f.f.outbound.calls))
        self.assertTrue(self.trial.stopped)
        self.assertEqual('sending', self.db.execute(
            'SELECT status FROM wecom_deliveries WHERE message_id=?', ('late-claim',)).fetchone()[0])
        self.assertEqual('pending', self.f.f.approval()['status'])

    def token_observation(self, end):
        for text in self.m.INPUTS[:2]:
            self.callback(text)
        requests = []

        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit):
                return json.dumps({'errcode': 0, 'access_token': 'synthetic', 'expires_in': 7200}).encode()

        def open_request(request, **kwargs):
            requests.append(request.full_url.split('?')[0])
            self.clock.elapsed = end
            return Response()

        # The dedicated control-only assembly must attach the final HTTP send guard.
        from dataclasses import replace
        from runtime.conversation.wecom_dev import create_app
        config = replace(self.f.f.protocol.config, sender_users={'alice': 'user'})
        with patch('runtime.conversation.wecom_dev.urllib.request.build_opener') as opener:
            opener.return_value.open = open_request
            app, service = create_app(self.f.f.path, None, control_only=True,
                wecom_config=config, admission=self.trial)
        self.app, self.service = app, service
        original = self.trial.before_send

        def send(message, response):
            result = original(message, response)
            self.clock.elapsed = 179
            return result

        with patch.object(self.trial, 'before_send', side_effect=send):
            self.callback(self.m.INPUTS[2])
        return requests

    def test_access_token_crossing_180_cannot_send_preview(self):
        requests = self.token_observation(181)
        self.assertEqual(1, len(requests))
        self.assertTrue(requests[0].endswith('/gettoken'))
        self.assertTrue(self.trial.stopped)
        self.assertEqual('pending', self.f.f.approval()['status'])

    def test_access_token_exactly_180_cannot_send_preview(self):
        requests = self.token_observation(180)
        self.assertEqual(1, len(requests))
        self.assertTrue(self.trial.stopped)

    def test_access_token_just_before_180_can_send_preview(self):
        requests = self.token_observation(179.999)
        self.assertEqual(2, len(requests))
        self.assertTrue(requests[1].endswith('/message/send'))
        self.assertEqual(3, self.trial.phase)
        self.assertFalse(self.trial.stopped)

    def test_final_send_guard_default_is_off(self):
        api = WeComAPI(self.f.f.protocol.config)
        self.assertIsNone(getattr(api, '_before_send', None))
