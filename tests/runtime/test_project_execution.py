"""R4-MVP-5: temporary projects and explicit one-Task execution only."""
import json
import os
import sys
import unittest
from unittest.mock import patch

from runtime.conversation.control_approval import ControlApproval
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from tests.runtime.test_project_planning import ProjectPlanningTests


class ProjectExecutionTests(unittest.TestCase):
    def setUp(self):
        self.f = ProjectPlanningTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.db, self.user, self.store, self.pid = self.f.db, self.f.user, self.f.store, self.f.pid
        self.root = self.f.f.root
        d = self.f.generate(); self.plan_id = d["plan_id"]
        created = self.f.service().apply(self.user, self.pid, self.plan_id)
        self.task = created["task_ids"]["T01"]
        self.goal = created["goal_id"]
        self.phone("当前项目上下文")
        self.session = self.db.execute("SELECT session_id FROM harness_sessions WHERE user_ref=? ORDER BY rowid DESC", (self.user,)).fetchone()[0]

    def service(self):
        from runtime.scope.task_execution import ProjectTaskExecution
        return ProjectTaskExecution(self.store)

    def phone(self, text, room="execution-room"):
        return self.f.f.phone(text, room=room)

    def spec(self, **changes):
        return dict({"reads": ["README.md"], "writes": [{"path": "result.py", "content": "answer = 42\n"}], "tests": [], "steps": ["读取选中文件", "写入交付物", "交付人工验收"], "deliverables": ["result.py"], "verification": "检查文件与验收标准"}, **changes)

    def prepare(self, **changes):
        return self.service().prepare(self.user, self.session, self.pid, self.task, self.spec(**changes))

    def run_draft(self, draft):
        service = self.service()
        approval = ControlApproval(self.db)
        preview = approval.preview(self.session, self.user, "执行项目任务 " + draft["execution_id"], self.pid, canonical=True)
        if preview is None: raise ValueError("preview unavailable")
        code, _ = preview
        command, error = approval.claim(self.session, self.user, code)
        self.assertIsNone(error)
        return service.execute(self.user, self.session, self.pid, draft["execution_id"])

    def test_unapproved_preview_does_not_write(self):
        d=self.prepare(); self.assertEqual("ready", d["status"]); self.assertFalse((self.root/"result.py").exists())
        with self.assertRaises(ValueError): self.service().execute(self.user,self.session,self.pid,d["execution_id"])

    def test_goal_plan_approval_is_not_execution_approval(self):
        d=self.prepare(); self.assertEqual("planned",GoalTaskStore(self.db,GoalStore(self.db,self.pid)).get(self.user,self.task[:8]).status)
        self.assertFalse((self.root/"result.py").exists())

    def test_confirmed_execution_creates_file_and_pending_evidence(self):
        d=self.run_draft(self.prepare()); self.assertEqual("succeeded",d["status"])
        self.assertEqual("answer = 42\n",(self.root/"result.py").read_text())
        e=self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?",(d["evidence_id"],)).fetchone()
        self.assertEqual("pending_verification",e["evidence_type"]);self.assertEqual(0,e["valid"])
        self.assertIn(d["execution_id"],e["source_ref"])

    def test_execution_does_not_accept_task_or_goal(self):
        self.run_draft(self.prepare());t=GoalTaskStore(self.db,GoalStore(self.db,self.pid))
        self.assertEqual("in_progress",t.get(self.user,self.task[:8]).status)
        self.assertIsNotNone(t.complete(self.user,self.task[:8])[1])
        self.assertFalse(GoalStore(self.db,self.pid).is_completed(self.goal))

    def test_dependency_must_be_valid_before_preview(self):
        self.task=self.f.service().detail(self.user,self.pid,self.plan_id)["task_ids"]["T02"]
        with self.assertRaises(ValueError):self.prepare()

    def test_unknown_project_root_rejected(self):
        with patch.dict(os.environ,{"STEPHEN_PROJECT_ROOTS":"{}"}),self.assertRaisesRegex(ValueError,"UNKNOWN"):self.prepare()

    def test_parent_traversal_rejected(self):
        with self.assertRaises(ValueError):self.prepare(writes=[{"path":"../escape.py","content":"x"}])

    def test_absolute_path_rejected(self):
        with self.assertRaises(ValueError):self.prepare(writes=[{"path":str(self.root/"x.py"),"content":"x"}])

    def test_sensitive_and_binary_paths_rejected(self):
        for path in [".git/config",".env","data.sqlite3","x.exe"]:
            with self.subTest(path=path),self.assertRaises(ValueError):self.prepare(writes=[{"path":path,"content":"x"}])

    def test_missing_parent_not_created_silently(self):
        with self.assertRaises(ValueError):self.prepare(writes=[{"path":"missing/x.py","content":"x"}])
        self.assertFalse((self.root/"missing").exists())

    def test_symlink_escape_rejected(self):
        from runtime.scope import files
        with patch.object(files,"_no_redirect",side_effect=ValueError("redirect")),self.assertRaises(ValueError):self.prepare()

    def test_read_file_changed_since_preview_stops_before_write(self):
        d=self.prepare();(self.root/"README.md").write_text("changed")
        with self.assertRaises(ValueError):self.run_draft(d)
        self.assertFalse((self.root/"result.py").exists())

    def test_existing_target_changed_since_preview_rejected(self):
        (self.root/"result.py").write_text("old");d=self.prepare();(self.root/"result.py").write_text("other")
        with self.assertRaises(ValueError):self.run_draft(d)
        self.assertEqual("other",(self.root/"result.py").read_text())

    def test_new_target_created_by_other_actor_rejected(self):
        d=self.prepare();(self.root/"result.py").write_text("other")
        with self.assertRaises(ValueError):self.run_draft(d)

    def test_cross_session_confirm_is_rejected(self):
        d=self.prepare();self.phone("执行项目任务 "+d["execution_id"])
        r=self.phone("确认",room="another-room");self.assertFalse((self.root/"result.py").exists())
        self.assertEqual("waiting_input",r.status)

    def test_cross_project_query_rejected(self):
        d=self.prepare();self.store.select(self.user,self.f.f.b.project_id)
        with self.assertRaises(ValueError):self.service().detail(self.user,self.f.f.b.project_id,d["execution_id"])

    def test_expired_approval_cannot_execute(self):
        d=self.prepare();self.phone("执行项目任务 "+d["execution_id"])
        self.db.execute("UPDATE natural_control_approvals SET expires_at='2000-01-01T00:00:00+00:00'")
        self.phone("确认");self.assertFalse((self.root/"result.py").exists())

    def test_pause_before_execution_rejects_authorization(self):
        d=self.prepare();GoalStore(self.db,self.pid).pause(self.user,self.goal[:8])
        with self.assertRaises(ValueError):self.run_draft(d)

    def test_duplicate_confirmation_never_replays(self):
        d=self.prepare();self.run_draft(d)
        with self.assertRaises(ValueError):self.service().execute(self.user,self.session,self.pid,d["execution_id"])
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_progress_evidence WHERE source_ref LIKE ?",('%'+d["execution_id"]+'%',)).fetchone()[0])

    def test_cancel_draft_never_writes(self):
        d=self.prepare();self.service().cancel(self.user,self.pid,d["execution_id"])
        with self.assertRaises(ValueError):self.run_draft(d)
        self.assertFalse((self.root/"result.py").exists())

    def test_new_preview_supersedes_old_execution(self):
        old=self.prepare();self.prepare(writes=[{"path":"other.py","content":"x"}])
        with self.assertRaises(ValueError):self.run_draft(old)

    def test_full_impact_contains_contents_tests_task_and_plan_version(self):
        d=self.prepare();text=self.service().impact(self.user,self.pid,d["execution_id"])
        for value in [self.task,self.plan_id,"answer = 42","verification","README.md"]:self.assertIn(value,text)

    def test_partial_failure_preserves_actual_changes_and_stops(self):
        d=self.prepare(writes=[{"path":"result.py","content":"first"},{"path":"second.py","content":"second"}])
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        original=ProjectLocalAdapter.execute
        def failed(adapter,request):
            if request.arguments.get("path")=="second.py":raise OSError("synthetic disk failure")
            return original(adapter,request)
        with patch.object(ProjectLocalAdapter,"execute",failed):r=self.run_draft(d)
        self.assertEqual("failed",r["status"]);self.assertEqual("first",(self.root/"result.py").read_text());self.assertFalse((self.root/"second.py").exists())
        self.assertTrue(r["result"]["changes"]);self.assertTrue(r["result"]["error"])

    def test_test_failure_recorded_without_task_acceptance(self):
        (self.root/"test_sample.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_x(self): self.fail('expected failure')\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_sample"],"timeout_seconds":5}]))
        self.assertEqual("failed",r["status"]);self.assertEqual(1,r["result"]["tests"][0]["exit_code"])
        self.assertIn("expected failure",r["result"]["tests"][0]["output"])

    def test_real_local_unittest_success_and_log(self):
        (self.root/"test_sample.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_x(self): self.assertEqual(42,__import__('result').answer)\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_sample"],"timeout_seconds":5}]))
        self.assertEqual("succeeded",r["status"]);self.assertEqual(0,r["result"]["tests"][0]["exit_code"])
        self.assertIn("OK",r["result"]["tests"][0]["output"])

    def test_shell_and_network_commands_rejected(self):
        for argv in [["cmd","/c","echo x"],["python","-c","print(1)"],["curl","example.invalid"]]:
            with self.subTest(argv=argv),self.assertRaises(ValueError):self.prepare(tests=[{"argv":argv,"timeout_seconds":5}])

    def test_child_network_is_denied_and_not_retried(self):
        (self.root/"test_network.py").write_text("import unittest,socket\nclass T(unittest.TestCase):\n def test_x(self): socket.create_connection(('127.0.0.1',9))\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_network"],"timeout_seconds":5}]))
        self.assertEqual("failed",r["status"]);self.assertIn("denied",r["result"]["tests"][0]["output"])

    def test_cli_phone_read_same_execution(self):
        d=self.run_draft(self.prepare());cmd="项目任务执行详情 "+d["execution_id"]
        self.assertIn(d["execution_id"],self.phone(cmd).text)
        self.assertIn(d["execution_id"],self.f.f.f.cli(cmd).text)

    def test_phone_prepare_preview_confirm_closed_loop(self):
        r=self.phone("准备项目任务 "+self.task+"："+json.dumps(self.spec(),ensure_ascii=False))
        self.assertIn("execution_id",r.text);d=json.loads(r.text.split("\n")[0])
        p=self.phone("执行项目任务 "+d["execution_id"]);self.f.f.f.code(p)
        self.assertFalse((self.root/"result.py").exists());r=self.phone("确认")
        self.assertIn("succeeded",r.text);self.assertTrue((self.root/"result.py").exists())

    def test_model_generation_uses_current_project_selected_files(self):
        from unittest.mock import Mock
        from runtime.harness.llm_client import LLMClient
        from runtime.goals.execution import ProviderReply
        from runtime.scope.responder import project_model_identity
        provider=Mock(endpoint="",model="",api_key="")
        provider.cost_bound.return_value={"amount":"0.03","currency":"USD","basis":"synthetic tariff"}
        provider.complete.return_value=ProviderReply(json.dumps(self.spec()),cost="0.02",currency="USD",usage={"total_tokens":20})
        model=LLMClient(provider,max_input_tokens=20000,max_output_tokens=4000,provider_id="synthetic",model_id="synthetic")
        identity=project_model_identity(model)
        code=self.store.preview_model_access(self.user,self.pid,identity)
        self.store.confirm_model_access(self.user,self.pid,identity,code)
        request={"files":["README.md"],"instruction":"实现交付物"}
        draft=self.service().preview_budget(self.user,self.session,self.pid,self.task,request,model,
            {"max_calls":1,"auto_retries":0,"max_cost":"0.10","cost_per_call":"0.05","currency":"USD"})
        command="确认项目任务预算 "+draft["budget_id"]
        approval=ControlApproval(self.db)
        code,_=approval.preview(self.session,self.user,command,self.pid,canonical=True)
        self.assertIsNone(approval.claim(self.session,self.user,code)[1])
        self.service().confirm_budget(self.user,self.session,self.pid,draft["budget_id"])
        d=self.service().prepare(self.user,self.session,self.pid,self.task,request,model)
        data=provider.complete.call_args.args[0]
        self.assertIn("Stack: Python",json.dumps(data));self.assertNotIn("B-private-material",json.dumps(data))
        self.assertEqual("ready",d["status"]);self.assertFalse((self.root/"result.py").exists())

    def test_model_authorization_required_for_generation(self):
        self.db.execute("UPDATE project_model_access SET status='disabled'")
        with self.assertRaises(ValueError):self.service().prepare(self.user,self.session,self.pid,self.task,{"files":[],"instruction":"执行"},self.f.model)
        self.f.model.complete_project_execution.assert_not_called()

    def test_a_b_a_keeps_draft_scope(self):
        d=self.prepare();self.store.select(self.user,self.f.f.b.project_id)
        with self.assertRaises(ValueError):self.service().detail(self.user,self.pid,d["execution_id"])
        self.store.select(self.user,self.pid);self.assertEqual(self.task,self.service().detail(self.user,self.pid,d["execution_id"])["task_id"])

    def test_short_task_id_supported(self):
        d=self.service().prepare(self.user,self.session,self.pid,self.task[:8],self.spec())
        self.assertEqual(self.task,d["task_id"])

    def test_preview_contains_goal_task_criteria_and_dependencies(self):
        d=self.prepare()
        self.assertEqual(self.task,d["task"]["task_id"])
        self.assertTrue(d["task"]["success_criteria"])
        self.assertEqual(self.goal,d["goal"]["goal_id"])
        self.assertEqual([],d["prerequisites"])

    def test_pending_result_requires_separate_manual_resolution(self):
        from runtime.goals.progress import GoalProgressStore
        d=self.run_draft(self.prepare());progress=GoalProgressStore(self.db,GoalStore(self.db,self.pid))
        self.assertFalse(progress.request_completion(self.user,self.goal[:8])[0])
        self.assertTrue(progress.acknowledge_pending(self.user,d["evidence_id"][:8],"已人工查看执行材料，仍待Task验收"))
        e=self.db.execute("SELECT * FROM goal_progress_evidence WHERE evidence_id=?",(d["evidence_id"],)).fetchone()
        self.assertEqual(0,e["valid"]);self.assertIsNotNone(e["resolved_at"])
        self.assertFalse(progress.request_completion(self.user,self.goal[:8])[0])

    def test_cli_actual_execution_reuses_confirmation_without_outer_transaction(self):
        from runtime.cli.__main__ import execute,preview_control
        self.f.f.f.cli("当前项目上下文")
        session=self.db.execute("SELECT session_id FROM harness_sessions WHERE user_ref=? ORDER BY rowid DESC",(self.user,)).fetchone()[0]
        d=self.service().prepare(self.user,session,self.pid,self.task,self.spec())
        cmd="执行项目任务 "+d["execution_id"];_,scope,state,_=preview_control(self.db,self.user,cmd)
        r=execute(self.db,self.user,self.f.f.f.sender,cmd,"exec-cli-0001",cmd,expected_mode=scope,expected_state=state)[0]
        self.assertIn("succeeded",r.text);self.assertTrue((self.root/"result.py").exists())
        r=execute(self.db,self.user,self.f.f.f.sender,cmd,"exec-cli-0001",cmd,expected_mode=scope,expected_state=state)[0]
        self.assertEqual(1,self.db.execute("SELECT count(*) FROM goal_progress_evidence WHERE source_ref LIKE ?",('%'+d["execution_id"]+'%',)).fetchone()[0])

    def test_execution_rejects_uncommitted_outer_transaction(self):
        from runtime.database.repositories import transaction
        d=self.prepare()
        with transaction(self.db),self.assertRaises(ValueError):self.service().execute(self.user,self.session,self.pid,d["execution_id"])
        self.assertFalse((self.root/"result.py").exists())

    def test_crash_admission_commits_and_never_replays(self):
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        d=self.prepare()
        with patch.object(ProjectLocalAdapter,"execute",side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):self.run_draft(d)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual("running",self.service().detail(self.user,self.pid,d["execution_id"])["status"])
        with self.assertRaises(ValueError):self.service().execute(self.user,self.session,self.pid,d["execution_id"])
        self.assertIn("UNKNOWN",self.service().detail(self.user,self.pid,d["execution_id"])["recovery"])

    def test_running_task_blocks_second_task_without_writes(self):
        d=self.prepare();self.db.execute("UPDATE project_task_executions SET status='running' WHERE execution_id=?",(d["execution_id"],))
        other=self.prepare(writes=[{"path":"other.py","content":"x"}])
        with self.assertRaises(ValueError):self.run_draft(other)
        self.assertFalse((self.root/"other.py").exists())

    def test_stop_after_pause_between_file_actions(self):
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        original=ProjectLocalAdapter.execute
        def pause(adapter,request):
            result=original(adapter,request)
            GoalStore(self.db,self.pid).pause(self.user,self.goal[:8])
            return result
        d=self.prepare(writes=[{"path":"result.py","content":"first"},{"path":"second.py","content":"second"}])
        with patch.object(ProjectLocalAdapter,"execute",pause):r=self.run_draft(d)
        self.assertEqual("failed",r["status"]);self.assertTrue((self.root/"result.py").exists());self.assertFalse((self.root/"second.py").exists())

    def test_stop_after_authorization_revoked_between_actions(self):
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        original=ProjectLocalAdapter.execute
        def revoke(adapter,request):
            result=original(adapter,request)
            self.db.execute("UPDATE natural_control_approvals SET status='expired'")
            return result
        d=self.prepare(writes=[{"path":"result.py","content":"first"},{"path":"second.py","content":"second"}])
        with patch.object(ProjectLocalAdapter,"execute",revoke):r=self.run_draft(d)
        self.assertEqual("failed",r["status"]);self.assertFalse((self.root/"second.py").exists())

    def test_stop_after_read_file_changes_during_execution(self):
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        original=ProjectLocalAdapter.execute
        def changed(adapter,request):
            result=original(adapter,request);(self.root/"README.md").write_text("changed")
            return result
        d=self.prepare(writes=[{"path":"result.py","content":"first"},{"path":"second.py","content":"second"}])
        with patch.object(ProjectLocalAdapter,"execute",changed):r=self.run_draft(d)
        self.assertEqual("failed",r["status"]);self.assertFalse((self.root/"second.py").exists())

    def test_plan_modified_after_preview_rejected(self):
        d=self.prepare();self.db.execute("UPDATE project_development_plans SET plan_json=replace(plan_json,'导出','修改') WHERE plan_id=?",(self.plan_id,))
        # Change even when the synthetic plan did not contain that word.
        self.db.execute("UPDATE project_development_plans SET request_json=request_json || ' ' WHERE plan_id=?",(self.plan_id,))
        with self.assertRaises(ValueError):self.run_draft(d)
        self.assertFalse((self.root/"result.py").exists())

    def test_unknown_deadline_requires_confirmation(self):
        self.db.execute("UPDATE personal_goals SET deadline_note='下周某天' WHERE goal_id=?",(self.goal,))
        with self.assertRaises(ValueError):self.prepare()

    def test_expired_deadline_rejected(self):
        self.db.execute("UPDATE personal_goals SET deadline_note='2020-01-01T00:00:00+00:00' WHERE goal_id=?",(self.goal,))
        with self.assertRaises(ValueError):self.prepare()

    def test_deadline_crossed_during_execution_stops_next_action(self):
        from datetime import datetime,timedelta,timezone
        from runtime.scope import task_execution
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        clock=[datetime.now(timezone.utc)]
        self.db.execute("UPDATE personal_goals SET deadline_note=? WHERE goal_id=?",((clock[0]+timedelta(seconds=1)).isoformat(),self.goal))
        original=ProjectLocalAdapter.execute
        def crossed(adapter,request):
            result=original(adapter,request);clock[0]+=timedelta(seconds=2);return result
        with patch.object(task_execution,"_now",side_effect=lambda:clock[0]):
            d=self.prepare(writes=[{"path":"result.py","content":"first"},{"path":"second.py","content":"second"}])
            with patch.object(ProjectLocalAdapter,"execute",crossed):r=self.run_draft(d)
        self.assertEqual("failed",r["status"]);self.assertFalse((self.root/"second.py").exists())

    def test_local_test_timeout_recorded(self):
        (self.root/"test_slow.py").write_text("import unittest,time\nclass T(unittest.TestCase):\n def test_x(self): time.sleep(3)\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_slow"],"timeout_seconds":1}]))
        self.assertEqual("failed",r["status"]);self.assertEqual("timeout",r["result"]["tests"][0]["reason"])

    def test_test_cannot_write_unpreviewed_file(self):
        (self.root/"test_write.py").write_text("import unittest,pathlib\nclass T(unittest.TestCase):\n def test_x(self): pathlib.Path('unapproved.py').write_text('oops')\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_write"],"timeout_seconds":5}]))
        self.assertEqual("failed",r["status"]);self.assertFalse((self.root/"unapproved.py").exists());self.assertIn("denied",r["result"]["tests"][0]["output"])

    def test_empty_test_suite_is_not_success(self):
        (self.root/"test_empty.py").write_text("# no tests\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_empty"],"timeout_seconds":5}]))
        self.assertEqual("failed",r["status"]);self.assertEqual(0,r["result"]["tests"][0]["counts"]["executed"])

    def test_new_migration_repeat_preserves_execution_and_evidence(self):
        from runtime.database.connection import init_db,require_schema
        d=self.run_draft(self.prepare());before=self.service().detail(self.user,self.pid,d["execution_id"])
        init_db(self.db);require_schema(self.db)
        self.assertEqual(before,self.service().detail(self.user,self.pid,d["execution_id"]))
        self.assertIsNone(self.db.execute("PRAGMA foreign_key_check").fetchone())

    def test_existing_0056_upgrade_preserves_task_and_plan(self):
        from runtime.database.connection import init_db, require_schema
        from tests.runtime.historical_schema import migrations_through

        fixture = ProjectPlanningTests()
        self.addCleanup(fixture.doCleanups)
        with migrations_through("0056"):
            fixture.setUp()
            plan_id = fixture.generate()["plan_id"]
            fixture.service().apply(fixture.user, fixture.pid, plan_id)
        before = fixture.count()
        plan = fixture.service().detail(fixture.user, fixture.pid, plan_id)
        init_db(fixture.db)
        require_schema(fixture.db)
        self.assertEqual(before, fixture.count())
        self.assertEqual(plan, fixture.service().detail(fixture.user, fixture.pid, plan_id))
        self.assertEqual(0, fixture.db.execute("SELECT count(*) FROM project_task_executions").fetchone()[0])


    def test_provider_proposal_uses_fixed_assistant_and_schema(self):
        from io import BytesIO
        from runtime.harness.llm_client import LLMClient,OpenAICompatibleProvider,request
        from runtime.harness.assistant_instructions import get_process_snapshot
        snapshot=get_process_snapshot()
        provider=OpenAICompatibleProvider("https://synthetic.invalid/v1/chat/completions","mock","synthetic",assistant_snapshot=snapshot)
        response=BytesIO(json.dumps({"choices":[{"message":{"content":json.dumps(self.spec())}}]}).encode())
        with patch.object(request,"urlopen",return_value=response) as send:
            LLMClient(provider,max_output_tokens=1000).complete_project_execution({"instruction":"propose only"})
        body=json.loads(send.call_args.args[0].data)
        self.assertIn(snapshot.text,body["messages"][0]["content"])
        self.assertIn("No execution",body["messages"][0]["content"])
        self.assertEqual("project_execution",body["response_format"]["json_schema"]["name"])

    def test_explicit_execution_preview_includes_current_project_context(self):
        self.store.save_context(self.user,self.pid,{"field":"主要语言","value":"Python","source":"synthetic fixture"})
        d=self.prepare()
        self.assertEqual(self.pid,d["project_context"]["scope"]["project_id"])
        self.assertIn("project_profile",d["project_context"])
        self.assertIn("project_context",self.service().impact(self.user,self.pid,d["execution_id"]))

    def test_unreadable_partial_write_retains_attempt_and_unknown_observation(self):
        from runtime.tool_adapters.project_local import ProjectLocalAdapter
        def broken(adapter,request):
            (self.root/"result.py").write_bytes(b"\xff")
            raise OSError("partial write interrupted")
        with patch.object(ProjectLocalAdapter,"execute",broken):r=self.run_draft(self.prepare())
        self.assertEqual("failed",r["status"])
        self.assertEqual("result.py",r["result"]["changes"][0]["path"])
        self.assertEqual("UNKNOWN",r["result"]["changes"][0]["after"]["status"])
        self.assertEqual("unknown",r["result"]["effect_certainty"])
        self.assertEqual(0,self.db.execute("SELECT valid FROM goal_progress_evidence WHERE evidence_id=?",(r["evidence_id"],)).fetchone()[0])

    def test_local_test_cannot_load_project_native_binary(self):
        (self.root/"untrusted.pyd").write_bytes(b"synthetic-native-file")
        (self.root/"test_native.py").write_text("import unittest,pathlib\nclass T(unittest.TestCase):\n def test_x(self): pathlib.Path('untrusted.pyd').read_bytes()\n")
        r=self.run_draft(self.prepare(tests=[{"argv":["python","-m","unittest","test_native"],"timeout_seconds":5}]))
        self.assertEqual("failed",r["status"])
        self.assertIn("native",r["result"]["tests"][0]["output"])
