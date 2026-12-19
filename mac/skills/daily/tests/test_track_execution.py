"""Execution tests, intentionally not run during the tracking implementation."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / 'scripts/track_execution.py'
spec = importlib.util.spec_from_file_location('daily_execution_test', SCRIPT)
tracking = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tracking)


class ExecutionTrackingTests(unittest.TestCase):
    def setUp(self):
        scratch = SKILL.parents[2] / '.gjc/evidence/daily-test-scratch'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fixture = scratch / uuid.uuid4().hex
        self.fixture.mkdir(mode=0o700)
        self.root = self.fixture / 'runs'
        self.runner = tracking.Runner(self.root, self.fixture)
        self.runner.init('run1', ['alpha', 'beta'])

    def tearDown(self):
        shutil.rmtree(self.fixture)

    def command(self, source):
        return [sys.executable, '-c', source]

    def receipt_path(self, attempt=1, step='alpha'):
        return self.root / 'run1' / step / f'attempt-{attempt}.json'

    def receipt(self, attempt=1, step='alpha'):
        return json.loads(self.receipt_path(attempt, step).read_text())

    def mutate(self, value, attempt=1):
        tracking.atomic_json(self.receipt_path(attempt), value)

    def lock_owner(self, value):
        tracking.atomic_json(self.root / 'run1/alpha/lock.json', value)

    def succeeded(self):
        return self.runner.run('run1', 'alpha', self.command('print("private output")'))

    def interrupted_fixture(self):
        self.succeeded()
        value = self.receipt()
        value.update(status='running', exit_code=None, finished_at=None)
        self.mutate(value)
        self.lock_owner({'host': socket.gethostname(), 'pid': 99999999})

    def wait_for(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail('Timed out waiting for local fixture state')

    def test_success_real_outputs_hashes_private_permissions_and_summary(self):
        command = self.command('import sys; print("secret-argument"); print("private-error", file=sys.stderr)')
        self.assertEqual(self.runner.run('run1', 'alpha', command), 0)
        value = self.receipt()
        self.assertEqual((value['schema'], value['status'], value['exit_code']), ('daily.step.v1', 'succeeded', 0))
        self.assertEqual(value['command_sha256'], hashlib.sha256(json.dumps(command, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest())
        for kind, text in [('stdout', b'secret-argument\n'), ('stderr', b'private-error\n')]:
            path = self.fixture / value[kind]['path']
            self.assertEqual(path.read_bytes(), text)
            self.assertEqual(value[kind]['sha256'], hashlib.sha256(text).hexdigest())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for path in (self.root, self.root / 'run1', self.root / 'run1/alpha'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        summary = self.runner.status('run1')
        self.assertEqual(summary['declared_steps'], 2)
        self.assertEqual((summary['totals']['planned'], summary['totals']['succeeded']), (1, 1))
        serialized = json.dumps(summary)
        self.assertNotIn('secret-argument', serialized)
        self.assertNotIn('private-error', serialized)
        self.assertEqual(value['executable'], Path(sys.executable).name)
        ref = summary['steps'][0]['receipts'][0]['receipt_ref']
        self.assertEqual(ref['sha256'], hashlib.sha256(self.receipt_path().read_bytes()).hexdigest())

    def test_nonzero_failure_is_propagated_and_recorded(self):
        self.assertEqual(self.runner.run('run1', 'alpha', self.command('import sys; sys.exit(9)')), 9)
        self.assertEqual((self.receipt()['status'], self.receipt()['exit_code']), ('failed', 9))
        self.assertEqual(self.runner.status('run1')['totals']['failed'], 1)

    def test_spawn_failure_is_failed_with_private_diagnostic(self):
        self.assertEqual(self.runner.run('run1', 'alpha', ['/nonexistent-daily-executable']), 127)
        value = self.receipt()
        self.assertEqual((value['status'], value['exit_code']), ('failed', 127))
        self.assertEqual((self.fixture / value['stderr']['path']).read_bytes(), b'Local process spawn failed.\n')

    def test_start_receipt_exists_before_spawn(self):
        real_popen = tracking.subprocess.Popen
        def spawn(*args, **kwargs):
            value = self.receipt()
            self.assertEqual((value['status'], value['exit_code'], value['finished_at']), ('running', None, None))
            self.assertEqual(self.runner.status('run1')['totals']['running'], 1)
            self.assertFalse(kwargs['shell'])
            self.assertTrue(kwargs['pass_fds'])
            return real_popen(*args, **kwargs)
        with patch.object(tracking.subprocess, 'Popen', side_effect=spawn):
            self.succeeded()

    def test_explicit_retry_preserves_history_and_counts(self):
        self.runner.run('run1', 'alpha', self.command('raise SystemExit(5)'))
        original = self.receipt_path().read_bytes()
        with self.assertRaises(tracking.TrackingError):
            self.succeeded()
        self.assertEqual(self.runner.run('run1', 'alpha', self.command('print("retry")'), retry=True), 0)
        self.assertEqual(self.receipt_path().read_bytes(), original)
        self.assertEqual(self.receipt(2)['attempt'], 2)
        self.assertEqual(self.runner.status('run1')['retry_count'], 1)
        with self.assertRaises(tracking.TrackingError):
            self.runner.run('run1', 'beta', self.command('pass'), retry=True)

    def test_completed_step_refuses_all_reentry(self):
        self.succeeded()
        for retry in (False, True):
            with self.subTest(retry=retry), self.assertRaises(tracking.TrackingError):
                self.runner.run('run1', 'alpha', self.command('pass'), retry=retry)
        self.assertFalse(self.receipt_path(2).exists())

    def test_dead_owner_recovery_is_interrupted_not_success_or_retry(self):
        self.interrupted_fixture()
        with patch.object(tracking.Runner, 'alive', return_value=False):
            result = self.runner.recover('run1')
        self.assertEqual(result['totals']['interrupted'], 1)
        self.assertIsNone(self.receipt()['exit_code'])
        self.assertFalse(self.receipt_path(2).exists())
        with self.assertRaises(tracking.TrackingError):
            self.succeeded()
        self.assertEqual(self.runner.run('run1', 'alpha', self.command('pass'), retry=True), 0)

    def test_live_and_foreign_owner_refused_without_receipt_mutation(self):
        self.interrupted_fixture()
        before = self.receipt_path().read_bytes()
        for owner in ({'host': socket.gethostname(), 'pid': os.getpid()}, {'host': 'foreign-host.invalid', 'pid': 99999999}):
            self.lock_owner(owner)
            for action in (lambda: self.runner.recover('run1'), lambda: self.succeeded()):
                with self.subTest(owner=owner), self.assertRaises(tracking.TrackingError):
                    action()
                self.assertEqual(self.receipt_path().read_bytes(), before)

    def test_running_without_owner_cannot_be_recovered(self):
        self.interrupted_fixture()
        self.lock_owner(None)
        with self.assertRaises(tracking.TrackingError):
            self.runner.recover('run1')
        self.assertEqual(self.receipt()['status'], 'running')

    def test_corrupt_receipt_and_evidence_refuse_status(self):
        self.succeeded()
        value = self.receipt()
        for field, replacement in [('schema', 'other'), ('attempt', True), ('exit_code', 8), ('status', 'planned'), ('started_at', 'no-date'), ('command_sha256', 'not-a-hash')]:
            altered = dict(value, **{field: replacement})
            self.mutate(altered)
            with self.subTest(field=field), self.assertRaises(tracking.TrackingError):
                self.runner.status('run1')
        self.mutate(value)
        (self.fixture / value['stdout']['path']).write_bytes(b'tampered')
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')

    def test_malformed_json_and_lock_refuse(self):
        self.succeeded()
        self.receipt_path().write_text('{')
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')
        self.lock_owner({'host': socket.gethostname(), 'pid': False})
        with self.assertRaises(tracking.TrackingError):
            self.runner.recover('run1')

    def test_invalid_identifiers_declarations_and_unlisted_steps_refused(self):
        for value in ('../escape', '/absolute', '.', '..', 'a/b', 'a.b', '한글', 'x' * 65, ''):
            with self.subTest(value=value), self.assertRaises(tracking.TrackingError):
                self.runner.init(value, ['step'])
        for steps in ([], ['same', 'same'], ['../escape']):
            with self.subTest(steps=steps), self.assertRaises(tracking.TrackingError):
                self.runner.init('another', steps)
        with self.assertRaises(tracking.TrackingError):
            self.runner.init('run1', ['changed'])
        with self.assertRaises(tracking.TrackingError):
            self.runner.run('run1', 'unlisted', self.command('pass'))
        self.assertEqual(self.runner.declaration('run1')['steps'], ['alpha', 'beta'])

    def test_report_is_written_under_private_evidence_not_daily_runs(self):
        result = self.runner.report('run1')
        self.assertEqual(result['path'], '.gjc/evidence/daily-runs/run1.md')
        report = self.fixture / result['path']
        self.assertTrue(report.is_file())
        self.assertFalse((self.fixture / 'Daily/Runs/run1.md').exists())
        self.assertEqual(report.stat().st_mode & 0o077, 0)

    def test_default_roots_use_configured_vault(self):
        vault = self.fixture / 'configured-vault'
        vault.mkdir(mode=0o700)
        config = self.fixture / 'config.json'
        config.write_text(json.dumps({'knowledge': {'vault': str(vault)}}))
        with patch.object(tracking, 'CONFIG_PATH', config):
            runner = tracking.Runner()
        self.assertEqual(runner.root, vault / '.gjc/evidence/daily-runs')
        self.assertEqual(runner.base, vault)

    def test_symbolic_root_and_traversal_and_foreign_base_refused(self):
        link = self.fixture / 'link'
        link.symlink_to(self.root, target_is_directory=True)
        for path in (link, self.fixture / '../escape'):
            with self.subTest(path=path), self.assertRaises(tracking.TrackingError):
                tracking.Runner(path)
        with self.assertRaises(tracking.TrackingError):
            tracking.Runner(self.root, self.fixture / 'other')

    def test_symbolic_log_and_escaping_evidence_reference_refused(self):
        self.succeeded()
        value = self.receipt()
        changed = dict(value)
        changed['stdout'] = {'path': '../outside', 'sha256': value['stdout']['sha256']}
        self.mutate(changed)
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')
        self.mutate(value)
        log = self.fixture / value['stdout']['path']
        target = self.fixture / 'outside'
        target.write_bytes(log.read_bytes())
        log.unlink()
        log.symlink_to(target)
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')

    def test_nonprivate_log_refused(self):
        self.succeeded()
        path = self.fixture / self.receipt()['stdout']['path']
        path.chmod(0o644)
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')

    def test_special_file_evidence_refused_without_fifo_blocking(self):
        self.succeeded()
        path = self.fixture / self.receipt()['stdout']['path']
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(tracking.TrackingError):
            self.runner.status('run1')

    def test_status_during_preparation_and_orphan_logs(self):
        real_atomic = tracking.atomic_json
        def write(path, value):
            if Path(path).name == 'attempt-1.json' and value['status'] == 'running':
                self.assertEqual(self.runner.status('run1')['totals']['planned'], 2)
            real_atomic(path, value)
        with patch.object(tracking, 'atomic_json', side_effect=write):
            self.succeeded()
        orphan = self.root / 'run1/beta/attempt-1.stdout'
        with os.fdopen(tracking.open_private(orphan, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb'):
            pass
        with self.assertRaises((tracking.TrackingError, OSError)):
            self.runner.status('run1')

    def test_concurrent_independent_steps_execute_without_global_manifest(self):
        def execute(step, other):
            ready = str(self.fixture / step)
            peer = str(self.fixture / other)
            source = ('from pathlib import Path; import time; '
                      f'Path({ready!r}).write_text("ready"); deadline=time.monotonic()+4\n'
                      f'while not Path({peer!r}).exists():\n'
                      ' if time.monotonic()>deadline: raise SystemExit(10)\n'
                      ' time.sleep(0.01)\n'
                      'print("parallel")')
            return self.runner.run('run1', step, self.command(source))
        with ThreadPoolExecutor(max_workers=2) as pool:
            alpha = pool.submit(execute, 'alpha', 'beta')
            beta = pool.submit(execute, 'beta', 'alpha')
            self.assertEqual((alpha.result(), beta.result()), (0, 0))
        self.assertEqual(self.runner.status('run1')['totals']['succeeded'], 2)

    def test_actual_worker_crash_keeps_child_lock_then_recovers(self):
        release = self.fixture / 'release-child'
        child_source = ('from pathlib import Path; import time; '
                        'print("child-ready",flush=True); deadline=time.monotonic()+5\n'
                        f'while not Path({str(release)!r}).exists():\n'
                        ' if time.monotonic()>deadline: raise SystemExit(10)\n'
                        ' time.sleep(0.01)\n')
        source = ("import importlib.util; from pathlib import Path; "
                  f"s=importlib.util.spec_from_file_location('worker', {str(SCRIPT)!r}); "
                  "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                  f"r=m.Runner(Path({str(self.root)!r}), Path({str(self.fixture)!r})); "
                  f"r.run('run1','alpha',[{sys.executable!r},'-c',{child_source!r}])")
        worker = subprocess.Popen(self.command(source), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log = self.root / 'run1/alpha/attempt-1.stdout'
        try:
            self.wait_for(lambda: log.exists() and b'child-ready' in log.read_bytes())
            with self.assertRaises(tracking.TrackingError):
                self.runner.run('run1', 'alpha', self.command('pass'))
            worker.send_signal(signal.SIGKILL)
            worker.wait(timeout=3)
            self.assertEqual(self.runner.status('run1')['totals']['running'], 1)
            with self.assertRaises(tracking.TrackingError):
                self.runner.recover('run1')
            release.touch()
            def recovered():
                try:
                    self.runner.recover('run1')
                    return True
                except tracking.TrackingError:
                    return False
            self.wait_for(recovered)
            self.assertEqual(self.receipt()['status'], 'interrupted')
        finally:
            release.touch()
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=3)

    def test_cli_nonzero_and_summary_never_expose_argv_or_output(self):
        # Patch only the fixed runner factory; the public API is the test root boundary.
        with patch.object(tracking, 'Runner', return_value=self.runner):
            import contextlib
            import io
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = tracking.main(['run', '--run-id', 'run1', '--step', 'alpha', '--', sys.executable, '-c', 'print("hidden-cli-token"); raise SystemExit(7)'])
            self.assertEqual(code, 7)
            self.assertNotIn('hidden-cli-token', out.getvalue())
            self.assertEqual(json.loads(out.getvalue())['totals']['failed'], 1)


    def test_cli_syntax_errors_never_echo_private_tokens(self):
        import contextlib
        import io
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            tracking.main(['private-unrecognized-token'])
        self.assertEqual(raised.exception.code, 2)
        self.assertNotIn('private-unrecognized-token', errors.getvalue())


if __name__ == '__main__':
    unittest.main()
