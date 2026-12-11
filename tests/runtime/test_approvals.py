"""Approval checkpoint, exact binding and at-most-once fake effect tests."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from runtime.approvals.fake_action import FakeActionCapability, FakeActionProvider
from runtime.approvals.service import ApprovalStore
from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.database.connection import connect, init_db
from runtime.database.repositories import Repository
from runtime.harness import Harness, HarnessGateway, HarnessStore, MockPlanner, PlanCandidate


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = connect(Path(self.temp.name) / "approval.sqlite3")
        init_db(self.db)
        self.now = datetime.now(timezone.utc)
        self.provider = FakeActionProvider()
        self.db.execute(
            """INSERT INTO automation_grants
               (grant_id,workflow_id,user_ref,scope_json,notification_scope_json,timezone,
                status,valid_from_at,expires_at,confirmed_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'active',?,?,?,?,?)""",
            ("fake-grant", "fake-action-test", "user",
             json.dumps({"version": 1, "capabilities": ["fake-action-create"]}),
             json.dumps({"version": 1, "channels": []}), "Asia/Shanghai",
             (self.now - timedelta(minutes=1)).isoformat(),
             (self.now + timedelta(days=1)).isoformat(),
             self.now.isoformat(), self.now.isoformat(), self.now.isoformat()))
        self.serial = 0

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def gateway(self, count=1, *, approval_store=None):
        action = FakeActionCapability(
            Repository(self.db), "user", "fake-grant", self.provider,
            clock=lambda: self.now)
        planner = MockPlanner(*(PlanCandidate("tool", "fake-action", "fake_action.create")
                                for _ in range(count)))
        harness = Harness(planner, approval_actions=(action,),
                          approval_store=approval_store, store=HarnessStore(self.db))
        gateway = ConversationGateway(
            HarnessGateway(harness), ConversationStore(self.db),
            (LocalMockAdapter({"alice": "user"}, channel="wecom"),))
        return gateway, harness

    def send(self, gateway, text, *, message_id=None, sender="alice", conversation="thread-1"):
        self.serial += 1
        return gateway.receive("wecom", {
            "message_id": message_id or f"m{self.serial}", "sender_ref": sender,
            "conversation_ref": conversation, "text": text,
            "received_at": self.now.isoformat()})

    def approval(self):
        return self.db.execute(
            "SELECT * FROM approval_requests ORDER BY created_at DESC, rowid DESC LIMIT 1").fetchone()

    def test_confirm_executes_exactly_once_and_duplicate_wecom_is_cached(self):
        gateway, _ = self.gateway()
        request = self.send(gateway, "创建测试动作：项目评审")
        self.assertEqual("waiting_input", request.status)
        row = self.approval()
        self.assertEqual("pending", row["status"])
        self.assertEqual({"title": "项目评审"}, json.loads(row["arguments_json"]))
        self.assertEqual([], self.provider.calls)
        result = self.send(gateway, "确认", message_id="confirm-1")
        self.assertEqual("completed", result.status)
        self.assertEqual(1, len(self.provider.calls))
        self.assertEqual("completed", self.approval()["execution_status"])
        self.assertEqual(result, self.send(gateway, "确认", message_id="confirm-1"))
        self.assertIn("没有待确认", self.send(gateway, "同意").text)
        self.assertEqual(1, len(self.provider.calls))

    def test_cancel_never_executes(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：取消例子")
        self.assertIn("已取消", self.send(gateway, "不执行").text)
        self.assertEqual("rejected", self.approval()["status"])
        self.assertEqual([], self.provider.calls)

    def test_expired_approval_cannot_execute(self):
        clock = [self.now]
        store = ApprovalStore(self.db, ttl_seconds=5, clock=lambda: clock[0])
        gateway, _ = self.gateway(approval_store=store)
        self.send(gateway, "创建测试动作：过期例子")
        clock[0] += timedelta(seconds=6)
        self.assertIn("已过期", self.send(gateway, "执行").text)
        self.assertEqual("expired", self.approval()["status"])
        self.assertEqual([], self.provider.calls)

    def test_argument_change_invalidates_old_approval(self):
        gateway, _ = self.gateway(count=2)
        self.send(gateway, "创建测试动作：旧参数")
        old_id = self.approval()["approval_id"]
        self.send(gateway, "创建测试动作：新参数")
        new_id = self.approval()["approval_id"]
        self.assertNotEqual(old_id, new_id)
        self.assertEqual("rejected", self.db.execute(
            "SELECT status FROM approval_requests WHERE approval_id=?", (old_id,)).fetchone()[0])
        self.assertIn("没有待确认", self.send(gateway, f"确认 {old_id}").text)
        self.assertEqual([], self.provider.calls)
        self.assertEqual("completed", self.send(gateway, f"确认 {new_id}").status)
        self.assertEqual("新参数", self.provider.calls[0].arguments["title"])

    def test_restart_recovers_pending_without_replanning(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：重启恢复")
        self.db.close()
        self.db = connect(Path(self.temp.name) / "approval.sqlite3")
        restarted, planner = self.gateway(count=0)
        self.assertEqual("completed", self.send(restarted, "确认").status)
        self.assertEqual([], planner.planner.contexts)
        self.assertEqual(1, len(self.provider.calls))

    def test_stored_arguments_changed_after_request_cannot_execute(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：原始参数")
        self.db.execute(
            "UPDATE approval_requests SET arguments_json=? WHERE approval_id=?",
            (json.dumps({"title": "被改动"}), self.approval()["approval_id"]))
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual("denied", self.approval()["execution_status"])
        self.assertEqual([], self.provider.calls)

    def test_invocation_arguments_changed_after_request_cannot_execute(self):
        gateway, harness = self.gateway()
        self.send(gateway, "创建测试动作：原始参数")
        action = harness._approval_actions["fake_action.create"]
        original = action.build_invocation

        def changed(proposal, approval_id):
            invocation = original(proposal, approval_id)
            return replace(invocation, tool_call=replace(
                invocation.tool_call, arguments={"title": "被改动"}))

        action.build_invocation = changed
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual("denied", self.approval()["execution_status"])
        self.assertEqual([], self.provider.calls)

    def test_grant_revoked_after_request_blocks_execution(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：权限复核")
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='fake-grant'")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual("denied", self.approval()["execution_status"])
        self.assertEqual([], self.provider.calls)

    def test_grant_denied_before_request_creates_no_approval(self):
        self.db.execute("UPDATE automation_grants SET status='revoked' WHERE grant_id='fake-grant'")
        gateway, _ = self.gateway()
        self.assertEqual("blocked", self.send(gateway, "创建测试动作：未授权").status)
        self.assertIsNone(self.approval())
        self.assertEqual([], self.provider.calls)

    def test_unknown_effect_is_not_retried(self):
        class UncertainProvider(FakeActionProvider):
            def execute(self, request):
                self.calls.append(request)
                raise OSError("effect result unknown")

        self.provider = UncertainProvider()
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：未知效果")
        self.assertEqual("blocked", self.send(gateway, "确认").status)
        self.assertEqual("unknown", self.approval()["execution_status"])
        self.assertIn("没有待确认", self.send(gateway, "确认").text)
        self.assertEqual(1, len(self.provider.calls))

    def test_other_conversation_cannot_confirm(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：隔离测试")
        self.assertIn("没有待确认", self.send(
            gateway, "确认", conversation="another-thread").text)
        self.assertEqual([], self.provider.calls)
        self.assertEqual("pending", self.approval()["status"])

    def test_multiple_pending_requires_explicit_selection(self):
        gateway, _ = self.gateway()
        self.send(gateway, "创建测试动作：第一项")
        first = self.approval()
        self.db.execute(
            """INSERT INTO approval_requests
               (approval_id,user_id,session_id,task_id,action_name,arguments_json,
                arguments_hash,summary,status,execution_status,created_at,expires_at)
               VALUES (?,?,?,?,?,?,?,?,'pending','not_started',?,?)""",
            ("other-pending", "user", first["session_id"], first["task_id"],
             "other.registered.action", "{}", "unused", "另一项操作",
             first["created_at"], first["expires_at"]))
        self.assertIn("多项待确认", self.send(gateway, "确认").text)
        self.assertEqual([], self.provider.calls)
        self.assertEqual("completed", self.send(
            gateway, f"确认 {first['approval_id']}").status)
        self.assertEqual(1, len(self.provider.calls))


if __name__ == "__main__":
    unittest.main()
