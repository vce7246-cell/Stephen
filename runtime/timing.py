"""Duration-only stage measurements; never include request or response content."""

import logging
import json
from contextvars import ContextVar
from contextlib import contextmanager
from time import perf_counter


_logger = logging.getLogger("runtime.conversation.timing")
_active: ContextVar[dict | None] = ContextVar("conversation_timing", default=None)


class _DurationFormatter(logging.Formatter):
    def format(self, record):
        if record.msg == "conversation.model_attempt":
            return json.dumps({"model_role": record.model_role,
                               "model_id": record.model_id,
                               "duration_ms": record.duration_ms,
                               "failure_category": record.failure_category})
        if record.msg == "conversation.turn_latency":
            return json.dumps({"stages_ms": record.stages_ms,
                               "total_server_ms": record.total_server_ms})
        return json.dumps({"stage": record.stage, "duration_ms": record.duration_ms})


def configure_timing_log(path):
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(_DurationFormatter())
    _logger.addHandler(handler)
    _logger.setLevel(logging.INFO)


def log_model_attempt(role: str, model_id: str, duration_ms: float,
                      failure_category: str):
    _logger.info("conversation.model_attempt", extra={
        "model_role": role, "model_id": model_id,
        "duration_ms": round(duration_ms, 3),
        "failure_category": failure_category})


@contextmanager
def timed_turn(started: float, inbound_ms: float):
    stages = {"inbound_callback": round(inbound_ms, 3)}
    token = _active.set(stages)
    try:
        yield
    finally:
        _active.reset(token)
        _logger.info("conversation.turn_latency", extra={
            "stages_ms": stages,
            "total_server_ms": round((perf_counter() - started) * 1000, 3)})


@contextmanager
def stage(name: str):
    start = perf_counter()
    try:
        yield
    finally:
        elapsed = round((perf_counter() - start) * 1000, 3)
        active = _active.get()
        if active is not None:
            active[name] = round(active.get(name, 0) + elapsed, 3)
        _logger.info("conversation.stage_duration", extra={
            "stage": name, "duration_ms": elapsed})
