"""Goal control through authenticated conversation, without background execution."""

import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from runtime.conversation import ConversationGateway, ConversationStore, LocalMockAdapter
from runtime.database.connection import connect, init_db
from runtime.goals import GoalGateway, GoalStore, GoalTaskStore
from runtime.harness.service import TaskResult


class FakeAgent:
    def __init__(self, db):
        self.harness = self
        self.db = db
        self.delegated = []

    def create_session(self, user_ref):
        from uuid import uuid4
        session_id = str(uuid4())
        self.db.execute("INSERT INTO harness_sessions VALUES (?,?,?)",
                        (session_id, user_ref, datetime.now(timezone.utc).isoformat()))
        return session_id

    def turns(self, session_id, user_ref):
        row = self.db.execute("SELECT user_ref FROM harness_sessions WHERE session_id=?",
                              (session_id,)).fetchone()
        if not row or row["user_ref"] != user_ref:
            raise ValueError("wrong session user")
        return ()

    def interactive(self, session_id, user_ref, text):
        self.turns(session_id, user_ref)
        self.delegated.append(text)
        return TaskResult("ordinary", "completed", "ordinary answer")


class GoalControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "goal.sqlite3"
        self.db = connect(self.path)
        init_db(self.db)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent = FakeAgent(self.db)
        self.count = 0
        self.gateway = self.make_gateway()

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def make_gateway(self):
        return ConversationGateway(
            GoalGateway(self.agent, self.store, self.task_store), ConversationStore(self.db),
            (LocalMockAdapter({"alice": "user-a", "bob": "user-b"}),))

    def send(self, text, *, sender="alice", conversation="one", message_id=None):
        self.count += 1
        return self.gateway.receive("local", {
            "message_id": message_id or str(self.count), "sender_ref": sender,
            "conversation_ref": conversation, "text": text,
            "received_at": datetime.now(timezone.utc).isoformat()})

    def test_milestone_and_completion_commands_across_sessions(self):
        self.send("创建目标：撰写报告")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        milestone_reply = self.send(
            f"创建里程碑 {goal_id}：交付报告；预期证据：用户确认验收")
        self.assertEqual("completed", milestone_reply.status)
        milestone_id = self.db.execute("SELECT milestone_id FROM goal_milestones").fetchone()[0][:8]
        self.assertEqual("waiting_input", self.send(
            f"确认里程碑 {milestone_id}：已交付", sender="bob").status)
        for field, value in (("完成标准", "报告由用户验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.assertEqual("waiting_input", self.send(f"申请完成目标 {goal_id}").status)
        self.assertEqual("completed", self.send(
            f"确认里程碑 {milestone_id}：报告已由我核对", conversation="new").status)
        self.assertIn("用户确认", self.send(f"目标详情 {goal_id}").text)
        self.assertIn("10 分钟", self.send(f"申请完成目标 {goal_id}").text)
        self.assertEqual("completed", self.send(
            f"确认完成目标 {goal_id}", conversation="new").status)
        self.assertIn("已完成", self.send(f"目标详情 {goal_id}").text)
        self.assertEqual("waiting_input", self.send(f"确认目标 {goal_id}").status)

    def test_draft_confirmation_requires_explicit_fields_and_never_executes(self):
        result = self.send("创建目标：持续整理 AI Agent 研究动态")
        self.assertEqual("completed", result.status)
        goal = self.store.list("user-a")[0]
        short_id = goal.goal_id[:8]
        self.assertEqual("draft", goal.status)
        self.assertEqual("waiting_input", self.send(f"确认目标 {short_id}").status)
        self.send(f"设置目标 {short_id} 完成标准：每周五提交有来源的摘要")
        self.send(f"设置目标 {short_id} 期限：2026-10-30")
        self.send(f"设置目标 {short_id} 复查节奏：每周五人工复查")
        self.assertEqual("completed", self.send(f"确认目标 {short_id}").status)
        self.assertEqual("confirmed", self.store.get("user-a", short_id).status)
        self.assertEqual([], self.agent.delegated)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules").fetchone()[0])
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM notification_intents").fetchone()[0])

    def test_cross_session_restart_and_user_isolation(self):
        self.send("创建目标：发布准备")
        goal = self.store.list("user-a")[0]
        short_id = goal.goal_id[:8]
        self.assertEqual("waiting_input", self.send(
            f"目标详情 {short_id}", sender="bob").status)
        self.assertEqual("waiting_input", self.send(
            f"设置目标 {short_id} 完成标准：伪造", sender="bob").status)
        self.assertIsNone(self.store.get("user-a", short_id).success_criteria)
        self.assertEqual((), self.store.list("user-b"))
        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        detail = self.send(f"目标详情 {short_id}", conversation="new-session")
        self.assertIn("发布准备", detail.text)
        duplicate = self.send("创建目标：发布准备", message_id="1")
        self.assertEqual(1, len(self.store.list("user-a")))
        self.assertEqual("completed", duplicate.status)
        self.assertEqual("ordinary answer", self.send("你好").text)

    def test_edit_pause_reconfirm_resume_and_termination_preview(self):
        self.send("创建目标：整理发布资料")
        short_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "发布清单完成"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {short_id} {field}：{value}")
        self.send(f"确认目标 {short_id}")
        self.send(f"暂停目标 {short_id}")
        self.send(f"设置目标 {short_id} 完成标准：清单经人工核对")
        self.send(f"设置目标 {short_id} 名称：核对发布清单")
        self.assertEqual("waiting_input", self.send(f"恢复目标 {short_id}").status)
        self.send(f"确认目标 {short_id}")
        self.assertEqual("paused", self.store.get("user-a", short_id).status)
        self.assertEqual("核对发布清单", self.store.get("user-a", short_id).title)
        self.send(f"恢复目标 {short_id}")
        self.assertEqual("confirmed", self.store.get("user-a", short_id).status)
        self.assertEqual("waiting_input", self.send(f"终止目标 {short_id}").status)
        self.assertEqual("confirmed", self.store.get("user-a", short_id).status)
        self.assertEqual("waiting_input", self.send("确认这个目标").status)
        self.assertEqual([], self.agent.delegated)
        self.send(f"确认终止目标 {short_id}")
        self.assertEqual("terminated", self.store.get("user-a", short_id).status)
        self.assertEqual("waiting_input", self.send(f"恢复目标 {short_id}").status)

    def test_termination_preview_is_invalid_after_edit(self):
        self.send("创建目标：整理研究资料")
        short_id = self.store.list("user-a")[0].goal_id[:8]
        self.send(f"终止目标 {short_id}")
        self.send(f"设置目标 {short_id} 完成标准：形成一页摘要")
        self.assertEqual("waiting_input", self.send(f"确认终止目标 {short_id}").status)
        self.assertEqual("draft", self.store.get("user-a", short_id).status)
    def test_goal_task_requires_user_evidence_and_does_not_complete_goal(self):
        self.send("创建目标：交付 v1.1 PRD")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "评审通过"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")

        created = self.send(
            f"创建目标任务 {goal_id}：起草 PRD；完成标准：评审通过")
        self.assertEqual("completed", created.status)
        task_id = self.task_store.list_for_goal("user-a", goal_id)[0].task_id[:8]
        self.assertEqual("waiting_input", self.send(f"完成目标任务 {task_id}").status)
        self.assertEqual("planned", self.task_store.get("user-a", task_id).status)
        self.send(f"开始目标任务 {task_id}")
        sensitive = self.send(f"记录任务证据 {task_id} 用户确认：密钥是 secret-value")
        self.assertEqual("waiting_input", sensitive.status)
        self.assertEqual((), self.task_store.evidence("user-a", task_id))
        self.send(f"记录任务证据 {task_id} 用户确认：PRD 已完成并通过评审")
        self.send(f"完成目标任务 {task_id}")

        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        goal_detail = self.send(f"目标详情 {goal_id}", conversation="after-restart")
        self.assertIn(task_id, goal_detail.text)
        self.assertIn("证据 1 条", goal_detail.text)
        task_detail = self.send(f"目标任务详情 {task_id}", conversation="after-restart")
        self.assertIn("用户确认，有效", task_detail.text)
        self.assertIn("PRD 已完成并通过评审", task_detail.text)
        task = self.task_store.get("user-a", task_id)
        evidence = self.task_store.evidence("user-a", task_id)
        self.assertEqual(1, len(evidence))
        self.assertEqual("user_confirmation", evidence[0].evidence_type)
        self.assertEqual("PRD 已完成并通过评审", evidence[0].summary)
        self.assertEqual("confirmed", self.store.get("user-a", goal_id).status)
        self.assertIsNone(self.task_store.get("user-b", task_id))
        self.assertEqual("waiting_input", self.send(f"目标任务详情 {task_id}", sender="bob").status)
        self.assertEqual([], self.agent.delegated)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules").fetchone()[0])

    def test_goal_list_pages_keep_older_personal_goal_accessible(self):
        old = self.store.create("user-a", "最早的个人目标")
        self.db.execute("UPDATE personal_goals SET updated_at='2020-01-01T00:00:00+00:00' "
                        "WHERE goal_id=?", (old.goal_id,))
        for index in range(11):
            self.store.create("user-a", f"目标{index:02d}")
        first = self.send("列出目标")
        second = self.send("我的目标 页 2")
        self.assertIn("共 12 个", first.text)
        self.assertIn(old.goal_id[:8], second.text)
        self.assertEqual("waiting_input", self.send("列出目标 页 3").status)
        self.assertEqual("waiting_input", self.send(
            "列出目标 页 2", sender="bob").status)
        self.assertIn("最早的个人目标", self.send(
            f"目标详情 {old.goal_id[:8]}").text)

    def test_completed_goal_task_evidence_dispute_preserves_history_and_scope(self):
        from runtime.goals.progress import GoalProgressStore
        self.send("创建目标：审核交付")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "用户核验"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        progress = GoalProgressStore(self.db, self.store)
        milestone = progress.add("user-a", goal_id, "验收", "用户确认")
        self.send(f"确认目标 {goal_id}")
        self.send(f"创建目标任务 {goal_id}：审核；完成标准：本人验收")
        task_id = self.task_store.list_for_goal("user-a", goal_id)[0].task_id[:8]
        self.send(f"开始目标任务 {task_id}")
        self.send(f"记录任务证据 {task_id} 用户确认：曾验收")
        evidence_id = self.task_store.evidence("user-a", task_id)[0].evidence_id[:8]
        self.send(f"完成目标任务 {task_id}")
        progress.confirm_evidence("user-a", milestone.milestone_id[:8], "本人验收")
        self.assertTrue(progress.request_completion("user-a", goal_id)[0])
        self.assertTrue(progress.complete("user-a", goal_id))
        self.assertEqual("waiting_input", self.send(
            f"标记任务证据失效 {evidence_id}：新发现问题").status)
        self.assertEqual("waiting_input", self.send(
            f"提出任务证据争议 {evidence_id}：冒充", sender="bob").status)
        self.assertEqual("waiting_input", self.send(
            f"提出任务证据争议 {evidence_id}：api_key 不应出现").status)
        self.assertEqual("completed", self.send(
            f"提出任务证据争议 {evidence_id}：原核对有误").status)
        self.assertEqual("waiting_input", self.send(
            f"提出任务证据争议 {evidence_id}：重复").status)
        dispute_id = self.task_store.disputes_for_task("user-a", task_id)[0]["dispute_id"][:8]
        self.assertEqual("completed", self.store.get("user-a", goal_id).status)
        self.assertEqual("completed", self.task_store.get("user-a", task_id).status)
        self.assertIn("任务证据争议待处理", self.send(f"目标详情 {goal_id}").text)
        self.assertIn("原核对有误", self.send(f"目标任务详情 {task_id}").text)
        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        self.assertEqual("waiting_input", self.send(
            f"确认任务争议已处理 {dispute_id}：伪造处理", sender="bob").status)
        self.assertEqual("completed", self.send(
            f"确认任务争议已处理 {dispute_id}：本人重新核对历史交付").status)
        self.assertEqual("waiting_input", self.send(
            f"确认任务争议已处理 {dispute_id}：重复").status)
        self.assertEqual("user_resolved", self.task_store.disputes_for_task(
            "user-a", task_id)[0]["status"])
        self.assertIn("用户确认已处理", self.send(f"目标详情 {goal_id}").text)

    def test_task_evidence_retraction_blocks_completion_and_marks_prior_completion_unverified(self):
        self.send("创建目标：发布核验")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "核对交付物"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.send(f"创建目标任务 {goal_id}：核对；完成标准：用户确认结果")
        task_id = self.task_store.list_for_goal("user-a", goal_id)[0].task_id[:8]
        self.send(f"开始目标任务 {task_id}")
        self.send(f"记录任务证据 {task_id} 用户确认：第一次核对")
        evidence_id = self.task_store.evidence("user-a", task_id)[0].evidence_id[:8]
        self.assertEqual("waiting_input", self.send(
            f"标记任务证据失效 {evidence_id}：不属本人", sender="bob").status)
        self.assertEqual("waiting_input", self.send(
            f"标记任务证据失效 {evidence_id}：api_key 已泄露").status)
        self.assertEqual("completed", self.send(
            f"标记任务证据失效 {evidence_id}：原材料有误").status)
        self.assertEqual("waiting_input", self.send(
            f"标记任务证据失效 {evidence_id}：重复撤回").status)
        self.assertEqual("waiting_input", self.send(f"完成目标任务 {task_id}").status)
        self.assertIn("已失效", self.send(f"目标任务详情 {task_id}").text)
        self.send(f"记录任务证据 {task_id} 用户确认：重新核对通过")
        self.assertEqual("completed", self.send(f"完成目标任务 {task_id}").status)
        from runtime.database.repositories import Repository
        event = {"event_type": "goal.task.completed", "source": "goal-task",
                 "source_event_ref": self.task_store.get("user-a", task_id).task_id,
                 "subject_ref": self.store.get("user-a", goal_id).goal_id}
        self.assertTrue(Repository(self.db).valid_goal_task_event(event))
        second = self.task_store.evidence("user-a", task_id)[1].evidence_id[:8]
        self.send(f"标记任务证据失效 {second}：新发现问题")
        self.assertEqual("needs_verification", self.task_store.progress_status("user-a", task_id))
        self.assertFalse(Repository(self.db).valid_goal_task_event(event))
        self.assertIn("待核验", self.send(f"目标详情 {goal_id}").text)
        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        self.assertEqual("needs_verification", self.task_store.progress_status("user-a", task_id))
        self.send(f"记录任务证据 {task_id} 用户确认：再次核对已通过")
        self.assertEqual("completed", self.task_store.progress_status("user-a", task_id))
        self.assertEqual("confirmed", self.store.get("user-a", goal_id).status)

    def test_goal_task_dependencies_block_early_start_and_survive_restart(self):
        self.send("创建目标：整理发布材料")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "材料验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        for title in ("发布", "复核", "起草"):
            self.send(f"创建目标任务 {goal_id}：{title}；完成标准：由用户确认")
        tasks = {task.title: task.task_id[:8] for task in
                 self.task_store.list_for_goal("user-a", goal_id)}
        publish, review, draft = (tasks[name] for name in ("发布", "复核", "起草"))
        self.assertEqual("completed", self.send(
            f"添加任务依赖 {publish} {review}").status)
        self.assertEqual("completed", self.send(
            f"添加任务依赖 {review} {draft}").status)
        self.assertEqual("waiting_input", self.send(
            f"添加任务依赖 {draft} {publish}").status)
        self.assertEqual("waiting_input", self.send(
            f"添加任务依赖 {publish} {review}").status)
        self.assertEqual("waiting_input", self.send(
            f"添加任务依赖 {publish} {draft}", sender="bob").status)
        other_goal = self.store.create("user-a", "另一目标")
        for field, value in (("success_criteria", "独立验收"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动")):
            self.store.set_field("user-a", other_goal.goal_id[:8], field, value)
        self.store.confirm("user-a", other_goal.goal_id[:8])
        unrelated = self.task_store.create("user-a", other_goal.goal_id[:8],
                                           "其他任务", "独立验收")
        self.assertFalse(self.task_store.add_dependency(
            "user-a", publish, unrelated.task_id[:8]))
        self.assertIn("复核", self.send(f"目标任务详情 {publish}").text)
        self.assertEqual("waiting_input", self.send(f"开始目标任务 {publish}").status)
        self.assertIn("前置任务", self.send(f"开始目标任务 {review}").text)

        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        self.assertEqual((review,), tuple(item.task_id[:8] for item in
                         self.task_store.dependencies("user-a", publish)))
        self.send(f"开始目标任务 {draft}")
        self.send(f"记录任务证据 {draft} 用户确认：我已验收草稿")
        self.send(f"完成目标任务 {draft}")
        self.assertEqual("completed", self.send(f"开始目标任务 {review}").status)
        self.send(f"取消目标任务 {review}")
        self.assertEqual("waiting_input", self.send(f"开始目标任务 {publish}").status)
        self.assertEqual("completed", self.send(
            f"移除任务依赖 {publish} {review}").status)
        self.assertEqual("completed", self.send(f"开始目标任务 {publish}").status)
        self.assertEqual("waiting_input", self.send(
            f"添加任务依赖 {publish} {draft}").status)

    def test_paused_goal_blocks_task_progress_and_evidence_is_append_only(self):
        self.send("创建目标：研究路线")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "一页结论"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.send(f"创建目标任务 {goal_id}：检查来源；完成标准：来源清单")
        task_id = self.task_store.list_for_goal("user-a", goal_id)[0].task_id[:8]
        self.send(f"开始目标任务 {task_id}")
        self.send(f"暂停目标 {goal_id}")
        self.assertEqual("waiting_input", self.send(
            f"创建目标任务 {goal_id}：新任务；完成标准：暂停期间不能创建").status)
        self.assertEqual("waiting_input", self.send(
            f"记录任务证据 {task_id} 用户确认：已检查").status)
        self.assertEqual("in_progress", self.task_store.get("user-a", task_id).status)
    def test_manual_goal_review_is_user_recorded_and_survives_restart(self):
        self.send("创建目标：完成路线评审")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "评审完成"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        response = self.send(
            f"复查目标 {goal_id}：状态：有风险；总结：外部资料尚未齐备；下一步：补齐来源后重新评估")
        self.assertEqual("completed", response.status)
        self.assertIn("人工复查", response.text)
        self.assertEqual([], self.agent.delegated)

        self.db.close()
        self.db = connect(self.path)
        self.store = GoalStore(self.db)
        self.task_store = GoalTaskStore(self.db, self.store)
        self.agent.db = self.db
        self.gateway = self.make_gateway()
        detail = self.send(f"目标详情 {goal_id}", conversation="review-after-restart")
        self.assertIn("at_risk", detail.text)
        self.assertIn("外部资料尚未齐备", detail.text)
        self.assertIn("补齐来源后重新评估", detail.text)

    def test_goal_review_schedule_request_is_explicit_scoped_and_revocable(self):
        self.send("创建目标：周度复盘")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "持续复盘"), ("期限", "无期限"),
                             ("复查节奏", "每周五")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM goal_schedule_requests").fetchone()[0])

        authorized = self.send(f"申请启用目标复查 {goal_id} 每周五 09:00 Asia/Shanghai")
        self.assertEqual("completed", authorized.status)
        self.assertIn("预览目标复查授权", authorized.text)
        row = self.db.execute(
            "SELECT * FROM goal_schedule_requests WHERE user_ref='user-a'").fetchone()
        self.assertEqual("weekly", row["cadence"])
        self.assertEqual(4, row["weekday"])
        self.assertEqual("09:00", row["local_time"])
        self.assertEqual("Asia/Shanghai", row["timezone"])
        self.assertEqual("requested", row["status"])
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules").fetchone()[0])

        self.send(f"暂停目标 {goal_id}")
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM goal_schedule_requests WHERE user_ref='user-a'").fetchone()[0])
        self.send(f"恢复目标 {goal_id}")
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM goal_schedule_requests WHERE user_ref='user-a'").fetchone()[0])
        self.assertEqual("completed", self.send(
            f"申请启用目标复查 {goal_id} 每周五 09:00 Asia/Shanghai").status)
        self.assertEqual("completed", self.send(f"停用目标复查 {goal_id}").status)
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM goal_schedule_requests WHERE user_ref='user-a'").fetchone()[0])
        self.assertEqual("completed", self.send(
            f"申请启用目标复查 {goal_id} 每周五 09:00 Asia/Shanghai").status)
        self.send(f"设置目标 {goal_id} 完成标准：重新确认后也不自动恢复复查授权")
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM goal_schedule_requests WHERE user_ref='user-a'").fetchone()[0])

    def test_goal_review_authorization_requires_separate_explicit_confirmation(self):
        self.send("创建目标：持续整理 AI Agent 动态")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "有来源的周报"), ("期限", "无期限"),
                             ("复查节奏", "每天复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.send(f"申请启用目标复查 {goal_id} 每天 09:00 Asia/Shanghai")
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM automation_grants").fetchone()[0])
        preview = self.send(f"预览目标复查授权 {goal_id}")
        self.assertEqual("waiting_input", preview.status)
        self.assertIn("只读 AI Research", preview.text)
        self.assertIn("企业微信主动发送", preview.text)
        token = re.search(r"确认目标复查授权 ([0-9a-f]{8})", preview.text)[1]
        self.assertEqual("waiting_input", self.send(f"确认目标复查授权 {token}", sender="bob").status)
        confirm = self.send(f"确认目标复查授权 {token}")
        self.assertEqual("completed", confirm.status)
        self.assertEqual(1, self.db.execute("SELECT count(*) FROM schedules WHERE enabled=1").fetchone()[0])
        self.assertEqual("waiting_input", self.send(f"确认目标复查授权 {token}").status)
        self.assertEqual([], self.agent.delegated)
        self.send(f"暂停目标 {goal_id}")
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM schedules WHERE enabled=1").fetchone()[0])

    def test_goal_review_schedule_request_rejects_unconfirmed_invalid_and_foreign(self):
        self.send("创建目标：授权边界")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        draft = self.send(f"申请启用目标复查 {goal_id} 每周五 09:00 Asia/Shanghai")
        self.assertEqual("waiting_input", draft.status)
        for field, value in (("完成标准", "验证复查"), ("期限", "无期限"),
                             ("复查节奏", "每周五")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        invalid = self.send(f"申请启用目标复查 {goal_id} 每周五 29:00 Asia/Shanghai")
        self.assertEqual("waiting_input", invalid.status)
        foreign = self.send(f"申请启用目标复查 {goal_id} 每周五 09:00 Asia/Shanghai", sender="bob")
        self.assertEqual("waiting_input", foreign.status)
        self.assertEqual(0, self.db.execute(
            "SELECT count(*) FROM goal_schedule_requests").fetchone()[0])

    def test_goal_review_rejects_paused_foreign_and_sensitive_content(self):
        self.send("创建目标：复查边界")
        goal_id = self.store.list("user-a")[0].goal_id[:8]
        for field, value in (("完成标准", "按期完成"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal_id} {field}：{value}")
        self.send(f"确认目标 {goal_id}")
        self.send(f"暂停目标 {goal_id}")
        paused = self.send(
            f"复查目标 {goal_id}：状态：受阻；总结：等待材料；下一步：联系负责人")
        self.assertEqual("waiting_input", paused.status)
        self.send(f"恢复目标 {goal_id}")
        sensitive = self.send(
            f"复查目标 {goal_id}：状态：受阻；总结：密码 secret-value 未核验；下一步：联系负责人")
        self.assertEqual("waiting_input", sensitive.status)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_reviews").fetchone()[0])
        foreign = self.send(
            f"复查目标 {goal_id}：状态：受阻；总结：等待材料；下一步：联系负责人", sender="bob")
        self.assertEqual("waiting_input", foreign.status)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_reviews").fetchone()[0])

    def test_goal_intent_does_not_fall_through_and_ambiguous_short_ids_fail_closed(self):
        self.send("创建目标：项目一")
        self.send("创建目标：项目二")
        self.assertEqual("waiting_input", self.send("确认目标 不存在").status)
        self.assertEqual([], self.agent.delegated)
        self.assertEqual("waiting_input", self.send("删除所有目标").status)
        self.assertEqual([], self.agent.delegated)


if __name__ == "__main__":
    unittest.main()














