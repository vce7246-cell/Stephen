import asyncio
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from runtime.cli import tui_project, tui_session
from runtime.cli.mock_runtime import LocalMockClient, LocalMockExecutor, LocalMockProvider
from stephen_tui import cli
from tests.runtime import test_phase1a_cli_closure as fixtures


def test_daily_project_without_personal_model_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv('STEPHEN_TEST_TEMP', str(tmp_path))
    fixture = fixtures.Phase1ACliClosureTests()
    try:
        fixture.setUp()
        monkeypatch.chdir(fixture.root)
        monkeypatch.setenv('STEPHEN_PROJECT_ROOTS', json.dumps({fixture.project: str(fixture.root)}))
        monkeypatch.setattr(tui_session, 'windows_sid', lambda: fixture.SID)

        def missing_personal(*args, **kwargs):
            raise RuntimeError('no personal credentials')

        monkeypatch.setattr(tui_session, 'model_client', missing_personal)
        provider = LocalMockProvider(choice=None)
        provider.bind_mock(fixture.user)
        client = LocalMockClient(provider, provider_id='mock', model_id=provider.model,
                                 conversation_budget_required=True, max_output_tokens=300)
        monkeypatch.setattr(tui_project, 'create_standalone_proxy_client', lambda *args: client)
        def execution_adapter(*, model):
            assert model == 'standalone-test-model'
            return LocalMockExecutor()

        monkeypatch.setattr(tui_project, 'CodexProcessExecutor', execution_adapter)

        home = tmp_path / 'account'
        config = home / '.stephen' / 'config.toml'
        config.parent.mkdir(parents=True)
        metadata = tmp_path / 'metadata.json'
        metadata.write_text(json.dumps({'expires_at': fixture.end.isoformat()}), encoding='utf-8')
        profile = dict(database=str(fixture.path), binding=str(fixture.binding), execution_model='standalone-test-model',
                       proxy_config=str(metadata), proxy_secret_store=str(tmp_path), proxy_batch_id=fixture.batch)
        config.write_text('[task]\n' + '\n'.join(key + '=' + json.dumps(value) for key, value in profile.items()),
                          encoding='utf-8')
        monkeypatch.setattr(Path, 'home', lambda: home)

        def turn(session, text):
            async def read():
                return ''.join([event.get('text', event.get('message', '')) async for event in session.send(text)])
            return asyncio.run(read())

        original = []

        def new(session, **kwargs):
            original.append(session.session_id)
            assert '请先查看当前计划' in turn(session, '批准计划')
            result = turn(session, '计划预览：请基于当前源码制定开发计划，改进登录流程。')
            assert '待审批' in result
            code = fixture.db.execute("SELECT approval_code FROM natural_control_approvals "
                                      "WHERE user_ref=? AND session_id=?", (fixture.user, session.session_id)).fetchone()[0]
            calls = len(provider.calls)
            assert '请明确' in turn(session, '确认操作 ' + code)
            assert '请明确' in turn(session, '创建目标：另一个目标')
            assert fixture.db.execute("SELECT status FROM natural_control_approvals WHERE approval_code=?",
                                      (code,)).fetchone()[0] == 'pending'
            assert len(provider.calls) == calls
            return 0

        monkeypatch.setattr(cli, 'run_app', new)
        assert cli.main([]) == 0

        def restored(fresh, **kwargs):
            assert '请先查看当前计划' in turn(fresh, '批准计划')
            assert original[0] in fresh.history.sessions()
            session, history = fresh.history.restore(original[0], False)
            assert history == ()
            assert '请先查看当前计划' in turn(session, '批准计划')
            assert '待审批' in turn(session, '查看当前计划')
            approved = turn(session, '批准计划')
            assert '创建任务并预览执行' in approved
            calls = len(provider.calls)
            receipt = "SELECT * FROM natural_control_approvals WHERE session_id=? AND user_ref=?"
            params = (session.session_id, fixture.user)
            before = tuple(fixture.db.execute(receipt, params).fetchone())
            again = turn(session, '批准计划')
            assert approved.split('｜')[0] + '｜已批准' in again
            assert '创建任务并预览执行' in again
            assert tuple(fixture.db.execute(receipt, params).fetchone()) == before
            assert not fixture.db.execute('SELECT 1 FROM daily_task_context WHERE session_id=?',
                                          (session.session_id,)).fetchone()
            assert '请先查看当前计划' in turn(fresh, '批准计划')
            assert len(provider.calls) == calls
            assert '当前项目和会话没有计划' in turn(fresh, '查看当前计划')
            assert not fixture.db.execute('SELECT 1 FROM codex_executions').fetchone()
            calls = len(provider.calls)
            assert fixture.scope.disable_model_access(fixture.user, fixture.project)
            assert '没有已绑定的执行任务' in turn(session, '停止当前任务')
            assert '模型授权不可用' in turn(session, '确认执行 deadbeef')
            monkeypatch.chdir(tmp_path)
            assert '授权的目录内' in turn(session, '确认执行 deadbeef')
            fixture.scope.select(fixture.user, None)
            assert '请先选择获准的项目' in turn(session, '确认执行 deadbeef')
            assert len(provider.calls) == calls
            return 0

        monkeypatch.setattr(cli, 'run_app', restored)
        assert cli.main([]) == 0
        monkeypatch.chdir(fixture.root)
        fixture.scope.select(fixture.user, fixture.project)
        metadata.unlink()
        def offline(fresh, **kwargs):
            restored_session, _ = fresh.history.restore(original[0], False)
            assert '没有已绑定的执行任务' in turn(restored_session, '查看执行结果')
            assert '没有已绑定的执行任务' in turn(restored_session, '查看执行状态')
            return 0
        monkeypatch.setattr(cli, 'run_app', offline)
        assert cli.main([]) == 0
    finally:
        monkeypatch.chdir(tmp_path)
        fixture.doCleanups()


