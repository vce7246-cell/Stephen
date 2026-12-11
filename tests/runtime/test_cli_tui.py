"""Exercise the optional TUI with Windows pipe keys, the actual CLI and synthetic data."""
import io
import json
import os
from contextlib import closing
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from unittest.mock import patch

from runtime.cli import __main__ as cli, tui
from runtime.cli.mock_runtime import LocalMockExecutor
from runtime.database.connection import connect
from runtime.harness.llm_client import OpenAICompatibleProvider
from runtime.router.task_execution import CodexProcessExecutor
from tests.runtime import test_phase1a_cli_closure as fixtures

try:
    from prompt_toolkit import application
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output import DummyOutput
except ImportError:
    create_pipe_input = None


class CliTuiTests(TestCase):
    @skipUnless(create_pipe_input, 'optional TUI dependency is absent')
    def test_multiline_paste_plan_and_approval_use_same_cli_session(self):
        fixture = fixtures.Phase1ACliClosureTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        argv = ['--db', str(fixture.path), '--binding', str(fixture.binding), '--interactive',
                '--tui', '--mock', '--mock-batch-id', fixture.batch]
        request = '计划预览：请基于当前源码制定开发计划。'
        pasted = '请说明登录功能的改动范围。\n请说明对应的测试。'
        rendered = []
        widths = []
        failures = []

        class Output(DummyOutput):
            columns = 100

            def get_size(self):
                widths.append(self.columns)
                return Size(rows=34, columns=self.columns)

        def capture_screen(app):
            screen = app.renderer.last_rendered_screen
            if screen is not None:
                # Terminal writes are deltas; inspect the actual composed rows.
                rendered.append('\n'.join(
                    ''.join(row[x].char for x in sorted(row)).rstrip()
                    for _, row in sorted(screen.data_buffer.items())
                ))

        make_app = application.Application

        def wait_for(*tokens):
            deadline = monotonic() + 8
            while monotonic() < deadline:
                screen = rendered[-1] if rendered else ''
                if all(token in screen for token in tokens):
                    return screen
                sleep(.01)
            raise AssertionError(f'未渲染状态 {tokens!r}；终端：{screen!r}')

        def drive(foreground):
            output = Output()
            with create_pipe_input() as pipe:
                def actor():
                    try:
                        wait_for('可以输入', 'Synthetic login project', 'LOCAL MOCK')
                        pipe.send_text('/')
                        wait_for('/status', '/model', '/help')
                        pipe.send_text('stat\r')
                        wait_for('会话状态：')
                        pipe.send_text('/mo\r')
                        wait_for('当前渠道和模型：')
                        pipe.send_text(request + '\x0a')
                        pipe.send_text('\x1b\x0a')
                        pipe.send_text('\x1b[200~' + pasted.replace('\n', '\r\n') + '\x1b[201~')
                        wait_for('请说明对应的测试。')
                        self.assertNotIn('待审批', '\n'.join(rendered))
                        pipe.send_text('\r')
                        screen = wait_for('待审批', 'accounts.py', '测试方案', '风险', '回滚方案',
                                          '批准计划 / 取消计划')
                        self.assertNotRegex(screen, r'[0-9a-f]{8} v1')
                        output.columns = 66
                        pipe.send_text('查看当前计划\r')
                        wait_for('查看当前计划', '批准计划 / 取消计划')
                        pipe.send_text('批准计划\x1b[15~')
                        wait_for('开发计划 · 已批准', '可以输入')
                        pipe.send_text('批准计划\r')
                        wait_for('没有打开待审批计划')
                        pipe.send_text(request + '\r')
                        wait_for('批准计划 / 取消计划')
                        pipe.send_text('取消计划\r')
                        wait_for('开发计划 · 已取消', '可以输入')
                        pipe.send_text(request + '\r')
                        wait_for('批准计划 / 取消计划')
                        with closing(connect(fixture.path)) as db, db:
                            db.execute("UPDATE natural_control_approvals SET expires_at='2000-01-01T00:00:00+00:00'")
                        pipe.send_text('批准计划\r')
                        wait_for('计划过期或授权已变化，未变更', '暂未执行')
                    except Exception as exc:
                        failures.append(exc)
                    finally:
                        pipe.send_text('\x1b[21~')
                        sleep(.3)
                        pipe.close()

                worker = Thread(target=actor)
                worker.start()
                try:
                    with patch.object(application, 'Application',
                                      side_effect=lambda **kw: make_app(after_render=capture_screen, **kw)):
                        return run_tui(foreground, input=pipe, output=output)
                finally:
                    worker.join()

        run_tui = tui.run_tui
        inp, out = io.StringIO(), io.StringIO()
        with (patch.object(cli, 'windows_sid', return_value=fixture.SID),
              patch.object(inp, 'isatty', return_value=True), patch.object(out, 'isatty', return_value=True),
              patch('sys.stdin', inp), patch('sys.stdout', out), patch.object(tui, 'run_tui', side_effect=drive),
              patch.dict(os.environ, {'STEPHEN_PROJECT_ROOTS': json.dumps({fixture.project:str(fixture.root)})}),
              patch.object(LocalMockExecutor, 'run', side_effect=AssertionError('executor invoked')) as execute,
              patch.object(CodexProcessExecutor, 'run', side_effect=AssertionError('real Codex invoked')) as codex,
              patch.object(OpenAICompatibleProvider, 'complete', side_effect=AssertionError('real API invoked')) as api):
            rc = cli.main(argv)
        if failures:
            raise failures[0]
        self.assertEqual(0, rc)
        self.assertIn(66, widths)
        self.assertIn('请说明登录功能的改动范围。', '\n'.join(rendered))
        plans = [m.get('execution_context') or {} for m in fixture.messages()]
        changes = [plan for plan in plans if plan.get('kind') == 'local_mock_plan']
        self.assertEqual(['pending', 'approved', 'pending', 'cancelled', 'pending'],
                         [change['status'] for change in changes])
        self.assertEqual(changes[0]['plan'], changes[1]['plan'])
        self.assertEqual(changes[2]['plan'], changes[3]['plan'])
        self.assertEqual(['planner'] * 3, [row['call_stage'] for row in fixture.calls()])
        self.assertNotRegex('\n'.join(rendered), r'[0-9a-f]{8} v1')
        for forbidden in (execute, codex, api):
            forbidden.assert_not_called()
