import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from runtime.router.codex_models import resolve_execution_model


class CodexModelCatalogTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(os, 'environ', {**os.environ, 'CODEX_HOME': directory}))
        self.cache = Path(directory) / 'models_cache.json'
        self.models = [dict(slug='hidden', visibility='hide', priority=0),
                       dict(slug='other', visibility='list', priority=3),
                       dict(slug='default', visibility='list', priority=1)]
        self.now = datetime.now(timezone.utc)
        self.receipt = dict(models=self.models, identity='fixture-account', client_version='test',
                            fetched_at=self.now.isoformat())
        self.native = self.enterContext(patch('runtime.router.codex_models.subprocess.run'))
        catalog = [dict(item, base_instructions='expanded by CLI') for item in reversed(self.models)]
        self.native.return_value = CompletedProcess([], 0, json.dumps({'models': catalog}))

    def select(self, model=None, **overrides):
        self.cache.write_text(json.dumps({**self.receipt, **overrides}), encoding='utf-8')
        return resolve_execution_model('reviewed-codex', model, version='test')

    def test_uses_only_visible_models_from_the_same_standalone_cli(self):
        self.assertEqual('default', self.select())
        self.assertEqual('other', self.select('other'))
        self.assertEqual(['reviewed-codex', 'debug', 'models'], self.native.call_args.args[0])
        for unavailable in ('desktop-only', 'hidden', ''):
            with self.subTest(unavailable=unavailable), self.assertRaises(ValueError):
                self.select(unavailable)

    def test_rejects_fallback_other_clients_expired_and_missing_account_catalogs(self):
        for overrides in ({'models': []}, {'client_version': 'desktop'}, {'identity': None},
                          {'fetched_at': (self.now - timedelta(minutes=6)).isoformat()},
                          {'fetched_at': (self.now + timedelta(minutes=1)).isoformat()},
                          {'fetched_at': 'bad'}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, '无法核对'):
                self.select('other', **overrides)
        self.native.side_effect = TimeoutExpired('debug models', 15)
        with self.assertRaisesRegex(ValueError, '无法核对'):
            self.select()

    def test_recovers_when_desktop_replaces_the_first_catalog_receipt(self):
        def refresh(*args, **kwargs):
            if self.native.call_count == 2:
                self.cache.write_text(json.dumps(self.receipt), encoding='utf-8')
            return self.native.return_value

        self.native.side_effect = refresh
        self.assertEqual('other', self.select('other', client_version='desktop'))
        self.assertEqual(2, self.native.call_count)
