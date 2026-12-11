"""Local CLI shares durable scope, Goal and conversation claims without a model."""

import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from runtime.cli.__main__ import binding, command_kind, execute, main, preview_control
from runtime.cli.state import control_revision
from runtime.database.connection import connect, init_db
from runtime.database.repositories import transaction
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.goals.reviews import GoalReviewStore
from runtime.memory.store import MemoryStore
from runtime.router.service import AgentRouter
from runtime.scope.store import ScopeStore
from tests.runtime.fake_model_route import FakeModelRoute


class CLITests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        init_db(self.db)
        self.sid = "S-1-5-21-123-456-789-1001"
        self.user = "stephen"

    def tearDown(self):
        self.db.close()

    def send(self, text, key=None, confirmed=None):
        project = ScopeStore(self.db).current(self.user)
        expected = project.project_id if project else "personal"
        return execute(self.db, self.user, self.sid, text, key, confirmed,
                       expected_mode=expected, expected_state=control_revision(self.db, self.user))

    def test_previous_memory_correction_paraphrase_requires_preview(self):
        record = MemoryStore(self.db).save(self.user, "Preference", "response.preference", "简洁")
        command = "之前记录的简洁偏好不对，应该改为详细解释"
        self.assertEqual("write", command_kind(command))
        _, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertIn("简洁", target)
        self.assertIn("详细解释", target)
        self.assertEqual("简洁", MemoryStore(self.db).get(self.user, record.memory_id).value)
        reply, _ = execute(self.db, self.user, self.sid, command,
                           "memory-paraphrase-01", command, expected_mode=scope,
                           expected_state=revision)
        self.assertEqual("completed", reply.status)
        self.assertEqual("详细解释", MemoryStore(self.db).get(self.user, record.memory_id).value)

    def test_natural_local_read_without_model_configuration(self):
        scopes = ScopeStore(self.db)
        project = scopes.create(self.user, "Stephen")
        scopes.select(self.user, project.project_id)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create(self.user, "发布验收")
        for field, value in (("success_criteria", "证据完整"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create(self.user, goal.goal_id[:8], "核对交付", "证据完整")
        for question in ("目前我处于哪个项目？", "我目前在哪个项目？"):
            mode_reply, _ = self.send(question)
            self.assertEqual("completed", mode_reply.status)
            self.assertIn("Stephen", mode_reply.text)
        reply, _ = self.send(f"帮我确认一下任务 {task.task_id[:8]} 的状态")
        self.assertEqual("completed", reply.status)
        self.assertIn("核对交付", reply.text)
        self.assertEqual("planned", tasks.get(self.user, task.task_id[:8]).status)
        unknown, _ = self.send("这个任务能替我改成已完成吗？")
        self.assertEqual("waiting_input", unknown.status)
        self.assertEqual("planned", tasks.get(self.user, task.task_id[:8]).status)

    def test_research_source_grant_requires_explicit_confirmation_and_revokes(self):
        from runtime.ai_research.grants import ResearchSourceAccess
        from runtime.ai_research.integration import ResearchConnection, ResearchGrantChecker
        from runtime.ai_research.sources import SourceCatalog
        from runtime.database.repositories import Repository

        self.assertEqual("read", command_kind("研究来源授权"))
        for command in ("预览研究来源授权", "确认研究来源授权 deadbeef",
                        "停用研究来源授权"):
            self.assertEqual("write", command_kind(command))
        _, scope, state, target = preview_control(self.db, self.user, "预览研究来源授权")
        self.assertIn("api.github.com", target)
        self.assertEqual("personal", scope)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM automation_grants").fetchone()[0])
        command = "预览研究来源授权"
        reply, _ = execute(self.db, self.user, self.sid, command, "research-preview-01",
                           command, expected_mode=scope, expected_state=state)
        code = reply.text.rsplit("确认研究来源授权 ", 1)[1][:8]
        self.assertEqual((), ResearchSourceAccess(self.db).active(self.user))
        _, _, state, _ = preview_control(self.db, self.user, f"确认研究来源授权 {code}")
        command = f"确认研究来源授权 {code}"
        reply, _ = execute(self.db, self.user, self.sid, command, "research-confirm-01",
                           command, expected_mode="personal", expected_state=state)
        self.assertEqual("completed", reply.status)
        grant_id = ResearchSourceAccess(self.db).active(self.user)[0]
        self.assertIn(grant_id, reply.text)
        self.assertFalse(ResearchSourceAccess(self.db).active("other"))
        checker = ResearchGrantChecker(Repository(self.db),
                                       ResearchConnection(self.user, grant_id, "Asia/Shanghai"),
                                       SourceCatalog("2"))
        self.assertTrue(checker.active())
        stale, _ = self.send(command, "research-replay-01", command)
        self.assertEqual("waiting_input", stale.status)
        project = ScopeStore(self.db).create(self.user, "Isolation")
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "personal mode"):
            preview_control(self.db, self.user, "预览研究来源授权")
        rejected, _ = self.send("预览研究来源授权", "research-project-01",
                                "预览研究来源授权")
        self.assertEqual("waiting_input", rejected.status)
        ScopeStore(self.db).select(self.user, None)
        command = "停用研究来源授权"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("撤销", target)
        reply, _ = execute(self.db, self.user, self.sid, command, "research-disable-01",
                           command, expected_mode=scope, expected_state=state)
        self.assertEqual("completed", reply.status)
        self.assertFalse(checker.active())
        self.assertEqual((), ResearchSourceAccess(self.db).active(self.user))

    def test_primary_answer_consent_is_separate_from_tool_grants(self):
        from runtime.harness import LLMClient
        from runtime.harness.response_access import PersonalPrimaryAccess
        from runtime.harness.provider_access import route_key

        model = LLMClient(FakeModelRoute(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "synthetic"),
            model_id="local", provider_id="local-proxy")
        self.assertEqual("read", command_kind("首选问答授权"))
        for command in ("预览首选问答授权", "确认首选问答授权 deadbeef", "停用首选问答授权"):
            self.assertEqual("write", command_kind(command))
        command = "预览首选问答授权"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("CPA 可继续转发上游", target)
        self.assertEqual("personal", scope)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM personal_primary_response_access").fetchone()[0])
        reply, _ = execute(self.db, self.user, self.sid, command, "primary-preview-01",
                           command, expected_mode=scope, expected_state=state,
                           planner_model=model, response_model=model)
        code = reply.text.rsplit("确认首选问答授权 ", 1)[1][:8]
        access = PersonalPrimaryAccess(self.db)
        self.assertFalse(access.active(self.user, route_key(model)))
        with self.assertRaisesRegex(ValueError, "state changed"):
            execute(self.db, self.user, self.sid, "创建目标：旧版本",
                    "primary-stale-01", "创建目标：旧版本",
                    expected_mode="personal", expected_state=state)
        command = f"确认首选问答授权 {code}"
        _, _, state, _ = preview_control(self.db, self.user, command)
        reply, _ = execute(self.db, self.user, self.sid, command, "primary-confirm-01",
                           command, expected_mode="personal", expected_state=state,
                           planner_model=model, response_model=model)
        self.assertEqual("completed", reply.status)
        self.assertTrue(access.active(self.user, route_key(model)))
        changed = LLMClient(FakeModelRoute(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "rotated"),
            model_id="local", provider_id="local-proxy")
        self.assertFalse(access.active(self.user, route_key(changed)))
        project = ScopeStore(self.db).create(self.user, "Private")
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "personal mode"):
            preview_control(self.db, self.user, "预览首选问答授权")
        ScopeStore(self.db).select(self.user, None)
        command = "停用首选问答授权"
        _, _, state, _ = preview_control(self.db, self.user, command)
        reply, _ = execute(self.db, self.user, self.sid, command, "primary-revoke-01",
                           command, expected_mode="personal", expected_state=state)
        self.assertEqual("completed", reply.status)
        self.assertFalse(access.active(self.user, route_key(model)))
    def test_independent_project_model_controls_are_scoped(self):
        self.assertEqual("read", command_kind("项目问答模型"))
        self.assertEqual("read", command_kind("委派详情08ff12b5"))
        self.assertEqual("read", command_kind("核验委派回执08ff12b5"))
        self.assertEqual("write", command_kind("预览项目问答授权 独立"))
        project = ScopeStore(self.db).create(self.user, "Synthetic")
        ScopeStore(self.db).select(self.user, project.project_id)
        mode, scope, _, target = preview_control(self.db, self.user, "预览项目问答授权 独立")
        self.assertEqual(project.project_id, scope)
        self.assertIn("项目", mode)
        self.assertIn("确认时", target)

    def test_planning_consent_changes_cli_revision_and_preview(self):
        from runtime.harness.response_access import PersonalPlanningAccess

        self.assertEqual("read", command_kind("规划模型"))
        for command in ("预览独立规划授权", "确认独立规划授权 deadbeef",
                        "默认规划模型 独立", "默认规划模型 本地", "停用独立规划模型"):
            self.assertEqual("write", command_kind(command))
        before = control_revision(self.db, self.user)
        _, _, _, target = preview_control(self.db, self.user, "预览独立规划授权")
        self.assertIn("当前请求和能力标识", target)
        access = PersonalPlanningAccess(self.db)
        code = access.preview(self.user, "route-a")
        self.assertNotEqual(before, control_revision(self.db, self.user))
        preview_control(self.db, self.user, f"确认独立规划授权 {code}")
        with self.assertRaisesRegex(ValueError, "approval unavailable"):
            preview_control(self.db, self.user, "确认独立规划授权 deadbeef")
        project = ScopeStore(self.db).create(self.user, "Other")
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "personal mode"):
            preview_control(self.db, self.user, "默认规划模型 独立")

    def test_independent_response_consent_expires_and_binds_route_identity(self):
        from runtime.harness.response_access import PersonalResponseAccess

        access = PersonalResponseAccess(self.db)
        first = access.preview(self.user, "provider-model-endpoint-key-1")
        second = access.preview(self.user, "provider-model-endpoint-key-1")
        self.assertFalse(access.confirm(self.user, "provider-model-endpoint-key-1", first))
        self.assertFalse(access.confirm("other", "provider-model-endpoint-key-1", second))
        self.assertFalse(access.confirm(self.user, "provider-model-endpoint-key-2", second))
        self.assertTrue(access.confirm(self.user, "provider-model-endpoint-key-1", second))
        self.assertFalse(access.active(self.user, "provider-model-endpoint-key-2"))
        self.assertTrue(access.set_default(self.user, "provider-model-endpoint-key-1", "independent"))
        self.assertEqual("primary", access.default(self.user, "provider-model-endpoint-key-2"))
        self.assertTrue(access.disable(self.user))
        self.assertEqual("primary", access.default(self.user, "provider-model-endpoint-key-1"))
        expired = access.preview(self.user, "provider-model-endpoint-key-1")
        self.db.execute("UPDATE personal_response_model_access SET requested_at=? WHERE user_ref=?",
                        ("2000-01-01T00:00:00+00:00", self.user))
        self.assertFalse(access.confirm(self.user, "provider-model-endpoint-key-1", expired))

    def test_research_source_preview_expires_and_new_preview_cancels_old_code(self):
        from runtime.ai_research.grants import ResearchSourceAccess

        access = ResearchSourceAccess(self.db)
        old = access.preview(self.user)
        fresh = access.preview(self.user)
        self.assertIsNone(access.confirm(self.user, old))
        self.assertIsNone(access.confirm("other", fresh))
        self.db.execute("UPDATE automation_grants SET expires_at='2000-01-01T00:00:00+00:00' "
                        "WHERE user_ref=? AND status='draft'", (self.user,))
        self.assertIsNone(access.confirm(self.user, fresh))
        self.assertEqual((), access.active(self.user))

    def test_archived_goal_task_evidence_is_read_only_in_cli(self):
        scopes = ScopeStore(self.db)
        project = scopes.create(self.user, "History")
        scopes.select(self.user, project.project_id)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create(self.user, "Review")
        for field, value in (("success_criteria", "accepted"),
                             ("deadline_note", "none"), ("review_rhythm", "manual")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create(self.user, goal.goal_id[:8], "Inspect", "review")
        tasks.start(self.user, task.task_id[:8])
        tasks.add_user_evidence(self.user, task.task_id[:8], "Reviewed history")
        scopes.archive(self.user, project.project_id)
        command = f"查看归档项目任务详情 {project.project_id[:8]} {task.task_id[:8]}"
        self.assertEqual("read", command_kind(command))
        before = control_revision(self.db, self.user)
        reply, mode = execute(self.db, self.user, self.sid, command, None, None)
        self.assertEqual("completed", reply.status)
        self.assertIn("Reviewed history", reply.text)
        self.assertEqual("个人", mode)
        self.assertEqual(before, control_revision(self.db, self.user))
        self.assertEqual("read", command_kind(
            f"查看归档项目目标详情 {project.project_id[:8]} {goal.goal_id[:8]}"))
        self.assertEqual("read", command_kind(
            f"查看归档项目决策版本 {project.project_id[:8]} " + "a" * 36))
        self.assertEqual("read", command_kind("列出目标 页 2"))
        self.assertEqual("read", command_kind("列出我的记忆 页 11"))
        self.assertEqual("read", command_kind("列出项目记忆 页 11"))
        other, _ = execute(self.db, "other", "other-sid", command, None, None)
        self.assertEqual("waiting_input", other.status)

    def test_compact_goal_detail_is_read_only(self):
        project = ScopeStore(self.db).create(self.user, "A")
        ScopeStore(self.db).select(self.user, project.project_id)
        goal = GoalStore(self.db, project.project_id).create(self.user, "A 草稿")
        command = f"目标详情{goal.goal_id[:8]}"
        self.assertEqual("read", command_kind(command))
        reply, _ = self.send(command)
        self.assertEqual("completed", reply.status)
        self.assertIn("A 草稿", reply.text)

    def test_task_evidence_correction_uses_scoped_cli_preview_and_confirm(self):
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "核验")
        for field, value in (("success_criteria", "本人确认"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create(self.user, goal.goal_id[:8], "核对", "验收")
        detail = f"目标任务详情{task.task_id[:8]}"
        self.assertEqual("read", command_kind(detail))
        self.assertIn("核对", self.send(detail)[0].text)
        tasks.start(self.user, task.task_id[:8])
        evidence = tasks.add_user_evidence(self.user, task.task_id[:8], "旧结论")
        command = f"标记任务证据失效 {evidence.evidence_id[:8]}：需要重验"
        self.assertEqual("write", command_kind(command))
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertEqual("personal", scope)
        self.assertIn("核对", target)
        response, _ = execute(self.db, self.user, self.sid, command,
                              "task-evidence-01", command,
                              expected_mode=scope, expected_state=state)
        self.assertEqual("completed", response.status)
        self.assertEqual(0, tasks.evidence(self.user, task.task_id[:8])[0].valid)
        self.assertEqual("write", command_kind(
            f"提出任务证据争议 {evidence.evidence_id[:8]}：原因"))
        self.assertEqual("write", command_kind(
            "确认任务争议已处理 abcdef12：人工核对"))

    def test_personal_memory_control_previews_and_cross_entry_revision(self):
        command = "以后用中文回复"
        with self.assertRaisesRegex(ValueError, "write requires"):
            execute(self.db, self.user, self.sid, command, None, None)
        self.assertEqual("completed", self.send(command, "memory-create-01", command)[0].status)
        record = MemoryStore(self.db).list(self.user)[0]
        self.assertIn("中文", self.send("列出我的记忆")[0].text)
        correction = f"修正记忆 {record.memory_id}：英文"
        before = control_revision(self.db, self.user)
        _, scope, version, target = preview_control(self.db, self.user, correction)
        self.assertEqual(("personal", before), (scope, version))
        self.assertIn("中文", target)
        self.assertEqual("中文", MemoryStore(self.db).get(self.user, record.memory_id).value)
        MemoryStore(self.db).save(self.user, "Preference", record.key, "中英双语")
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, correction, "memory-stale-01", correction,
                    expected_mode="personal", expected_state=before)
        self.assertEqual("completed", self.send(
            correction, "memory-correct-01", correction)[0].status)
        self.assertEqual("英文", MemoryStore(self.db).get(self.user, record.memory_id).value)
        fact = "记住我的职业是产品经理"
        self.assertEqual("completed", self.send(fact, "memory-fact-01", fact)[0].status)
        self.assertIn("产品经理", self.send("列出我的记忆")[0].text)
        project = ScopeStore(self.db).create(self.user, "A")
        ScopeStore(self.db).select(self.user, project.project_id)
        preview_control(self.db, self.user, "记住项目决策 发布：先核验")
        with self.assertRaisesRegex(ValueError, "personal mode"):
            preview_control(self.db, self.user, f"停用记忆 {record.memory_id}")
        blocked = self.send(f"停用记忆 {record.memory_id}", "memory-project-01",
                            f"停用记忆 {record.memory_id}")[0]
        self.assertEqual("waiting_input", blocked.status)
        self.assertIn("个人模式", blocked.text)
        ScopeStore(self.db).select(self.user, None)
        self.assertEqual("completed", self.send(
            f"停用记忆 {record.memory_id}", "memory-disable-01",
            f"停用记忆 {record.memory_id}")[0].status)
        self.assertNotIn("英文", self.send("列出我的记忆")[0].text)

    def test_natural_memory_edits_require_cli_preview_and_current_state(self):
        memory = MemoryStore(self.db).save(
            self.user, "Preference", "response.language", "中文")
        correction = "把中文的回复偏好改成英文"
        self.assertEqual("write", command_kind(correction))
        _, scope, state, target = preview_control(self.db, self.user, correction)
        self.assertIn("中文", target)
        self.assertIn("英文", target)
        with self.assertRaisesRegex(ValueError, "write requires"):
            execute(self.db, self.user, self.sid, correction, None, None)
        self.assertEqual("中文", MemoryStore(self.db).get(self.user, memory.memory_id).value)
        self.assertEqual("completed", execute(
            self.db, self.user, self.sid, correction, "natural-memory-01", correction,
            expected_mode=scope, expected_state=state)[0].status)
        self.assertEqual("英文", MemoryStore(self.db).get(self.user, memory.memory_id).value)
        project = ScopeStore(self.db).create(self.user, "A")
        ScopeStore(self.db).select(self.user, project.project_id)
        ScopeStore(self.db).save_memory(self.user, project.project_id,
                                        "Decision", "发布条件", "先核验")
        command = "忘掉项目里关于发布条件的决策"
        _, scope, state, target = preview_control(self.db, self.user, command)
        self.assertIn("发布条件", target)
        self.assertIn("撤回", target)
        self.assertEqual("completed", execute(
            self.db, self.user, self.sid, command, "natural-memory-02", command,
            expected_mode=scope, expected_state=state)[0].status)
        self.assertEqual((), ScopeStore(self.db).memories(self.user, project.project_id))
        self.assertEqual("英文", MemoryStore(self.db).get(self.user, memory.memory_id).value)

    def test_natural_memory_preview_rejects_explicit_other_mode(self):
        MemoryStore(self.db).save(self.user, "Preference", "response.preference", "简洁")
        project = ScopeStore(self.db).create(self.user, "A")
        ScopeStore(self.db).select(self.user, project.project_id)
        ScopeStore(self.db).save_memory(self.user, project.project_id,
                                        "Decision", "答复风格", "简洁")
        ScopeStore(self.db).select(self.user, None)
        with self.assertRaisesRegex(ValueError, "different mode"):
            preview_control(self.db, self.user, "忘掉项目里关于简洁的决策")
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "different mode"):
            preview_control(self.db, self.user, "忘掉我的偏好简洁")

    def test_review_authorization_preview_is_scoped_and_read_only(self):
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "每周来源复查")
        short = goal.goal_id[:8]
        for field, value in (("success_criteria", "有可追溯摘要"),
                             ("deadline_note", "无期限"),
                             ("review_rhythm", "每周")):
            goals.set_field(self.user, short, field, value)
        goals.confirm(self.user, short)
        reviews = GoalReviewStore(self.db, goals)
        reviews.create_schedule_request(self.user, short, "weekly", 0,
                                        "09:00", "Asia/Shanghai")
        code, _ = reviews.preview_authorization(self.user, short)
        state = control_revision(self.db, self.user)
        command = f"确认目标复查授权 {code}"
        _, scope, version, target = preview_control(self.db, self.user, command)
        self.assertEqual(("personal", state), (scope, version))
        for text in ("每周来源复查", "每周一 09:00 Asia/Shanghai", "企业微信", "审批到期"):
            self.assertIn(text, target)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM schedules WHERE workflow_id='goal-review'").fetchone()[0])
        with self.assertRaisesRegex(ValueError, "current scope"):
            preview_control(self.db, "other", command)
        project = ScopeStore(self.db).create(self.user, "项目")
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "current scope"):
            preview_control(self.db, self.user, command)
        ScopeStore(self.db).select(self.user, None)
        self.db.execute("UPDATE goal_review_approvals SET expires_at=? WHERE approval_id LIKE ?",
                        ("2000-01-01T00:00:00+00:00", code + "%"))
        with self.assertRaisesRegex(ValueError, "current scope"):
            preview_control(self.db, self.user, command)

    def test_shared_project_goal_and_retry(self):
        response, mode = self.send("创建项目：A", "project0001", "创建项目：A")
        self.assertEqual("completed", response.status)
        project = ScopeStore(self.db).projects(self.user)[0]
        self.send(f"进入项目 {project.project_id[:8]}", "switch0001",
                  f"进入项目 {project.project_id[:8]}")
        text = "创建目标：交付A"
        response, mode = self.send(text, "goal00001", text)
        self.assertIn("项目｜A", mode)
        self.assertIn(project.project_id, mode)
        self.assertEqual("交付A", GoalStore(self.db, project.project_id).list(self.user)[0].title)
        repeated, _ = self.send(text, "goal00001", text)
        self.assertEqual(response, repeated)
        self.assertEqual(1, len(GoalStore(self.db, project.project_id).list(self.user)))
        self.assertEqual(0, len(GoalStore(self.db).list(self.user)))
        listed, _ = self.send("列出目标")
        self.assertIn("交付A", listed.text)
        with self.assertRaisesRegex(ValueError, "reused"):
            self.send("创建目标：交付B", "goal00001", "创建目标：交付B")

    def test_preview_is_read_only_and_scoped(self):
        _, goal_scope, _, goal_target = preview_control(self.db, self.user, "创建目标：交付准备")
        self.assertEqual("personal", goal_scope)
        self.assertIn("拟创建 Goal 草稿：交付准备", goal_target)
        self.assertEqual((), GoalStore(self.db).list(self.user))
        with self.assertRaisesRegex(ValueError, "Goal title"):
            preview_control(self.db, self.user, "创建目标： ")
        mode, scope, revision, target = preview_control(self.db, self.user, "创建项目： A ")
        self.assertEqual("personal", scope)
        self.assertIn("拟创建项目：A", target)
        self.assertEqual((), ScopeStore(self.db).projects(self.user))
        with self.assertRaisesRegex(ValueError, "project name"):
            preview_control(self.db, self.user, "创建项目： ")
        self.send("创建项目：A", "project0007", "创建项目：A")
        with self.assertRaisesRegex(ValueError, "project name"):
            preview_control(self.db, self.user, "创建项目:A")
        project = ScopeStore(self.db).projects(self.user)[0]
        goal = GoalStore(self.db, project.project_id).create(self.user, "项目目标")
        command = f"进入项目 {project.project_id}"
        mode, scope, revision, target = preview_control(self.db, self.user, command)
        self.assertEqual("personal", scope)
        self.assertEqual(control_revision(self.db, self.user), revision)
        self.assertIn(project.project_id, target)
        self.assertIsNone(ScopeStore(self.db).current(self.user))
        self.assertEqual("write", command_kind(f"进入项目{project.project_id[:8]}"))
        self.assertIn(project.project_id, preview_control(
            self.db, self.user, f"进入项目{project.project_id[:8]}")[3])
        ScopeStore(self.db).select(self.user, project.project_id)
        mode, scope, revision, target = preview_control(
            self.db, self.user, f"确认目标 {goal.goal_id[:8]}")
        self.assertEqual(project.project_id, scope)
        self.assertIn("项目目标", target)
        self.assertEqual("draft", GoalStore(self.db, project.project_id).get(
            self.user, goal.goal_id[:8]).status)
        with self.assertRaisesRegex(ValueError, "current scope"):
            ScopeStore(self.db).select(self.user, None)
            preview_control(self.db, self.user, f"确认目标 {goal.goal_id[:8]}")
        with self.assertRaisesRegex(ValueError, "only supported write"):
            preview_control(self.db, self.user, "列出目标")

    def test_task_dependency_preview_and_cross_project_scope(self):
        scopes = ScopeStore(self.db)
        project_a = scopes.create(self.user, "A")
        project_b = scopes.create(self.user, "B")
        scopes.select(self.user, project_a.project_id)
        goals = GoalStore(self.db, project_a.project_id)
        goal = goals.create(self.user, "发布")
        for field, value in (("success_criteria", "验收"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        later = tasks.create(self.user, goal.goal_id[:8], "发布", "发布完成")
        earlier = tasks.create(self.user, goal.goal_id[:8], "复核", "核对结果")
        command = f"添加任务依赖 {later.task_id[:8]} {earlier.task_id[:8]}"
        mode, scope, previous, target = preview_control(self.db, self.user, command)
        self.assertIn("发布", target)
        self.assertIn("复核", target)
        self.assertEqual((), tasks.dependencies(self.user, later.task_id[:8]))
        result, _ = execute(self.db, self.user, self.sid, command, "dependency-01", command,
                            expected_mode=scope, expected_state=previous)
        self.assertEqual("completed", result.status, result.text)
        self.assertNotEqual(previous, control_revision(self.db, self.user))
        self.assertIsNone(tasks.start(self.user, later.task_id[:8]))
        from runtime.scope.context import ProjectContextBuilder
        snapshot = ProjectContextBuilder(scopes).build(self.user, project_a.project_id,
                                                       "发布")
        publish = next(item for item in snapshot["goals"][0]["tasks"]
                       if item["task_id"] == later.task_id)
        self.assertEqual(earlier.task_id, publish["dependencies"][0]["task_id"])
        self.assertEqual(later.task_id, ProjectContextBuilder(scopes).build(
            self.user, project_a.project_id, "依赖")["goals"][0]["tasks"][0]["task_id"])
        self.assertIn("前置任务", ProjectContextBuilder(scopes).describe(
            self.user, project_a.project_id, "发布"))
        self.assertIsNone(AgentRouter(self.db).preview(
            self.user, project_a.project_id, later.task_id[:8], "Codex"))
        scopes.select(self.user, project_b.project_id)
        with self.assertRaisesRegex(ValueError, "current scope"):
            preview_control(self.db, self.user, command)
        scopes.select(self.user, project_a.project_id)
        self.assertEqual(1, len(tasks.dependencies(self.user, later.task_id[:8])))

    def test_handoff_write_preview_identifies_task_and_stays_in_project(self):
        project = ScopeStore(self.db).create(self.user, "交付项目")
        ScopeStore(self.db).select(self.user, project.project_id)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create(self.user, "发布")
        for field, value in (("success_criteria", "经复核发布"),
                             ("deadline_note", "本周"), ("review_rhythm", "手动")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        task = GoalTaskStore(self.db, goals).create(
            self.user, goal.goal_id[:8], "代码交付", "测试通过")
        _, _, _, proposal = preview_control(
            self.db, self.user, f"预览任务委派 {task.task_id[:8]} Codex")
        self.assertIn("拟交给：Codex", proposal)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM agent_handoffs").fetchone()[0])
        handoff_id, code, *_ = AgentRouter(self.db).preview(
            self.user, project.project_id, task.task_id[:8], "Codex")
        state = control_revision(self.db, self.user)
        for command in (f"确认任务委派 {code}",
                        f"取消任务委派 {handoff_id[:8]}"):
            _, scope, version, target = preview_control(self.db, self.user, command)
            self.assertEqual((project.project_id, state), (scope, version))
            for expected in ("代码交付", "测试通过", "codex", handoff_id[:8]):
                self.assertIn(expected, target)
        self.assertEqual("pending", AgentRouter(self.db).detail(
            self.user, project.project_id, handoff_id[:8])["status"])
        AgentRouter(self.db).confirm(self.user, project.project_id, code)
        preview_control(self.db, self.user, f"登记委派回传 {handoff_id[:8]}：已交付")
        AgentRouter(self.db).record_return(self.user, project.project_id,
                                           handoff_id[:8], "已交付")
        for command in (f"核验委派回传 {handoff_id[:8]} 证据 deadbeef：通过",
                        f"驳回委派回传 {handoff_id[:8]}：未通过"):
            _, _, _, target = preview_control(self.db, self.user, command)
            self.assertIn("needs_verification", target)
            self.assertIn("代码交付", target)
        self.assertEqual("needs_verification", AgentRouter(self.db).detail(
            self.user, project.project_id, handoff_id[:8])["status"])
        other = ScopeStore(self.db).create(self.user, "另一项目")
        ScopeStore(self.db).select(self.user, other.project_id)
        with self.assertRaisesRegex(ValueError, "handoff unavailable"):
            preview_control(self.db, self.user, f"取消任务委派 {handoff_id[:8]}")

    def test_authorization_previews_are_guarded_writes(self):
        for command in ("预览目标复查授权 12345678", "预览项目问答授权", "预览规划备用模型"):
            self.assertEqual("write", command_kind(command))
        goals = GoalStore(self.db)
        goal = goals.create(self.user, "定期复查")
        for field, value in (("success_criteria", "有结论"),
                             ("deadline_note", "无期限"), ("review_rhythm", "每天")):
            goals.set_field(self.user, goal.goal_id[:8], field, value)
        goals.confirm(self.user, goal.goal_id[:8])
        GoalReviewStore(self.db, goals).create_schedule_request(
            self.user, goal.goal_id[:8], "daily", None, "09:00", "Asia/Shanghai")
        command = f"预览目标复查授权 {goal.goal_id[:8]}"
        old_state = control_revision(self.db, self.user)
        preview_control(self.db, self.user, command)
        self.assertEqual(old_state, control_revision(self.db, self.user))
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM goal_review_approvals").fetchone()[0])
        with self.assertRaisesRegex(ValueError, "requires"):
            execute(self.db, self.user, self.sid, command, None, None)
        response, _ = self.send(command, "approval01", command)
        self.assertIn("授权预览", response.text)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM goal_review_approvals").fetchone()[0])
        self.assertNotEqual(old_state, control_revision(self.db, self.user))
        repeated, _ = self.send(command, "approval01", command)
        self.assertEqual(response, repeated)
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM goal_review_approvals").fetchone()[0])
    def test_refuses_unconfirmed_or_unrouted_commands(self):
        self.assertIsNone(command_kind("今天有哪些邮件"))
        reply, _ = self.send("今天有哪些邮件")
        self.assertEqual("waiting_input", reply.status)
        with self.assertRaisesRegex(ValueError, "requires"):
            self.send("创建目标：意外写入")
        with self.assertRaisesRegex(ValueError, "requires"):
            self.send("创建目标：意外写入", "goal00002", "创建目标：别的")
        self.assertEqual((), GoalStore(self.db).list(self.user))

    def test_project_memory_delete_requires_preview_and_shows_target(self):
        project = ScopeStore(self.db).create(self.user, "A")
        ScopeStore(self.db).select(self.user, project.project_id)
        row = ScopeStore(self.db).save_memory(
            self.user, project.project_id, "Decision", "发布条件", "旧结论")
        command = f"删除项目记忆 {row['memory_id']}"
        self.assertEqual("read", command_kind(f"查看项目决策版本 {row['memory_id']}"))
        self.assertEqual("write", command_kind(command))
        self.assertIn("发布条件", preview_control(self.db, self.user, command)[3])
        with self.assertRaisesRegex(ValueError, "requires"):
            self.send(command)
        response, _ = self.send(command, "memorydelete001", command)
        self.assertIn("已删除", response.text)
        self.assertEqual((), ScopeStore(self.db).memories(self.user, project.project_id))

    def test_sid_binding_rejects_other_account(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "binding.json"
            path.write_text(json.dumps({"windows_sid": self.sid, "user_ref": self.user}),
                            encoding="utf-8")
            self.assertEqual(self.user, binding(path, self.sid))
            with self.assertRaisesRegex(ValueError, "binding"):
                binding(path, "S-1-5-21-123-456-789-1002")

    def test_stale_mode_rejects_write(self):
        self.send("创建项目：A", "project0004", "创建项目：A")
        project = ScopeStore(self.db).projects(self.user)[0]
        ScopeStore(self.db).select(self.user, project.project_id)
        with self.assertRaisesRegex(ValueError, "mode changed"):
            execute(self.db, self.user, self.sid, "创建目标：旧作用域",
                    "goal00004", "创建目标：旧作用域", expected_mode="personal",
                    expected_state=control_revision(self.db, self.user))
        self.assertEqual((), GoalStore(self.db, project.project_id).list(self.user))

    def test_goal_or_task_change_rejects_stale_state(self):
        goal = GoalStore(self.db).create(self.user, "交付")
        old = control_revision(self.db, self.user)
        GoalStore(self.db).set_field(self.user, goal.goal_id[:8], "success_criteria", "有证据")
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, f"暂停目标 {goal.goal_id[:8]}",
                    "pause0001", f"暂停目标 {goal.goal_id[:8]}",
                    expected_mode="personal", expected_state=old)
        goals = GoalStore(self.db)
        goals.set_field(self.user, goal.goal_id[:8], "deadline_note", "本周")
        goals.set_field(self.user, goal.goal_id[:8], "review_rhythm", "手动")
        goals.confirm(self.user, goal.goal_id[:8])
        task = GoalTaskStore(self.db).create(self.user, goal.goal_id[:8], "实现", "可复核")
        old = control_revision(self.db, self.user)
        GoalTaskStore(self.db).start(self.user, task.task_id[:8])
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, f"取消目标任务 {task.task_id[:8]}",
                    "cancel001", f"取消目标任务 {task.task_id[:8]}",
                    expected_mode="personal", expected_state=old)
        self.assertEqual("in_progress", GoalTaskStore(self.db).get(self.user, task.task_id[:8]).status)
    def test_outer_transaction_rolls_back_nested_gateway_write(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with transaction(self.db):
                execute(self.db, self.user, self.sid, "创建目标：临时", "goal00006",
                        "创建目标：临时", expected_mode="personal",
                        expected_state=control_revision(self.db, self.user))
                raise RuntimeError("abort")
        self.assertEqual((), GoalStore(self.db).list(self.user))
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE message_id='goal00006'").fetchone()[0])
    def test_project_memory_change_invalidates_old_cli_state(self):
        project = ScopeStore(self.db).create(self.user, "交付项目")
        ScopeStore(self.db).select(self.user, project.project_id)
        old = control_revision(self.db, self.user)
        record = ScopeStore(self.db).save_memory(
            self.user, project.project_id, "Decision", "验收", "需要原始证据")
        self.assertNotEqual(old, control_revision(self.db, self.user))
        after_create = control_revision(self.db, self.user)
        ScopeStore(self.db).save_memory(
            self.user, project.project_id, "Decision", "验收", "需要复核证据")
        self.assertNotEqual(after_create, control_revision(self.db, self.user))
        command = "创建目标：旧记忆背景"
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, command, "stale-memory-001", command,
                    expected_mode=project.project_id, expected_state=after_create)
        self.assertEqual((), GoalStore(self.db, project.project_id).list(self.user))
        before_withdrawal = control_revision(self.db, self.user)
        ScopeStore(self.db).disable_memory(self.user, project.project_id, record["memory_id"])
        self.assertNotEqual(before_withdrawal, control_revision(self.db, self.user))
    def test_project_lifecycle_change_invalidates_old_cli_state(self):
        old = control_revision(self.db, self.user)
        project = ScopeStore(self.db).create(self.user, "交付项目")
        self.assertNotEqual(old, control_revision(self.db, self.user))
        stale = "创建项目：另一个项目"
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, stale, "stale-project-01", stale,
                    expected_mode="personal", expected_state=old)
        after_create = control_revision(self.db, self.user)
        ScopeStore(self.db).archive(self.user, project.project_id)
        self.assertNotEqual(after_create, control_revision(self.db, self.user))
        self.assertEqual(["交付项目"], [p.name for p in ScopeStore(self.db).projects(self.user)])

    def test_project_sensitivity_preview_confirmation_and_stale_state(self):
        project = ScopeStore(self.db).create(self.user, "机密项目")
        ScopeStore(self.db).select(self.user, project.project_id)
        command = "标记当前项目敏感"
        self.assertEqual("write", command_kind(command))
        before = control_revision(self.db, self.user)
        mode, scope, state, target = preview_control(self.db, self.user, command)
        self.assertEqual((project.project_id, before), (scope, state))
        self.assertIn("停用项目模型授权", target)
        self.assertEqual("standard", ScopeStore(self.db).current(self.user).sensitivity)
        response, _ = self.send(command, "sensitive-1", command)
        self.assertIn("标记敏感", response.text)
        self.assertNotEqual(before, control_revision(self.db, self.user))
        with self.assertRaisesRegex(ValueError, "control state changed"):
            execute(self.db, self.user, self.sid, "恢复当前项目普通", "stale-sensitive",
                    "恢复当前项目普通", expected_mode=project.project_id, expected_state=before)
        self.assertIn("敏感", self.send("当前模式")[0].text)
        self.assertEqual("completed", self.send("恢复当前项目普通", "standard-1",
                                                "恢复当前项目普通")[0].status)
        self.assertEqual("standard", ScopeStore(self.db).current(self.user).sensitivity)

    def test_project_archive_and_memory_preview_identify_target_without_writing(self):
        project = ScopeStore(self.db).create(self.user, "交付项目")
        archive = f"归档项目 {project.project_id[:8]}"
        old = control_revision(self.db, self.user)
        mode, scope, state, target = preview_control(self.db, self.user, archive)
        self.assertEqual(("个人", "personal", old), (mode, scope, state))
        self.assertIn(project.project_id, target)
        self.assertIn("交付项目", target)
        self.assertEqual("active", ScopeStore(self.db).projects(self.user)[0].status)
        ScopeStore(self.db).select(self.user, project.project_id)
        record = ScopeStore(self.db).save_memory(
            self.user, project.project_id, "Decision", "验收", "必须有证据")
        old = control_revision(self.db, self.user)
        command = f"修正项目记忆 {record['memory_id']}：重新核验"
        mode, scope, state, target = preview_control(self.db, self.user, command)
        self.assertEqual((project.project_id, old), (scope, state))
        self.assertIn(record["memory_id"], target)
        self.assertIn("验收", target)
        self.assertEqual("必须有证据", ScopeStore(self.db).memories(
            self.user, project.project_id)[0]["value"])
        ScopeStore(self.db).select(self.user, None)
        with self.assertRaisesRegex(ValueError, "current project"):
            preview_control(self.db, self.user, command)
    def test_wrong_identity_cannot_read_other_project(self):
        self.send("创建项目：A", "project0002", "创建项目：A")
        response, mode = execute(self.db, "stranger", "S-1-5-21-999-999-999-1001",
                                 "列出项目", None, None)
        self.assertIn("暂无项目", response.text)
        self.assertEqual("个人", mode)


    def test_direct_completion_plan_and_required_task_use_shared_gate(self):
        def act(command, key):
            return self.send(command, key, command)[0]
        act("创建目标：直接验收", "direct-create")
        goal = GoalStore(self.db).list(self.user)[0]
        gid = goal.goal_id[:8]
        for i, field in enumerate(("完成标准：用户核对全部结果", "期限：无期限",
                                   "复查节奏：手动", "完成计划：无里程碑")):
            self.assertEqual("completed", act(f"设置目标 {gid} {field}", f"direct-field-{i}").status)
        act(f"确认目标 {gid}", "direct-confirm")
        text = f"创建目标任务 {gid}：整理；完成标准：人工核对"
        self.assertIn("默认", preview_control(self.db, self.user, text)[3])
        act(text, "direct-task")
        task = GoalTaskStore(self.db).list_for_goal(self.user, gid)[0]
        act(f"确认目标直接证据 {gid}：本人已核对全部标准", "direct-evidence")
        self.assertIn("必要任务", act(f"申请完成目标 {gid}", "direct-block").text)
        for i, command in enumerate((f"开始目标任务 {task.task_id[:8]}",
                                     f"记录任务证据 {task.task_id[:8]} 用户确认：已核对交付",
                                     f"完成目标任务 {task.task_id[:8]}")):
            self.assertEqual("completed", act(command, f"direct-finish-{i}").status)
        self.assertIn("10 分钟", act(f"申请完成目标 {gid}", "direct-request").text)
        self.assertEqual("completed", act(f"确认完成目标 {gid}", "direct-final").status)
        self.assertEqual("completed", GoalStore(self.db).get(self.user, gid).status)

    def test_necessity_preview_keeps_scope_and_requires_new_goal_confirmation(self):
        self.send("创建目标：标准覆盖", "class-create", "创建目标：标准覆盖")
        goal = GoalStore(self.db).list(self.user)[0]
        gid = goal.goal_id[:8]
        for field, value in (("success_criteria", "本人验收"), ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            GoalStore(self.db).set_field(self.user, gid, field, value)
        GoalStore(self.db).confirm(self.user, gid)
        task = GoalTaskStore(self.db).create(self.user, gid, "可选背景", "人工整理")
        command = f"设置任务必要性 {task.task_id[:8]}：参考"
        self.assertIn("重新确认", preview_control(self.db, self.user, command)[3])
        self.assertEqual("required", GoalTaskStore(self.db).get(self.user, task.task_id[:8]).necessity)
        response = self.send(command, "class-change", command)[0]
        self.assertEqual("completed", response.status)
        self.assertEqual("draft", GoalStore(self.db).get(self.user, gid).status)
        self.assertEqual("reference", GoalTaskStore(self.db).get(self.user, task.task_id[:8]).necessity)


class CLIEntrypointTests(unittest.TestCase):
    def test_cli_loads_model_file_for_personal_fallback_authorization(self):
        sid, user = "S-1-5-21-123-456-789-1001", "stephen"
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "v11.db"
            binding_path = Path(folder) / "binding.json"
            models_path = Path(folder) / "models.env"
            binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": user}), encoding="utf-8")
            models_path.write_text(
                "PLANNER_MODEL=plan\n"
                "RESPONSE_MODEL=plan\n"
                "STEPHEN_PRIMARY_ENDPOINT=http://127.0.0.1:8317/v1/chat/completions\n"
                "STEPHEN_PRIMARY_API_KEY=synthetic-primary\n"
                "STEPHEN_FALLBACK_PROVIDER_ID=deepseek\n"
                "STEPHEN_FALLBACK_MODEL=deepseek-v4-flash\n"
                "STEPHEN_FALLBACK_ENDPOINT=https://api.deepseek.com/chat/completions\n"
                "STEPHEN_FALLBACK_API_KEY=synthetic-fallback\n"
                "STEPHEN_FALLBACK_APPROVAL=personal-context\n", encoding="utf-8")
            db = connect(db_path)
            init_db(db)
            db.close()
            base = ["--db", str(db_path), "--binding", str(binding_path),
                    "--models-env", str(models_path)]
            def invoke(*args, expected=0):
                output, errors = StringIO(), StringIO()
                with patch("runtime.cli.__main__.windows_sid", return_value=sid), \
                        patch("runtime.conversation.wecom_dev.OpenAICompatibleProvider", FakeModelRoute), \
                        redirect_stdout(output), redirect_stderr(errors):
                    code = main(base + list(args))
                self.assertEqual((expected, ""), (code, errors.getvalue()))
                return output.getvalue()
            self.assertIn("deepseek/deepseek-v4-flash", invoke("模型路径"))
            db = connect(db_path)
            try:
                state = control_revision(db, user)
            finally:
                db.close()
            command = "预览规划备用模型"
            preview = invoke("--expect-mode", "personal", "--expect-state", state,
                             "--request-id", "cli-model-001", "--confirm", command, command, expected=1)
            self.assertIn("api.deepseek.com", preview)
            code = preview.rsplit("确认规划备用模型 ", 1)[1][:8]
            db = connect(db_path)
            try:
                state = control_revision(db, user)
            finally:
                db.close()
            command = f"确认规划备用模型 {code}"
            self.assertIn("已允许", invoke("--expect-mode", "personal", "--expect-state", state,
                "--request-id", "cli-model-002", "--confirm", command, command))
            self.assertIn("active", invoke("模型路径"))

    def test_preview_confirm_retry_and_guards_through_main(self):
        sid = "S-1-5-21-123-456-789-1001"
        user = "stephen"
        command = "创建目标：命令行交付"
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "v11.db"
            binding_path = Path(folder) / "binding.json"
            binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": user}), encoding="utf-8")
            db = connect(db_path)
            try:
                init_db(db)
                state = control_revision(db, user)
            finally:
                db.close()
            base = ["--db", str(db_path), "--binding", str(binding_path)]

            def invoke(*args, identity=sid):
                output, errors = StringIO(), StringIO()
                with patch("runtime.cli.__main__.windows_sid", return_value=identity), \
                        redirect_stdout(output), redirect_stderr(errors):
                    try:
                        code = main(base + list(args))
                    except SystemExit as exc:
                        code = exc.code
                return code, output.getvalue(), errors.getvalue()

            code, output, errors = invoke("--preview", command)
            self.assertEqual((0, ""), (code, errors))
            self.assertIn(f"--expect-mode personal --expect-state {state}", output)
            db = connect(db_path)
            try:
                self.assertEqual((), GoalStore(db).list(user))
                self.assertEqual(0, db.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0])
            finally:
                db.close()

            write = ["--expect-mode", "personal", "--expect-state", state,
                     "--request-id", "cli-entry-001", "--confirm", command, command]
            code, output, errors = invoke(*write, identity="S-1-5-21-123-456-789-1002")
            self.assertEqual(2, code)
            self.assertIn("binding", errors)
            code, output, errors = invoke(*write)
            self.assertEqual((0, ""), (code, errors))
            self.assertIn("命令行交付", output)
            first_output = output
            self.assertEqual((0, first_output, ""), invoke(*write))

            stale = ["--expect-mode", "personal", "--expect-state", state,
                     "--request-id", "cli-entry-002", "--confirm", "创建目标：过期状态", "创建目标：过期状态"]
            code, output, errors = invoke(*stale)
            self.assertEqual(2, code)
            self.assertIn("control state changed", errors)
            db = connect(db_path)
            try:
                self.assertEqual(["命令行交付"], [goal.title for goal in GoalStore(db).list(user)])
                count = db.execute("SELECT COUNT(*) FROM conversation_messages WHERE channel='cli'").fetchone()[0]
                self.assertEqual(1, count)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()














