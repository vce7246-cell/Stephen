"""Explicit reference evidence supports standards without changing Task necessity."""

import json
import hashlib
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from runtime.conversation.control import ControlAgent
from runtime.goals.gateway import GoalGateway
from runtime.goals.tasks import GoalTaskStore
from runtime.goals.store import GoalStore
from runtime.goals.progress import GoalProgressStore
from runtime.scope.store import ScopeStore
from runtime.router.service import AgentRouter
from runtime.router.artifacts import AgentArtifactStore
from tests.runtime.test_goal_progress import GoalProgressTests


class GoalEvidenceReferenceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = GoalProgressTests("test_milestone_confirmation_evidence_and_terminal_completion")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.goals, self.progress = self.fixture.db, self.fixture.goals, self.fixture.progress
        self.gid = self.fixture.short_id
        self.first = self.progress.add("alice", self.gid, "研究结论", "核对标准一")
        self.second = self.progress.add("alice", self.gid, "独立核验", "核对标准二")
        self.goals.confirm("alice", self.gid)
        self.tasks = GoalTaskStore(self.db, self.goals)
        self.task = self.tasks.create("alice", self.gid, "参考材料", "可引用的人工核对")
        self.tasks.set_necessity("alice", self.task.task_id[:8], "reference")
        self.goals.confirm("alice", self.gid)
        self.tasks.start("alice", self.task.task_id[:8])
        self.source = self.tasks.add_user_evidence("alice", self.task.task_id[:8], "已核对参考结果")
        self.gateway = GoalGateway(ControlAgent(self.db), self.goals)
        self.session = self.gateway.create_session("alice")

    def confirm(self, milestone, evidence=None, criterion="标准一"):
        suffix = f"；引用任务证据：{evidence.evidence_id[:8]}={criterion}" if evidence else ""
        return self.gateway.interactive(
            self.session, "alice", f"确认里程碑 {milestone.milestone_id[:8]}：本人验收{suffix}")

    def test_reference_evidence_records_exact_standard_edges(self):
        self.assertEqual("completed", self.confirm(self.first, self.source).state)
        row = self.progress.evidence_for_goal("alice", self.gid)[0]
        self.assertIsNotNone(row["source_ref"])
        self.assertEqual([{"evidence_id": self.source.evidence_id, "criterion": "标准一"}],
                         json.loads(row["source_ref"])["task_evidence_refs"])
        self.assertEqual("reference", self.tasks.get("alice", self.task.task_id[:8]).necessity)
        self.assertEqual("in_progress", self.tasks.get("alice", self.task.task_id[:8]).status)

    def test_cited_reference_evidence_loss_blocks_goal_and_reopens_dependents(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.tasks.invalidate_evidence("alice", self.source.evidence_id[:8], "参考结果撤回")
        self.assertFalse(self.progress.complete("alice", self.gid))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        statuses = {m.milestone_id: m.status for m in self.progress.list_for_goal("alice", self.gid)}
        self.assertEqual("planned", statuses[self.first.milestone_id])
        self.assertEqual("verified", statuses[self.second.milestone_id])

    def test_uncited_reference_task_and_its_invalid_evidence_do_not_block(self):
        self.confirm(self.first)
        self.confirm(self.second)
        self.tasks.invalidate_evidence("alice", self.source.evidence_id[:8], "未引用背景撤回")
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.assertTrue(self.progress.complete("alice", self.gid))
        self.assertEqual("in_progress", self.tasks.get("alice", self.task.task_id[:8]).status)

    def test_one_source_supports_multiple_standards_and_recovery_requires_new_acceptance(self):
        self.confirm(self.first, self.source, "标准一|" + self.source.evidence_id[:8] + "=标准一")
        self.confirm(self.second, self.source, "标准二")
        before = self.progress.evidence_for_goal("alice", self.gid)
        self.assertEqual(2, len(before))
        self.assertEqual(1, len(json.loads(before[0]["source_ref"])["task_evidence_refs"]))
        self.tasks.invalidate_evidence("alice", self.source.evidence_id[:8], "共用结果失效")
        invalid = self.progress.evidence_for_goal("alice", self.gid)
        self.assertTrue(all(not e["valid"] and "引用" in e["resolution_note"] for e in invalid))
        self.assertTrue(all(m.status == "planned" for m in self.progress.list_for_goal("alice", self.gid)))
        new = self.tasks.add_user_evidence("alice", self.task.task_id[:8], "重新核对结果的新版本")
        self.assertNotEqual(self.source.evidence_id, new.evidence_id)
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertEqual("waiting_input", self.confirm(self.first, self.source).state)
        self.assertEqual("completed", self.confirm(self.first, new).state)
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertEqual("completed", self.confirm(self.second, new, "标准二").state)
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])
        self.assertTrue(self.progress.complete("alice", self.gid))
        self.assertEqual(4, len(self.progress.evidence_for_goal("alice", self.gid)))

    def new_source(self, user="alice", project_id=None, direct=False):
        goals = GoalStore(self.db, project_id)
        goal = goals.create(user, "其他结果")
        for field, value in (("success_criteria", "标准一和标准二"), ("deadline_note", "无期限"),
                             ("review_rhythm", "手动")):
            goals.set_field(user, goal.goal_id[:8], field, value)
        if direct:
            goals.set_field(user, goal.goal_id[:8], "completion_mode", "direct")
        goals.confirm(user, goal.goal_id[:8])
        tasks = GoalTaskStore(self.db, goals)
        task = tasks.create(user, goal.goal_id[:8], "背景结果", "用户核对")
        tasks.set_necessity(user, task.task_id[:8], "reference")
        goals.confirm(user, goal.goal_id[:8])
        tasks.start(user, task.task_id[:8])
        evidence = tasks.add_user_evidence(user, task.task_id[:8], "参考核对")
        return goals, GoalProgressStore(self.db, goals), task, evidence, goal.goal_id[:8]

    def test_cross_goal_project_and_user_references_are_rejected(self):
        project = ScopeStore(self.db).create("alice", "其他项目")
        for user, project_id in (("alice", None), ("alice", project.project_id), ("bob", None)):
            with self.subTest(user=user, project_id=project_id):
                source = self.new_source(user, project_id)[3]
                self.assertEqual("waiting_input", self.confirm(self.first, source).state)
                self.assertEqual((), self.progress.evidence_for_goal("alice", self.gid))
        self.confirm(self.first)
        self.confirm(self.second)
        self.assertTrue(self.progress.request_completion("alice", self.gid)[0])

    def test_direct_goal_references_two_standards_without_duplicate_proofs(self):
        goals, progress, task, source, gid = self.new_source(direct=True)
        summary = f"全部验收；引用任务证据：{source.evidence_id[:8]}=标准一|{source.evidence_id[:8]}=标准二"
        gateway = GoalGateway(ControlAgent(self.db), goals)
        sid = gateway.create_session("alice")
        command = f"确认目标直接证据 {gid}：{summary}"
        self.assertEqual("completed", gateway.interactive(sid, "alice", command).state)
        rows = progress.evidence_for_goal("alice", gid)
        self.assertEqual(1, len(rows))
        refs = json.loads(rows[0]["source_ref"])["task_evidence_refs"]
        self.assertEqual(2, len(refs))
        self.assertEqual({source.evidence_id}, {r["evidence_id"] for r in refs})
        self.assertTrue(progress.request_completion("alice", gid)[0])
        GoalTaskStore(self.db, goals).invalidate_evidence("alice", source.evidence_id[:8], "结果撤回")
        self.assertFalse(progress.complete("alice", gid))
        self.assertFalse(progress.request_completion("alice", gid)[0])
        self.assertEqual((), progress.list_for_goal("alice", gid))

    def test_cancelling_cited_task_reopens_its_acceptance_without_upgrading_necessity(self):
        self.confirm(self.first, self.source)
        self.confirm(self.second)
        self.assertIsNotNone(self.tasks.cancel("alice", self.task.task_id[:8]))
        self.assertFalse(self.progress.request_completion("alice", self.gid)[0])
        self.assertEqual("reference", self.tasks.get("alice", self.task.task_id[:8]).necessity)
        evidence = {row["milestone_id"]: row for row in self.progress.evidence_for_goal("alice", self.gid)}
        self.assertFalse(evidence[self.first.milestone_id]["valid"])
        self.assertTrue(evidence[self.second.milestone_id]["valid"])

    def test_malformed_or_invalid_references_never_create_acceptance(self):
        for suffix in ("bad", "ffffffff=标准一", self.source.evidence_id[:8] + "=",
                       "|".join(self.source.evidence_id[:8] + "=标准" + str(i) for i in range(11))):
            with self.subTest(suffix=suffix):
                result = self.gateway.interactive(self.session, "alice",
                    f"确认里程碑 {self.first.milestone_id[:8]}：核对；引用任务证据：{suffix}")
                self.assertEqual("waiting_input", result.state)
                self.assertEqual((), self.progress.evidence_for_goal("alice", self.gid))

    def artifact_plan(self):
        project = ScopeStore(self.db).create("alice", "产物项目")
        ScopeStore(self.db).select("alice", project.project_id)
        goals, progress, task, source, gid = self.new_source(project_id=project.project_id)
        milestone = progress.add("alice", gid, "产物标准", "用户核对")
        goals.confirm("alice", gid)
        router = AgentRouter(self.db)
        package = router.preview("alice", project.project_id, task.task_id[:8], "Codex")
        self.assertIsNotNone(package)
        handoff, code = package[:2]
        self.assertIsNotNone(router.confirm("alice", project.project_id, code))
        stamp, execution = datetime.now(timezone.utc).isoformat(), uuid4().hex
        self.db.execute("UPDATE agent_handoffs SET status='user_verified',verification_evidence_id=? "
                        "WHERE handoff_id=?", (source.evidence_id, handoff))
        workspace = Path(self.fixture.temp.name)
        path = workspace / "synthetic-result.txt"
        path.write_text("synthetic result", encoding="utf-8")
        self.db.execute("INSERT INTO codex_executions "
                        "(execution_id,handoff_id,user_ref,project_id,workspace,request_id,status,report_path,started_at) "
                        "VALUES (?,?,'alice',?,?,?,'returned','synthetic-receipt',?)",
                        (execution, handoff, project.project_id, str(workspace), uuid4().hex, stamp))
        self.db.execute("INSERT INTO codex_execution_baselines VALUES (?,'unborn')", (execution,))
        artifact = uuid4().hex
        self.db.execute("INSERT INTO agent_artifacts "
                        "(artifact_id,handoff_id,execution_id,task_id,project_id,user_ref,relative_path,sha256,status,registered_at) "
                        "VALUES (?,?,?,?,?,'alice',?,?,'checked',?)",
                        (artifact, handoff, execution, task.task_id, project.project_id, path.name,
                         hashlib.sha256(path.read_bytes()).hexdigest(), stamp))
        return goals, progress, source, gid, milestone, path, artifact, project.project_id

    def test_changed_cited_artifact_reopens_milestone(self):
        with patch("runtime.router.codex_cli.verify_receipt", return_value="verified"), patch.object(
                AgentArtifactStore, "_changed_since_baseline", return_value=True):
            goals, progress, source, gid, m, path, artifact, project = self.artifact_plan()
            self.assertIsNotNone(progress.confirm_evidence("alice", m.milestone_id[:8],
                f"交付核对；引用任务证据：{source.evidence_id[:8]}=产物标准"))
            self.assertTrue(progress.request_completion("alice", gid)[0])
            path.write_text("changed result", encoding="utf-8")
            self.assertFalse(progress.complete("alice", gid))
            self.assertEqual("planned", progress.list_for_goal("alice", gid)[0].status)
            self.assertFalse(progress.evidence_for_goal("alice", gid)[0]["valid"])
            self.assertIn("变化", self.db.execute("SELECT invalid_reason FROM agent_artifacts WHERE artifact_id=?",
                                                 (artifact,)).fetchone()[0])

    def test_retracted_cited_artifact_reopens_milestone(self):
        with patch("runtime.router.codex_cli.verify_receipt", return_value="verified"), patch.object(
                AgentArtifactStore, "_changed_since_baseline", return_value=True):
            goals, progress, source, gid, m, path, artifact, project = self.artifact_plan()
            progress.confirm_evidence("alice", m.milestone_id[:8],
                f"交付核对；引用任务证据：{source.evidence_id[:8]}=产物标准")
            self.assertTrue(AgentArtifactStore(self.db).retract("alice", project, artifact[:8], "交付撤回"))
            self.assertEqual("planned", progress.list_for_goal("alice", gid)[0].status)
            self.assertFalse(progress.request_completion("alice", gid)[0])

    def test_reverified_handoff_cannot_detach_previous_reference(self):
        with patch("runtime.router.codex_cli.verify_receipt", return_value="verified"), patch.object(
                AgentArtifactStore, "_changed_since_baseline", return_value=True):
            goals, progress, source, gid, m, path, artifact, project = self.artifact_plan()
            progress.confirm_evidence("alice", m.milestone_id[:8],
                f"交付核对；引用任务证据：{source.evidence_id[:8]}=产物标准")
            task_id = self.db.execute("SELECT task_id FROM goal_evidence WHERE evidence_id=?",
                                      (source.evidence_id,)).fetchone()[0]
            new = GoalTaskStore(self.db, goals).add_user_evidence("alice", task_id[:8], "新的交付验收")
            self.db.execute("UPDATE agent_handoffs SET verification_evidence_id=? WHERE verification_evidence_id=?",
                            (new.evidence_id, source.evidence_id))
            self.assertFalse(progress.request_completion("alice", gid)[0])
            self.assertFalse(progress.evidence_for_goal("alice", gid)[0]["valid"])

    def test_completed_goal_records_dispute_without_rewriting_history(self):
        with patch("runtime.router.codex_cli.verify_receipt", return_value="verified"), patch.object(
                AgentArtifactStore, "_changed_since_baseline", return_value=True):
            goals, progress, source, gid, m, path, artifact, project = self.artifact_plan()
            progress.confirm_evidence("alice", m.milestone_id[:8],
                f"交付核对；引用任务证据：{source.evidence_id[:8]}=产物标准")
            self.assertTrue(progress.request_completion("alice", gid)[0])
            self.assertTrue(progress.complete("alice", gid))
            before = tuple(self.db.execute("SELECT * FROM goal_completions WHERE goal_id=?",
                                           (goals.get("alice", gid).goal_id,)).fetchone())
            path.write_text("changed after completion", encoding="utf-8")
            self.assertEqual(1, len(progress.disputes_for_goal("alice", gid)))
            self.assertEqual(1, len(progress.disputes_for_goal("alice", gid)))
            self.assertEqual("completed", goals.get("alice", gid).status)
            self.assertEqual(before, tuple(self.db.execute("SELECT * FROM goal_completions WHERE goal_id=?",
                                                          (goals.get("alice", gid).goal_id,)).fetchone()))
            gateway = GoalGateway(ControlAgent(self.db), goals)
            text = gateway.interactive(gateway.create_session("alice"), "alice", f"目标详情 {gid}").text
            self.assertIn("争议", text)
            self.assertIn("产物标准", text)

    def test_reference_flow_through_encrypted_wecom_and_cli(self):
        from tests.runtime.test_wecom_adapter import WeComTests
        from runtime.conversation.wecom_dev import create_app
        from runtime.cli.__main__ import execute
        from runtime.cli.state import control_revision
        fixture = WeComTests("test_control_only_wecom_and_cli_share_goal_task_without_model")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        with patch("runtime.conversation.wecom_dev.WeComConfig.from_environment", return_value=fixture.config), patch(
                "runtime.conversation.wecom_dev.model_client", side_effect=AssertionError("no model")):
            app, service = create_app(fixture.delivery.database_path, None, control_only=True)
        service.adapter.outbound = fixture.outbound
        self.addCleanup(lambda: service._gateway_local.gateway.agent.harness.store.db.close())
        db = fixture.fixture.db

        def mobile(command):
            query, body = fixture.callback(msg_id=uuid4().hex, text=command)
            self.assertEqual("200 OK", fixture.call_app(app, "POST", query, body)[0])
            self.assertTrue(service.process_one())
            return fixture.confirm_goal_write(app, service)

        def cli(command):
            return execute(db, "user", "S-1-5-21-123-456-789-1001", command, uuid4().hex, command,
                           expected_mode="personal", expected_state=control_revision(db, "user"))[0]

        mobile("创建目标：引用验收")
        goals = GoalStore(db)
        gid = goals.list("user")[0].goal_id[:8]
        for field in ("完成标准：参考结果支撑最终标准", "期限：无期限", "复查节奏：手动", "完成计划：无里程碑"):
            self.assertEqual("completed", cli(f"设置目标 {gid} {field}").status)
        mobile(f"确认目标 {gid}")
        cli(f"创建目标任务 {gid}：背景；完成标准：用户核验")
        task = GoalTaskStore(db).list_for_goal("user", gid)[0]
        cli(f"设置任务必要性 {task.task_id[:8]}：参考")
        mobile(f"确认目标 {gid}")
        cli(f"开始目标任务 {task.task_id[:8]}")
        cli(f"记录任务证据 {task.task_id[:8]} 用户确认：资料已核对")
        source = GoalTaskStore(db).evidence("user", task.task_id[:8])[0]
        self.assertIn("直接确认证据", mobile(
            f"确认目标直接证据 {gid}：结果已验收；引用任务证据：{source.evidence_id[:8]}=最终标准"))
        self.assertIn("最终标准", cli(f"目标详情 {gid}").text)
        self.assertIn("10 分钟", cli(f"申请完成目标 {gid}").text)
        cli(f"标记任务证据失效 {source.evidence_id[:8]}：资料撤回")
        self.assertIn("条件不足", mobile(f"确认完成目标 {gid}"))
        cli(f"记录任务证据 {task.task_id[:8]} 用户确认：补充核对新版资料")
        new = GoalTaskStore(db).evidence("user", task.task_id[:8])[-1]
        mobile(f"确认目标直接证据 {gid}：重新验收；引用任务证据：{new.evidence_id[:8]}=最终标准")
        cli(f"申请完成目标 {gid}")
        self.assertIn("用户确认完成", mobile(f"确认完成目标 {gid}"))
