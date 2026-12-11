"""Fast WeCom callback acknowledgment and deferred Conversation Gateway delivery."""

import hashlib
import json
import logging
import queue
import threading
from time import perf_counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

from runtime.conversation.contracts import ConversationResponse
from runtime.conversation.gateway import ConversationGateway
from runtime.conversation.wecom import (VerifiedWeComText, WeComAdapter,
                                        WeComCallbackError, WeComUnsupportedMessage)
from runtime.conversation.wecom_api import WeComDeliveryError
from runtime.database.connection import connect
from runtime.database.repositories import transaction
from runtime.timing import stage, timed_turn


_logger = logging.getLogger(__name__)


class WeComTemporaryError(RuntimeError):
    pass


class WeComDeliveryStore:
    """At-most-once outbound claim; a crash never silently re-sends a reply."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)

    @staticmethod
    def _stamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _hash(message: VerifiedWeComText) -> str:
        body = json.dumps([message.sender_ref, message.text, message.received_at],
                          ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def claim(self, message: VerifiedWeComText) -> bool:
        with closing(connect(self.database_path)) as db, transaction(db):
            row = db.execute("SELECT sender_ref,body_hash FROM wecom_deliveries WHERE message_id=?",
                             (message.message_id,)).fetchone()
            digest = self._hash(message)
            if row is not None:
                if row["sender_ref"] != message.sender_ref or row["body_hash"] != digest:
                    raise WeComCallbackError("WeCom message ID reused")
                return False
            stamp = self._stamp()
            db.execute("""INSERT INTO wecom_deliveries
                       (message_id,sender_ref,body_hash,status,created_at,updated_at)
                       VALUES (?,?,?,'queued',?,?)""",
                       (message.message_id, message.sender_ref, digest, stamp, stamp))
            return True

    def release_queued(self, message_id: str) -> None:
        with closing(connect(self.database_path)) as db, transaction(db):
            db.execute("DELETE FROM wecom_deliveries WHERE message_id=? AND status='queued'",
                       (message_id,))

    def claim_result(self, execution_id, recipient, digest):
        """Separate at-most-once execution receipt; not a synthetic inbound message."""
        key = 'codex-result-' + execution_id
        with closing(connect(self.database_path)) as db, transaction(db):
            row = db.execute('SELECT sender_ref,body_hash FROM wecom_deliveries WHERE message_id=?',(key,)).fetchone()
            if row:
                if row['sender_ref'] != recipient or row['body_hash'] != digest:
                    raise ValueError('execution recipient or receipt changed')
                return False
            stamp = self._stamp()
            db.execute("INSERT INTO wecom_deliveries(message_id,sender_ref,body_hash,status,created_at,updated_at) "
                       "VALUES (?,?,?,'queued',?,?)",(key,recipient,digest,stamp,stamp))
        return True

    def mark_sending(self, message_id: str) -> bool:
        with closing(connect(self.database_path)) as db, transaction(db):
            return db.execute(
                """UPDATE wecom_deliveries SET status='sending',updated_at=?
                   WHERE message_id=? AND status='queued'""",
                (self._stamp(), message_id)).rowcount == 1

    def mark_sent(self, message_id: str) -> None:
        with closing(connect(self.database_path)) as db, transaction(db):
            if db.execute(
                    """UPDATE wecom_deliveries SET status='sent',updated_at=?
                       WHERE message_id=? AND status='sending'""",
                    (self._stamp(), message_id)).rowcount != 1:
                raise RuntimeError("WeCom delivery state changed")

    def mark_unknown(self, message_id: str, *, stage: str | None = None,
                     category: str | None = None, code: int | None = None) -> None:
        safe_stage = stage if stage in {"gettoken", "send", "record_sent", "other"} else None
        safe_category = category if category in {
            "transport", "rejected", "invalid_response", "other"} else None
        safe_code = code if type(code) is int and 0 <= code <= 999999 else None
        with closing(connect(self.database_path)) as db, transaction(db):
            db.execute(
                """UPDATE wecom_deliveries SET status='unknown',updated_at=?,
                   error_stage=?,error_category=?,error_code=?
                   WHERE message_id=? AND status IN ('queued','sending')""",
                (self._stamp(), safe_stage, safe_category, safe_code, message_id))


class WeComCallbackService:
    def __init__(self, adapter: WeComAdapter, deliveries: WeComDeliveryStore,
                 gateway_factory: Callable[[], ConversationGateway], *, queue_size: int = 100,
                 admission=None, on_close=None):
        self.adapter = adapter
        self.deliveries = deliveries
        self.gateway_factory = gateway_factory
        self.admission = admission  # None preserves the normal callback/CLI behavior.
        self.on_close = on_close
        self._gateway_local = threading.local()
        self._queue: queue.Queue[VerifiedWeComText | None] = queue.Queue(queue_size)
        self._worker: threading.Thread | None = None
        self._timing_started: dict[str, tuple[float, float]] = {}

    def verify_url(self, query: dict[str, str]) -> bytes:
        return self.adapter.verify_url(query)

    def accept(self, query: dict[str, str], body: bytes,
               *, started: float | None = None) -> None:
        started = perf_counter() if started is None else started
        try:
            message = self.adapter.decode_callback(query, body)
        except WeComUnsupportedMessage:
            return
        except BaseException as exc:
            if self.admission: self.admission.exception('callback_verification', exc)
            raise
        try:
            self.adapter.authenticate(self.adapter.normalize(message))
        except BaseException as exc:
            if self.admission: self.admission.exception('callback_identity', exc)
            raise
        if self.admission and not self.admission.admit(message):
            return
        try:
            if not self.deliveries.claim(message):
                return
        except BaseException as exc:
            if self.admission: self.admission.exception('callback_claim', exc)
            raise
        try:
            self._timing_started[message.message_id] = (
                started, (perf_counter() - started) * 1000)
            self._queue.put_nowait(message)
        except queue.Full as exc:
            if self.admission: self.admission.exception('callback_queue', exc)
            self._timing_started.pop(message.message_id, None)
            self.deliveries.release_queued(message.message_id)
            raise WeComTemporaryError("WeCom callback queue is full") from None

    def process_one(self) -> bool:
        try:
            message = self._queue.get_nowait()
        except queue.Empty:
            return False
        if message is None:
            self._queue.task_done()
            return False
        try:
            self._process(message)
            return True
        finally:
            self._queue.task_done()

    def _process(self, message: VerifiedWeComText) -> None:
        started, inbound_ms = self._timing_started.pop(
            message.message_id, (perf_counter(), 0.0))
        try:
            with timed_turn(started, inbound_ms):
                self._deliver(message)
        except BaseException as exc:
            if self.admission and not self.admission.stopped:
                self.admission.exception('listener_process', exc)
            raise

    def _deliver(self, message: VerifiedWeComText) -> None:
        try:
            if not hasattr(self._gateway_local, "gateway"):
                self._gateway_local.gateway = self.gateway_factory()
            if self.admission and not self.admission.before_process(message):
                return
            response = self._gateway_local.gateway.receive("wecom", message)
        except Exception as exc:
            if self.admission:
                self.admission.exception('listener_gateway', exc)
                raise
            _logger.error("gateway delivery failed: %s", type(exc).__name__)
            response = ConversationResponse(
                message.sender_ref, "暂时无法处理此消息。", "error", None, None)
        if self.admission and not self.admission.before_send(message, response):
            return
        if response.status == "processing" or not self.deliveries.mark_sending(message.message_id):
            self.deliveries.mark_unknown(message.message_id)
            if self.admission: self.admission.reject('delivery_processing_or_claim_changed')
            return
        delivery_stage = "send"
        try:
            with stage("outbound_response"):
                if self.admission and not self.admission.send_allowed():
                    return
                self.adapter.send_reply(response)
            delivery_stage = "record_sent"
            self.deliveries.mark_sent(message.message_id)
        except BaseException as exc:
            if self.admission: self.admission.exception('listener_' + delivery_stage, exc)
            if not isinstance(exc, Exception): raise
            if isinstance(exc, WeComDeliveryError):
                safe_stage = exc.stage if exc.stage in {"gettoken", "send"} else "other"
                safe_category = exc.category if exc.category in {
                    "transport", "rejected", "invalid_response"} else "other"
                safe_code = exc.code if type(exc.code) is int and 0 <= exc.code <= 999999 else None
                _logger.error("outbound delivery failed: stage=%s category=%s code=%s",
                              safe_stage, safe_category,
                              safe_code if safe_code is not None else "unavailable")
            else:
                _logger.error("outbound delivery failed: stage=%s type=%s",
                              delivery_stage, type(exc).__name__)
            self.deliveries.mark_unknown(
                message.message_id,
                stage=exc.stage if isinstance(exc, WeComDeliveryError) else delivery_stage,
                category=exc.category if isinstance(exc, WeComDeliveryError) else "other",
                code=exc.code if isinstance(exc, WeComDeliveryError) else None)
            return
        if self.admission:
            self.admission.delivered(message, response)
        after_reply = getattr(getattr(self._gateway_local,'gateway',None), 'after_reply', None)
        if after_reply:
            after_reply('wecom', message, response)

    def start(self) -> None:
        if self._worker is not None:
            raise RuntimeError("WeCom worker already started")

        def run():
            try:
                while True:
                    message = self._queue.get()
                    try:
                        if message is None:
                            return
                        try:
                            self._process(message)
                        except Exception:
                            try:
                                self.deliveries.mark_unknown(message.message_id)
                            except Exception:
                                pass
                    finally:
                        self._queue.task_done()
            finally:
                gateway=getattr(self._gateway_local,'gateway',None)
                if gateway and callable(getattr(gateway,'close',None)):gateway.close()

        self._worker = threading.Thread(target=run, daemon=True, name="wecom-callback")
        self._worker.start()

    def stop(self) -> None:
        if self._worker is not None:
            self._queue.put(None, timeout=5)
            self._worker.join(timeout=10)
            if self._worker.is_alive():
                raise RuntimeError("WeCom worker did not stop")
            self._worker = None
        if self.on_close:self.on_close()


class WeComCallbackApp:
    """WSGI callback path to mount behind an operator-managed HTTPS endpoint."""

    def __init__(self, service: WeComCallbackService, *, path: str = "/wecom/callback"):
        self.service, self.path = service, path

    def __call__(self, environ, start_response):
        started = perf_counter()
        if environ.get("PATH_INFO") != self.path:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b""]
        try:
            parsed = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
            if any(len(value) != 1 for value in parsed.values()):
                raise WeComCallbackError("duplicate callback parameter")
            query = {key: value[0] for key, value in parsed.items()}
            method = environ.get("REQUEST_METHOD")
            if method == "GET":
                payload = self.service.verify_url(query)
            elif method == "POST":
                size = int(environ.get("CONTENT_LENGTH") or 0)
                if not 0 < size <= 65536:
                    raise WeComCallbackError("invalid callback size")
                body = environ["wsgi.input"].read(size)
                if len(body) != size:
                    raise WeComCallbackError("incomplete callback")
                self.service.accept(query, body, started=started)
                payload = b""
            else:
                start_response("405 Method Not Allowed", [("Content-Type", "text/plain")])
                return [b""]
        except WeComCallbackError:
            start_response("401 Unauthorized", [("Content-Type", "text/plain")])
            return [b""]
        except WeComTemporaryError:
            start_response("503 Service Unavailable", [("Content-Type", "text/plain")])
            return [b""]
        except (KeyError, TypeError, ValueError):
            start_response("400 Bad Request", [("Content-Type", "text/plain")])
            return [b""]
        start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
        return [payload]