def test_project_profile_does_not_accept_repository_task_settings(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    repository = tmp_path / 'repository'
    (repository / '.stephen').mkdir(parents=True)
    (repository / '.stephen' / 'config.toml').write_text('[task]\nproxy_batch_id="untrusted"', encoding='utf-8')
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.chdir(repository)
    assert cli._task_settings() == {}


def test_single_prompt_declines_task_controls(monkeypatch, capsys):
    monkeypatch.setattr(cli, '_task_settings', lambda: {})
    assert cli.main(['-p', '确认执行 deadbeef']) == 1
    result = capsys.readouterr()
    assert not result.out and '同一交互会话' in result.err


def test_interrupt_discards_plan_and_result_that_never_reached_the_terminal():
    async def run():
        started, release = Event(), Event()
        runtime = SimpleNamespace(scope=SimpleNamespace(current=lambda user: object()), tasks=SimpleNamespace(),
                                  user='owner', sender='sid', db=None, result_inboxes={})
        session = tui_project.DailyAgentSession(None, 'original', 'owner', reply_models=None, project=runtime)

        def pending(text):
            started.set()
            assert release.wait(2)
            session.project.shown_plan = ('project', '1234abcd v1')
            runtime.tasks.daily_review_shown = ('owner', 'original', 'execution', 'receipt')
            return SimpleNamespace(status='completed', text='undelivered')

        session.project.receive = pending
        async def read():
            return [event async for event in session.send('查看执行结果')]

        consumer = asyncio.create_task(read())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            session.interrupt()
        finally:
            release.set()
        assert await consumer == [{'type': 'error', 'message': '生成已中断'}]
        assert session.project.shown_plan is None and runtime.tasks.daily_review_shown is None

    asyncio.run(run())


def test_undelivered_task_summary_waits_for_original_project_and_restored_session():
    async def run():
        runtime = tui_project.DailyProjectRuntime(None, None, 'owner', 'sid', {}, None)
        current = ['project-a']
        loop = asyncio.get_running_loop()
        checking, finish, scope_changed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        def project_id():
            if current[0] == 'project-b':
                loop.call_soon_threadsafe(scope_changed.set)
            return current[0]

        runtime.notification_project = project_id

        def session(name):
            agent = tui_project.DailyAgentSession(None, name, 'owner', reply_models=None, project=runtime)

            async def terminal(execution):
                assert execution == 'task-execution'
                checking.set()
                await finish.wait()
                return '原任务已结束'

            agent._terminal_notice = terminal
            return agent

        original = session('original')
        submitted = SimpleNamespace(execution_context=dict(kind='daily_task_submitted',
                                    project_id='project-a', execution_id='task-execution'))
        original._queue_submission(submitted)
        source = original.task_notifications()
        pending = asyncio.create_task(anext(source))
        await asyncio.wait_for(checking.wait(), 2)
        current[0] = 'project-b'
        finish.set()
        await asyncio.wait_for(scope_changed.wait(), 2)
        assert not pending.done()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await source.aclose()

        current[0] = 'project-a'
        other = session('another-conversation').task_notifications()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(other), .1)
        restored = session('original')
        source = restored.task_notifications()
        assert await asyncio.wait_for(anext(source), 2) == '原任务已结束'
        restored._queue_submission(submitted)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(source), .1)

    asyncio.run(run())
