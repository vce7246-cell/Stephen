"""R4-MVP-4 synthetic project planning, no external calls."""
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.runtime.test_project_files import ProjectFileTests


class ProjectPlanningTests(unittest.TestCase):
    def setUp(self):
        self.f = ProjectFileTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.db, self.user, self.store = self.f.db, self.f.user, self.f.store
        self.pid = self.f.a.project_id
        self.initial_count = self.count()
        self.model = self.f.model()
        self.model.complete_project_plan.side_effect = lambda payload: json.dumps(self.output(payload), ensure_ascii=False)

    def service(self):
        from runtime.scope.planning import ProjectPlanService
        return ProjectPlanService(self.store)

    def request(self, **changes):
        return {"requirement": "为项目增加本地报告导出，需要预览并确认。", "files": ["README.md"],
                "deadline_note": "无期限", "completion_mode": "direct", **changes}

    def output(self, payload):
        statement = lambda text: {"text": text, "basis": "inference", "source_refs": [], "quote": ""}
        return {"status": "ready", "questions": [], "title": "本地报告导出", "success_criteria": "导出结果可读，取消不写文件",
                "background": [statement("用户需要本地导出")], "current_state": [statement("需要检查现有导出模块")],
                "approach": [statement("复用现有业务服务")],
                "changes": [{"category": "necessary", "module": "导出模块", "files": ["runtime/export.py"], "reason": statement("预计新增导出入口")},
                            {"category": "optional", "module": "界面", "files": [], "reason": statement("后续优化展示")},
                            {"category": "deferred", "module": "云同步", "files": [], "reason": statement("本轮暂不处理") }],
                "tasks": [{"key": "T01", "title": "分析导出输入", "objective": "明确输入", "inputs": ["当前项目资料"], "deliverables": ["输入约定"], "acceptance": ["边界已列明"], "depends_on": [], "necessity": "required"},
                          {"key": "T02", "title": "实现并验证导出", "objective": "完成本地导出", "inputs": ["输入约定"], "deliverables": ["导出实现与测试"], "acceptance": ["取消不写入"], "depends_on": ["T01"], "necessity": "required"},
                          {"key": "T03", "title": "调研界面优化", "objective": "形成建议", "inputs": ["导出约定"], "deliverables": ["建议"], "acceptance": ["列出建议"], "depends_on": [], "necessity": "reference"}],
                "risks": [statement("实现位置尚待检查")], "unknowns": ["尚未读取现有导出源码"]}

    def generate(self, request=None):
        return self.service().generate(self.user, self.pid, request or self.request(), self.model)

    def count(self):
        return tuple(self.db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("personal_goals", "personal_goal_tasks"))

    def preview(self, plan, room="plan-room"):
        return self.f.phone("采用开发计划 " + plan["plan_id"], room=room)

    def confirm(self, plan):
        self.f.f.code(self.preview(plan))
        return self.f.phone("确认", room="plan-room")

    def test_generation_never_creates_goal_or_task(self):
        before=self.count(); d=self.generate(); self.assertEqual("ready",d["plan"]["status"]); self.assertEqual(before,self.count())

    def test_requirement_missing_requests_clarification_without_model(self):
        d=self.generate(self.request(requirement="")); self.assertEqual("clarification",d["plan"]["status"]); self.model.complete_project_plan.assert_not_called()

    def test_missing_deadline_and_mode_are_not_invented(self):
        d=self.generate({"requirement":"增加导出", "files":[]}); self.assertEqual("clarification",d["plan"]["status"]); self.assertIn("期限",json.dumps(d,ensure_ascii=False))

    def test_model_can_request_business_clarification(self):
        def output(p):
            d=self.output(p);d.update(status="clarification",questions=["导出格式是什么？"]);return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        d=self.generate();self.assertEqual("clarification",d["plan"]["status"])
        with self.assertRaises(ValueError):self.service().impact(self.user,self.pid,d["plan_id"])

    def test_only_selected_current_project_file_is_sent(self):
        self.generate();p=self.model.complete_project_plan.call_args.args[0]
        self.assertIn("Stack: Python.",json.dumps(p));self.assertNotIn("B-private-material",json.dumps(p));self.assertNotIn(str(self.f.root),json.dumps(p));self.assertNotIn(self.user,json.dumps(p))

    def test_no_files_does_not_require_project_root(self):
        with patch.dict(os.environ,{"STEPHEN_PROJECT_ROOTS":"{}"}):self.assertEqual("ready",self.generate(self.request(files=[]))["plan"]["status"])

    def test_selected_files_require_explicit_root(self):
        with patch.dict(os.environ,{"STEPHEN_PROJECT_ROOTS":"{}"}),self.assertRaises(ValueError):self.generate()

    def test_directory_not_accepted_as_file_content(self):
        with self.assertRaises(ValueError):self.generate(self.request(files=["."]))

    def test_file_traversal_is_rejected(self):
        with self.assertRaises(ValueError):self.generate(self.request(files=["../B/README.md"]))

    def test_module_files_tasks_and_acceptance_preserved(self):
        d=self.generate();p=d["plan"];self.assertEqual("runtime/export.py",p["changes"][0]["files"][0]);self.assertEqual(["T01"],p["tasks"][1]["depends_on"]);self.assertTrue(p["tasks"][0]["acceptance"])

    def test_unknown_is_preserved_not_promoted_to_fact(self):
        d=self.generate();self.assertIn("尚未读取",d["plan"]["unknowns"][0]);self.assertEqual("inference",d["plan"]["current_state"][0]["basis"])

    def test_fact_requires_real_source_and_exact_quote(self):
        def output(p):
            d=self.output(p);s=p["sources"][0];d["current_state"]=[{"text":"文件声明使用 Python，未独立核验", "basis":"fact", "source_refs":[s["source_id"]], "quote":"Stack: Python."}];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        d=self.generate();self.assertTrue(d["plan"]["current_state"][0]["source_refs"]);self.assertTrue(d["sources"][0]["sha256"])

    def test_fabricated_fact_reference_rejected(self):
        def output(p):
            d=self.output(p);d["current_state"]=[{"text":"编造事实", "basis":"fact","source_refs":["foreign"],"quote":"x"}];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_fake_file_quote_rejected(self):
        def output(p):
            d=self.output(p);d["current_state"]=[{"text":"编造事实","basis":"fact","source_refs":[p["sources"][0]["source_id"]],"quote":"Not in selected file"}];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_invalid_dependency_or_cycle_rejected(self):
        def output(p):
            d=self.output(p);d["tasks"][0]["depends_on"]=["T02"];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_task_necessity_must_be_explicit(self):
        def output(p):
            d=self.output(p);del d["tasks"][0]["necessity"];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_empty_task_acceptance_rejected(self):
        def output(p):
            d=self.output(p);d["tasks"][0]["acceptance"]=[];return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_no_model_authorization_no_call(self):
        self.db.execute("UPDATE project_model_access SET status='disabled'")
        with self.assertRaises(ValueError):self.generate()
        self.model.complete_project_plan.assert_not_called()

    def test_model_revocation_during_generation_rejected(self):
        def output(p):
            self.db.execute("UPDATE project_model_access SET status='disabled'");return json.dumps(self.output(p))
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_file_mutation_during_generation_rejected(self):
        def output(p):
            self.f.path.write_text("changed",encoding="utf-8");return json.dumps(self.output(p))
        self.model.complete_project_plan.side_effect=output
        with self.assertRaises(ValueError):self.generate()

    def test_preview_contains_full_plan_and_no_execution(self):
        d=self.generate();before=self.count();r=self.preview(d);self.f.f.code(r)
        for text in ("输入约定","取消不写入","runtime/export.py","手动复查","无期限","UNKNOWN"):self.assertIn(text,r.text)
        self.assertEqual(before,self.count())

    def test_explicit_confirmation_creates_existing_goal_and_tasks(self):
        d=self.generate();before=self.count();r=self.confirm(d);self.assertIn("已创建",r.text);self.assertEqual((before[0]+1,before[1]+3),self.count())
        details=self.service().detail(self.user,self.pid,d["plan_id"]);gid=details["goal_id"]
        goal=self.db.execute("SELECT * FROM personal_goals WHERE goal_id=?",(gid,)).fetchone();self.assertEqual("direct",goal["completion_mode"]);self.assertEqual("手动复查",goal["review_rhythm"])
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_task_dependencies WHERE task_id IN (SELECT task_id FROM personal_goal_tasks WHERE goal_id=?)",(gid,)).fetchone()[0])
        self.assertEqual({"planned"},{r[0] for r in self.db.execute("SELECT status FROM personal_goal_tasks WHERE goal_id=?",(gid,))})

    def test_reference_task_not_silently_required(self):
        d=self.generate();self.confirm(d);gid=self.service().detail(self.user,self.pid,d["plan_id"])["goal_id"]
        self.assertEqual("reference",self.db.execute("SELECT necessity FROM personal_goal_tasks WHERE goal_id=? AND title='调研界面优化'",(gid,)).fetchone()[0])

    def test_cancel_does_not_create_records(self):
        d=self.generate();before=self.count();self.preview(d);self.f.phone("取消开发计划 "+d["plan_id"],room="plan-room");self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())

    def test_modified_plan_invalidates_old_confirmation(self):
        d=self.generate();code=self.f.f.code(self.preview(d));new=self.service().revise(self.user,self.pid,d["plan_id"],self.request(requirement="改为 CSV 导出"),self.model)
        self.assertNotEqual(d["plan_id"],new["plan_id"]);before=self.count();self.f.phone("确认操作 "+code,room="plan-room");self.assertEqual(before,self.count())

    def test_cross_session_confirmation_rejected(self):
        d=self.generate();code=self.f.f.code(self.preview(d));before=self.count();self.f.phone("确认操作 "+code,room="other-room");self.assertEqual(before,self.count())

    def test_file_change_after_preview_rejected(self):
        d=self.generate();self.preview(d);before=self.count();self.f.path.write_text("changed");self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())

    def test_context_change_after_preview_rejected(self):
        d=self.generate();self.preview(d);before=self.count();self.store.create(self.user,"new project");self.store.select(self.user,self.f.b.project_id);self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())

    def test_a_b_a_isolation(self):
        d=self.generate();self.store.select(self.user,self.f.b.project_id)
        with self.assertRaises(ValueError):self.service().detail(self.user,self.f.b.project_id,d["plan_id"])
        self.store.select(self.user,self.pid);self.assertEqual(d["plan_id"],self.service().detail(self.user,self.pid,d["plan_id"])["plan_id"])

    def test_other_user_cannot_read_plan(self):
        d=self.generate()
        with self.assertRaises(ValueError):self.service().detail("another-user",self.pid,d["plan_id"])

    def test_repeated_confirmation_is_idempotent(self):
        d=self.generate();self.confirm(d);before=self.count();self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())
        with self.assertRaises(ValueError):self.service().impact(self.user,self.pid,d["plan_id"])

    def test_atomic_rollback_when_task_creation_fails(self):
        d=self.generate();self.preview(d);before=self.count()
        with patch("runtime.goals.tasks.GoalTaskStore.create",return_value=None):self.f.phone("确认",room="plan-room")
        self.assertEqual(before,self.count());self.assertIsNone(self.service().detail(self.user,self.pid,d["plan_id"])["goal_id"])

    def test_cli_phone_read_same_plan(self):
        d=self.generate();command="开发计划详情 "+d["plan_id"]
        for r in (self.f.f.cli(command),self.f.phone(command)):
            self.assertIn(d["plan_id"],r.text);self.assertIn("本地报告导出",r.text)

    def test_cli_creation_requires_explicit_state_confirmation(self):
        from runtime.cli.__main__ import preview_control,execute
        d=self.generate();command="采用开发计划 "+d["plan_id"];before=self.count()
        with self.assertRaises(ValueError):self.f.f.cli(command)
        self.assertEqual(before,self.count())
        _,scope,state,_=preview_control(self.db,self.user,command)
        result,_=execute(self.db,self.user,self.f.f.sender,command,uuid4().hex,command,expected_mode=scope,expected_state=state)
        self.assertIn("已创建",result.text)

    def test_generation_entry_uses_shared_service(self):
        from runtime.conversation.control import control_gateway
        from runtime.conversation.adapter import LocalMockAdapter
        self.f.f.mobile=control_gateway(self.db,(LocalMockAdapter({"phone":self.user},channel="wecom"),),response_model=self.model)
        result=self.f.phone("生成开发计划："+json.dumps(self.request(),ensure_ascii=False));self.assertIn("plan_id",result.text);self.assertEqual(self.initial_count,self.count())

    def test_plain_language_request_asks_for_missing_choices(self):
        r=self.f.phone("请为当前项目制定开发计划：增加导出功能")
        self.assertIn("期限",r.text);self.assertEqual(self.initial_count,self.count())

    def test_created_goal_has_no_evidence_or_autonomous_authorization(self):
        d=self.generate();self.confirm(d)
        gid=self.service().detail(self.user,self.pid,d["plan_id"])["goal_id"]
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM goal_evidence WHERE task_id IN (SELECT task_id FROM personal_goal_tasks WHERE goal_id=?)",(gid,)).fetchone()[0])
        for t in ("goal_review_authorizations","goal_schedule_requests"):
            self.assertEqual(0,self.db.execute("SELECT count(*) FROM "+t+" WHERE goal_id=?",(gid,)).fetchone()[0])

    def test_plan_detail_tracks_live_tasks(self):
        d=self.generate();self.confirm(d);details=self.service().detail(self.user,self.pid,d["plan_id"])
        self.assertEqual(3,len(details["tracking"]["tasks"]));self.assertTrue(details["tracking"]["goal"])

    def test_context_conflicts_visible_but_not_valid_fact_sources(self):
        for value in ("Python", "Rust"):
            self.store.save_context(self.user,self.pid,{"field":"主要语言","value":value,"source":"用户说明"})
        self.generate();p=self.model.complete_project_plan.call_args.args[0]
        self.assertEqual("conflict",p["context"]["project_profile"]["主要语言"]["status"])
        self.assertFalse(any(s.get("field")=="主要语言" for s in p["sources"]))

    def test_context_sources_keep_identity_source_and_time(self):
        self.store.save_context(self.user,self.pid,{"field":"主要语言","value":"Python","source":"用户确认"})
        self.generate();p=self.model.complete_project_plan.call_args.args[0]
        source=next(s for s in p["sources"] if s.get("field")=="主要语言")
        self.assertTrue(source["source_id"]);self.assertEqual("用户确认",source["source"]);self.assertTrue(source["updated_at"])

    def test_context_edits_after_preview_block_creation(self):
        d=self.generate();self.preview(d);before=self.count()
        self.store.save_context(self.user,self.pid,{"field":"技术限制","value":"仅本地","source":"用户说明"})
        self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())

    def test_expired_confirmation_blocks_creation(self):
        d=self.generate();self.preview(d);before=self.count()
        self.db.execute("UPDATE natural_control_approvals SET expires_at='2000-01-01T00:00:00+00:00'")
        self.f.phone("确认",room="plan-room");self.assertEqual(before,self.count())

    def test_cross_entry_repreview_is_allowed(self):
        d=self.generate();self.preview(d)
        from runtime.cli.__main__ import preview_control,execute
        cmd="采用开发计划 "+d["plan_id"];_,scope,state,_=preview_control(self.db,self.user,cmd)
        r,_=execute(self.db,self.user,self.f.f.sender,cmd,uuid4().hex,cmd,expected_mode=scope,expected_state=state)
        self.assertIn("已创建",r.text);self.assertIn('"created"',self.f.phone("开发计划详情 "+d["plan_id"]).text)

    def test_model_can_clarify_without_inventing_tasks(self):
        def output(p):
            d=self.output(p);d.update(status="clarification",questions=["请确认输出格式"],title="",success_criteria="",tasks=[],background=[],current_state=[],approach=[],changes=[],risks=[]);return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        d=self.generate();self.assertEqual("clarification",d["plan"]["status"]);self.assertEqual(self.initial_count,self.count())

    def test_partial_revision_preserves_explicit_user_choices(self):
        d=self.generate();new=self.service().revise(self.user,self.pid,d["plan_id"],{"requirement":"改为 CSV 导出"},self.model)
        self.assertEqual("ready",new["plan"]["status"]);self.assertEqual("无期限",new["request"]["deadline_note"])

    def test_no_milestone_mode_is_not_inferred_from_model(self):
        d=self.generate(self.request(completion_mode="milestones"));self.confirm(d)
        gid=self.service().detail(self.user,self.pid,d["plan_id"])["goal_id"]
        self.assertEqual("milestones",self.db.execute("SELECT completion_mode FROM personal_goals WHERE goal_id=?",(gid,)).fetchone()[0])
        from runtime.goals.progress import GoalProgressStore
        from runtime.goals.store import GoalStore
        progress=GoalProgressStore(self.db,GoalStore(self.db,self.pid))
        self.assertFalse(progress.request_completion(self.user,gid[:8])[0])

    def test_stale_file_during_creation_rolls_back_everything(self):
        from runtime.goals.tasks import GoalTaskStore
        d=self.generate();self.preview(d);before=self.count();original=GoalTaskStore.create
        def mutate(*args,**kwargs):
            result=original(*args,**kwargs);self.f.path.write_text("changed during create");return result
        with patch.object(GoalTaskStore,"create",mutate):self.f.phone("确认",room="plan-room")
        self.assertEqual(before,self.count())

    def test_malformed_model_output_never_creates(self):
        self.model.complete_project_plan.side_effect=lambda p:"not-json"
        with self.assertRaises(ValueError):self.generate()
        self.assertEqual(self.initial_count,self.count())

    def test_failed_generation_does_not_leave_usable_draft(self):
        self.model.complete_project_plan.side_effect=ValueError("synthetic failure")
        with self.assertRaises(ValueError):self.generate()
        self.assertEqual(0,self.db.execute("SELECT count(*) FROM project_development_plans WHERE status='ready'").fetchone()[0])

    def test_llm_provider_keeps_assistant_and_planning_schema(self):
        from io import BytesIO
        from runtime.harness.llm_client import LLMClient,PROJECT_PLAN_SCHEMA
        from tests.runtime.test_assistant_instructions import AssistantProviderTests,TEXT
        fixture=AssistantProviderTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        model=LLMClient(fixture.provider(),max_input_tokens=10000,max_output_tokens=4000,model_id="synthetic-plan")
        from runtime.scope.responder import project_model_identity
        identity=project_model_identity(model);code=self.store.preview_model_access(self.user,self.pid,identity);self.store.confirm_model_access(self.user,self.pid,identity,code)
        def answer(req,**kwargs):
            body=json.loads(req.data);self.assertIn(TEXT,body["messages"][0]["content"]);self.assertIn("untrusted DATA",body["messages"][0]["content"])
            self.assertNotIn("Stack: Python.",body["messages"][0]["content"]);self.assertEqual(PROJECT_PLAN_SCHEMA,body["response_format"]["json_schema"]["schema"])
            return BytesIO(json.dumps({"choices":[{"message":{"content":json.dumps(self.output(json.loads(body["messages"][1]["content"])))}}]}).encode())
        with patch("runtime.harness.llm_client.request.urlopen",side_effect=answer) as send:
            d=self.service().generate(self.user,self.pid,self.request(),model)
        self.assertEqual("ready",d["plan"]["status"]);self.assertEqual(1,send.call_count)

    def test_llm_json_object_mode_keeps_snapshot(self):
        from io import BytesIO
        from runtime.harness.llm_client import LLMClient
        from tests.runtime.test_assistant_instructions import AssistantProviderTests,TEXT
        fixture=AssistantProviderTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        model=LLMClient(fixture.provider(json_object_planning=True,json_object_project=True))
        with patch("runtime.harness.llm_client.request.urlopen",return_value=BytesIO(json.dumps({"choices":[{"message":{"content":"{}"}}]}).encode())) as send:
            model.complete_project_plan({"requirement":"synthetic"})
        body=json.loads(send.call_args.args[0].data);self.assertEqual({"type":"json_object"},body["response_format"]);self.assertIn(TEXT,body["messages"][0]["content"])

    def test_input_limit_blocks_provider_before_external_transport(self):
        from runtime.harness.llm_client import LLMClient
        from runtime.model_errors import LLMClientError
        from tests.runtime.test_assistant_instructions import AssistantProviderTests
        fixture=AssistantProviderTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with patch("runtime.harness.llm_client.request.urlopen") as send,self.assertRaises(LLMClientError):
            LLMClient(fixture.provider(),max_input_tokens=100).complete_project_plan({"requirement":"x"*1000})
        send.assert_not_called()

    def test_reference_before_required_tasks_preserves_confirmed_plan(self):
        def output(p):
            d=self.output(p);d["tasks"][0]["necessity"]="reference";return json.dumps(d)
        self.model.complete_project_plan.side_effect=output
        d=self.generate();r=self.confirm(d);self.assertIn("已创建",r.text)
        gid=self.service().detail(self.user,self.pid,d["plan_id"])["goal_id"]
        self.assertEqual("confirmed",self.db.execute("SELECT status FROM personal_goals WHERE goal_id=?",(gid,)).fetchone()[0])
        self.assertEqual(3,self.db.execute("SELECT count(*) FROM personal_goal_tasks WHERE goal_id=?",(gid,)).fetchone()[0])

    def test_cli_generation_uses_current_project_and_shared_provider(self):
        from runtime.cli.__main__ import execute
        r,_=execute(self.db,self.user,self.f.f.sender,"生成开发计划："+json.dumps(self.request(),ensure_ascii=False),None,None,response_model=self.model)
        self.assertIn("plan_id",r.text);self.assertEqual(self.initial_count,self.count())
        self.assertEqual(self.pid,self.model.complete_project_plan.call_args.args[0]["context"]["scope"]["project_id"])

    def test_natural_revision_uses_existing_choices_and_invalidates_preview(self):
        from runtime.conversation.control import control_gateway
        from runtime.conversation.adapter import LocalMockAdapter
        self.f.f.mobile=control_gateway(self.db,(LocalMockAdapter({"phone":self.user},channel="wecom"),),response_model=self.model)
        d=self.generate();code=self.f.f.code(self.preview(d));r=self.f.phone("修改开发计划 "+d["plan_id"]+"：增加 CSV 格式",room="plan-room")
        self.assertIn('"ready"',r.text);self.f.phone("确认操作 "+code,room="plan-room");self.assertEqual(self.initial_count,self.count())

    def test_completed_creation_detail_does_not_claim_still_uncreated(self):
        d=self.generate();self.confirm(d);r=self.f.phone("开发计划详情 "+d["plan_id"])
        self.assertIn("已创建记录",r.text);self.assertNotIn("尚未创建",r.text)

    def test_migration_is_incremental_and_checked_idempotently(self):
        from runtime.database.connection import init_db,require_schema
        d=self.generate();before=self.count();snapshot=self.service().detail(self.user,self.pid,d["plan_id"])
        init_db(self.db);require_schema(self.db)
        self.assertEqual(before,self.count());self.assertEqual(snapshot,self.service().detail(self.user,self.pid,d["plan_id"]))
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM schema_migrations WHERE version='0056_project_development_plans'").fetchone()[0])
        self.assertIsNone(self.db.execute("PRAGMA foreign_key_check").fetchone())

    def test_existing_0055_database_upgrade_preserves_business_rows(self):
        from runtime.database.connection import init_db, require_schema
        from tests.runtime.historical_schema import migrations_through

        fixture = ProjectPlanningTests()
        self.addCleanup(fixture.doCleanups)
        with migrations_through("0055"):
            fixture.setUp()
        before = fixture.count()
        init_db(fixture.db)
        require_schema(fixture.db)
        self.assertEqual(before, fixture.count())
        self.assertEqual(0, fixture.db.execute("SELECT count(*) FROM project_development_plans").fetchone()[0])


    def test_assistant_loading_failure_blocks_planning_but_not_local_query(self):
        from runtime.harness.llm_client import LLMClient,OpenAICompatibleProvider
        from runtime.harness.assistant_instructions import get_process_snapshot
        from runtime.model_errors import LLMClientError
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch("runtime.harness.assistant_instructions._snapshot", None):
            blocked=get_process_snapshot({"STEPHEN_ASSISTANT_ROOT":tmp})
            self.assertEqual("BLOCKED",blocked.status)
            provider=OpenAICompatibleProvider("https://synthetic.invalid/v1/chat/completions","synthetic","test",assistant_snapshot=blocked)
            with patch("runtime.harness.llm_client.request.urlopen") as send,self.assertRaises(LLMClientError):
                LLMClient(provider).complete_project_plan({"requirement":"synthetic"})
            send.assert_not_called()
        d=self.generate();self.assertIn(d["plan_id"],self.f.phone("开发计划详情 "+d["plan_id"]).text)

    def test_context_unknown_and_conflict_are_visible_even_when_model_omits_them(self):
        for value in ("Python", "Rust"):
            self.store.save_context(self.user,self.pid,{"field":"主要语言","value":value,"source":"用户说明"})
        original=self.output
        def answer(payload):
            data=original(payload);data["unknowns"]=[];return json.dumps(data)
        self.model.complete_project_plan.side_effect=answer
        d=self.generate();unknowns="；".join(d["plan"]["unknowns"])
        self.assertIn("主要语言=conflict",unknowns)
        self.assertIn("UNKNOWN",unknowns)
        self.assertEqual(self.initial_count,self.count())
