"""Project mode boundary and explicit memory lifecycle on an isolated database."""

import unittest
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from uuid import uuid4

from runtime.database import connection
from runtime.database.connection import connect, init_db
from runtime.harness.service import TaskResult
from runtime.memory.context import MemoryContextBuilder
from runtime.memory.store import MemoryStore
from runtime.memory.service import MemoryManagementGateway
from runtime.harness.service import HarnessContext
from runtime.scope import ScopeGateway, ScopeStore
from runtime.scope.context import ProjectContextBuilder
from runtime.goals.store import GoalStore
from runtime.goals.gateway import GoalGateway
from runtime.goals.tasks import GoalTaskStore
from tests.runtime.fake_model_route import FakeModelRoute


def historical_goal(db, user_ref, title, project_id=None):
    """Seed pre-R2 SQL without making current services accept an old schema."""
    gid, stamp = uuid4().hex, datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO personal_goals "
               "(goal_id,user_ref,title,success_criteria,deadline_note,review_rhythm,status,"
               "confirmed_at,revision,created_at,updated_at,project_id) "
               "VALUES (?,?,?,'用户验收','无期限','手动','confirmed',?,1,?,?,?)",
               (gid, user_ref, title, stamp, stamp, stamp, project_id))
    return SimpleNamespace(goal_id=gid)


def historical_task(db, goal_id, user_ref, title, criteria, status="planned"):
    tid, stamp = uuid4().hex, datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO personal_goal_tasks "
               "(task_id,goal_id,user_ref,title,success_criteria,status,created_at,updated_at) "
               "VALUES (?,?,?,?,?,?,?,?)", (tid, goal_id, user_ref, title, criteria, status, stamp, stamp))
    return SimpleNamespace(task_id=tid, title=title)


class FakeHarness:
    def __init__(self):
        self.sessions = {}

    def turns(self, session_id, user_ref):
        if self.sessions.get(session_id) != user_ref:
            raise ValueError("wrong user")
        return ()


class FakeAgent:
    def __init__(self, db):
        self.db = db
        self.harness = FakeHarness()
        self.calls = []

    def create_session(self, user_ref):
        session = f"session-{user_ref}"
        self.harness.sessions[session] = user_ref
        from runtime.harness.store import HarnessStore
        if not HarnessStore(self.db).session(session):
            HarnessStore(self.db).create_session(session, user_ref)
        return session

    def interactive(self, session_id, user_ref, text):
        self.calls.append((session_id, user_ref, text))
        return TaskResult("personal-task", "completed", "personal")


