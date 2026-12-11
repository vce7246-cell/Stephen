"""Guarded cross-process subscription test; only launches this file's Fake CLI child."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
from runtime.cli import __main__ as cli
from runtime.cli.mock_runtime import LocalMockExecutor, SubscriptionMockProvider
from runtime.harness.llm_client import OpenAICompatibleProvider
from runtime.router import task_execution
from tests.runtime.test_subscription_cli import SID, SubscriptionCliTests

ROOT = Path(os.environ['STEPHEN_TEST_TEMP']).resolve(strict=True)
SCRIPT = Path(__file__).resolve()
REAL_CONNECT, REAL_POPEN = sqlite3.connect, subprocess.Popen


def deny(*args, **kwargs):
    raise AssertionError('real network, provider, executor or child launch forbidden')


def fixture_path(value):
    path = Path(value).resolve()
    if not path.is_relative_to(ROOT):
        deny()
    return path


def checked_db(database, *args, **kwargs):
    return REAL_CONNECT(fixture_path(database), *args, **kwargs)


def guard():
    stack = ExitStack()
    for module, attr in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                         (socket.socket, 'sendto'), (socket, 'create_connection'),
                         (socket, 'getaddrinfo'), (subprocess, 'Popen'),
                         (OpenAICompatibleProvider, '__init__'), (OpenAICompatibleProvider, 'complete'),
                         (LocalMockExecutor, 'run'), (task_execution.CodexProcessExecutor, 'run'),
                         (task_execution, '_git')):
        stack.enter_context(patch.object(module, attr, deny))
    stack.enter_context(patch.object(sqlite3, 'connect', checked_db))
    return stack


def child(directory, batch, marker_name, behavior):
    root = fixture_path(directory)
    marker = fixture_path(root / marker_name)
    if marker.parent != root or marker.exists() or behavior not in {'normal', 'hold_abort'}:
        deny()
    original = SubscriptionMockProvider._fake_upstream

    def upstream(provider, path, body):
        with marker.open('a', encoding='utf-8') as wire:
            wire.write(json.dumps({'pid': os.getpid(), 'path': path, 'request': json.loads(body)},
                                  ensure_ascii=False) + '\n')
        if behavior == 'hold_abort':
            release = marker.with_suffix('.abort')
            for _ in range(1000):
                if release.exists():
                    os._exit(79)
                time.sleep(.01)
            raise TimeoutError('orchestrator never released held request')
        return original(provider, path, body)

    with guard(), patch.object(cli, 'windows_sid', return_value=SID), patch.object(
            SubscriptionMockProvider, '_fake_upstream', upstream):
        return cli.main(['--db', str(root/'fixture.sqlite'), '--binding', str(root/'binding.json'),
                         '--interactive', '--mock', '--mock-batch-id', batch, '--mock-subscription'])


class Processes(unittest.TestCase):
    def setUp(self):
        fixture = SubscriptionCliTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.fund(subscription=True)
        self.fixture = fixture

    def launch(self, name, prompt, behavior='normal'):
        f = self.fixture
        marker = fixture_path(f.root / f'{name}.jsonl')
        env = {k: os.environ[k] for k in ('SystemRoot', 'TEMP', 'TMP') if k in os.environ}
        synthetic_profile = f.root / 'synthetic-profile'
        synthetic_profile.mkdir(exist_ok=True)
        env.update(f.project_env(), STEPHEN_TEST_TEMP=str(ROOT), USERPROFILE=str(synthetic_profile))
        # This is the only process launch in the orchestrator; no input controls the command.
        process = REAL_POPEN([sys.executable, '-B', '-I', '-X', 'utf8', str(SCRIPT), '--child',
                             str(f.root), f.batch, marker.name, behavior], env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding='utf-8')
        self.addCleanup(self.reap, process)
        process.stdin.write(prompt + '\n')
        process.stdin.close()
        process.stdin = None
        return process, marker

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    def observe(self, process, code):
        out, err = process.communicate(timeout=10)
        print(f'CHILD pid={process.pid} exit={process.returncode}\nstdout:\n{out}stderr:\n{err}', flush=True)
        self.assertEqual(code, process.returncode, (out, err))
        if code == 0:
            self.assertIn('LOCAL MOCK', out)

    def test_five_actual_dispatches_survive_restart(self):
        hits = []
        for i, prompt in enumerate(('第一条问题', '第二条问题', '请先澄清第三条', '拒绝第六次')):
            process, marker = self.launch(f'round-{i}', prompt)
            self.observe(process, 0)
            if marker.exists():
                hits.extend(json.loads(line) for line in marker.read_text(encoding='utf-8').splitlines())
        self.assertEqual(5, len(hits))
        self.assertEqual(3, len({h['pid'] for h in hits}))
        self.assertTrue(all(h['path'] == '/v1/chat/completions' and
                            not {'max_tokens', 'max_completion_tokens'} & h['request'].keys() for h in hits))
        self.assertEqual(['planner', 'answer', 'planner', 'answer', 'planner'],
                         [r['call_stage'] for r in self.fixture.calls()])
        self.assertFalse(self.fixture.db.execute('SELECT 1 FROM codex_executions').fetchone())
        print('FAKE_DISPATCHES=5 PIDS=3 CLI_LIFETIMES=4 CODEX_ROWS=0', flush=True)

    def test_held_request_denies_second_process_and_abort_is_not_replayed(self):
        first, wire = self.launch('held', '固定第一个请求', 'hold_abort')
        for _ in range(500):
            if wire.exists() and wire.stat().st_size:
                break
            if first.poll() is not None:
                self.observe(first, 79)
                self.fail('first CLI exited before entering Fake upstream')
            time.sleep(.01)
        else:
            self.fail('first CLI did not enter Fake upstream')
        row, = self.fixture.calls()
        self.assertEqual('reserved', row['status'])
        self.assertIsNotNone(row['dispatched_at'])
        second, second_wire = self.launch('concurrent', '另一个进程不得立即派发')
        self.observe(second, 0)
        self.assertIsNone(first.poll())
        self.assertFalse(second_wire.exists())
        self.assertEqual([row], self.fixture.calls())
        wire.with_suffix('.abort').touch()
        self.observe(first, 79)
        third, third_wire = self.launch('restart', '异常退出后不得重放')
        self.observe(third, 0)
        self.assertFalse(third_wire.exists())
        self.assertEqual([row], self.fixture.calls())
        self.assertEqual(1, len(wire.read_text(encoding='utf-8').splitlines()))
        self.assertFalse(self.fixture.db.execute('SELECT 1 FROM codex_executions').fetchone())
        print('HELD_DISPATCHES=1 CONCURRENT_DISPATCHES=0 RESTART_DISPATCHES=0 STATUS=reserved CODEX_ROWS=0', flush=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--child']:
        raise SystemExit(child(*sys.argv[2:]))
    with guard():
        unittest.main(argv=['guarded-subscription-processes', '-v', 'Processes'])
