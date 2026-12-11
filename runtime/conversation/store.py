"""Durable external identity mapping and at-most-once message claims."""

import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Callable

from runtime.conversation.contracts import (ConversationMessage, ConversationResponse,
                                            ConversationSession)
from runtime.database.repositories import transaction


class ConversationStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @staticmethod
    def _stamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _body_hash(message: ConversationMessage) -> str:
        body = json.dumps([message.conversation_ref, message.text],
                          ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def claim(self, message: ConversationMessage, user_ref: str,
              create_session: Callable[[str], str]
              ) -> tuple[ConversationSession, ConversationResponse | None, bool]:
        """Return mapping, cached response, and whether the message was seen before."""
        with transaction(self.db):
            prior = self.db.execute(
                """SELECT conversation_ref,body_hash,status,response_json
                   FROM conversation_messages WHERE channel=? AND sender_ref=? AND message_id=?""",
                (message.channel, message.sender_ref, message.message_id)).fetchone()
            digest = self._body_hash(message)
            if prior is not None and (prior["conversation_ref"] != message.conversation_ref
                                      or prior["body_hash"] != digest):
                raise ValueError("message_id reused with different content")
            row = self.db.execute(
                """SELECT * FROM conversation_sessions
                   WHERE channel=? AND conversation_ref=? AND sender_ref=?""",
                (message.channel, message.conversation_ref, message.sender_ref)).fetchone()
            if row is None:
                session_id = create_session(user_ref)
                stamp = self._stamp()
                self.db.execute(
                    """INSERT INTO conversation_sessions
                       (channel,conversation_ref,sender_ref,user_ref,harness_session_ref,created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (message.channel, message.conversation_ref, message.sender_ref,
                     user_ref, session_id, stamp))
                session = ConversationSession(message.channel, message.conversation_ref,
                                              message.sender_ref, user_ref, session_id, stamp)
            else:
                session = ConversationSession(**dict(row))
                if session.user_ref != user_ref:
                    raise ValueError("conversation identity binding changed")
            if prior is not None:
                cached = (ConversationResponse(**json.loads(prior["response_json"]))
                          if prior["status"] == "completed" else None)
                return session, cached, True
            self.db.execute(
                """INSERT INTO conversation_messages
                   (channel,sender_ref,message_id,conversation_ref,body_hash,status,response_json,created_at)
                   VALUES (?,?,?,?,?,'processing',NULL,?)""",
                (message.channel, message.sender_ref, message.message_id,
                 message.conversation_ref, digest, self._stamp()))
            return session, None, False

    def complete(self, message: ConversationMessage, response: ConversationResponse,
                 *, transient: bool = False) -> None:
        data = asdict(response)
        if transient:
            data["text"] = "已按确认读取邮件正文；内容不保留。"
        data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with transaction(self.db):
            changed = self.db.execute(
                """UPDATE conversation_messages SET status='completed',response_json=?
                   WHERE channel=? AND sender_ref=? AND message_id=? AND status='processing'""",
                (data, message.channel, message.sender_ref, message.message_id)).rowcount
            if changed != 1:
                raise ValueError("conversation message is not processing")