class FakeProjectModel:
    model_id = "project-test-model"

    def __init__(self):
        self.calls = []
        self.ref = None
        self.on_call = None

    def complete_project_response(self, snapshot):
        self.calls.append(snapshot)
        if self.on_call:
            self.on_call()
        ref = self.ref or snapshot["memories"][0]["memory_id"]
        return json.dumps({"response": "项目决定需要证据。", "source_refs": [ref]})


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        init_db(self.db)
        self.store = ScopeStore(self.db)
        self.agent = FakeAgent(self.db)
        self.gateway = ScopeGateway(GoalGateway(self.agent, GoalStore(self.db)), self.store)
        self.session = self.gateway.create_session("alice")

    def tearDown(self):
        self.db.close()

    def send(self, text, user="alice", session=None):
        session = session or self.session
        result = self.gateway.interactive(session, user, text)
        # These legacy business scenarios explicitly approve canonical Goal writes.
        # R3.1's dedicated tests separately assert that preview alone cannot mutate.
        if result.text.startswith("影响预览：") and "尚未执行；请在本会话回复" in result.text:
            code = re.search(r"确认操作 ([0-9a-f]{8})", result.text)[1]
            result = self.gateway.interactive(session, user, "确认操作 " + code)
        return result

    def test_bare_project_id_requests_explicit_switch_without_model_call(self):
        project = self.store.create("alice", "B")
        short_id = project.project_id[:8]
        response = self.send(short_id)
        self.assertEqual("waiting_input", response.state)
        self.assertIn(f"进入项目 {short_id}", response.text)
        self.assertIsNone(self.store.current("alice"))
        self.assertEqual([], self.agent.calls)
        self.assertEqual("completed", self.send(f"进入项目{short_id}").state)
        self.assertEqual(project.project_id, self.store.current("alice").project_id)

    def test_compact_goal_detail_reads_only_current_project(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        goal = GoalStore(self.db, a.project_id).create("alice", "A 交付草稿")
        command = f"目标详情{goal.goal_id[:8]}"
        response = self.send(command)
        self.assertEqual("completed", response.state)
        self.assertIn("A 交付草稿", response.text)
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertNotIn("A 交付草稿", self.send(command).text)

    def test_project_switch_persists_and_blocks_personal_agent(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.assertEqual("personal", self.send("普通问题").text)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertEqual(a.project_id, ScopeStore(self.db).current("alice").project_id)
        created = self.send("创建目标：只限A")
        self.assertEqual("completed", created.state)
        self.assertEqual("只限A", GoalStore(self.db, a.project_id).list("alice")[0].title)
        self.assertEqual(1, len(self.agent.calls))
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual((), GoalStore(self.db, b.project_id).list("alice"))
        self.assertEqual((), GoalStore(self.db).list("alice"))
        self.assertIn("B", self.send("当前模式").text)
        self.send("进入个人模式")
        self.assertEqual("personal", self.send("普通问题").text)
        self.assertEqual(2, len(self.agent.calls))

    def test_project_work_reference_requires_explicit_scope_selection(self):
        a = self.store.create("alice", "Stephen")
        b = self.store.create("alice", "Other")
        requested = self.send("在 Stephen 项目里推进发布准备")
        self.assertEqual("waiting_input", requested.state)
        self.assertIn(a.project_id[:8], requested.text)
        self.assertIn("本次未执行", requested.text)
        self.assertIsNone(self.store.current("alice"))
        self.assertEqual([], self.agent.calls)
        ambiguous = self.send("在这个项目里继续发布准备")
        self.assertEqual("waiting_input", ambiguous.state)
        self.assertIn(a.project_id[:8], ambiguous.text)
        self.assertIn(b.project_id[:8], ambiguous.text)
        self.send(f"进入项目 {b.project_id[:8]}")
        cross = self.send("在 Stephen 项目里推进发布准备")
        self.assertEqual("waiting_input", cross.state)
        self.assertEqual(b.project_id, self.store.current("alice").project_id)
        self.send("进入个人模式")
        self.assertEqual("personal", self.send("在项目管理中如何沟通？").text)
        self.assertEqual(1, len(self.agent.calls))

    def test_manual_and_project_goal_details_do_not_inherit_personal_auto_review(self):
        self.send("创建目标：个人学习")
        personal = GoalStore(self.db).list("alice")[0]
        for field, value in (("完成标准", "材料完成"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {personal.goal_id[:8]} {field}：{value}")
        self.send(f"确认目标 {personal.goal_id[:8]}")
        personal_detail = self.send(f"目标详情 {personal.goal_id[:8]}").text
        self.assertIn("按约定手动复查", personal_detail)
        self.assertNotIn("请检查 Goal Review", personal_detail)
        project = self.store.create("alice", "项目")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：项目交付")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        for field, value in (("完成标准", "完成验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal.goal_id[:8]} {field}：{value}")
        self.send(f"确认目标 {goal.goal_id[:8]}")
        detail = self.send(f"目标详情 {goal.goal_id[:8]}").text
        self.assertIn("项目自动复查未启用", detail)
        self.assertIn("项目自动复查通知：不适用", detail)
        self.assertNotIn("请检查 Goal Review", detail)
        self.assertNotIn("最近自动复查通知", detail)

    def test_project_cannot_borrow_personal_goal_review_authorization(self):
        from runtime.goals.reviews import GoalReviewStore

        self.send("创建目标：个人复查")
        personal = GoalStore(self.db).list("alice")[0]
        for field, value in (("完成标准", "证据完整"), ("期限", "无期限"),
                             ("复查节奏", "每天")):
            self.send(f"设置目标 {personal.goal_id[:8]} {field}：{value}")
        self.send(f"确认目标 {personal.goal_id[:8]}")
        personal_reviews = GoalReviewStore(self.db)
        personal_reviews.create_schedule_request("alice", personal.goal_id[:8],
                                                 "daily", None, "09:00", "Asia/Shanghai")
        approval, _ = personal_reviews.preview_authorization("alice", personal.goal_id[:8])

        project = self.store.create("alice", "项目")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：项目复查")
        project_goals = GoalStore(self.db, project.project_id)
        goal = project_goals.list("alice")[0]
        for field, value in (("完成标准", "可核对"), ("期限", "无期限"),
                             ("复查节奏", "每天")):
            self.send(f"设置目标 {goal.goal_id[:8]} {field}：{value}")
        self.send(f"确认目标 {goal.goal_id[:8]}")
        project_reviews = GoalReviewStore(self.db, project_goals)
        self.assertIsNone(project_reviews.create_schedule_request(
            "alice", goal.goal_id[:8], "daily", None, "09:00", "Asia/Shanghai"))
        self.assertIsNone(project_reviews.preview_authorization("alice", goal.goal_id[:8]))
        self.assertIsNone(project_reviews.confirm_authorization("alice", approval))
        self.assertEqual("pending", self.db.execute(
            "SELECT status FROM goal_review_approvals WHERE substr(approval_id,1,8)=?",
            (approval,)).fetchone()[0])
        self.assertEqual("blocked", project_goals.lifecycle("alice", goal.goal_id[:8]))
        self.assertIn("项目自动复查未启用", self.send(f"目标详情 {goal.goal_id[:8]}").text)
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM goal_schedule_requests WHERE goal_id=?", (goal.goal_id,)).fetchone()[0])

    def test_project_memory_correction_and_withdrawal_are_scoped(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：证据齐全")
        record = self.store.memories("alice", a.project_id)[0]
        self.send(f"修正项目记忆 {record['memory_id']}：复核完成")
        self.assertEqual("复核完成", self.store.memories("alice", a.project_id)[0]["value"])
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual((), self.store.memories("alice", b.project_id))
        self.assertEqual("waiting_input", self.send(
            f"修正项目记忆 {record['memory_id']}：错误内容").state)
        self.assertIn("没有找到", self.send(f"撤回项目记忆 {record['memory_id']}").text)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send(f"撤回项目记忆 {record['memory_id']}")
        self.assertEqual((), self.store.memories("alice", a.project_id))

    def test_natural_project_memory_change_is_scoped_and_versioned(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：证据齐全")
        original = self.store.memories("alice", a.project_id)[0]
        changed = self.send("把项目发布条件的决策改为先人工复核")
        self.assertEqual("completed", changed.state)
        self.assertEqual("先人工复核", self.store.memories("alice", a.project_id)[0]["value"])
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(
            "忘掉项目里关于发布条件的决策").state)
        self.assertEqual("先人工复核", self.store.memories("alice", a.project_id)[0]["value"])
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertEqual("completed", self.send(
            "忘掉项目里关于发布条件的决策").state)
        self.assertEqual((), self.store.memories("alice", a.project_id))
        self.assertEqual([], self.agent.calls)

    def test_previous_project_memory_correction_paraphrase_is_scoped(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：证据齐全")
        reply = self.send("之前记录的项目发布条件不对，应该改为先人工复核")
        self.assertEqual("completed", reply.state)
        self.assertEqual("先人工复核", self.store.memories("alice", a.project_id)[0]["value"])
        self.send(f"进入项目 {b.project_id[:8]}")
        refused = self.send("之前记录的项目发布条件不对，应该改为自动通过")
        self.assertEqual("waiting_input", refused.state)
        self.assertEqual("先人工复核", self.store.memories("alice", a.project_id)[0]["value"])
        self.send("进入个人模式")
        personal = MemoryStore(self.db).save("alice", "Knowledge", "发布条件", "证据齐全")
        wrong_scope = self.send("之前记录的项目发布条件不对，应该改为自动通过")
        self.assertEqual("waiting_input", wrong_scope.state)
        self.assertEqual("证据齐全", MemoryStore(self.db).get("alice", personal.memory_id).value)

    def test_natural_memory_writes_do_not_cross_personal_project_boundary(self):
        personal = MemoryStore(self.db).save("alice", "Preference", "response.preference", "简洁")
        project = self.store.create("alice", "A")
        self.store.select("alice", project.project_id)
        self.store.save_memory("alice", project.project_id, "Decision", "答复风格", "简洁")
        self.store.select("alice", None)
        personal_reply = self.send("忘掉项目里关于简洁的决策")
        self.assertEqual("waiting_input", personal_reply.state)
        self.assertEqual("active", MemoryStore(self.db).get("alice", personal.memory_id).status)
        self.store.select("alice", project.project_id)
        project_reply = self.send("忘掉我的偏好简洁")
        self.assertEqual("waiting_input", project_reply.state)
        self.assertEqual(1, len(self.store.memories("alice", project.project_id)))
        self.assertEqual("active", MemoryStore(self.db).get("alice", personal.memory_id).status)

    def test_memory_revision_migration_preserves_existing_decision(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            db = connect(path)
            files = connection._files()
            before_memory_revisions = next(
                index for index, item in enumerate(files)
                if item.name.startswith("0031_project_memory_revisions"))
            with patch.object(connection, "_files",
                              return_value=files[:before_memory_revisions]):
                init_db(db)
            store = ScopeStore(db)
            project = store.create("alice", "A")
            store.select("alice", project.project_id)
            old = store.save_memory("alice", project.project_id, "Decision", "发布", "旧结论")
            db.close()
            upgraded = connect(path)
            try:
                init_db(upgraded)
                self.assertEqual("旧结论", ScopeStore(upgraded).memories(
                    "alice", project.project_id)[0]["value"])
                ScopeStore(upgraded).save_memory("alice", project.project_id,
                                                 "Decision", "发布", "新结论")
                current, history = ScopeStore(upgraded).memory_versions(
                    "alice", project.project_id, old["memory_id"])
                self.assertEqual("新结论", current["value"])
                self.assertEqual("旧结论", history[0]["value"])
            finally:
                upgraded.close()

    def test_completed_task_dispute_migration_preserves_existing_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v11.sqlite3"
            db = connect(path)
            files = connection._files()
            before_disputes = next(i for i, item in enumerate(files)
                                   if item.name.startswith("0036_completed_task_evidence_disputes"))
            with patch.object(connection, "_files", return_value=files[:before_disputes]):
                init_db(db)
            goal = historical_goal(db, "alice", "historical")
            task = historical_task(db, goal.goal_id, "alice", "核对", "用户验收", "completed")
            evidence = SimpleNamespace(evidence_id=uuid4().hex)
            db.execute("INSERT INTO goal_evidence "
                       "(evidence_id,task_id,user_ref,evidence_type,summary,recorded_at) "
                       "VALUES (?,?,'alice','user_confirmation','旧核对结果',?)",
                       (evidence.evidence_id, task.task_id, datetime.now(timezone.utc).isoformat()))
            db.close()
            upgraded = connect(path)
            try:
                init_db(upgraded)
                self.assertEqual("旧核对结果", upgraded.execute(
                    "SELECT summary FROM goal_evidence WHERE evidence_id=?",
                    (evidence.evidence_id,)).fetchone()[0])
                self.assertEqual("completed", GoalTaskStore(upgraded).get(
                    "alice", task.task_id[:8]).status)
                self.assertEqual(0, upgraded.execute(
                    "SELECT count(*) FROM task_evidence_disputes").fetchone()[0])
            finally:
                upgraded.close()
            backup = Path(str(path) + ".pre-0036_completed_task_evidence_disputes.bak")
            self.assertTrue(backup.is_file())
            old = connect(backup)
            try:
                self.assertIsNone(old.execute(
                    "SELECT name FROM sqlite_master WHERE name='task_evidence_disputes'").fetchone())
                self.assertEqual("旧核对结果", old.execute(
                    "SELECT summary FROM goal_evidence").fetchone()[0])
            finally:
                old.close()

    def test_task_evidence_validity_migration_preserves_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v11.sqlite3"
            db = connect(path)
            files = connection._files()
            before_validity = next(i for i, item in enumerate(files)
                                   if item.name.startswith("0035_goal_task_evidence_validity"))
            with patch.object(connection, "_files", return_value=files[:before_validity]):
                init_db(db)
            goal = historical_goal(db, "alice", "historical")
            db.execute("UPDATE personal_goals SET status='confirmed' WHERE goal_id=?",
                       (goal.goal_id,))
            task = historical_task(db, goal.goal_id, "alice", "核对", "人工确认")
            stamp = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO goal_evidence "
                       "(evidence_id,task_id,user_ref,evidence_type,summary,recorded_at) "
                       "VALUES (?,?,?,'user_confirmation',?,?)",
                       ("d" * 32, task.task_id, "alice", "旧证据", stamp))
            db.close()
            upgraded = connect(path)
            try:
                init_db(upgraded)
                row = upgraded.execute("SELECT * FROM goal_evidence WHERE evidence_id=?",
                                       ("d" * 32,)).fetchone()
                self.assertEqual("旧证据", row["summary"])
                self.assertEqual(1, row["valid"])
                self.assertIsNone(row["invalidated_at"])
            finally:
                upgraded.close()
            backup = Path(str(path) + ".pre-0035_goal_task_evidence_validity.bak")
            self.assertTrue(backup.is_file())
            old = connect(backup)
            try:
                self.assertNotIn("valid", [row[1] for row in old.execute(
                    "PRAGMA table_info(goal_evidence)")])
                self.assertEqual("旧证据", old.execute(
                    "SELECT summary FROM goal_evidence").fetchone()[0])
            finally:
                old.close()

    def test_sensitivity_migration_preserves_projects_authorization_and_returns(self):
        from runtime.router.service import AgentRouter

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v11.sqlite3"
            db = connect(path)
            files = connection._files()
            before_sensitivity = next(index for index, item in enumerate(files)
                                      if item.name.startswith("0034_project_sensitivity"))
            with patch.object(connection, "_files", return_value=files[:before_sensitivity]):
                init_db(db)
            scopes = ScopeStore(db)
            project = scopes.create("alice", "既有项目")
            other = scopes.create("bob", "其他用户")
            scopes.select("alice", project.project_id)
            model_id = "upstream-model"
            db.execute("INSERT INTO project_model_access VALUES (?,?,?,'active',NULL,?,?)",
                       (project.project_id, "alice", model_id,
                        "2026-10-20T00:00:00+00:00", "2026-10-20T00:01:00+00:00"))
            goal = historical_goal(db, "alice", "交付", project.project_id)
            db.execute("UPDATE personal_goals SET success_criteria='人工核验' WHERE goal_id=?", (goal.goal_id,))
            ready_task = historical_task(db, goal.goal_id, "alice", "待执行", "核验")
            returned_task = historical_task(db, goal.goal_id, "alice", "待核验", "核验")
            # Construct old-schema handoffs as historical rows; current Router uses later migrations.
            ready_id, returned_id = "a" * 32, "b" * 32
            for handoff_id, task_row, status in ((ready_id, ready_task, "ready"),
                                                 (returned_id, returned_task, "needs_verification")):
                stamp = db.execute("SELECT updated_at FROM personal_goal_tasks WHERE task_id=?",
                                   (task_row.task_id,)).fetchone()[0]
                db.execute("INSERT INTO agent_handoffs "
                           "(handoff_id,user_ref,project_id,goal_id,goal_revision,task_id,"
                           "task_updated_at,task_status,executor,status,goal_title,goal_criteria,"
                           "goal_deadline,task_title,task_criteria,return_summary,created_at,updated_at) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (handoff_id, "alice", project.project_id, goal.goal_id, 1,
                            task_row.task_id, stamp, "planned", "codex", status,
                            "交付", "人工核验", "无期限", task_row.title, "核验",
                            "交付待核验" if status == "needs_verification" else None, stamp, stamp))
            db.close()

            upgraded = connect(path)
            try:
                init_db(upgraded)
                scopes = ScopeStore(upgraded)
                self.assertEqual("standard", scopes.current("alice").sensitivity)
                self.assertEqual("standard", scopes.projects("bob")[0].sensitivity)
                self.assertEqual(other.project_id, scopes.projects("bob")[0].project_id)
                self.assertTrue(scopes.model_access_active("alice", project.project_id, model_id))
                self.assertTrue(scopes.set_sensitivity("alice", project.project_id, "sensitive"))
                self.assertFalse(scopes.model_access_active("alice", project.project_id, model_id))
                router = AgentRouter(upgraded)
                self.assertEqual("cancelled", router.detail(
                    "alice", project.project_id, ready_id[:8])["status"])
                self.assertEqual("needs_verification", router.detail(
                    "alice", project.project_id, returned_id[:8])["status"])
                self.assertEqual("standard", scopes.projects("bob")[0].sensitivity)
            finally:
                upgraded.close()
            backup = Path(str(path) + ".pre-0034_project_sensitivity.bak")
            self.assertTrue(backup.is_file())
            old = connect(backup)
            try:
                self.assertNotIn("sensitivity", [row[1] for row in old.execute(
                    "PRAGMA table_info(projects)")])
                self.assertEqual(1, old.execute(
                    "SELECT COUNT(*) FROM project_model_access WHERE status='active'").fetchone()[0])
            finally:
                old.close()

    def test_decision_versions_and_explicit_deletion_are_project_scoped(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：原标准")
        memory = self.store.memories("alice", a.project_id)[0]
        mid = memory["memory_id"]
        self.send(f"修正项目记忆 {mid}：新标准")
        self.send(f"修正项目记忆 {mid}：最终标准")
        versions = self.send(f"查看项目决策版本 {mid}").text
        self.assertIn("最终标准", versions)
        self.assertIn("已替换版本 2｜新标准", versions)
        self.assertIn("已替换版本 1｜原标准", versions)
        self.assertEqual("最终标准", self.store.memories("alice", a.project_id)[0]["value"])
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"查看项目决策版本 {mid}").state)
        self.assertEqual("waiting_input", self.send(f"删除项目记忆 {mid}").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertIn("已删除", self.send(f"删除项目记忆 {mid}").text)
        self.assertEqual((), self.store.memories("alice", a.project_id))
        self.assertEqual((None, ()), self.store.memory_versions("alice", a.project_id, mid))
        self.assertEqual(0, self.db.execute(
            "SELECT COUNT(*) FROM project_memory_revisions WHERE memory_id=?", (mid,)).fetchone()[0])

    def test_project_goal_task_evidence_and_context_isolation(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：先核查证据")
        self.assertEqual("completed", self.send("创建目标：发布版本A").state)
        goal = GoalStore(self.db, a.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "验收材料齐全"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.assertEqual("completed", self.send(f"设置目标 {gid} {field}：{value}").state)
        self.assertEqual("completed", self.send(f"确认目标 {gid}").state)
        self.assertEqual("completed", self.send(f"创建里程碑 {gid}：验收；预期证据：核验记录").state)
        self.assertEqual("completed", self.send(f"确认目标 {gid}").state)
        milestone_id = self.db.execute("SELECT milestone_id FROM goal_milestones WHERE goal_id=?",
                                      (goal.goal_id,)).fetchone()[0][:8]
        self.assertEqual("completed", self.send(
            f"创建目标任务 {gid}：整理证据；完成标准：材料可追溯").state)
        task = GoalTaskStore(self.db, GoalStore(self.db, a.project_id)).list_for_goal("alice", gid)[0]
        tid = task.task_id[:8]
        compact = self.send(f"目标任务详情{tid}")
        self.assertEqual("completed", compact.state)
        self.assertIn("整理证据", compact.text)
        self.assertEqual("completed", self.send(f"开始目标任务 {tid}").state)
        self.assertEqual("completed", self.send(
            f"记录任务证据 {tid} 用户确认：材料已经归档").state)
        self.assertEqual("completed", self.send(f"完成目标任务 {tid}").state)
        snapshot = ProjectContextBuilder(self.store).build("alice", a.project_id, "")
        self.assertEqual(a.project_id, snapshot["scope"]["project_id"])
        self.assertEqual(gid, snapshot["goals"][0]["goal_id"][:8])
        self.assertEqual("completed", snapshot["goals"][0]["tasks"][0]["status"])
        self.assertEqual("user_confirmation", snapshot["goals"][0]["tasks"][0]["evidence"][0]["source"])
        self.assertIn("先核查证据", self.send("查看当前依据").text)
        self.assertEqual(gid, ProjectContextBuilder(self.store).build(
            "alice", a.project_id, "整理证据")["goals"][0]["goal_id"][:8])
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"目标详情 {gid}").state)
        self.assertEqual("waiting_input", self.send(f"目标任务详情 {tid}").state)
        self.assertEqual("waiting_input", self.send(f"目标任务详情{tid}").state)
        self.assertEqual("waiting_input", self.send(f"确认里程碑 {milestone_id}：错误证据").state)
        self.assertEqual("waiting_input", self.send(f"记录任务证据 {tid} 用户确认：错误证据").state)
        self.assertEqual("waiting_input", self.send(f"暂停目标 {gid}").state)
        self.assertNotIn("先核查证据", self.send("查看当前依据").text)
        self.assertNotIn("发布版本A", self.send("查看当前依据").text)
        with self.assertRaises(ValueError):
            ProjectContextBuilder(self.store).build("alice", a.project_id)
        self.send("进入个人模式")
        self.assertEqual((), GoalStore(self.db).list("alice"))
        self.assertEqual("completed", self.send("创建目标：个人计划").state)
        self.assertEqual("个人计划", GoalStore(self.db).list("alice")[0].title)
        self.assertEqual(1, len(GoalStore(self.db, a.project_id).list("alice")))
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertIn("发布版本A", self.send("列出目标").text)
        self.assertEqual("completed", self.send(f"确认里程碑 {milestone_id}：核验记录齐全").state)
        self.assertEqual("waiting_input", self.send(f"申请完成目标 {gid}").state)
        self.assertEqual("completed", self.send(f"确认完成目标 {gid}").state)
        self.send(f"归档项目 {a.project_id[:8]}")
        self.assertEqual("confirmed", self.db.execute(
            "SELECT status FROM personal_goals WHERE goal_id=?", (goal.goal_id,)).fetchone()[0])
        self.assertIsNone(GoalStore(self.db, a.project_id).get("alice", gid))

    def test_invalid_evidence_revokes_pending_completion_with_project_boundary(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("创建目标：校验资料")
        goal = GoalStore(self.db, a.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "全部材料可复查"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"创建里程碑 {gid}：资料；预期证据：核验记录")
        self.send(f"确认目标 {gid}")
        milestone_id = self.db.execute("SELECT milestone_id FROM goal_milestones WHERE goal_id=?",
                                       (goal.goal_id,)).fetchone()[0][:8]
        self.send(f"确认里程碑 {milestone_id}：记录齐全")
        evidence = self.db.execute("SELECT evidence_id FROM goal_progress_evidence WHERE goal_id=?",
                                   (goal.goal_id,)).fetchone()[0]
        eid = evidence[:8]
        self.assertEqual("waiting_input", self.send(f"申请完成目标 {gid}").state)
        self.assertEqual(1, self.db.execute("SELECT count(*) FROM goal_completions WHERE goal_id=?",
                                            (goal.goal_id,)).fetchone()[0])
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"标记目标证据失效 {eid}：来源已撤回").state)
        self.send("进入个人模式")
        self.assertEqual("waiting_input", self.send(f"标记目标证据失效 {eid}：来源已撤回").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertEqual("completed", self.send(f"标记目标证据失效 {eid}：来源已撤回").state)
        self.assertEqual(0, self.db.execute(
            "SELECT valid FROM goal_progress_evidence WHERE evidence_id=?", (evidence,)).fetchone()[0])
        self.assertEqual("来源已撤回", self.db.execute(
            "SELECT resolution_note FROM goal_progress_evidence WHERE evidence_id=?",
            (evidence,)).fetchone()[0])
        self.assertEqual("planned", self.db.execute(
            "SELECT status FROM goal_milestones WHERE substr(milestone_id,1,8)=?",
            (milestone_id,)).fetchone()[0])
        context = ProjectContextBuilder(self.store).build("alice", a.project_id, "资料")
        self.assertEqual("planned", context["goals"][0]["milestones"][0]["status"])
        self.assertFalse(context["goals"][0]["evidence"][0]["valid"])
        self.assertIn("已失效", self.send("查看当前依据：资料").text)
        self.assertEqual(0, self.db.execute("SELECT count(*) FROM goal_completions WHERE goal_id=?",
                                            (goal.goal_id,)).fetchone()[0])
        self.assertEqual("waiting_input", self.send(f"确认完成目标 {gid}").state)
        self.assertEqual("completed", self.send(f"确认里程碑 {milestone_id}：新的核验记录").state)
        self.assertEqual("waiting_input", self.send(f"申请完成目标 {gid}").state)
        self.assertEqual("completed", self.send(f"确认完成目标 {gid}").state)
        latest = self.db.execute("SELECT evidence_id FROM goal_progress_evidence "
                                 "WHERE goal_id=? AND valid=1", (goal.goal_id,)).fetchone()[0][:8]
        self.assertEqual("waiting_input", self.send(f"标记目标证据失效 {latest}：事后撤回").state)
        self.assertEqual("waiting_input", self.send(f"标记目标证据失效 {eid}：重复请求").state)

    def test_archive_cancels_ready_handoffs_and_model_access_but_keeps_return(self):
        from runtime.router.service import AgentRouter
        project = self.store.create("alice", "Release")
        other = self.store.create("bob", "Other")
        self.store.select("alice", project.project_id)
        self.store.select("bob", other.project_id)
        model_id = "project-model"
        code = self.store.preview_model_access("alice", project.project_id, model_id)
        self.assertTrue(self.store.confirm_model_access("alice", project.project_id,
                                                        model_id, code))
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "Release")
        for field, value in (("success_criteria", "验收"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        goals.confirm("alice", goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        ready_task = tasks.create("alice", goal.goal_id[:8], "Ready", "核验")
        returned_task = tasks.create("alice", goal.goal_id[:8], "Returned", "核验")
        router = AgentRouter(self.db)
        ready_id, ready_code, *_ = router.preview(
            "alice", project.project_id, ready_task.task_id[:8], "Codex")
        self.assertTrue(router.confirm("alice", project.project_id, ready_code))
        returned_id, return_code, *_ = router.preview(
            "alice", project.project_id, returned_task.task_id[:8], "Codex")
        self.assertTrue(router.confirm("alice", project.project_id, return_code))
        self.assertTrue(router.record_return("alice", project.project_id,
                                             returned_id[:8], "交付待核验"))
        self.assertTrue(self.store.archive("alice", project.project_id))
        self.assertFalse(self.store.model_access_active("alice", project.project_id, model_id))
        self.assertEqual("disabled", self.db.execute(
            "SELECT status FROM project_model_access WHERE project_id=?",
            (project.project_id,)).fetchone()[0])
        self.assertEqual("cancelled", self.db.execute(
            "SELECT status FROM agent_handoffs WHERE handoff_id=?",
            (ready_id,)).fetchone()[0])
        self.assertEqual("needs_verification", self.db.execute(
            "SELECT status FROM agent_handoffs WHERE handoff_id=?",
            (returned_id,)).fetchone()[0])
        self.assertIsNone(router.ready_package("alice", project.project_id, ready_id[:8]))
        ready_history = self.send(
            f"查看归档项目任务详情 {project.project_id[:8]} {ready_task.task_id[:8]}").text
        returned_history = self.send(
            f"查看归档项目任务详情 {project.project_id[:8]} {returned_task.task_id[:8]}").text
        self.assertIn(f"交接 {ready_id[:8]}｜codex｜cancelled", ready_history)
        self.assertIn(f"交接 {returned_id[:8]}｜codex｜needs_verification", returned_history)
        self.assertIn("交付待核验", returned_history)
        self.assertEqual("waiting_input", self.send(
            f"查看归档项目任务详情 {project.project_id[:8]} {ready_task.task_id[:8]}",
            user="bob", session=self.gateway.create_session("bob")).state)
        self.assertEqual("paused", self.db.execute(
            "SELECT status FROM personal_goals WHERE goal_id=?",
            (goal.goal_id,)).fetchone()[0])
        self.assertIsNone(self.store.current("alice"))
        self.assertEqual(other.project_id, self.store.current("bob").project_id)
        self.assertFalse(self.store.archive("alice", project.project_id))

    def test_goal_list_pages_stay_with_current_project(self):
        project = self.store.create("alice", "A")
        other = self.store.create("alice", "B")
        self.store.select("alice", project.project_id)
        goals = GoalStore(self.db, project.project_id)
        old = goals.create("alice", "最早的项目目标")
        self.db.execute("UPDATE personal_goals SET updated_at='2020-01-01T00:00:00+00:00' "
                        "WHERE goal_id=?", (old.goal_id,))
        for index in range(11):
            goals.create("alice", f"A目标{index:02d}")
        GoalStore(self.db, other.project_id).create("alice", "B秘密目标")
        listing = self.send("列出目标 页 2")
        self.assertEqual("completed", listing.state)
        self.assertIn(old.goal_id[:8], listing.text)
        self.assertNotIn("B秘密目标", listing.text)
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertEqual("waiting_input", self.send("列出目标 页 2").state)
        self.assertNotIn("最早的项目目标", self.send("列出目标").text)

    def test_older_than_hundredth_project_memory_is_scoped_and_retrievable(self):
        project = self.store.create("alice", "A")
        other = self.store.create("alice", "B")
        self.store.select("alice", project.project_id)
        old = self.store.save_memory("alice", project.project_id,
                                     "Knowledge", "老项目原则", "先核对交付证据")
        self.db.execute("UPDATE project_memories SET updated_at='2020-01-01T00:00:00+00:00' "
                        "WHERE memory_id=?", (old["memory_id"],))
        for index in range(104):
            self.store.save_memory("alice", project.project_id,
                                   "Knowledge", f"其他{index:03d}", f"内容{index:03d}")
        listing = self.send("列出项目记忆 页 11")
        self.assertEqual("completed", listing.state)
        self.assertIn("共 105 条", listing.text)
        self.assertIn(old["memory_id"], listing.text)
        self.assertEqual("waiting_input", self.send("列出项目记忆 页 12").state)
        selected = ProjectContextBuilder(self.store).build(
            "alice", project.project_id, "老项目原则")
        self.assertEqual([old["memory_id"]], [m["memory_id"] for m in selected["memories"]])
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(
            f"修正项目记忆 {old['memory_id']}：越域修改").state)
        self.send(f"进入项目 {project.project_id[:8]}")
        self.assertEqual("completed", self.send(
            f"修正项目记忆 {old['memory_id']}：先核验用户证据").state)
        selected = ProjectContextBuilder(self.store).build(
            "alice", project.project_id, "老项目原则")
        self.assertEqual("先核验用户证据", selected["memories"][0]["value"])
        self.assertEqual("completed", self.send(
            f"撤回项目记忆 {old['memory_id']}").state)
        self.assertEqual([], ProjectContextBuilder(self.store).build(
            "alice", project.project_id, "老项目原则")["memories"])

    def test_archived_decision_versions_keep_provenance_and_scope(self):
        project = self.store.create("alice", "Archive")
        self.store.select("alice", project.project_id)
        first = self.store.save_memory("alice", project.project_id,
                                       "Decision", "验收条件", "版本00")
        for index in range(1, 23):
            self.store.save_memory("alice", project.project_id,
                                   "Decision", "验收条件", f"版本{index:02d}")
        self.store.archive("alice", project.project_id)
        command = f"查看归档项目决策版本 {project.project_id[:8]} {first['memory_id']}"
        first_page = self.send(command).text
        second_page = self.send(command + " 页 2").text
        self.assertIn("版本22", first_page)
        self.assertIn("旧版本共 22 个", second_page)
        self.assertIn("版本00", second_page)
        self.assertIn("来源：user_explicit", second_page)
        self.assertEqual("waiting_input", self.send(command + " 页 3").state)
        self.assertEqual("waiting_input", self.send(command, user="bob",
            session=self.gateway.create_session("bob")).state)

    def test_archived_history_pages_reach_older_goals_tasks_evidence_and_memories(self):
        from runtime.goals.progress import GoalProgressStore
        project = self.store.create("alice", "History")
        self.store.select("alice", project.project_id)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "G00")
        for index in range(1, 21):
            goals.create("alice", f"G{index:02d}")
        for field, value in (("success_criteria", "验收"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动复查")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        progress = GoalProgressStore(self.db, goals)
        milestones = [progress.add("alice", goal.goal_id[:8], f"M{index:02d}", "用户确认")
                      for index in range(11)]
        goals.confirm("alice", goal.goal_id[:8])
        for index, milestone in enumerate(milestones):
            progress.confirm_evidence("alice", milestone.milestone_id[:8], f"历史来源{index:02d}")
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create("alice", goal.goal_id[:8], "复查", "人工验收")
        tasks.start("alice", task.task_id[:8])
        for index in range(11):
            tasks.add_user_evidence("alice", task.task_id[:8], f"Task 历史依据{index:02d}")
            self.store.save_memory("alice", project.project_id, "Knowledge",
                                   f"Archive{index:02d}", f"Value{index:02d}")
        for index in range(20):
            tasks.create("alice", goal.goal_id[:8], f"T{index:02d}", "人工验收")
        self.store.archive("alice", project.project_id)
        pid, gid, tid = project.project_id[:8], goal.goal_id[:8], task.task_id[:8]
        first = self.send(f"查看归档项目目标 {pid}").text
        second = self.send(f"查看归档项目目标 {pid} 页 2").text
        self.assertIn("共 21 项", first)
        self.assertIn("第 2 页", second)
        self.assertEqual(21, len(set(re.findall(r"G\d{2}", first + second))))
        self.assertEqual("waiting_input", self.send(f"查看归档项目目标 {pid} 页 3").state)
        self.assertIn("共 11 条", self.send(f"查看归档项目记忆 {pid} 页 2").text)
        self.assertEqual("waiting_input", self.send(f"查看归档项目记忆 {pid} 页 3").state)
        goal_first = self.send(f"查看归档项目目标详情 {pid} {gid}").text
        goal_second = self.send(f"查看归档项目目标详情 {pid} {gid} 页 2").text
        self.assertIn("Task 共 21 个", goal_second)
        self.assertEqual(20, len(set(re.findall(r"\bT\d{2}\b", goal_first + goal_second))))
        self.assertIn("共 11 条", goal_second)
        self.assertIn("历史来源", goal_second)
        self.assertIn("Task 历史依据", self.send(
            f"查看归档项目任务详情 {pid} {tid} 页 2").text)
        self.assertEqual("waiting_input", self.send(
            f"查看归档项目任务详情 {pid} {tid} 页 3").state)
        self.assertIn("共 21 项", self.send("查看归档项目目标 History").text)

    def test_archive_pauses_active_project_goal_and_keeps_read_only_history(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：持续跟进")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "确认结果"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {gid} {field}：{value}")
        from runtime.goals.progress import GoalProgressStore
        progress = GoalProgressStore(self.db, GoalStore(self.db, project.project_id))
        milestone = progress.add("alice", gid, "验收", "用户确认")
        self.send(f"确认目标 {gid}")
        self.assertEqual("confirmed", GoalStore(self.db, project.project_id).get("alice", gid).status)
        self.send(f"创建目标任务 {gid}：复核材料；完成标准：用户确认")
        task = GoalTaskStore(self.db, GoalStore(self.db, project.project_id)).list_for_goal("alice", gid)[0]
        self.send(f"开始目标任务 {task.task_id[:8]}")
        evidence = self.send(f"记录任务证据 {task.task_id[:8]} 用户确认：材料已经核对")
        self.assertEqual("completed", evidence.state)
        progress.confirm_evidence("alice", milestone.milestone_id[:8], "里程碑已人工核对")
        self.send(f"归档项目 {project.project_id[:8]}")
        self.assertEqual("paused", self.db.execute(
            "SELECT status FROM personal_goals WHERE goal_id=?", (goal.goal_id,)).fetchone()[0])
        self.assertIn("持续跟进", self.send(f"查看归档项目目标 {project.project_id[:8]}").text)
        goal_detail = self.send(f"查看归档项目目标详情 {project.project_id[:8]} {gid}")
        self.assertIn("里程碑已人工核对", goal_detail.text)
        self.assertIn(task.task_id[:8], goal_detail.text)
        task_detail = self.send(
            f"查看归档项目任务详情 {project.project_id[:8]} {task.task_id[:8]}")
        self.assertIn("材料已经核对", task_detail.text)
        self.assertIn("user_confirmation", task_detail.text)
        self.assertEqual("waiting_input", self.send(
            f"查看归档项目任务详情 {project.project_id[:8]} {task.task_id[:8]}",
            user="bob", session=self.gateway.create_session("bob")).state)
        self.assertEqual("waiting_input", self.send(
            f"查看归档项目目标详情 {project.project_id[:8]} ffffffff").state)
        self.assertEqual("waiting_input", self.send(
            f"查看归档项目目标 {project.project_id[:8]}",
                         user="bob", session=self.gateway.create_session("bob")).state)
        self.assertEqual("waiting_input", self.send(f"进入项目 {project.project_id[:8]}").state)
        self.assertEqual((), GoalStore(self.db).list("alice"))

    def test_context_selects_relevant_project_items_with_bound(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        self.send("记住项目知识 人员：三个人")
        self.send("创建目标：发布版本")
        self.send("创建目标：整理档案")
        builder = ProjectContextBuilder(ScopeStore(self.db), max_chars=1000)
        selected = builder.build("alice", project.project_id, "发布")
        self.assertEqual(["发布版本"], [g["title"] for g in selected["goals"]])
        self.assertEqual(["发布条件"], [m["key"] for m in selected["memories"]])
        phrased = builder.build("alice", project.project_id,
                               "关于发布，为什么得核对材料？")
        self.assertEqual(["发布版本"], [g["title"] for g in phrased["goals"]])
        self.assertEqual(["发布条件"], [m["key"] for m in phrased["memories"]])
        next_step = builder.build("alice", project.project_id, "关于发布，下一步由谁来做？")
        self.assertEqual(["发布版本"], [g["title"] for g in next_step["goals"]])
        self.assertEqual(["发布条件"], [m["key"] for m in next_step["memories"]])
        unrelated = builder.build("alice", project.project_id, "关于档案，下一步由谁来做？")
        self.assertEqual(["整理档案"], [g["title"] for g in unrelated["goals"]])
        self.assertEqual([], unrelated["memories"])
        self.assertLessEqual(len(json.dumps(selected, ensure_ascii=False)), 1000)
        self.assertEqual("user_explicit", selected["memories"][0]["source"])
        self.send("进入个人模式")
        with self.assertRaises(ValueError):
            builder.build("alice", project.project_id, "发布")

    def test_pending_evidence_acknowledgement_stays_in_current_scope(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：项目进展")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "人工检查"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        goal = GoalStore(self.db, project.project_id).get("alice", gid)
        self.db.execute("""INSERT INTO goal_progress_evidence
            (evidence_id,goal_id,user_ref,goal_revision,evidence_type,summary,valid,recorded_at)
            VALUES (?,?,?,?, 'pending_verification','待核验',0,'2026-10-16T00:00:00+00:00')""",
            ("a" * 32, goal.goal_id, "alice", goal.revision))
        from runtime.goals.progress import GoalProgressStore
        self.assertFalse(GoalProgressStore(self.db).acknowledge_pending(
            "alice", "a" * 8, "误处理"))
        self.assertEqual("waiting_input", self.send("复核目标证据 " + "a" * 8).state)
        self.assertTrue(GoalProgressStore(self.db, GoalStore(self.db, project.project_id))
                        .acknowledge_pending("alice", "a" * 8, "已人工检查"))

    def test_completed_dispute_is_project_scoped_and_visible_in_context(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("创建目标：发布验收")
        goal = GoalStore(self.db, a.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "用户验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建里程碑 {gid}：验收；预期证据：用户核验")
        self.send(f"确认目标 {gid}")
        from runtime.goals.progress import GoalProgressStore
        progress = GoalProgressStore(self.db, GoalStore(self.db, a.project_id))
        milestone = progress.list_for_goal("alice", gid)[0]
        self.send(f"确认里程碑 {milestone.milestone_id[:8]}：已核验")
        self.send(f"申请完成目标 {gid}")
        self.send(f"确认完成目标 {gid}")
        evidence = progress.evidence_for_goal("alice", gid)[0]
        eid = evidence["evidence_id"][:8]
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"提出目标证据争议 {eid}：疑问").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        result = self.send(f"提出目标证据争议 {eid}：原核验有疑问")
        self.assertEqual("completed", result.state)
        self.assertIn("证据争议待处理", self.send(f"目标详情 {gid}").text)
        snapshot = ProjectContextBuilder(self.store).build("alice", a.project_id, "发布")
        self.assertTrue(snapshot["goals"][0]["evidence_disputed"])
        self.assertIn("证据争议待处理", self.send("查看当前依据：发布").text)
        dispute = progress.disputes_for_goal("alice", gid)[0]
        self.assertEqual("completed", self.send(
            f"确认目标争议已处理 {dispute['dispute_id'][:8]}：我已核验").state)
        self.assertFalse(ProjectContextBuilder(self.store).build(
            "alice", a.project_id, "发布")["goals"][0]["evidence_disputed"])

    def test_retracted_prerequisite_blocks_next_task_and_project_handoff(self):
        from runtime.router import AgentRouter
        project = self.store.create("alice", "A")
        other = self.store.create("alice", "B")
        self.send(f"进入项目 {project.project_id[:8]}")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "Release")
        for field, value in (("success_criteria", "核对交付"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动复查")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        goals.confirm("alice", goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        first = tasks.create("alice", goal.goal_id[:8], "准备", "核验")
        next_task = tasks.create("alice", goal.goal_id[:8], "交付", "核验")
        self.assertTrue(tasks.add_dependency("alice", next_task.task_id[:8], first.task_id[:8]))
        tasks.start("alice", first.task_id[:8])
        evidence = tasks.add_user_evidence("alice", first.task_id[:8], "已核对")
        tasks.complete("alice", first.task_id[:8])
        self.assertTrue(tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "发现错误"))
        self.assertIsNone(tasks.start("alice", next_task.task_id[:8]))
        self.assertIsNone(AgentRouter(self.db).preview(
            "alice", project.project_id, next_task.task_id[:8], "Codex"))
        self.assertIn("前置任务未完成", self.send(
            f"任务执行建议 {next_task.task_id[:8]}").text)
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(
            f"标记任务证据失效 {evidence.evidence_id[:8]}：跨项目").state)
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send(f"记录任务证据 {first.task_id[:8]} 用户确认：重新核对")
        self.assertIsNotNone(tasks.start("alice", next_task.task_id[:8]))

    def test_route_advice_names_unfinished_dependency_and_goal_pause(self):
        project = self.store.create("alice", "Delivery")
        other = self.store.create("alice", "Other")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：交付")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.list("alice")[0]
        for field, value in (("完成标准", "用户验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {goal.goal_id[:8]} {field}：{value}")
        self.send(f"确认目标 {goal.goal_id[:8]}")
        tasks = GoalTaskStore(self.db, goals)
        prerequisite = tasks.create("alice", goal.goal_id[:8], "先核对", "证据齐全")
        target = tasks.create("alice", goal.goal_id[:8], "再发布", "结果核验")
        self.assertTrue(tasks.add_dependency("alice", target.task_id[:8], prerequisite.task_id[:8]))
        advice = self.send(f"任务执行建议 {target.task_id[:8]}")
        self.assertIn("前置任务未完成：先核对", advice.text)
        self.assertIn("先处理这些 Task", advice.text)
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertNotIn("先核对", self.send(f"任务执行建议 {target.task_id[:8]}").text)
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send(f"开始目标任务 {prerequisite.task_id[:8]}")
        self.send(f"记录任务证据 {prerequisite.task_id[:8]} 用户确认：材料已核对")
        self.send(f"完成目标任务 {prerequisite.task_id[:8]}")
        advice = self.send(f"任务执行建议 {target.task_id[:8]}").text
        self.assertIn("当前默认由用户推进", advice)
        self.assertIn("Codex 可在本机单次执行", advice)
        self.assertIn("Claude Code 由用户手动转交", advice)
        self.send(f"暂停目标 {goal.goal_id[:8]}")
        self.assertIn("所属 Goal 未处于已确认状态", self.send(
            f"任务执行建议 {target.task_id[:8]}").text)

    def test_new_handoff_keeps_cancelled_unknown_execution_visible(self):
        project = self.store.create("alice", "Delivery")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：发布")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "用户核对"), ("期限", "无期限"),
                             ("复查节奏", "手动")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：修复问题；完成标准：核对测试")
        task = GoalTaskStore(self.db, GoalStore(self.db, project.project_id)).list_for_goal(
            "alice", gid)[0]
        tid = task.task_id[:8]
        old = self.send(f"预览任务委派 {tid} Codex")
        code = old.text.rsplit("确认任务委派 ", 1)[1][:8]
        self.send(f"确认任务委派 {code}")
        handoff = self.db.execute("SELECT handoff_id FROM agent_handoffs").fetchone()[0]
        self.db.execute(
            "INSERT INTO codex_executions VALUES (?,?,?,?,?,?,'unknown',NULL,?,NULL,?,?)",
            ("unknown-test-execution", handoff, "alice", project.project_id,
             "isolated-repo", "unknown-test-request", "receipt.txt",
             datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
        self.send(f"取消任务委派 {handoff[:8]}")
        self.assertIn("执行结果未知", self.send(f"任务执行建议 {tid}").text)
        self.assertIn("执行结果未知", self.send(f"目标任务详情 {tid}").text)
        newer = self.send(f"预览任务委派 {tid} Codex")
        self.assertIn("执行结果未知", newer.text)
        self.assertIn(handoff[:8], newer.text)
        self.assertIn("执行结果未知", self.send(f"任务执行建议 {tid}").text)
        new_code = newer.text.rsplit("确认任务委派 ", 1)[1][:8]
        package = self.send(f"确认任务委派 {new_code}")
        self.assertIn("执行结果未知", package.text)
        self.assertIn(handoff[:8], package.text)
        self.assertIn("执行结果未知", self.send(f"任务执行建议 {tid}").text)
        self.assertEqual("unknown", self.db.execute(
            "SELECT status FROM codex_executions WHERE handoff_id=?", (handoff,)).fetchone()[0])
        self.assertEqual(1, self.db.execute("SELECT COUNT(*) FROM codex_executions").fetchone()[0])

    def test_manual_agent_handoff_is_scoped_single_use_and_unverified(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.assertEqual("waiting_input", self.send("预览任务委派 abcdef12 Codex").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 内部细节：不要外发")
        self.send("创建目标：发布项目")
        goal = GoalStore(self.db, a.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "用户验收"), ("期限", "无期限"),
                             ("复查节奏", "手动复查")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：修复登录问题；完成标准：用户核对测试")
        task = GoalTaskStore(self.db, GoalStore(self.db, a.project_id)).list_for_goal("alice", gid)[0]
        tid = task.task_id[:8]
        self.assertIn("当前默认由用户推进", self.send(f"任务执行建议 {tid}").text)
        self.assertIn("执行主体：用户", self.send(f"目标任务详情 {tid}").text)
        preview = self.send(f"预览任务委派 {tid} Codex")
        self.assertEqual("waiting_input", preview.state)
        self.assertIn("Goal 完成标准：用户验收｜期限：无期限", preview.text)
        self.assertIn("停止条件", preview.text)
        self.assertIn("Task 完成标准：用户核对测试", preview.text)
        self.assertNotIn("内部细节", preview.text)
        self.assertIn("不会自动发送给外部工具", preview.text)
        code = preview.text.rsplit("确认任务委派 ", 1)[1][:8]
        self.assertIn("交接待用户确认", self.send(f"任务执行建议 {tid}").text)
        self.assertIn("执行主体：用户（Codex 交接预览待确认", self.send(f"目标任务详情 {tid}").text)
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"确认任务委派 {code}").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        package = self.send(f"确认任务委派 {code}")
        self.assertEqual("completed", package.state)
        self.assertIn("Stephen 尚未启动外部 Agent", package.text)
        detail = self.send(f"目标任务详情 {tid}").text
        self.assertIn("执行主体：Codex", detail)
        self.assertIn("委派详情 ", detail)
        self.assertIn("期限：无期限", package.text)
        self.assertIn("停止条件", package.text)
        self.assertNotIn("内部细节", package.text)
        self.assertEqual("waiting_input", self.send(f"确认任务委派 {code}").state)
        handoff = self.db.execute("SELECT * FROM agent_handoffs WHERE task_id=?",
                                  (task.task_id,)).fetchone()
        self.assertEqual("ready", handoff["status"])
        self.assertIn("已有待执行交接", self.send(f"任务执行建议 {tid}").text)
        self.gateway = ScopeGateway(GoalGateway(self.agent, GoalStore(self.db)), ScopeStore(self.db))
        self.assertIn("ready", self.send(f"委派详情 {handoff['handoff_id'][:8]}").text)
        natural = ScopeGateway(GoalGateway(self.agent, GoalStore(self.db)),
                               self.store, natural_only=True)
        for query in (f"交接 {handoff['handoff_id'][:8]} 现在怎么样？",
                      f"Codex 委派 {handoff['handoff_id'][:8]} 的状态如何？",
                      f"这次交接 {handoff['handoff_id'][:8]} 有什么进展？",
                      f"这份交付 {handoff['handoff_id'][:8]} 的结果如何？"):
            response = natural.interactive(self.session, "alice", query)
            self.assertEqual("completed", response.state)
            self.assertIn(f"交接 {handoff['handoff_id'][:8]}", response.text)
            self.assertIn("ready", response.text)
        joined = natural.interactive(
            self.session, "alice", "委派详情" + handoff["handoff_id"][:8])
        self.assertEqual("completed", joined.state)
        self.assertIn(handoff["handoff_id"][:8], joined.text)
        receipt = natural.interactive(
            self.session, "alice", "核验委派回执" + handoff["handoff_id"][:8])
        self.assertEqual("waiting_input", receipt.state)
        self.assertIn("没有可核验", receipt.text)
        implicit = natural.interactive(self.session, "alice", "这次 Codex 交接现在怎么样？")
        self.assertEqual("completed", implicit.state)
        self.assertIn(f"交接 {handoff['handoff_id'][:8]}", implicit.text)
        delivery = natural.interactive(self.session, "alice", "这次 Codex 交付现在怎么样？")
        self.assertEqual("completed", delivery.state)
        self.assertIn(f"交接 {handoff['handoff_id'][:8]}", delivery.text)
        project_progress = natural.interactive(self.session, "alice", "当前项目交付进展怎么样？")
        self.assertNotIn(f"交接 {handoff['handoff_id'][:8]}｜codex", project_progress.text)
        self.store.select("alice", b.project_id)
        self.assertNotIn(f"交接 {handoff['handoff_id'][:8]}",
                         natural.interactive(self.session, "alice",
                                             f"交接 {handoff['handoff_id'][:8]} 现在怎么样？").text)
        self.assertNotIn(handoff["handoff_id"][:8], natural.interactive(
            self.session, "alice", "委派详情" + handoff["handoff_id"][:8]).text)
        self.store.select("alice", a.project_id)
        self.assertEqual("waiting_input", self.send(f"登记委派回传 {handoff['handoff_id'][:8]}：伪造",
                                                  user="bob", session=self.gateway.create_session("bob")).state)
        self.assertEqual("completed", self.send(
            f"登记委派回传 {handoff['handoff_id'][:8]}：外部工具声称已修复").state)
        self.assertEqual("needs_verification", self.db.execute(
            "SELECT status FROM agent_handoffs WHERE handoff_id=?",
            (handoff["handoff_id"],)).fetchone()[0])
        self.assertIn("回传待核验", self.send(f"任务执行建议 {tid}").text)
        snapshot = ProjectContextBuilder(self.store).build("alice", a.project_id, "修复登录")
        self.assertEqual("needs_verification", snapshot["goals"][0]["tasks"][0]["handoff"]["status"])
        self.assertEqual("needs_verification", snapshot["goals"][0]["tasks"][0]["status"])
        self.assertIn("状态：待核验", self.send(f"目标任务详情 {tid}").text)
        self.assertIn(f"{tid}｜修复登录问题｜待核验", self.send(f"目标详情 {gid}").text)
        self.assertIn("人工转交", self.send("查看当前依据：修复登录").text)
        self.assertEqual("planned", GoalTaskStore(
            self.db, GoalStore(self.db, a.project_id)).get("alice", tid).status)
        self.assertEqual((), GoalTaskStore(self.db, GoalStore(self.db, a.project_id))
                         .evidence("alice", tid))
        self.assertEqual("waiting_input", self.send(f"预览任务委派 {tid} ClaudeCode").state)
        self.assertIn("needs_verification", self.send(
            f"委派详情 {handoff['handoff_id'][:8]}").text)
        self.assertEqual("completed", self.send(
            f"取消任务委派 {handoff['handoff_id'][:8]}").state)
        detail = self.send(f"目标任务详情 {tid}").text
        self.assertIn("状态：待办", detail)
        self.assertIn("委派详情 " + handoff["handoff_id"][:8], detail)
        self.assertEqual("waiting_input", self.send(f"登记委派回传 {handoff['handoff_id'][:8]}：重放").state)

    def test_handoff_review_links_post_return_evidence_before_task_completion(self):
        project = self.store.create("alice", "Review")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：发布")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "验收通过"), ("期限", "无期限"),
                             ("复查节奏", "手动")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：修复问题；完成标准：核对测试")
        tasks = GoalTaskStore(self.db, GoalStore(self.db, project.project_id))
        tid = tasks.list_for_goal("alice", gid)[0].task_id[:8]
        self.send(f"开始目标任务 {tid}")
        self.send(f"记录任务证据 {tid} 用户确认：委派前的旧记录")
        prior = tasks.evidence("alice", tid)[0].evidence_id[:8]
        code = self.send(f"预览任务委派 {tid} Codex").text.rsplit("确认任务委派 ", 1)[1][:8]
        self.send(f"确认任务委派 {code}")
        handoff = self.db.execute("SELECT handoff_id FROM agent_handoffs").fetchone()[0][:8]
        self.assertEqual("waiting_input", self.send(f"完成目标任务 {tid}").state)
        self.send(f"登记委派回传 {handoff}：外部工具报告修复")
        self.assertEqual("waiting_input", self.send(
            f"核验委派回传 {handoff} 证据 {prior}：尝试使用旧证据").state)
        self.assertEqual("waiting_input", self.send(
            f"核验委派回传 {handoff} 证据 deadbeef：通过").state)
        self.send(f"记录任务证据 {tid} 用户确认：我已核对交付物和测试")
        evidence = next(item.evidence_id[:8] for item in tasks.evidence("alice", tid)
                        if item.summary == "我已核对交付物和测试")
        self.assertEqual("waiting_input", self.send(f"完成目标任务 {tid}").state)
        self.assertEqual("waiting_input", self.send(
            f"核验委派回传 {handoff} 证据 {evidence}：通过",
            user="bob", session=self.gateway.create_session("bob")).state)
        self.assertEqual("completed", self.send(
            f"标记任务证据失效 {evidence}：核对材料已撤回").state)
        self.assertEqual("waiting_input", self.send(
            f"核验委派回传 {handoff} 证据 {evidence}：材料已撤回仍尝试通过").state)
        self.assertEqual("needs_verification", self.db.execute(
            "SELECT status FROM agent_handoffs WHERE substr(handoff_id,1,8)=?",
            (handoff,)).fetchone()[0])
        self.send(f"记录任务证据 {tid} 用户确认：重新核对交付物和测试")
        evidence = next(item.evidence_id[:8] for item in tasks.evidence("alice", tid)
                        if item.summary == "重新核对交付物和测试")
        reviewed = self.send(f"核验委派回传 {handoff} 证据 {evidence}：已对照标准核对测试")
        self.assertEqual("completed", reviewed.state, reviewed.text)
        self.assertEqual("waiting_input", self.send(
            f"核验委派回传 {handoff} 证据 {evidence}：重复").state)
        row = self.db.execute("SELECT * FROM agent_handoffs WHERE substr(handoff_id,1,8)=?",
                              (handoff,)).fetchone()
        self.assertEqual(("user_verified", evidence),
                         (row["status"], row["verification_evidence_id"][:8]))
        self.assertIn("user_verified", self.send(f"委派详情 {handoff}").text)
        self.assertEqual("completed", self.send(f"完成目标任务 {tid}").state)
        self.assertEqual("completed", self.send(
            f"标记任务证据失效 {evidence}：验收依据被撤回").state)
        self.assertEqual("needs_verification", tasks.progress_status("alice", tid))
        self.assertEqual("needs_verification", self.db.execute(
            "SELECT status FROM agent_handoffs WHERE substr(handoff_id,1,8)=?",
            (handoff,)).fetchone()[0])
        self.send(f"记录任务证据 {tid} 用户确认：重新验收交付物")
        replacement = next(item.evidence_id[:8] for item in tasks.evidence("alice", tid)
                           if item.summary == "重新验收交付物")
        self.assertEqual("completed", self.send(
            f"核验委派回传 {handoff} 证据 {replacement}：重新核验通过").state)
        self.assertEqual("completed", tasks.progress_status("alice", tid))

    def test_rejected_handoff_can_be_rerouted_without_completing_task(self):
        project = self.store.create("alice", "Rejected")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：发布")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "验收通过"), ("期限", "无期限"),
                             ("复查节奏", "手动")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：修复问题；完成标准：核对测试")
        tid = GoalTaskStore(self.db, GoalStore(self.db, project.project_id)).list_for_goal(
            "alice", gid)[0].task_id[:8]
        code = self.send(f"预览任务委派 {tid} Codex").text.rsplit("确认任务委派 ", 1)[1][:8]
        self.send(f"确认任务委派 {code}")
        handoff = self.db.execute("SELECT handoff_id FROM agent_handoffs").fetchone()[0][:8]
        self.send(f"登记委派回传 {handoff}：声称完成")
        self.assertEqual("completed", self.send(f"驳回委派回传 {handoff}：测试未通过").state)
        self.send(f"开始目标任务 {tid}")
        self.assertEqual("rejected", self.db.execute(
            "SELECT status FROM agent_handoffs").fetchone()[0])
        self.assertEqual("waiting_input", self.send(f"取消任务委派 {handoff}").state)
        self.assertEqual("waiting_input", self.send(f"完成目标任务 {tid}").state)
        next_preview = self.send(f"预览任务委派 {tid} ClaudeCode")
        self.assertEqual("waiting_input", next_preview.state)
        self.assertIn("确认任务委派", next_preview.text)
        self.assertEqual(2, self.db.execute("SELECT count(*) FROM agent_handoffs").fetchone()[0])

    def test_handoff_migration_preserves_return_and_requires_new_evidence(self):
        from unittest.mock import patch
        from runtime.database import connection
        from runtime.router import AgentRouter

        historical = connect(":memory:")
        try:
            files = connection._files()
            with patch("runtime.database.connection._files", return_value=files[:next(i for i, path in enumerate(files) if path.name.startswith("0028_"))]):
                init_db(historical)
            scopes = ScopeStore(historical)
            project = scopes.create("alice", "Historic")
            scopes.select("alice", project.project_id)
            goals = GoalStore(historical, project.project_id)
            goal = historical_goal(historical, "alice", "Release", project.project_id)
            historical.execute(
                "UPDATE personal_goals SET status='confirmed',success_criteria='review',"
                "deadline_note='none',review_rhythm='manual' WHERE goal_id=?", (goal.goal_id,))
            tasks = GoalTaskStore(historical, goals)
            task = historical_task(historical, goal.goal_id, "alice", "Check", "approved")
            historical.execute("UPDATE personal_goal_tasks SET status='in_progress' "
                               "WHERE task_id=?", (task.task_id,))
            # Seed the old schema directly before migrating to current evidence semantics.
            historical.execute("INSERT INTO goal_evidence "
                               "(evidence_id,task_id,user_ref,evidence_type,summary,recorded_at) "
                               "VALUES (?,?,?,'user_confirmation',?,?)",
                               ("c" * 32, task.task_id, "alice", "prior user note",
                                datetime.now(timezone.utc).isoformat()))
            old_id = "c" * 8
            task_stamp = historical.execute(
                "SELECT updated_at FROM personal_goal_tasks WHERE task_id=?",
                (task.task_id,)).fetchone()[0]
            handoff = "a" * 32
            historical.execute(
                """INSERT INTO agent_handoffs
                (handoff_id,user_ref,project_id,goal_id,goal_revision,task_id,task_updated_at,
                 task_status,executor,status,goal_title,goal_criteria,goal_deadline,
                 task_title,task_criteria,return_summary,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,'needs_verification',?,?,?,?,?,?,?,?)""",
                (handoff, "alice", project.project_id, goal.goal_id, 1, task.task_id,
                 task_stamp, "in_progress", "codex", "Release", "review", "none",
                 "Check", "approved", "returned", task_stamp, task_stamp))
            init_db(historical)
            router = AgentRouter(historical)
            row = historical.execute("SELECT * FROM agent_handoffs WHERE handoff_id=?",
                                     (handoff,)).fetchone()
            self.assertEqual("needs_verification", row["status"])
            self.assertGreater(row["return_evidence_rowid"], 0)
            self.assertFalse(router.review_return("alice", project.project_id,
                                                  handoff[:8], True, "reviewed", old_id))
            new = tasks.add_user_evidence("alice", task.task_id[:8], "reviewed delivery")
            self.assertTrue(router.review_return("alice", project.project_id,
                                                 handoff[:8], True, "reviewed", new.evidence_id[:8]))
        finally:
            historical.close()

    def test_personal_planning_choice_is_separate_and_revocable(self):
        from runtime.harness import LLMClient
        from runtime.harness.provider_access import route_key
        from runtime.harness.response_access import PersonalPlanningAccess, PersonalResponseAccess

        primary = LLMClient(FakeModelRoute(
            "http://127.0.0.1:8317/v1/chat/completions", "first", "key"),
            model_id="first", provider_id="local-proxy")
        alternate = LLMClient(FakeModelRoute(
            "https://other.example/v1/chat/completions", "second", "secret"),
            model_id="second", provider_id="other-provider")
        self.gateway = ScopeGateway(GoalGateway(self.agent, GoalStore(self.db)),
                                    self.store, planner_model=primary,
                                    planner_fallback=alternate)
        key = route_key(alternate)
        access = PersonalPlanningAccess(self.db)
        self.assertEqual("primary", access.default("alice", key))
        self.assertEqual("waiting_input", self.send("用独立模型规划：制定合成计划").state)
        self.assertEqual("waiting_input", self.send("默认规划模型 独立").state)
        code = self.send("预览独立规划授权").text.rsplit("确认独立规划授权 ", 1)[1][:8]
        self.assertFalse(PersonalResponseAccess(self.db).active("alice", key))
        self.assertEqual("waiting_input", self.send(
            f"确认独立规划授权 {code}", user="bob",
            session=self.gateway.create_session("bob")).state)
        self.db.execute("UPDATE personal_planning_model_access SET requested_at=? WHERE user_ref=?",
                        ("2020-01-01T00:00:00+00:00", "alice"))
        self.assertEqual("waiting_input", self.send(f"确认独立规划授权 {code}").state)
        code = self.send("预览独立规划授权").text.rsplit("确认独立规划授权 ", 1)[1][:8]
        self.assertEqual("completed", self.send(f"确认独立规划授权 {code}").state)
        self.assertEqual("waiting_input", self.send("用独立模型规划：制定合成计划").state)
        self.assertEqual("completed", self.send("用独立模型规划：查看今天邮件").state)
        self.assertEqual("用独立模型规划：查看今天邮件", self.agent.calls[-1][2])
        self.assertEqual("waiting_input", self.send("用独立模型规划：我的密码是abc").state)
        self.assertEqual("completed", self.send("默认规划模型 独立").state)
        self.assertEqual("independent", access.default("alice", key))
        changed = LLMClient(FakeModelRoute(
            "https://changed.example/v1/chat/completions", "second", "secret"),
            model_id="second", provider_id="other-provider")
        self.assertEqual("primary", access.default("alice", route_key(changed)))
        self.assertEqual("completed", self.send("停用独立规划模型").state)
        self.assertEqual("primary", access.default("alice", key))
        self.assertEqual("waiting_input", self.send("默认规划模型 独立").state)

    def test_personal_fallback_requires_user_confirmation_and_can_be_revoked(self):
        from runtime.harness import LLMClient
        from runtime.harness.provider_access import PlannerFallbackAccess, route_key
        from runtime.conversation.wecom_dev import _personal_fallback_allowed
        from runtime.harness.service import HarnessContext, ConversationTurn

        primary = LLMClient(FakeModelRoute(
            "http://127.0.0.1:8317/v1/chat/completions", "first", "key"),
            model_id="first", provider_id="local-proxy")
        alternate = LLMClient(FakeModelRoute(
            "https://other.example/v1/chat/completions", "second", "secret"),
            model_id="second", provider_id="other-provider")
        self.gateway = ScopeGateway(GoalGateway(self.agent, GoalStore(self.db)),
                                    self.store, planner_model=primary,
                                    planner_fallback=alternate)
        access = PlannerFallbackAccess(self.db)
        context = HarnessContext("hello", (ConversationTurn("a", "user", "hello", "t"),), (), ())
        request = {"current_user_message": "hello"}
        allowed = lambda: _personal_fallback_allowed(
            self.db, "alice", alternate, context, request)
        self.assertFalse(allowed())
        self.assertIn("unapproved", self.send("模型路径").text)
        preview = self.send("预览规划备用模型")
        self.assertEqual("waiting_input", preview.state)
        self.assertIn("https://other.example", preview.text)
        self.assertNotIn("secret", preview.text)
        code = preview.text.rsplit("确认规划备用模型 ", 1)[1][:8]
        self.assertEqual("waiting_input", self.send(f"确认规划备用模型 {code}",
            user="bob", session=self.gateway.create_session("bob")).state)
        self.assertFalse(allowed())
        project = self.store.create("alice", "Restricted")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"确认规划备用模型 {code}").state)
        self.send("进入个人模式")
        self.db.execute("UPDATE planner_fallback_access SET requested_at='2020-01-01T00:00:00+00:00' "
                        "WHERE user_ref='alice'")
        self.assertEqual("waiting_input", self.send(f"确认规划备用模型 {code}").state)
        code = self.send("预览规划备用模型").text.rsplit("确认规划备用模型 ", 1)[1][:8]
        self.assertEqual("completed", self.send(f"确认规划备用模型 {code}").state)
        self.assertTrue(allowed())
        self.assertFalse(_personal_fallback_allowed(self.db, "bob", alternate, context, request))
        self.send(f"进入项目 {project.project_id[:8]}")
        self.assertFalse(allowed())
        self.send("进入个人模式")
        changed = LLMClient(FakeModelRoute(
            "https://changed.example/v1/chat/completions", "second", "secret"),
            model_id="second", provider_id="other-provider")
        self.assertFalse(access.active("alice", route_key(changed)))
        changed_account = LLMClient(FakeModelRoute(
            "https://other.example/v1/chat/completions", "second", "rotated-key"),
            model_id="second", provider_id="other-provider")
        self.assertFalse(access.active("alice", route_key(changed_account)))
        self.assertEqual("completed", self.send("停用规划备用模型").state)
        self.assertFalse(allowed())
        self.assertEqual("waiting_input", self.send(f"确认规划备用模型 {code}").state)

    def test_agent_handoff_preview_expires_on_task_or_goal_change(self):
        a = self.store.create("alice", "A")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("创建目标：发布")
        goal = GoalStore(self.db, a.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "已验收"), ("期限", "无期限"),
                             ("复查节奏", "手动")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：改文档；完成标准：审阅完成")
        tid = GoalTaskStore(self.db, GoalStore(self.db, a.project_id)).list_for_goal("alice", gid)[0].task_id[:8]
        code = self.send(f"预览任务委派 {tid} ClaudeCode").text.rsplit(
            "确认任务委派 ", 1)[1][:8]
        self.send(f"设置目标 {gid} 完成标准：更新后的验收")
        self.assertEqual("waiting_input", self.send(f"确认任务委派 {code}").state)
        self.send(f"确认目标 {gid}")
        self.assertIn("交接依据已变化", self.send(f"任务执行建议 {tid}").text)
        code = self.send(f"预览任务委派 {tid} Codex").text.rsplit(
            "确认任务委派 ", 1)[1][:8]
        self.db.execute("UPDATE agent_handoffs SET created_at='2020-01-01T00:00:00+00:00' "
                        "WHERE approval_code=?", (code,))
        self.assertIn("交接预览已过期", self.send(f"任务执行建议 {tid}").text)
        self.assertIn("交接预览已过期；请重新预览，未委派或执行", self.send(f"目标任务详情 {tid}").text)
        self.assertEqual("waiting_input", self.send(f"确认任务委派 {code}").state)

    def test_handoff_return_rejects_task_change_after_confirmation(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("创建目标：发布")
        goal = GoalStore(self.db, project.project_id).list("alice")[0]
        gid = goal.goal_id[:8]
        for field, value in (("完成标准", "验收"), ("期限", "无期限"),
                             ("复查节奏", "手动")):
            self.send(f"设置目标 {gid} {field}：{value}")
        self.send(f"确认目标 {gid}")
        self.send(f"创建目标任务 {gid}：修复问题；完成标准：测试通过")
        tid = GoalTaskStore(self.db, GoalStore(self.db, project.project_id)).list_for_goal(
            "alice", gid)[0].task_id[:8]
        code = self.send(f"预览任务委派 {tid} Codex").text.rsplit(
            "确认任务委派 ", 1)[1][:8]
        self.send(f"确认任务委派 {code}")
        handoff = self.db.execute("SELECT handoff_id FROM agent_handoffs").fetchone()[0][:8]
        self.send(f"开始目标任务 {tid}")
        self.assertIn("交接依据已变化", self.send(f"任务执行建议 {tid}").text)
        self.assertEqual("waiting_input", self.send(f"登记委派回传 {handoff}：已完成").state)
        self.assertEqual("ready", self.db.execute(
            "SELECT status FROM agent_handoffs").fetchone()[0])

    def test_project_context_reports_omitted_goals_and_blocks_partial_answer(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        goals = GoalStore(self.db, project.project_id)
        for index in range(4):
            goals.create("alice", f"发布目标{index}")
        context = ProjectContextBuilder(self.store)
        snapshot = context.build("alice", project.project_id, "发布")
        self.assertTrue(snapshot["truncated"])
        self.assertEqual(1, snapshot["omitted"]["goals"])
        self.assertTrue(snapshot["critical_omission"])
        self.assertIn("已省略", context.describe("alice", project.project_id, "发布"))
        model = FakeProjectModel()
        self.gateway.project_model = model
        code = self.send("预览项目问答授权").text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        answer = self.send("发布")
        self.assertEqual("waiting_input", answer.state)
        self.assertIn("缩小查询", answer.text)
        self.assertEqual([], model.calls)

    def test_project_context_keeps_matched_task_beyond_default_cap(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "发布")
        short = goal.goal_id[:8]
        for field, value in (("success_criteria", "验收通过"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field("alice", short, field, value)
        goals.confirm("alice", short)
        tasks = GoalTaskStore(self.db, goals)
        for index in range(5):
            tasks.create("alice", short, f"工作项{index}", "用户复核")
        snapshot = ProjectContextBuilder(self.store).build(
            "alice", project.project_id, "工作项4")
        self.assertIn("工作项4", [item["title"] for item in snapshot["goals"][0]["tasks"]])
        self.assertFalse(snapshot["critical_omission"])
        self.assertEqual(1, snapshot["omitted"]["tasks"])
    def test_project_context_does_not_answer_from_partial_evidence(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "发布")
        short = goal.goal_id[:8]
        for field, value in (("success_criteria", "需要证据"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field("alice", short, field, value)
        goals.confirm("alice", short)
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create("alice", short, "核验", "证据充分")
        tasks.start("alice", task.task_id[:8])
        for index in range(3):
            tasks.add_user_evidence("alice", task.task_id[:8], f"核验记录{index}")
        snapshot = ProjectContextBuilder(self.store).build(
            "alice", project.project_id, "证据")
        self.assertEqual(1, snapshot["omitted"]["evidence"])
        self.assertTrue(snapshot["critical_omission"])
        self.assertIn("已省略", self.send("查看当前依据：证据").text)
    def test_project_provider_switch_requires_new_scope_grant(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        primary, alternate = FakeProjectModel(), FakeProjectModel()
        alternate.model_id = "independent-model"
        alternate.provider_id = "independent-provider"
        alternate.provider = SimpleNamespace(endpoint="https://other.example/chat/completions",
                                             model="independent-model", api_key="synthetic")
        self.gateway.project_model, self.gateway.planner_fallback = primary, alternate
        self.assertEqual("waiting_input", self.send("发布条件").state)
        preview = self.send("预览项目问答授权 独立")
        self.assertIn("https://other.example", preview.text)
        self.assertIn("若没有生效首选授权，也会作为当前项目的唯一问答路径", preview.text)
        self.assertNotIn("synthetic", preview.text)
        code = preview.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(f"确认项目问答授权 {code}").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        self.assertEqual("completed", self.send(f"确认项目问答授权 {code}").state)
        self.assertIn("备用 独立", self.send("项目问答模型").text)
        answer = self.send("发布条件")
        self.assertIn("independent-provider/independent-model", answer.text)
        self.assertEqual([], primary.calls)
        self.assertEqual(["需要证据"], [m["value"] for m in alternate.calls[-1]["memories"]])
        local = self.send("预览项目问答授权")
        self.assertIn("independent-provider/independent-model", self.send("发布条件").text)
        code = local.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.assertEqual("completed", self.send(f"确认项目问答授权 {code}").state)
        self.assertIn("本地", self.send("项目问答模型").text)
        self.assertIn("依据 ID", self.send("发布条件").text)
        self.assertEqual(2, len(alternate.calls))
        self.send("标记当前项目敏感")
        self.assertIn("敏感项目", self.send("预览项目问答授权 独立").text)
        self.assertEqual("waiting_input", self.send("发布条件").state)

    def test_http_429_requires_project_alternate_grant_before_fallback(self):
        from urllib.error import HTTPError
        from runtime.harness.llm_client import LLMClient
        from runtime.scope.responder import project_model_identity
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")

        class RateLimitedProvider:
            endpoint = "http://127.0.0.1:8317/v1/chat/completions"
            model = "rate-limited"
            api_key = "synthetic"
            calls = 0

            def complete(self, prompt, schema, *, timeout, max_output_tokens):
                self.calls += 1
                raise HTTPError(self.endpoint, 429, "Too Many Requests", None, None)

        provider = RateLimitedProvider()
        client = LLMClient(provider, model_id=provider.model, provider_id="local-proxy")
        primary = SimpleNamespace(provider=provider, model_id=client.model_id,
                                  provider_id=client.provider_id,
                                  complete_project_response=client.complete_project_response)
        alternate = FakeProjectModel()
        alternate.provider_id, alternate.model_id = "independent-provider", "independent-model"
        self.gateway.project_model, self.gateway.planner_fallback = primary, alternate
        code = self.store.preview_model_access(
            "alice", project.project_id, project_model_identity(primary))
        self.assertTrue(self.store.confirm_model_access(
            "alice", project.project_id, project_model_identity(primary), code))

        denied = self.send("发布条件")
        self.assertIn("提供方不可用", denied.text)
        self.assertEqual(1, provider.calls)
        self.assertEqual([], alternate.calls)
        code = self.store.preview_model_access(
            "alice", project.project_id, project_model_identity(alternate), "alternate")
        self.assertTrue(self.store.confirm_model_access(
            "alice", project.project_id, project_model_identity(alternate), code, "alternate"))
        answer = self.send("发布条件")
        self.assertIn("已按项目备用授权回落", answer.text)
        self.assertIn("依据 ID", answer.text)
        self.assertEqual(2, provider.calls)
        self.assertEqual(1, len(alternate.calls))
        self.assertEqual([("local-proxy", "failed", "provider_unavailable", "answer"),
                          ("independent-provider", "completed", None, "answer")],
                         [tuple(row) for row in self.db.execute(
                             "SELECT provider_id,status,reason_code,purpose FROM project_model_routes "
                             "WHERE project_id=? ORDER BY rowid DESC LIMIT 2",
                             (project.project_id,))][::-1])

    def test_project_model_upgrade_preserves_existing_active_grant(self):
        files = connection._files()
        before_alternates = next(i for i, file in enumerate(files)
                                 if file.name.startswith("0045_"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "project-model.sqlite3"
            old = connect(path)
            try:
                with patch("runtime.database.connection._files", return_value=files[:before_alternates]):
                    init_db(old)
                project = ScopeStore(old).create("alice", "A")
                ScopeStore(old).select("alice", project.project_id)
                old.execute("INSERT INTO project_model_access VALUES (?,?,?,'active',NULL,?,?)",
                            (project.project_id, "alice", "legacy-model",
                             "2026-10-28T00:00:00+00:00", "2026-10-28T00:01:00+00:00"))
            finally:
                old.close()
            upgraded = connect(path)
            try:
                init_db(upgraded)
                self.assertTrue(ScopeStore(upgraded).model_access_active(
                    "alice", project.project_id, "legacy-model"))
                row = upgraded.execute("SELECT role,status FROM project_model_access").fetchone()
                self.assertEqual(("primary", "active"), tuple(row))
                self.assertEqual("ok", upgraded.execute("PRAGMA quick_check").fetchone()[0])
            finally:
                upgraded.close()

    def test_project_route_upgrade_labels_historical_answers(self):
        files = connection._files()
        before_purpose = next(i for i, file in enumerate(files)
                              if file.name.startswith("0046_"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "model-route.sqlite3"
            old = connect(path)
            try:
                with patch("runtime.database.connection._files", return_value=files[:before_purpose]):
                    init_db(old)
                project = ScopeStore(old).create("alice", "A")
                old.execute("INSERT INTO project_model_routes VALUES (?,?,?,?,?,?,?,?)",
                            ("r" * 32, "alice", project.project_id, "local-proxy", "model",
                             "completed", None, "2026-10-28T00:00:00+00:00"))
            finally:
                old.close()
            upgraded = connect(path)
            try:
                init_db(upgraded)
                row = upgraded.execute("SELECT purpose,status FROM project_model_routes").fetchone()
                self.assertEqual(("answer", "completed"), tuple(row))
                self.assertEqual("ok", upgraded.execute("PRAGMA quick_check").fetchone()[0])
            finally:
                upgraded.close()

    def test_project_fallback_uses_separately_approved_provider_only_on_unavailability(self):
        from runtime.model_errors import LLMClientError
        project = self.store.create("alice", "A")
        other = self.store.create("alice", "B")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        primary, alternate = FakeProjectModel(), FakeProjectModel()
        primary.provider_id, alternate.provider_id = "local-proxy", "independent-provider"
        alternate.model_id = "independent-model"
        self.gateway.project_model, self.gateway.planner_fallback = primary, alternate
        first = self.send("预览项目问答授权")
        code = first.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        def unavailable():
            raise LLMClientError("unavailable")
        primary.on_call = unavailable
        denied = self.send("发布条件")
        self.assertIn("提供方不可用", denied.text)
        self.assertEqual([], alternate.calls)
        preview = self.send("预览项目问答授权 独立")
        self.assertIn("独立", preview.text)
        self.assertEqual([], alternate.calls)
        code = preview.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        answer = self.send("发布条件")
        self.assertIn("已按项目备用授权回落", answer.text)
        self.assertIn("independent-provider/independent-model", answer.text)
        self.assertIn("依据 ID", answer.text)
        self.assertEqual(1, len(alternate.calls))
        self.assertIn("local-proxy", self.send("项目问答模型").text)
        self.assertIn("independent-provider", self.send("项目问答模型").text)
        self.assertEqual([("local-proxy", "failed", "provider_unavailable"),
                          ("independent-provider", "completed", None)],
                         [tuple(row) for row in self.db.execute(
                             "SELECT provider_id,status,reason_code FROM project_model_routes "
                             "WHERE project_id=? ORDER BY rowid DESC LIMIT 2", (project.project_id,))][::-1])
        from runtime.model_errors import LLMInputError
        def input_limit():
            raise LLMInputError("local budget")
        primary.on_call = input_limit
        limited = self.send("发布条件")
        self.assertIn("输入超过模型限制", limited.text)
        self.assertEqual(1, len(alternate.calls))
        self.assertIn("输入超限", self.send("最近模型路由").text)
        primary.on_call, primary.ref = None, "forged-ref"
        invalid = self.send("发布条件")
        self.assertIn("输出或依据未通过核验", invalid.text)
        self.assertEqual(1, len(alternate.calls))
        primary.ref, primary.on_call = None, unavailable
        alternate.model_id = "changed-model"
        self.assertIn("提供方不可用", self.send("发布条件").text)
        self.assertEqual(1, len(alternate.calls))
        alternate.model_id = "independent-model"
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual(1, len(alternate.calls))
        self.send(f"进入项目 {project.project_id[:8]}")
        self.assertIn("已停用", self.send("停用项目问答").text)
        self.assertEqual(2, self.db.execute(
            "SELECT count(*) FROM project_model_access WHERE project_id=? AND status='disabled'",
            (project.project_id,)).fetchone()[0])
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual(1, len(alternate.calls))

    def test_project_model_answer_requires_scoped_confirmed_access_and_refs(self):
        a = self.store.create("alice", "A")
        b = self.store.create("alice", "B")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        self.send(f"进入项目 {b.project_id[:8]}")
        self.send("记住项目决策 发布条件：另一套规则")
        self.send(f"进入项目 {a.project_id[:8]}")
        model = FakeProjectModel()
        self.gateway.project_model = model
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual([], model.calls)
        preview = self.send("预览项目问答授权")
        code = preview.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.assertIn("最多 8000 字", preview.text)
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual("completed", self.send(f"确认项目问答授权 {code}").state)
        result = self.send("发布条件")
        self.assertIn("依据 ID", result.text)
        self.assertIn("project-test-model", self.send("最近模型路由").text)
        self.assertIn("最近模型路由", self.send("最近这个项目用了哪个模型？").text)
        route = self.db.execute(
            "SELECT provider_id,model_id,status,reason_code FROM project_model_routes "
            "WHERE user_ref=? AND project_id=? ORDER BY rowid DESC LIMIT 1",
            ("alice", a.project_id)).fetchone()
        self.assertEqual(("未标明", "project-test-model", "completed", None), tuple(route))
        self.assertEqual(a.project_id, model.calls[-1]["scope"]["project_id"])
        self.assertEqual(["需要证据"], [m["value"] for m in model.calls[-1]["memories"]])
        model.ref = "forged-source"
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertIn("输出无效", self.send("最近模型路由").text)
        model.ref = None
        from runtime.model_errors import LLMClientError
        def unavailable():
            raise LLMClientError("offline")
        model.on_call = unavailable
        failure = self.send("发布条件")
        self.assertIn("提供方不可用", failure.text)
        self.assertIn("稍后重试", failure.text)
        self.assertIn("提供方不可用", self.send("最近模型路由").text)
        self.assertNotIn("body", [column[1] for column in self.db.execute(
            "PRAGMA table_info(project_model_routes)")])
        model.on_call = None
        self.send(f"进入项目 {b.project_id[:8]}")
        self.assertNotIn("project-test-model", self.send("最近模型路由").text)
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.send(f"进入项目 {a.project_id[:8]}")
        model.model_id = "other-model"
        self.assertEqual("waiting_input", self.send("发布条件").state)
        model.model_id = "project-test-model"
        model.provider = SimpleNamespace(endpoint="https://example.invalid/v1")
        self.assertEqual("waiting_input", self.send("发布条件").state)
        del model.provider
        self.send("停用项目问答")
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual(3, len(model.calls))

    def test_completed_project_task_dispute_is_scoped_and_excluded_from_model(self):
        from runtime.cli.state import control_revision
        from runtime.goals.progress import GoalProgressStore
        project = self.store.create("alice", "A")
        other = self.store.create("alice", "B")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 核对：需人工确认")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "核对项目")
        for field, value in (("success_criteria", "用户核对"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        progress = GoalProgressStore(self.db, goals)
        milestone = progress.add("alice", goal.goal_id[:8], "验收", "用户确认")
        goals.confirm("alice", goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create("alice", goal.goal_id[:8], "核对", "人工确认")
        tasks.start("alice", task.task_id[:8])
        evidence = tasks.add_user_evidence("alice", task.task_id[:8], "旧交付结论")
        tasks.complete("alice", task.task_id[:8])
        progress.confirm_evidence("alice", milestone.milestone_id[:8], "用户确认")
        self.assertTrue(progress.request_completion("alice", goal.goal_id[:8])[0])
        self.assertTrue(progress.complete("alice", goal.goal_id[:8]))
        model = FakeProjectModel()
        self.gateway.project_model = model
        code = self.send("预览项目问答授权").text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        self.assertEqual("completed", self.send("核对").state)
        self.assertIn("旧交付结论", json.dumps(model.calls[-1], ensure_ascii=False))
        self.send(f"进入项目 {other.project_id[:8]}")
        self.assertEqual("waiting_input", self.send(
            f"提出任务证据争议 {evidence.evidence_id[:8]}：跨项目").state)
        self.send(f"进入项目 {project.project_id[:8]}")
        before = control_revision(self.db, "alice")
        self.assertEqual("completed", self.send(
            f"提出任务证据争议 {evidence.evidence_id[:8]}：来源不可靠").state)
        self.assertNotEqual(before, control_revision(self.db, "alice"))
        self.assertIn("证据争议待处理", self.send("查看当前依据：核对").text)
        self.assertEqual("completed", self.send("核对").state)
        self.assertNotIn("旧交付结论", json.dumps(model.calls[-1], ensure_ascii=False))
        self.assertEqual("needs_verification", model.calls[-1]["goals"][0]["tasks"][0]["status"])
        model.ref = evidence.evidence_id
        self.assertEqual("waiting_input", self.send("核对").state)
        dispute_id = tasks.disputes_for_task("alice", task.task_id[:8])[0]["dispute_id"][:8]
        self.assertEqual("completed", self.send(
            f"确认任务争议已处理 {dispute_id}：重新核查交付").state)
        self.assertEqual("completed", self.send("核对").state)
        self.assertIn("旧交付结论", json.dumps(model.calls[-1], ensure_ascii=False))
        goal_evidence = progress.evidence_for_goal("alice", goal.goal_id[:8])[0]
        self.assertIn(goal_evidence["evidence_id"], json.dumps(model.calls[-1]))
        goal_dispute_id = progress.report_completed_dispute(
            "alice", goal_evidence["evidence_id"][:8], "里程碑依据存疑")
        self.assertEqual("completed", self.send("核对").state)
        self.assertNotIn(goal_evidence["evidence_id"], json.dumps(model.calls[-1]))
        model.ref = goal_evidence["evidence_id"]
        self.assertEqual("waiting_input", self.send("核对").state)
        self.assertTrue(progress.resolve_completed_dispute(
            "alice", goal_dispute_id[:8], "重新检查了里程碑"))

    def test_project_model_never_reads_or_cites_retracted_task_evidence(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 核对：本人复查")
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "证据核对")
        for field, value in (("success_criteria", "人工审阅"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        goals.confirm("alice", goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create("alice", goal.goal_id[:8], "核对", "证据充分")
        tasks.start("alice", task.task_id[:8])
        evidence = tasks.add_user_evidence("alice", task.task_id[:8], "过时结论")
        model = FakeProjectModel()
        self.gateway.project_model = model
        code = self.send("预览项目问答授权").text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        self.assertEqual("completed", self.send("核对").state)
        self.assertIn("过时结论", json.dumps(model.calls[-1], ensure_ascii=False))
        self.assertTrue(tasks.invalidate_evidence("alice", evidence.evidence_id[:8], "已过期"))
        self.assertIn("已失效", self.send("查看当前依据：核对").text)
        self.assertEqual("completed", self.send("核对").state)
        self.assertNotIn("过时结论", json.dumps(model.calls[-1], ensure_ascii=False))
        model.ref = evidence.evidence_id
        self.assertEqual("waiting_input", self.send("核对").state)
        model.ref = None
        replacement = tasks.add_user_evidence("alice", task.task_id[:8], "复查后结论")
        model.on_call = lambda: tasks.invalidate_evidence(
            "alice", replacement.evidence_id[:8], "模型调用期间失效")
        self.assertEqual("waiting_input", self.send("核对").state)

    def test_sensitive_project_blocks_model_and_handoff_but_keeps_return_review(self):
        from runtime.router.service import AgentRouter
        from runtime.cli.state import control_revision

        project = self.store.create("alice", "Private")
        other = self.store.create("bob", "Other")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 验收：需要证据")
        model = FakeProjectModel()
        self.gateway.project_model = model
        preview = self.send("预览项目问答授权")
        code = preview.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.assertEqual("completed", self.send(f"确认项目问答授权 {code}").state)
        self.assertEqual("completed", self.send("验收").state)
        goals = GoalStore(self.db, project.project_id)
        goal = goals.create("alice", "发布")
        for field, value in (("success_criteria", "用户验收"),
                             ("deadline_note", "无期限"), ("review_rhythm", "手动")):
            goals.set_field("alice", goal.goal_id[:8], field, value)
        goals.confirm("alice", goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        pending_task = tasks.create("alice", goal.goal_id[:8], "待执行", "核对")
        returned_task = tasks.create("alice", goal.goal_id[:8], "待核验", "核对")
        router = AgentRouter(self.db)
        ready_id, ready_code, *_ = router.preview("alice", project.project_id,
                                                  pending_task.task_id[:8], "Codex")
        router.confirm("alice", project.project_id, ready_code)
        returned_id, return_code, *_ = router.preview("alice", project.project_id,
                                                      returned_task.task_id[:8], "Codex")
        router.confirm("alice", project.project_id, return_code)
        self.assertTrue(router.record_return("alice", project.project_id, returned_id[:8], "已交付待核对"))
        before = control_revision(self.db, "alice")
        self.assertEqual("completed", self.send("标记当前项目敏感").state)
        self.assertNotEqual(before, control_revision(self.db, "alice"))
        self.assertIn("敏感", self.send("当前模式").text)
        self.assertIn("敏感", self.send("列出项目").text)
        self.assertEqual("cancelled", router.detail("alice", project.project_id, ready_id[:8])["status"])
        self.assertIsNone(router.ready_package("alice", project.project_id, ready_id[:8]))
        self.assertEqual("needs_verification", router.detail("alice", project.project_id, returned_id[:8])["status"])
        self.send(f"开始目标任务 {returned_task.task_id[:8]}")
        self.assertIn("回传待核验", self.send(
            f"任务执行建议 {returned_task.task_id[:8]}").text)
        self.assertEqual("waiting_input", self.send("验收").state)
        self.assertEqual(1, len(model.calls))
        self.assertIn("敏感项目", self.send("预览项目问答授权").text)
        self.assertIn("外部 Agent 委派不可用", self.send(
            f"任务执行建议 {pending_task.task_id[:8]}").text)
        self.assertEqual("waiting_input", self.send(f"预览任务委派 {pending_task.task_id[:8]} Codex").state)
        self.assertIsNone(router.preview("alice", project.project_id, pending_task.task_id[:8], "Codex"))
        from runtime.cli.__main__ import preview_control
        with self.assertRaisesRegex(ValueError, "sensitive project"):
            preview_control(self.db, "alice",
                            f"预览任务委派 {pending_task.task_id[:8]} Codex")
        self.assertFalse(self.store.set_sensitivity("bob", project.project_id, "standard"))
        self.assertEqual("standard", self.store.projects("bob")[0].sensitivity)
        self.assertEqual(other.project_id, self.store.projects("bob")[0].project_id)
        self.assertEqual("completed", self.send(f"驳回委派回传 {returned_id[:8]}：交付未通过").state)
        self.assertEqual("completed", self.send("恢复当前项目普通").state)
        self.assertEqual("waiting_input", self.send("验收").state)
        self.assertFalse(self.store.model_access_active("alice", project.project_id,
                                                        model.model_id))

    def test_project_model_authorization_follows_provider_and_credential(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        model = FakeProjectModel()
        model.provider_id = "provider-a"
        model.provider = SimpleNamespace(endpoint="https://example.invalid/v1",
                                         api_key="account-a", model="project-test-model")
        self.gateway.project_model = model
        preview = self.send("预览项目问答授权")
        self.assertIn("provider-a", preview.text)
        code = preview.text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.assertEqual("completed", self.send(f"确认项目问答授权 {code}").state)
        self.assertEqual("completed", self.send("发布条件").state)
        model.provider_id = "provider-b"
        self.assertEqual("waiting_input", self.send("发布条件").state)
        model.provider_id = "provider-a"
        model.provider.api_key = "account-b"
        self.assertEqual("waiting_input", self.send("发布条件").state)
        model.provider.api_key = "account-a"
        model.provider.model = "changed-upstream-model"
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual(1, len(model.calls))
    def test_project_answer_blocks_context_change_during_model_call(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        model = FakeProjectModel()
        self.gateway.project_model = model
        code = self.send("预览项目问答授权").text.rsplit(
            "确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        model.on_call = lambda: self.store.save_memory(
            "alice", project.project_id, "Decision", "发布条件", "已修改")
        self.assertEqual("waiting_input", self.send("发布条件").state)
        self.assertEqual("已修改", self.store.memories("alice", project.project_id)[0]["value"])

    def test_project_model_blocks_sensitive_snapshot_and_expired_approval(self):
        project = self.store.create("alice", "A")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 发布条件：需要证据")
        model = FakeProjectModel()
        self.gateway.project_model = model
        code = self.send("预览项目问答授权").text.rsplit(
            "确认项目问答授权 ", 1)[1][:8]
        self.db.execute("UPDATE project_model_access SET requested_at='2020-01-01T00:00:00+00:00'")
        self.assertEqual("waiting_input", self.send(f"确认项目问答授权 {code}").state)
        code = self.send("预览项目问答授权").text.rsplit(
            "确认项目问答授权 ", 1)[1][:8]
        self.send(f"确认项目问答授权 {code}")
        self.assertEqual("waiting_input", self.send("发布条件 token").state)
        self.assertEqual([], model.calls)
        self.send("创建目标：发布 password")
        self.assertEqual("waiting_input", self.send("发布").state)
        self.assertEqual([], model.calls)

    def test_project_model_pending_approval_invalidated_by_new_preview(self):
        a = self.store.create("alice", "A")
        self.send(f"进入项目 {a.project_id[:8]}")
        self.gateway.project_model = FakeProjectModel()
        first = self.send("预览项目问答授权").text.rsplit("确认项目问答授权 ", 1)[1][:8]
        second = self.send("预览项目问答授权").text.rsplit("确认项目问答授权 ", 1)[1][:8]
        self.assertEqual("waiting_input", self.send(f"确认项目问答授权 {first}").state)
        self.assertEqual("completed", self.send(f"确认项目问答授权 {second}").state)

    def test_personal_memory_correct_by_id_and_source(self):
        store = MemoryStore(self.db)
        original = store.save("alice", "Preference", "response.preference", "短句")
        memory_gateway = MemoryManagementGateway(self.agent, store)
        result = memory_gateway.interactive(self.session, "alice",
            f"修正记忆 {original.memory_id}：先讲结论")
        self.assertEqual("completed", result.state)
        self.assertEqual("先讲结论", store.get("alice", original.memory_id).value)
        data = MemoryContextBuilder(store, "alice").build(
            HarnessContext("怎样安排时间", (), (), ()))
        self.assertEqual("personal", data["retrieved_memory"][0]["scope"])
        self.assertEqual("user_explicit", data["retrieved_memory"][0]["source"])
        self.assertTrue(data["retrieved_memory"][0]["updated_at"])
        store.disable("alice", original.memory_id)
        self.assertEqual([], MemoryContextBuilder(store, "alice").build(
            HarnessContext("怎样安排时间", (), (), ()))["retrieved_memory"])

    def test_identity_archive_and_legacy_project_memory(self):
        project = self.store.create("alice", "A")
        self.assertIsNone(self.store.current("bob"))
        with self.assertRaises(ValueError):
            self.send(f"进入项目 {project.project_id[:8]}", user="bob")
        self.send(f"进入项目 {project.project_id[:8]}")
        self.send("记住项目决策 验收：证据完整")
        self.assertEqual("waiting_input", self.send("未知指令").state)
        self.assertIn("敏感", self.send("记住项目知识 凭据：token=123").text)
        self.send(f"归档项目 {project.project_id[:8]}")
        self.assertIsNone(self.store.current("alice"))
        self.assertEqual("archived", self.store.projects("alice")[0].status)
        self.assertIn("证据完整", self.send(f"查看归档项目记忆 {project.project_id[:8]}").text)
        self.assertEqual("waiting_input", self.send(f"进入项目 {project.project_id[:8]}").state)
        memory = MemoryStore(self.db)
        memory.save("alice", "Project", "project.name", "A的私有事实")
        data = MemoryContextBuilder(memory, "alice").build(
            HarnessContext("项目名称和项目事实", (), (), ()))
        self.assertNotIn("A的私有事实", str(data))


if __name__ == "__main__":
    unittest.main()




















