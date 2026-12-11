"""Phase 1A local Mock CLI Agent workflow tests."""
import json
import unittest
from unittest.mock import patch

from runtime.cli.mock_runtime import create_local_mock_runtime
from tests.runtime import test_conversation_model_budget as budget


class Phase1ACliAgentTests(budget.ConversationBudgetTests):
    def setUp(self):
        super().setUp()
        self.provider.choice = 'CODEX'
        self.runtime.close()
        self.runtime = create_local_mock_runtime(self.path, self.user, self.executor,
                                                  client=self.client, plans=self.fixture.plan)
        self.mock_provider = self.runtime.agent_factory(self.db).harness.planner.model.provider
        self.mock_provider.choice = 'CODEX'
        self.addCleanup(self.runtime.close)
        self.gateway = self.runtime.gateway(self.db, (self.cli_adapter,), user_ref=self.user)

    def test_mock_runtime_is_independently_assembled_and_budgeted(self):
        self.fund()
        response = self.cli('帮我分析当前项目，并制定一个增加用户登录功能的开发计划。')
        self.assertEqual('waiting_input', response.status)
        self.assertIn('执行预览', response.text)
        self.assertEqual([], self.executor.calls)
        rows = self.rows()
        self.assertGreaterEqual(len(rows), 1)

    def test_plan_approval_records_only_and_does_not_start_executor(self):
        self.fund()
        response = self.cli('帮我分析当前项目，并制定一个增加用户登录功能的开发计划。')
        self.assertEqual('waiting_input', response.status)
        approved = self.cli('确认')
        self.assertIn(approved.status, {'waiting_input', 'completed', 'blocked'})
        self.assertEqual([], self.executor.calls)
        self.assertFalse(self.db.execute('SELECT 1 FROM codex_executions').fetchone())

    def test_normal_writing_uses_direct_path_without_goal_creation(self):
        self.mock_provider.choice = 'DIRECT'
        before = self.db.execute('SELECT COUNT(*) FROM personal_goals').fetchone()[0]
        self.fund()
        response = self.cli('帮我写一段项目介绍')
        self.assertEqual('completed', response.status)
        self.assertEqual(before, self.db.execute('SELECT COUNT(*) FROM personal_goals').fetchone()[0])


if __name__ == '__main__':
    unittest.main()


def load_tests(loader, tests, pattern):
    names = [
        'tests.runtime.test_phase1a_cli_agent.Phase1ACliAgentTests.test_mock_runtime_is_independently_assembled_and_budgeted',
        'tests.runtime.test_phase1a_cli_agent.Phase1ACliAgentTests.test_plan_approval_records_only_and_does_not_start_executor',
        'tests.runtime.test_phase1a_cli_agent.Phase1ACliAgentTests.test_normal_writing_uses_direct_path_without_goal_creation',
    ]
    return loader.loadTestsFromNames(names)
