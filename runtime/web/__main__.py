"""Loopback Web control surface over the same authenticated Goal/Scope commands."""

import argparse
import base64
import hashlib
import hmac
import html
import json
import secrets
import sys
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, make_server

from runtime.cli.__main__ import execute
from runtime.conversation.control_commands import command_kind, preview_control
from runtime.conversation.control import ControlAgent
from runtime.cli.state import control_revision
from runtime.database.connection import connect, require_schema
from runtime.scope.store import ScopeStore
from runtime.goals.store import GoalStore
from runtime.goals.gateway import GoalGateway
from runtime.router.service import AgentRouter
from runtime.router.artifacts import AgentArtifactStore


_LIFECYCLE_LABELS = {
    "draft": "草稿", "confirmed": "已确认",
    "pending_confirmation": "待确认", "active": "进行中", "blocked": "受阻",
    "needs_verification": "待核验", "paused": "已暂停",
    "completed": "已完成", "terminated": "已终止",
}

class QuietHandler(WSGIRequestHandler):
    timeout = 5

    def handle(self):
        try:
            super().handle()
        except TimeoutError:
            pass

    def log_message(self, format, *args):
        pass


class WebControlApp:
    def __init__(self, db_path, config, *, planner_model=None, planner_fallback=None, response_model=None):
        if (set(config) != {"user_ref", "password_salt", "password_hash", "session_key"}
                or not isinstance(config["user_ref"], str) or not config["user_ref"]):
            raise ValueError("invalid Web account configuration")
        self.user_ref = config["user_ref"]
        self.salt = bytes.fromhex(config["password_salt"])
        self.password_hash = bytes.fromhex(config["password_hash"])
        self.key = bytes.fromhex(config["session_key"])
        if len(self.salt) < 16 or len(self.password_hash) != 32 or len(self.key) < 32:
            raise ValueError("weak Web account configuration")
        self.db_path = db_path
        self.planner_model = planner_model
        self.planner_fallback = planner_fallback
        self.response_model = response_model

    def _sign(self, value):
        return hmac.new(self.key, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def _session(self, cookie_header):
        try:
            cookie = SimpleCookie()
            cookie.load(cookie_header)
            token = cookie["stephen_session"].value
            payload, signature = token.rsplit(".", 1)
            if not hmac.compare_digest(self._sign(payload), signature):
                return None
            data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if data["user"] != self.user_ref or data["expires"] <= time.time():
                return None
            return token
        except (KeyError, ValueError, TypeError, IndexError, base64.binascii.Error):
            return None

    def _cookie(self):
        data = {"user": self.user_ref, "expires": int(time.time()) + 1200,
                "nonce": secrets.token_hex(16)}
        payload = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
        return f"stephen_session={payload}.{self._sign(payload)}; HttpOnly; SameSite=Strict; Path=/; Max-Age=1200"

    @staticmethod
    def _switch_form(command, label, csrf):
        return ("<form action='/preview' method='post'>"
                f"<input type='hidden' name='csrf' value='{csrf}'>"
                f"<input type='hidden' name='command' value='{html.escape(command, quote=True)}'>"
                f"<button>{html.escape(label)}</button></form>")
    @staticmethod
    def _page(title, body):
        return ("<!doctype html><html lang='zh'><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width, initial-scale=1'>"
                "<title>Stephen · " + html.escape(title) + "</title>"
                "<main style='font:16px system-ui;max-width:50rem;margin:2rem auto;line-height:1.6'>"
                "<h1>Stephen · " + html.escape(title) + "</h1>" + body + "</main></html>").encode("utf-8")

    def _reply(self, start_response, status, title, body, cookie=None):
        content = self._page(title, body)
        headers = [("Content-Type", "text/html; charset=utf-8"),
                   ("Content-Length", str(len(content))),
                   ("Cache-Control", "no-store"),
                   ("X-Content-Type-Options", "nosniff"),
                   ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'"),
                   ("Referrer-Policy", "no-referrer"),
                   ("X-Frame-Options", "DENY")]
        if cookie:
            headers.append(("Set-Cookie", cookie))
        start_response(status, headers)
        return [content]

    @staticmethod
    def _form(environ):
        length = int(environ.get("CONTENT_LENGTH") or "0")
        if length < 1 or length > 20000 or environ.get("CONTENT_TYPE", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            raise ValueError("invalid form")
        raw = environ["wsgi.input"].read(length).decode("utf-8")
        parsed = parse_qs(raw, keep_blank_values=True, strict_parsing=True)
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("duplicate form field")
        return {key: values[0] for key, values in parsed.items()}

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO")
        method = environ.get("REQUEST_METHOD")
        if path == "/login" and method == "GET":
            return self._reply(start_response, "200 OK", "登录",
                               "<form method='post'><label>口令 <input name='password' type='password' required></label><button>登录</button></form>")
        if path == "/login" and method == "POST":
            try:
                form = self._form(environ)
                password = form["password"]
                if len(password) > 256:
                    raise ValueError("invalid password")
                candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), self.salt, 200000)
                if not hmac.compare_digest(candidate, self.password_hash):
                    raise ValueError("invalid password")
            except (ValueError, KeyError, UnicodeError):
                return self._reply(start_response, "401 Unauthorized", "登录失败", "<p>凭据无效。</p>")
            return self._reply(start_response, "200 OK", "已登录",
                               "<p><a href='/'>进入控制台</a></p>", self._cookie())
        token = self._session(environ.get("HTTP_COOKIE", ""))
        if token is None:
            return self._reply(start_response, "401 Unauthorized", "需要登录",
                               "<p>会话无效或已过期。<a href='/login'>重新登录</a></p>")
        csrf = self._sign("csrf:" + token)
        if path == "/" and method == "GET":
            db = connect(self.db_path)
            try:
                require_schema(db)
                project = ScopeStore(db).current(self.user_ref)
                mode = f"项目｜{project.name}（{project.project_id}）" if project else "个人"
                projects = ScopeStore(db).projects(self.user_ref)
                goal_store = GoalStore(db, project.project_id if project else None)
                all_goals = goal_store.list(self.user_ref)
                goal_rows = all_goals[:20]
                updated = {row["goal_id"]: row["updated_at"] for row in db.execute(
                    "SELECT goal_id,updated_at FROM personal_goals WHERE user_ref=? AND project_id IS ?",
                    (self.user_ref, project.project_id if project else None))}
                formatter = GoalGateway(ControlAgent(db), goal_store)
                router = AgentRouter(db) if project else None
                panels = []
                for goal in goal_rows:
                    tasks = formatter.task_store.list_for_goal(self.user_ref, goal.goal_id[:8]) or ()
                    task_items = []
                    goal_attention = False
                    for task in tasks:
                        rework = (task.status == "completed" and
                                  formatter.task_store.progress_status(
                                      self.user_ref, task.task_id[:8]) == "needs_verification")
                        goal_attention |= rework
                        evidence = formatter.task_store.evidence(self.user_ref, task.task_id[:8]) or ()
                        latest_handoff = (db.execute(
                            "SELECT h.handoff_id,h.status,x.status AS execution_status FROM agent_handoffs h "
                            "LEFT JOIN codex_executions x ON x.handoff_id=h.handoff_id "
                            "WHERE h.task_id=? AND h.user_ref=? AND h.project_id=? "
                            "ORDER BY h.created_at DESC,h.handoff_id DESC LIMIT 1",
                            (task.task_id, self.user_ref, project.project_id)).fetchone()
                            if project else None)
                        artifact_store = AgentArtifactStore(db) if project else None
                        artifacts = (
                            artifact_store.for_task(
                                self.user_ref, project.project_id, task.task_id[:8]) if project else ())
                        artifact_items = "".join(
                            f"<li>产物 {row['artifact_id'][:8]}｜交接 {row['handoff_id'][:8]}｜"
                            f"{html.escape(row['relative_path'])}｜SHA-256 {row['sha256'][:12]}…｜"
                            f"回执 {html.escape(receipt)}｜"
                            f"文件 {html.escape(file_state)}｜{html.escape(state)}｜"
                            f"人工核验：{artifact_store.review_label(row, state)}</li>"
                            for row, state in artifacts
                            for receipt, file_state in [artifact_store.states(row)])
                        show_handoff = (latest_handoff and
                            (latest_handoff["status"] in {"pending", "ready", "needs_verification"}
                             or (latest_handoff["status"] == "cancelled" and
                                 latest_handoff["execution_status"] == "unknown")))
                        unknown_note = (router.unknown_execution_note(
                            self.user_ref, project.project_id, task.task_id) if router else "")
                        goal_attention |= bool(unknown_note)
                        handoff_note = ("<p>交接提示：" + html.escape(
                            router.advise(self.user_ref, project.project_id, task.task_id[:8]) or "交接不可用")
                            + (f"｜查看：委派详情 {latest_handoff['handoff_id'][:8]}"
                               if latest_handoff else "") + "</p>"
                            if show_handoff or unknown_note else "")
                        rework_note = (
                            "<p>下一步：Goal 已完成，保留历史；请人工核对证据争议，不能重开该 Task。</p>"
                            if rework and goal.status == "completed" else
                            f"<p>下一步：核对失效原因；如需重做，发送 开始目标任务 "
                            f"{task.task_id[:8]}，再核验新证据。旧批准不会重放。</p>" if rework else "")
                        evidence_items = "".join(
                            f"<li>{item.evidence_id[:8]}｜{html.escape(item.evidence_type)}｜"
                            f"{'有效' if item.valid else '已失效'}｜{html.escape(item.recorded_at)}｜"
                            f"{html.escape(item.summary)}</li>" for item in evidence[-5:])
                        task_items.append(
                            f"<li><details{' open' if unknown_note or rework else ''}><summary>Task {task.task_id[:8]}｜{html.escape(task.title)}｜"
                            f"{html.escape(formatter._task_status(task))}｜有效证据 {sum(item.valid for item in evidence)} 条"
                            f"{'｜执行效果待核对' if unknown_note else ''}"
                            f"</summary><p>完成标准：{html.escape(task.success_criteria)}｜更新：{html.escape(task.updated_at)}</p>"
                            f"{handoff_note}{rework_note}<ul>{evidence_items or '<li>暂无证据</li>'}</ul>"
                            f"<p>委派产物：</p><ul>{artifact_items or '<li>暂无</li>'}</ul></details></li>")
                    panels.append(
                        f"<details{' open' if goal_attention else ''}><summary>{html.escape(goal.title)}｜{html.escape(_LIFECYCLE_LABELS.get(goal.status, goal.status))}｜"
                        f"推进 {html.escape(_LIFECYCLE_LABELS.get(goal_store.lifecycle(self.user_ref, goal.goal_id[:8]), '待确认'))}｜"
                        f"{goal.goal_id[:8]}｜Task {len(tasks)} 项｜更新 {html.escape(updated[goal.goal_id])}"
                        f"{'｜执行效果待核对' if goal_attention else ''}</summary>"
                        f"<pre>{html.escape(formatter._format(goal))}</pre>"
                        f"<h3>关联 Task 与证据</h3><ul>{''.join(task_items) or '<li>暂无关联 Task</li>'}</ul></details>")
            finally:
                db.close()
            project_items = "".join(
                "<li>" + html.escape(item.name) + "｜" + html.escape(item.project_id)
                + "｜更新 " + html.escape(item.updated_at)
                + ("｜敏感" if item.sensitivity == "sensitive" else "｜普通")
                + ("｜已归档" if item.status == "archived" else
                   "｜当前" if project and item.project_id == project.project_id else
                   self._switch_form("进入项目 " + item.project_id, "进入项目", csrf))
                + "</li>" for item in projects)
            switch_personal = ("" if project is None else
                               self._switch_form("进入个人模式", "进入个人模式", csrf))
            sensitivity_control = ("" if project is None else self._switch_form(
                "恢复当前项目普通" if project.sensitivity == "sensitive" else "标记当前项目敏感",
                "恢复普通" if project.sensitivity == "sensitive" else "标记敏感", csrf))
            return self._reply(start_response, "200 OK", "总览",
                f"<p>用户：{html.escape(self.user_ref)}｜模式：{html.escape(mode)}</p>"
                f"<section><h2>作用域</h2>{switch_personal}{sensitivity_control}<ul>{project_items}</ul></section>"
                f"<h2>当前作用域目标（共 {len(all_goals)} 项，最多显示 20 项）</h2>"
                + "".join(panels) +
                "<p>可输入现有 Stephen 控制指令查看 Goal/Task/Evidence 和委派状态，或预览变更。</p>"
                "<form action='/preview' method='post'><label>指令 <input name='command' required size='65'></label>"
                f"<input type='hidden' name='csrf' value='{csrf}'><button>预览</button></form>")
        if path in ("/preview", "/execute") and method == "POST":
            try:
                form = self._form(environ)
                if not hmac.compare_digest(form["csrf"], csrf):
                    raise ValueError("CSRF check failed")
                command = form["command"]
                kind = command_kind(command)
                if kind is None or len(command) > 16000:
                    raise ValueError("unsupported control command")
                db = connect(self.db_path)
                try:
                    require_schema(db)
                    project = ScopeStore(db).current(self.user_ref)
                    mode_id = project.project_id if project else "personal"
                    state = control_revision(db, self.user_ref)
                    if path == "/preview":
                        target = "只读指令；不会修改状态。"
                        if kind == "write":
                            _, mode_id, state, target = preview_control(
                                db, self.user_ref, command)
                        request_id = uuid4().hex
                        proof = self._sign("preview:" + token + ":" + mode_id + ":" + state + ":" + request_id + ":" + command)
                        body = (f"<p>用户：{html.escape(self.user_ref)}｜当前作用域：{html.escape(mode_id)}</p>"
                                f"<pre>{html.escape(command)}</pre>"
                                f"<p>操作目标：{html.escape(target)}</p>"
                                "<p>确认后将执行一次；若其他入口切换了模式，请重新预览。</p>"
                                "<form action='/execute' method='post'>"
                                f"<input type='hidden' name='csrf' value='{csrf}'>"
                                f"<input type='hidden' name='command' value='{html.escape(command, quote=True)}'>"
                                f"<input type='hidden' name='mode' value='{html.escape(mode_id)}'>"
                                f"<input type='hidden' name='state' value='{state}'>"
                                f"<input type='hidden' name='request_id' value='{request_id}'>"
                                f"<input type='hidden' name='proof' value='{proof}'>"
                                "<button>确认执行</button></form><p><a href='/'>返回总览</a></p>")
                        return self._reply(start_response, "200 OK", "操作预览", body)
                    expected = self._sign("preview:" + token + ":" + form["mode"] + ":" + form["state"] + ":" + form["request_id"] + ":" + command)
                    prior = db.execute("SELECT 1 FROM conversation_messages WHERE channel='web' "
                                       "AND sender_ref=? AND message_id=?",
                                       (self.user_ref, form["request_id"])).fetchone()
                    if (not hmac.compare_digest(expected, form["proof"])
                            or (prior is None and (mode_id != form["mode"]
                                                   or state != form["state"]))):
                        raise ValueError("preview expired or scope changed")
                    response, mode = execute(db, self.user_ref, self.user_ref, command,
                                             form["request_id"], command if kind == "write" else None,
                                             channel="web", expected_mode=form["mode"],
                                             expected_state=form["state"],
                                             planner_model=self.planner_model,
                                             planner_fallback=self.planner_fallback, response_model=self.response_model)
                finally:
                    db.close()
            except (ValueError, KeyError, UnicodeError):
                return self._reply(start_response, "409 Conflict", "请重新预览",
                                   "<p>指令、确认或作用域已变化；请求未执行。<a href='/'>返回总览</a></p>")
            return self._reply(start_response, "200 OK", "操作结果",
                               f"<p>用户：{html.escape(self.user_ref)}｜模式：{html.escape(mode)}｜状态：{html.escape(response.status)}</p>"
                               f"<pre>{html.escape(response.text)}</pre><p><a href='/'>返回总览</a></p>")
        return self._reply(start_response, "404 Not Found", "未找到", "<p>无此页面。</p>")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Stephen loopback Web control")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--models-env", type=Path,
                        help="explicit model settings for route preview and approval")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    primary = alternate = response = None
    if args.models_env is not None:
        from runtime.conversation.model_settings import load_model_settings
        from runtime.conversation.wecom_dev import model_client, planner_fallback_client
        settings = load_model_settings(args.models_env)
        primary = model_client(settings.get("PLANNER_MODEL"), settings=settings)
        response = model_client(settings.get("RESPONSE_MODEL"), settings=settings)
        alternate = planner_fallback_client(primary, settings=settings)
    app = WebControlApp(args.db, json.loads(args.config.read_text(encoding="utf-8")),
                        planner_model=primary, planner_fallback=alternate, response_model=response)
    db = connect(args.db)
    try:
        require_schema(db)
    finally:
        db.close()
    with make_server("127.0.0.1", args.port, app, handler_class=QuietHandler) as server:
        print(f"Stephen Web: http://127.0.0.1:{args.port}/login")
        server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())













