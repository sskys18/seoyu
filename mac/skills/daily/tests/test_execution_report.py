import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('report_execution', ROOT / 'scripts/track_execution.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)

class ExecutionReportTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[4] / '.gjc/evidence/knowledge/execution-report-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.runner = module.Runner(self.base / 'runs', self.base)
        self.runner.init('example', ['capture', 'verify'])

    def test_planned_and_completed_reports_are_idempotent_and_private(self):
        first = self.runner.report('example')
        path = self.base / first['path']
        self.assertIn('Succeeded: 0/2', path.read_text())
        self.assertIn('| capture | planned | 0 |', path.read_text())
        self.assertFalse(self.runner.report('example')['written'])
        self.runner.run('example', 'capture', [sys.executable, '-c', 'print("PRIVATE_OUTPUT_DO_NOT_COPY")'])
        result = self.runner.report('example')
        self.assertTrue(result['written'])
        body = path.read_text()
        self.assertIn('Succeeded: 1/2', body)
        self.assertIn('| capture | succeeded | 1 |', body)
        self.assertNotIn('PRIVATE_OUTPUT_DO_NOT_COPY', body)
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertFalse(self.runner.report('example')['written'])

    def test_manual_edits_and_symlinks_are_not_overwritten(self):
        result = self.runner.report('example')
        path = self.base / result['path']
        path.write_text(path.read_text() + 'Owner edit\n')
        before = path.read_bytes()
        with self.assertRaisesRegex(module.TrackingError, 'User-edited'):
            self.runner.report('example')
        self.assertEqual(path.read_bytes(), before)
        path.unlink()
        target = self.base / 'owner.md'
        target.write_text('owner work')
        path.symlink_to(target)
        with self.assertRaises(module.TrackingError):
            self.runner.report('example')
        self.assertEqual(target.read_text(), 'owner work')

    def test_failed_attempt_and_explicit_retry_remain_visible(self):
        self.runner.run('example', 'capture', [sys.executable, '-c', 'raise SystemExit(7)'])
        result = self.runner.report('example')
        path = self.base / result['path']
        self.assertIn('| capture | failed | 1 |', path.read_text())
        self.runner.run('example', 'capture', [sys.executable, '-c', 'print("ok")'], retry=True)
        result = self.runner.report('example')
        body = path.read_text()
        self.assertIn('| capture | succeeded | 2 |', body)
        self.assertIn('capture attempt 1:', body)
        self.assertIn('capture attempt 2:', body)
        self.assertIn('retries: 1', body)

if __name__ == '__main__':
    unittest.main()
