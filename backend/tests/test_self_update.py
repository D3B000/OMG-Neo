import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from self_update import (CHECK_INTERVAL, UPDATER, install_root, prepare,
                         record_path, summary, updater_path)


class SelfUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.install = Path(self.temp.name) / 'OMG-Neo'
        self.install.mkdir()
        (self.install / UPDATER).write_bytes(b'updater')
        self.commands = []

    def write_record(self, **changes):
        path = record_path(self.install)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {'schema': 1, 'status': 'ok', 'checkedAt': 1000.0,
                  'current': '0.0.1', 'version': '0.0.2', 'available': True,
                  'verified': True, 'package': str(path.parent / 'downloads/a.zip'),
                  'source': 'api'}
        record.update(changes)
        package = Path(record['package'])
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_bytes(b'package')
        path.write_text(json.dumps(record), encoding='utf-8')
        return path

    def runner(self, code=0, stdout='{"status":"ready"}', stderr=''):
        def run(command, **kwargs):
            self.commands.append((command, kwargs))
            return subprocess.CompletedProcess(command, code, stdout, stderr)
        return run

    def test_disabled_and_missing_updater_do_not_spawn(self):
        self.assertEqual(prepare(self.install, enabled=False,
                                 runner=self.runner())['status'], 'disabled')
        (self.install / UPDATER).unlink()
        self.assertEqual(prepare(self.install, enabled=True,
                                 runner=self.runner())['status'], 'unavailable')
        self.assertEqual(self.commands, [])

    def test_fresh_cache_is_reused_without_spawning(self):
        self.write_record()
        result = prepare(self.install, enabled=True, runner=self.runner(),
                         now=lambda: 1000.0 + CHECK_INTERVAL - 1)
        self.assertEqual(result['status'], 'cached')
        self.assertEqual(self.commands, [])

    def test_expired_cache_runs_headless_check_and_download(self):
        self.write_record(checkedAt=1.0)
        def run(command, **kwargs):
            self.commands.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, '{"status":"ready"}', '')
        result = prepare(self.install, enabled=True, runner=run, now=lambda: 100000.0)
        self.assertEqual(result['status'], 'ready')
        command, kwargs = self.commands[0]
        self.assertEqual(command, [str(self.install / UPDATER), '--check', '--download',
                                   '--silent', '--install-dir', str(self.install)])
        self.assertEqual(kwargs['timeout'], 45)
        self.assertTrue(kwargs['stdout'] is subprocess.PIPE)

    def test_updater_error_is_reported_without_launching_app(self):
        result = prepare(self.install, enabled=True,
                         runner=self.runner(code=1, stderr='bad package'),
                         now=lambda: 5000.0)
        self.assertEqual(result['status'], 'error')
        self.assertIn('bad package', result['error'])

    def test_summary_maps_cache_to_ui_states(self):
        self.assertEqual(summary(None), {'status': 'unavailable'})
        self.assertEqual(summary(self.install)['status'], 'idle')
        self.write_record()
        self.assertEqual(summary(self.install)['status'], 'ready')
        self.write_record(verified=False)
        self.assertEqual(summary(self.install)['status'], 'pending')
        self.write_record(available=False)
        self.assertEqual(summary(self.install)['status'], 'current')

    def test_dev_backend_has_no_install_root(self):
        with patch.object(sys, 'frozen', False, create=True):
            self.assertIsNone(install_root())
        self.assertEqual(updater_path(self.install), self.install / UPDATER)


if __name__ == '__main__':
    unittest.main()
