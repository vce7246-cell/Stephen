"""Web login, CSRF, preview, shared state and scope conflict."""

import hashlib
import io
import re
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen
from urllib.parse import urlencode
from wsgiref.simple_server import make_server

from runtime.database.connection import connect, init_db
from runtime.cli.__main__ import execute
from runtime.cli.state import control_revision
from runtime.goals.store import GoalStore
from runtime.goals.tasks import GoalTaskStore
from runtime.memory.store import MemoryStore
from runtime.scope.store import ScopeStore
from runtime.web.__main__ import QuietHandler, WebControlApp


class WebServerTests(unittest.TestCase):
    def test_incomplete_request_does_not_block_next_client_indefinitely(self):
        def app(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ready"]

        server = make_server("127.0.0.1", 0, app, handler_class=QuietHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        first = socket.create_connection(("127.0.0.1", server.server_port))
        try:
            first.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n")
            with urlopen(f"http://127.0.0.1:{server.server_port}/", timeout=7) as response:
                self.assertEqual(b"ready", response.read())
        finally:
            first.sendall(b"\r\n")
            first.close()
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


class WebSetupTests(unittest.TestCase):
    def test_local_setup_uses_cli_identity_and_supports_web_login(self):
        import json
        from unittest.mock import patch
        from runtime.web.setup import create
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db_path = root / "state.sqlite3"
            db = connect(db_path)
            init_db(db)
            db.close()
            binding_path = root / "binding.json"
            sid = "S-1-5-21-123-456-789-1001"
            binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": "stephen"}),
                                    encoding="utf-8")
            output = root / "login.json"
            with patch("runtime.web.setup.windows_sid", return_value=sid):
                with self.assertRaisesRegex(ValueError, "matching password"):
                    create(binding_path, password="not-matching", repeated="other", path=output)
                self.assertFalse(output.exists())
                created = create(binding_path, password="long-private-password",
                                 repeated="long-private-password", path=output)
                with self.assertRaisesRegex(ValueError, "already exists"):
                    create(binding_path, password="another-long-password",
                           repeated="another-long-password", path=output)
            self.assertEqual(output, created)
            config = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual("stephen", config["user_ref"])
            self.assertNotIn("long-private-password", output.read_text(encoding="utf-8"))
            app = WebControlApp(db_path, config)
            body = urlencode({"password": "long-private-password"}).encode()
            statuses = []
            b"".join(app({"PATH_INFO": "/login", "REQUEST_METHOD": "POST",
                          "CONTENT_TYPE": "application/x-www-form-urlencoded",
                          "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)},
                         lambda status, headers: statuses.append(status)))
            self.assertEqual(["200 OK"], statuses)
            with patch("runtime.web.setup.windows_sid", return_value="S-1-5-21-999"):
                with self.assertRaisesRegex(ValueError, "binding"):
                    create(binding_path, password="long-private-password",
                           repeated="long-private-password", path=root / "wrong.json")


    def test_setup_entrypoint_does_not_echo_password(self):
        import json
        import os
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from runtime.web.setup import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binding_path = root / "binding.json"
            sid = "S-1-5-21-123-456-789-1001"
            binding_path.write_text(json.dumps({"windows_sid": sid, "user_ref": "stephen"}),
                                    encoding="utf-8")
            output = StringIO()
            with patch.dict(os.environ, {"LOCALAPPDATA": directory}), patch(
                    "runtime.web.setup.windows_sid", return_value=sid), patch(
                    "runtime.web.setup.getpass.getpass",
                    side_effect=["private-web-password", "private-web-password"]), redirect_stdout(output):
                self.assertEqual(0, main(["--binding", str(binding_path)]))
            self.assertTrue((root / "Stephen" / "v11-web.json").is_file())
            self.assertNotIn("private-web-password", output.getvalue())


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "web.sqlite3"
        db = connect(self.db_path)
        init_db(db)
        db.close()
        salt = b"test-salt-value-12345"
        self.app = WebControlApp(self.db_path, {
            "user_ref": "stephen", "password_salt": salt.hex(),
            "password_hash": hashlib.pbkdf2_hmac("sha256", b"correct", salt, 200000).hex(),
            "session_key": (b"secret-key-value-1234567890-1234567890").hex(),
        })

    def tearDown(self):
        self.temp.cleanup()

    def request(self, path="/", method="GET", form=None, cookie=""):
        body = urlencode(form or {}).encode()
        headers = []
        def start(status, values):
            headers.extend([status, dict(values)])
        result = self.app({"PATH_INFO": path, "REQUEST_METHOD": method,
                           "CONTENT_TYPE": "application/x-www-form-urlencoded",
                           "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
                           "HTTP_COOKIE": cookie}, start)
        return headers[0], headers[1], b"".join(result).decode()

    @staticmethod
    def hidden(page):
        return dict(re.findall(r"<input type='hidden' name='([^']+)' value='([^']*)'>", page))

    def login(self):
        status, headers, _ = self.request("/login", "POST", {"password": "correct"})
        self.assertEqual("200 OK", status)
        return headers["Set-Cookie"].split(";", 1)[0]

    def test_compact_goal_detail_can_be_read_in_project_mode(self):
        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "A")
            ScopeStore(db).select("stephen", project.project_id)
            goal = GoalStore(db, project.project_id).create("stephen", "A 草稿")
        finally:
            db.close()
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        command = f"目标详情{goal.goal_id[:8]}"
        status, _, page = self.request("/preview", "POST", {
            "csrf": csrf, "command": command}, cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("只读指令", page)
        status, _, page = self.request("/execute", "POST", self.hidden(page), cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("A 草稿", page)

    def test_research_grant_preview_cli_confirm_web_revoke(self):
        from runtime.ai_research.grants import ResearchSourceAccess

        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "预览研究来源授权"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            row = db.execute("SELECT grant_id FROM automation_grants WHERE user_ref='stephen' "
                             "AND status='draft'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual((), ResearchSourceAccess(db).active("stephen"))
            command = f"确认研究来源授权 {row['grant_id'][:8]}"
            reply, _ = execute(db, "stephen", "S-1-5-21-123-456-789-1001", command,
                               "research-web-cli-01", command,
                               expected_mode="personal", expected_state=control_revision(db, "stephen"))
            self.assertEqual("completed", reply.status)
            self.assertEqual((row['grant_id'],), ResearchSourceAccess(db).active("stephen"))
        finally:
            db.close()
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "停用研究来源授权"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertEqual((), ResearchSourceAccess(db).active("stephen"))
        finally:
            db.close()

    def test_cli_web_share_independent_response_choice(self):
        from runtime.harness import LLMClient, OpenAICompatibleProvider
        from runtime.harness.response_access import PersonalResponseAccess
        from runtime.harness.provider_access import route_key

        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "synthetic"),
            model_id="local", provider_id="local-proxy")
        alternate = LLMClient(OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "deepseek-v4-flash", "synthetic"),
            model_id="deepseek-v4-flash", provider_id="deepseek")
        self.app.planner_model, self.app.planner_fallback = primary, alternate
        db = connect(self.db_path)
        sid = "S-1-5-21-123-456-789-1001"
        try:
            def write(command, key):
                return execute(db, "stephen", sid, command, key, command,
                               expected_mode="personal", expected_state=control_revision(db, "stephen"),
                               planner_model=primary, planner_fallback=alternate)[0]
            preview = write("预览独立回答授权", "response-cli-preview").text
            code = preview.rsplit("确认独立回答授权 ", 1)[1][:8]
            self.assertEqual("completed", write(f"确认独立回答授权 {code}",
                                                "response-cli-confirm").status)
        finally:
            db.close()
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "默认回答模型 独立"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertEqual("independent", PersonalResponseAccess(db).default(
                "stephen", route_key(alternate)))
            reply, _ = execute(db, "stephen", sid, "回答模型", None, None,
                               planner_model=primary, planner_fallback=alternate)
            self.assertIn("默认：独立", reply.text)
        finally:
            db.close()
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "停用独立回答模型"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertFalse(PersonalResponseAccess(db).active("stephen", route_key(alternate)))
        finally:
            db.close()

    def test_web_and_cli_share_primary_answer_consent(self):
        from runtime.harness import LLMClient, OpenAICompatibleProvider
        from runtime.harness.response_access import PersonalPrimaryAccess
        from runtime.harness.provider_access import route_key

        model = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "synthetic"),
            model_id="local", provider_id="local-proxy")
        self.app.response_model = model
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "预览首选问答授权"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            row = db.execute("SELECT approval_code FROM personal_primary_response_access "
                             "WHERE user_ref='stephen'").fetchone()
            self.assertIsNotNone(row)
            command = f"确认首选问答授权 {row['approval_code']}"
            reply, _ = execute(db, "stephen", "S-1-5-21-123-456-789-1001",
                               command, "web-primary-confirm-01", command,
                               expected_mode="personal", expected_state=control_revision(db, "stephen"),
                               response_model=model)
            self.assertEqual("completed", reply.status)
            self.assertTrue(PersonalPrimaryAccess(db).active("stephen", route_key(model)))
        finally:
            db.close()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "停用首选问答授权"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertFalse(PersonalPrimaryAccess(db).active("stephen", route_key(model)))
        finally:
            db.close()
    def test_web_project_independent_preview_shares_cli_state(self):
        from runtime.harness import LLMClient, OpenAICompatibleProvider
        from runtime.scope.responder import project_model_identity
        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "synthetic"),
            model_id="local", provider_id="local-proxy")
        alternate = LLMClient(OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "remote", "synthetic"),
            model_id="remote", provider_id="other")
        self.app.planner_model, self.app.planner_fallback = primary, alternate
        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "Synthetic")
            ScopeStore(db).select("stephen", project.project_id)
        finally:
            db.close()
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "预览项目问答授权 独立"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            row = db.execute("SELECT model_id,status FROM project_model_access WHERE project_id=?",
                             (project.project_id,)).fetchone()
            self.assertEqual((project_model_identity(alternate), "pending"),
                             (row["model_id"], row["status"]))
        finally:
            db.close()

    def test_web_and_cli_share_personal_planning_default(self):
        from runtime.harness import LLMClient, OpenAICompatibleProvider
        from runtime.harness.provider_access import route_key
        from runtime.harness.response_access import PersonalPlanningAccess
        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "local", "synthetic"),
            model_id="local", provider_id="local-proxy")
        alternate = LLMClient(OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "remote", "synthetic"),
            model_id="remote", provider_id="other")
        self.app.planner_model, self.app.planner_fallback = primary, alternate
        db = connect(self.db_path)
        try:
            sid = "S-1-5-21-123-456-789-1001"
            def write(command, key):
                return execute(db, "stephen", sid, command, key, command,
                               expected_mode="personal", expected_state=control_revision(db, "stephen"),
                               planner_model=primary, planner_fallback=alternate)[0]
            preview = write("预览独立规划授权", "planning-preview").text
            code = preview.rsplit("确认独立规划授权 ", 1)[1][:8]
            self.assertEqual("completed", write(f"确认独立规划授权 {code}", "planning-confirm").status)
        finally:
            db.close()
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "默认规划模型 独立"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertEqual("independent", PersonalPlanningAccess(db).default(
                "stephen", route_key(alternate)))
            reply, _ = execute(db, "stephen", sid, "规划模型", None, None,
                               planner_model=primary, planner_fallback=alternate)
            self.assertIn("默认：独立", reply.text)
        finally:
            db.close()

    def test_web_reads_and_revokes_cli_authorized_model_route(self):
        from runtime.harness import LLMClient, OpenAICompatibleProvider
        primary = LLMClient(OpenAICompatibleProvider(
            "http://127.0.0.1:8317/v1/chat/completions", "plan", "synthetic"),
            model_id="plan", provider_id="local-proxy")
        fallback = LLMClient(OpenAICompatibleProvider(
            "https://api.deepseek.com/chat/completions", "deepseek-v4-flash", "synthetic",
            json_object_planning=True), model_id="deepseek-v4-flash", provider_id="deepseek")
        self.app.planner_model, self.app.planner_fallback = primary, fallback
        db = connect(self.db_path)
        try:
            sid = "S-1-5-21-123-456-789-1001"
            def write(command, key):
                return execute(db, "stephen", sid, command, key, command,
                               expected_mode="personal", expected_state=control_revision(db, "stephen"),
                               planner_model=primary, planner_fallback=fallback)[0]
            preview = write("预览规划备用模型", "cli-model-preview").text
            code = preview.rsplit("确认规划备用模型 ", 1)[1][:8]
            self.assertEqual("completed", write(f"确认规划备用模型 {code}",
                                                "cli-model-confirm").status)
        finally:
            db.close()
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "模型路径"}, cookie)[2])
        status, _, page = self.request("/execute", "POST", fields, cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("deepseek/deepseek-v4-flash", page)
        self.assertIn("active", page)
        fields = self.hidden(self.request("/preview", "POST", {
            "csrf": csrf, "command": "停用规划备用模型"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            response, _ = execute(db, "stephen", sid, "模型路径", None, None,
                                  planner_model=primary, planner_fallback=fallback)
            self.assertIn("disabled", response.text)
        finally:
            db.close()

    def test_login_csrf_and_shared_goal_retry(self):
        self.assertEqual("401 Unauthorized", self.request()[0])
        self.assertEqual("401 Unauthorized", self.request("/login", "POST", {"password": "wrong"})[0])
        cookie = self.login()
        _, _, dashboard = self.request(cookie=cookie)
        csrf = self.hidden(dashboard)["csrf"]
        self.assertEqual("409 Conflict", self.request("/preview", "POST",
                         {"csrf": "bad", "command": "创建目标：A"}, cookie)[0])
        _, _, preview = self.request("/preview", "POST", {"csrf": csrf,
                                        "command": "创建目标：A"}, cookie)
        self.assertIn("personal", preview)
        fields = self.hidden(preview)
        result = self.request("/execute", "POST", fields, cookie)
        self.assertEqual("200 OK", result[0])
        self.assertIn("创建", result[2])
        self.assertEqual(result[2], self.request("/execute", "POST", fields, cookie)[2])
        db = connect(self.db_path)
        try:
            self.assertEqual(1, len(GoalStore(db).list("stephen")))
        finally:
            db.close()
        self.assertEqual("401 Unauthorized", self.request(cookie=cookie + "bad")[0])

    def test_project_preview_shows_target_without_creating_it(self):
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        status, _, page = self.request("/preview", "POST", {
            "csrf": csrf, "command": "创建项目：真实项目"}, cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("操作目标：拟创建项目：真实项目", page)
        db = connect(self.db_path)
        try:
            self.assertEqual((), ScopeStore(db).projects("stephen"))
        finally:
            db.close()
        self.assertEqual("409 Conflict", self.request("/preview", "POST", {
            "csrf": csrf, "command": "创建项目： "}, cookie)[0])
        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "B")
        finally:
            db.close()
        status, _, page = self.request("/preview", "POST", {
            "csrf": csrf, "command": f"进入项目{project.project_id[:8]}"}, cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("目标项目：B", page)

    def test_goal_preview_shows_draft_boundary_without_creating_it(self):
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        status, _, page = self.request("/preview", "POST", {
            "csrf": csrf, "command": "创建目标：交付准备"}, cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("拟创建 Goal 草稿：交付准备", page)
        self.assertIn("不会启动复查或通知", page)
        db = connect(self.db_path)
        try:
            self.assertEqual((), GoalStore(db).list("stephen"))
        finally:
            db.close()

    def test_personal_memory_write_is_shared_with_cli(self):
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        command = "以后用中文回复"
        status, _, page = self.request("/preview", "POST",
                                       {"csrf": csrf, "command": command}, cookie)
        self.assertEqual("200 OK", status)
        fields = self.hidden(page)
        self.assertEqual("200 OK", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            records = MemoryStore(db).list("stephen")
            self.assertEqual("中文", records[0].value)
            response, _ = execute(db, "stephen", "S-1-5-21-123-456-789-1001",
                                  "列出我的记忆", None, None)
            self.assertIn("中文", response.text)
        finally:
            db.close()
    def test_scope_switch_invalidates_preview(self):
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {"csrf": csrf,
                             "command": "创建目标：不应创建"}, cookie)[2])
        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "A")
            ScopeStore(db).select("stephen", project.project_id)
        finally:
            db.close()
        self.assertEqual("409 Conflict", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertEqual((), GoalStore(db, project.project_id).list("stephen"))
        finally:
            db.close()

    def test_dashboard_refresh_does_not_store_private_goal_messages(self):
        db = connect(self.db_path)
        try:
            GoalStore(db).create("stephen", "只读总览目标")
        finally:
            db.close()
        cookie = self.login()
        for _ in range(3):
            status, _, page = self.request(cookie=cookie)
            self.assertEqual("200 OK", status)
            self.assertIn("只读总览目标", page)
        db = connect(self.db_path)
        try:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM conversation_sessions").fetchone()[0])
        finally:
            db.close()

    def test_dashboard_shows_scoped_task_and_evidence_relationship(self):
        db = connect(self.db_path)
        try:
            goals = GoalStore(db)
            goal = goals.create("stephen", "个人目标")
            for field, value in (("success_criteria", "完成检查"),
                                 ("deadline_note", "无期限"),
                                 ("review_rhythm", "手动复查")):
                goals.set_field("stephen", goal.goal_id[:8], field, value)
            goals.confirm("stephen", goal.goal_id[:8])
            tasks = GoalTaskStore(db, goals)
            task = tasks.create("stephen", goal.goal_id[:8], "核对交付", "有人确认")
            tasks.start("stephen", task.task_id[:8])
            tasks.add_user_evidence("stephen", task.task_id[:8], "已核对 <结果>")
            project = ScopeStore(db).create("stephen", "另一个项目")
            GoalStore(db, project.project_id).create("stephen", "项目私有目标")
        finally:
            db.close()
        _, _, page = self.request(cookie=self.login())
        self.assertIn("个人目标", page)
        self.assertIn("Task " + task.task_id[:8], page)
        self.assertIn("核对交付", page)
        self.assertIn("有效证据 1 条", page)
        self.assertIn("已核对 &lt;结果&gt;", page)
        self.assertNotIn("项目私有目标", page)
        self.assertNotIn("已核对 <结果>", page)

    def test_project_dashboard_shows_only_current_project_goal_and_task(self):
        db = connect(self.db_path)
        try:
            scope = ScopeStore(db)
            first = scope.create("stephen", "A")
            second = scope.create("stephen", "B")
            first_goals = GoalStore(db, first.project_id)
            first_goal = first_goals.create("stephen", "A 发布目标")
            for field, value in (("success_criteria", "独立验收"),
                                 ("deadline_note", "无期限"),
                                 ("review_rhythm", "手动复查")):
                first_goals.set_field("stephen", first_goal.goal_id[:8], field, value)
            first_goals.confirm("stephen", first_goal.goal_id[:8])
            task = GoalTaskStore(db, first_goals).create(
                "stephen", first_goal.goal_id[:8], "A 回执核验", "用户核对哈希")
            GoalStore(db, second.project_id).create("stephen", "B 私有目标")
            GoalStore(db).create("stephen", "个人私有目标")
            scope.select("stephen", first.project_id)
        finally:
            db.close()
        cookie = self.login()
        self.assertEqual("200 OK", self.request(cookie=cookie)[0])
        page = self.request(cookie=cookie)[2]
        self.assertIn("A 发布目标", page)
        self.assertIn("已确认", page)
        self.assertIn("Task " + task.task_id[:8], page)
        self.assertIn("A 回执核验", page)
        self.assertNotIn("B 私有目标", page)
        self.assertNotIn("个人私有目标", page)
        db = connect(self.db_path)
        try:
            ScopeStore(db).select("stephen", second.project_id)
        finally:
            db.close()
        page = self.request(cookie=cookie)[2]
        self.assertIn("B 私有目标", page)
        self.assertNotIn("A 发布目标", page)
        self.assertNotIn("A 回执核验", page)
    def test_expired_handoff_is_visible_in_web_and_rejected_by_cli(self):
        from runtime.router.service import AgentRouter

        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "A")
            ScopeStore(db).select("stephen", project.project_id)
            goals = GoalStore(db, project.project_id)
            goal = goals.create("stephen", "交付")
            for field, value in (("success_criteria", "核验完成"),
                                 ("deadline_note", "无期限"),
                                 ("review_rhythm", "手动复查")):
                goals.set_field("stephen", goal.goal_id[:8], field, value)
            goals.confirm("stephen", goal.goal_id[:8])
            task = GoalTaskStore(db, goals).create(
                "stephen", goal.goal_id[:8], "代码交接", "人工核对")
            _, code, *_ = AgentRouter(db).preview(
                "stephen", project.project_id, task.task_id[:8], "Codex")
            db.execute("UPDATE agent_handoffs SET created_at='2020-01-01T00:00:00+00:00' "
                       "WHERE approval_code=?", (code,))
        finally:
            db.close()
        cookie = self.login()
        overview = self.request(cookie=cookie)[2]
        self.assertIn("交接提示：", overview)
        self.assertIn("交接预览已过期", overview)
        self.assertIn("请重新预览", overview)
        csrf = self.hidden(overview)["csrf"]
        status, _, page = self.request("/preview", "POST", {
            "csrf": csrf, "command": f"任务执行建议 {task.task_id[:8]}"}, cookie)
        self.assertEqual("200 OK", status)
        status, _, page = self.request("/execute", "POST", self.hidden(page), cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("交接预览已过期", page)
        status, _, detail = self.request("/preview", "POST", {
            "csrf": csrf, "command": f"目标任务详情 {task.task_id[:8]}"}, cookie)
        self.assertEqual("200 OK", status)
        status, _, detail = self.request("/execute", "POST", self.hidden(detail), cookie)
        self.assertEqual("200 OK", status)
        self.assertIn("执行主体：用户", detail)
        self.assertIn("交接预览已过期", detail)
        self.assertNotIn("执行主体：Codex", detail)
        db = connect(self.db_path)
        try:
            command = f"确认任务委派 {code}"
            response, _ = execute(db, "stephen", "S-1-5-21-123-456-789-1001",
                                  command, "expired-handoff-cli", command,
                                  expected_mode=project.project_id,
                                  expected_state=control_revision(db, "stephen"))
            self.assertEqual("waiting_input", response.status)
            self.assertEqual("pending", db.execute(
                "SELECT status FROM agent_handoffs WHERE approval_code=?",
                (code,)).fetchone()[0])
        finally:
            db.close()
    def test_returned_codex_receipt_is_visible_as_unverified_task(self):
        from runtime.router.service import AgentRouter

        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "A")
            ScopeStore(db).select("stephen", project.project_id)
            goals = GoalStore(db, project.project_id)
            goal = goals.create("stephen", "交付")
            for field, value in (("success_criteria", "核验完成"),
                                 ("deadline_note", "无期限"),
                                 ("review_rhythm", "手动复查")):
                goals.set_field("stephen", goal.goal_id[:8], field, value)
            goals.confirm("stephen", goal.goal_id[:8])
            task = GoalTaskStore(db, goals).create(
                "stephen", goal.goal_id[:8], "代码交接", "人工核对")
            handoff_id, code, *_ = AgentRouter(db).preview(
                "stephen", project.project_id, task.task_id[:8], "Codex")
            AgentRouter(db).confirm("stephen", project.project_id, code)
            db.execute("INSERT INTO codex_executions VALUES "
                       "(?,?,?,?,?,?,'returned',0,?,?,?,?)",
                       ("execution-1", handoff_id, "stephen", project.project_id,
                        str(self.db_path.parent / "isolated"), "request-1", str(self.db_path.parent / "receipt.txt"), "sha256",
                        "2026-10-22T00:00:00+00:00", "2026-10-22T00:01:00+00:00"))
        finally:
            db.close()
        cookie = self.login()
        page = self.request(cookie=cookie)[2]
        self.assertRegex(page, "Task " + task.task_id[:8] + r"[^<]*待核验")
        self.assertIn("Codex 已返回回执，交付待核验", page)
        self.assertIn("委派详情 " + handoff_id[:8], page)
        self.assertNotIn("已有待执行交接", page)
        db = connect(self.db_path)
        try:
            db.execute("UPDATE agent_handoffs SET status='cancelled' WHERE handoff_id=?", (handoff_id,))
            db.execute("UPDATE codex_executions SET status='unknown',report_sha256=NULL WHERE handoff_id=?",
                       (handoff_id,))
        finally:
            db.close()
        page = self.request(cookie=cookie)[2]
        self.assertRegex(page, "Task " + task.task_id[:8] + r"[^<]*待办")
        self.assertIn("取消的 Codex 执行结果未知", page)
        self.assertIn(handoff_id[:8], page)
        self.assertRegex(page, r"<details open><summary>交付[^<]*执行效果待核对")
        self.assertRegex(page, r"<details open><summary>Task " + task.task_id[:8] + r"[^<]*执行效果待核对")
        db = connect(self.db_path)
        try:
            AgentRouter(db).preview("stephen", project.project_id, task.task_id[:8], "Codex")
        finally:
            db.close()
        page = self.request(cookie=cookie)[2]
        self.assertIn("执行效果待核对", page)
        self.assertIn("执行结果未知", page)
        db = connect(self.db_path)
        try:
            new_handoff = db.execute(
                "SELECT handoff_id FROM agent_handoffs WHERE handoff_id!=?", (handoff_id,)).fetchone()[0]
            AgentRouter(db).cancel("stephen", project.project_id, new_handoff[:8])
        finally:
            db.close()
        page = self.request(cookie=cookie)[2]
        self.assertIn("执行效果待核对", page)
        self.assertIn("交接提示：", page)
        self.assertIn("执行结果未知", page)
        self.assertIn(handoff_id[:8], page)

    def test_project_switch_controls_use_confirmed_gateway(self):
        db = connect(self.db_path)
        try:
            project = ScopeStore(db).create("stephen", "A<script>")
            other = ScopeStore(db).create("someone-else", "Private")
        finally:
            db.close()
        cookie = self.login()
        _, _, page = self.request(cookie=cookie)
        self.assertIn("A&lt;script&gt;", page)
        self.assertNotIn("A<script>", page)
        self.assertNotIn(other.project_id, page)
        self.assertIn(project.project_id, page)
        self.assertIn("进入项目", page)
        forms = re.findall(r"<form action='/preview' method='post'>(.*?)</form>", page)
        fields = next((self.hidden(form) for form in forms
                       if self.hidden(form).get("command") == "进入项目 " + project.project_id), None)
        self.assertIsNotNone(fields)
        db = connect(self.db_path)
        try:
            self.assertIsNone(ScopeStore(db).current("stephen"))
        finally:
            db.close()
        _, _, preview_page = self.request("/preview", "POST", fields, cookie)
        self.assertEqual("200 OK", self.request("/execute", "POST",
                         self.hidden(preview_page), cookie)[0])
        _, _, current_page = self.request(cookie=cookie)
        self.assertIn("项目｜A&lt;script&gt;（" + project.project_id + "）", current_page)
        personal = next(self.hidden(form) for form in
                        re.findall(r"<form action='/preview' method='post'>(.*?)</form>", current_page)
                        if self.hidden(form).get("command") == "进入个人模式")
        _, _, preview_page = self.request("/preview", "POST", personal, cookie)
        self.assertEqual("200 OK", self.request("/execute", "POST",
                         self.hidden(preview_page), cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertIsNone(ScopeStore(db).current("stephen"))
        finally:
            db.close()
    def test_cli_update_after_preview_blocks_web_write(self):
        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        fields = self.hidden(self.request("/preview", "POST", {"csrf": csrf,
                             "command": "创建目标：Web旧预览"}, cookie)[2])
        db = connect(self.db_path)
        try:
            execute(db, "stephen", "S-1-5-21-123-456-789-1001",
                    "创建目标：CLI新写入", "goal00005", "创建目标：CLI新写入",
                    expected_mode="personal", expected_state=control_revision(db, "stephen"))
        finally:
            db.close()
        self.assertEqual("409 Conflict", self.request("/execute", "POST", fields, cookie)[0])
        db = connect(self.db_path)
        try:
            self.assertEqual(["CLI新写入"], [g.title for g in GoalStore(db).list("stephen")])
        finally:
            db.close()
    def test_cli_and_web_share_project_goal_details(self):
        db = connect(self.db_path)
        try:
            sid = "S-1-5-21-123-456-789-1001"
            execute(db, "stephen", sid, "创建项目：A", "project0003", "创建项目：A", expected_mode="personal", expected_state=control_revision(db, "stephen"))
            project = ScopeStore(db).projects("stephen")[0]
            switch = f"进入项目 {project.project_id[:8]}"
            execute(db, "stephen", sid, switch, "switch0003", switch, expected_mode="personal", expected_state=control_revision(db, "stephen"))
            execute(db, "stephen", sid, "创建目标：跨入口", "goal00003", "创建目标：跨入口", expected_mode=project.project_id, expected_state=control_revision(db, "stephen"))
        finally:
            db.close()
        cookie = self.login()
        _, _, page = self.request(cookie=cookie)
        self.assertIn("跨入口", page)
        self.assertIn("项目｜A", page)
        self.assertIn("完成标准", page)
        self.assertIn("推进 待确认", page)
        self.assertIn("更新 ", page)
        csrf = self.hidden(page)["csrf"]
        preview = self.hidden(self.request("/preview", "POST", {"csrf": csrf,
                              "command": "进入个人模式"}, cookie)[2])
        self.assertEqual("200 OK", self.request("/execute", "POST", preview, cookie)[0])
        db = connect(self.db_path)
        try:
            result, mode = execute(db, "stephen", sid, "当前模式", None, None)
            self.assertEqual("个人", mode)
            self.assertIn("个人", result.text)
        finally:
            db.close()
    def test_session_expiry_and_free_text_rejected(self):
        import time
        from unittest.mock import patch

        cookie = self.login()
        csrf = self.hidden(self.request(cookie=cookie)[2])["csrf"]
        self.assertEqual("409 Conflict", self.request("/preview", "POST",
                         {"csrf": csrf, "command": "读取邮件正文"}, cookie)[0])
        with patch("runtime.web.__main__.time.time", return_value=time.time() + 1201):
            self.assertEqual("401 Unauthorized", self.request(cookie=cookie)[0])
            self.assertEqual("401 Unauthorized", self.request("/preview", "POST",
                             {"csrf": csrf, "command": "创建目标：过期会话"}, cookie)[0])
        token = self.app._session(cookie)
        self.assertIsNotNone(token)
        self.app.key = b"a different signing key entirely!"
        self.assertEqual("401 Unauthorized", self.request(cookie=cookie)[0])


if __name__ == "__main__":
    unittest.main()








