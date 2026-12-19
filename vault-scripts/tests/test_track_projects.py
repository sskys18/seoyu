"""Local project recording, evidence and preservation contracts."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import track_projects as tracking

SPEC = importlib.util.spec_from_file_location(
    'project_test_execution', Path(__file__).resolve().parents[2] / 'mac/skills/daily/scripts/track_execution.py')
execution = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(execution)
SCRATCH = ROOT / '.gjc/evidence/daily-tracking-261014/tests'


def row(project='herdr', identity='native-1', date='261013', cost=0.125):
    return dict(project=project, session_id=identity, date=date, source='gjc',
                usage_scope='kst_day', input_tokens=10, output_tokens=2,
                total_tokens=12, error_count=3, cost_estimate=cost)


def snapshot(rows):
    matches = {}
    for item in rows:
        label = f"session {item['source']}/{item['session_id']}"
        matches.setdefault(item['date'], {'project_of': {}})['project_of'][label] = item['project'].title()
    return {'sessions': rows, 'matches': matches}


class ProjectTrackingTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        self.manual = '# Project\n\n## Journal\nUser-authored prose stays.\n\n'
        self.original_hubs = {}
        for project in ('Herdr', 'Travel'):
            path = self.vault / 'Efforts/On' / project / '_index.md'
            path.parent.mkdir(parents=True)
            content = self.manual + tracking.tracking_section([], f'Efforts/On/{project}') + '\n\n## Weekly Log\nmanual weekly text\n'
            path.write_text(content)
            self.original_hubs[path] = content
        self.stage_dir = self.vault / '.gjc/evidence/tests/project-stage'
        self.stage_dir.mkdir(parents=True)
        (self.stage_dir / 'stage.json').write_text(json.dumps({
            'schema': 'daily.project-stage.v1', 'vault': str(self.vault),
            'runtime': str(self.vault / '.gjc/runtime'), 'baseline': '0' * 40,
        }))
        self.stage = tracking.Stage(self.vault, self.stage_dir, object())
        self.source = self.vault / 'source.json'
        self.source.write_text('{"source":"fixture"}')
        self.evidence = self.reference(self.source)

    def reference(self, path):
        return {'path': path.relative_to(self.vault).as_posix(),
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    def record(self, **changes):
        value = dict(project='Herdr', id='decision-1', type='decision', status='observed',
                     summary='Owner chose local evidence-backed tracking.', goals=[], blockers=[],
                     next_actions=['Record the next explicit product decision.'], evidence=[self.evidence])
        value.update(changes)
        return value

    def apply(self, values, session=False):
        plan = tracking.render_batch(self.vault, values, session=session, stage=self.stage)
        return tracking.apply_batch(self.vault, plan, self.stage)

    def write_vault_records(self, values):
        for value in values:
            record = tracking.normalize_record(self.vault, value)
            effort = f"Efforts/On/{record['project']}"
            path = self.vault / tracking.record_relative(record['project'], record['type'], record['id'], effort)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(tracking.render_record(record, effort))

    def native(self, rows):
        return tracking.render_sync(snapshot(rows), self.evidence)

    def test_native_grouping_costs_ids_and_cross_day_identity(self):
        values = self.native([row(), row(identity='native-2', cost=0.2),
                              row('travel', 'continued', '261011'), row('travel', 'continued', '261012')])
        self.assertEqual(len(values), 3)
        herdr = next(v for v in values if v['project'] == 'Herdr')
        self.assertEqual(herdr['cost_estimate'], '0.325')
        self.assertEqual((herdr['total_tokens'], herdr['error_count']), (24, 6))
        self.assertEqual([s['session_id'] for s in herdr['sessions']], ['native-1', 'native-2'])
        result = self.apply(values, session=True)
        self.assertEqual(result['records'], 3)
        index_path = self.vault / 'Efforts/On/Herdr/_index.md'
        index = self.stage.read_text(index_path)
        self.assertIn('- 단계: unknown', index)
        self.assertIn('(observed)', index)
        self.assertNotIn('(verified)', index)
        self.assertEqual(index_path.read_text(), self.original_hubs[index_path])
        record_path = self.vault / 'Calendar/Logs/Projects/Herdr/records/session-log/sessions-2026-10-13.md'
        self.assertFalse(record_path.exists())
        self.assertTrue((self.stage_dir / 'files' / record_path.relative_to(self.vault)).is_file())

    def test_repeat_snapshot_writes_nothing_and_preserves_manual_text(self):
        values = self.native([row()])
        self.apply(values, session=True)
        self.assertEqual(self.apply(values, session=True)['written'], [])
        text = self.stage.read_text(self.vault / 'Efforts/On/Herdr/_index.md')
        self.assertIn(self.manual, text)
        self.assertIn('## Weekly Log\nmanual weekly text', text)
        self.assertEqual(text.count(tracking.START), 1)

    def test_equivalent_snapshot_preserves_original_native_proof(self):
        first = self.native([row()])
        self.apply(first, session=True)
        other = self.vault / 'different-container.json'
        other.write_text('{"sessions":"same claims, different container"}')
        second = tracking.render_sync(snapshot([row()]), self.reference(other))
        self.assertEqual(self.apply(second, session=True)['written'], [])
        record_path = self.vault / 'Calendar/Logs/Projects/Herdr/records/session-log/sessions-2026-10-13.md'
        metadata = tracking.parse_managed(self.stage.read_text(record_path).encode('utf-8'), 'Efforts/On/Herdr')
        self.assertEqual(metadata['evidence'], [self.evidence])

    def test_changed_native_claims_are_not_silently_overwritten(self):
        self.apply(self.native([row()]), session=True)
        changed = self.native([row(cost=9)])
        with self.assertRaisesRegex(ValueError, 'conflicting immutable'):
            self.apply(changed, session=True)

    def test_duplicate_native_day_and_invalid_usage_rejected(self):
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.native([row(), row()])
        for field, value in [('usage_scope', 'lifetime'), ('total_tokens', 999),
                             ('input_tokens', -1), ('source', 'codex'),
                             ('cost_estimate', 'NaN'), ('error_count', True)]:
            bad = row()
            bad[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.native([bad])

    def test_source_failure_is_not_empty_success(self):
        for snapshot in ({'sessions': {'status': 'error'}},
                         {'sessions': [], 'status': 'error'},
                         {'sessions': [], 'github': {'error': 'API failed'}}):
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                tracking.render_sync(snapshot, self.evidence)

    def test_edited_record_and_index_are_preserved(self):
        self.apply([self.record()])
        path = self.vault / 'Efforts/On/Herdr/records/decision/decision-1.md'
        before = self.stage.read_text(path)
        self.stage.write_text(path, before + '\nOwner edit\n')
        edited = self.stage.read_text(path)
        with self.assertRaisesRegex(ValueError, 'user-edited'):
            self.apply([self.record(id='new')])
        self.assertEqual(self.stage.read_text(path), edited)
        self.stage.write_text(path, before)
        index = self.vault / 'Efforts/On/Herdr/_index.md'
        before = self.stage.read_text(index)
        self.stage.write_text(index, before.replace('### 진행', '### Owner changed progress'))
        edited = self.stage.read_text(index)
        with self.assertRaisesRegex(ValueError, 'user-edited'):
            self.apply([self.record()])
        self.assertEqual(self.stage.read_text(index), edited)

    def test_later_bad_record_prevents_entire_batch_writes(self):
        before = self.original_hubs[self.vault / 'Efforts/On/Herdr/_index.md']
        with self.assertRaises(ValueError):
            self.apply([self.record(), self.record(project='Travel', id='bad', evidence=[])])
        self.assertFalse(self.stage.exists(self.vault / 'Efforts/On/Herdr/records/decision/decision-1.md'))
        self.assertEqual((self.vault / 'Efforts/On/Herdr/_index.md').read_text(), before)

    def test_conflicting_ids_and_record_types_fail(self):
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.apply([self.record(), self.record(type='troubleshooting')])
        self.apply([self.record()])
        with self.assertRaisesRegex(ValueError, 'conflicting immutable'):
            self.apply([self.record(summary='Different historical decision.')])
        for field, value in [('type', 'session-log'), ('status', 'done'), ('project', '../Escape'), ('id', '../escape')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.apply([self.record(**{field: value})])

    def test_progress_order_uses_recording_timestamp_not_identifier(self):
        first = self.record(id='z-old', type='progress', recorded_at='2026-10-14T10:00:00+09:00',
                            stage='Earlier stage', goals=['Earlier goal'])
        later = self.record(id='a-new', type='progress', recorded_at='2026-10-14T02:00:00+00:00',
                            stage='Explicit current stage', status='blocked', goals=['Owner-defined goal'],
                            blockers=['Waiting for the owner decision.'], next_actions=['Review the decision.'])
        self.apply([first, later])
        text = self.stage.read_text(self.vault / 'Efforts/On/Herdr/_index.md')
        self.assertIn('- 단계: Explicit current stage', text)
        self.assertIn('- 상태: blocked', text)
        self.assertIn('Owner-defined goal', text)
        self.assertIn('Waiting for the owner decision.', text)
        self.assertIn('Review the decision.', text)
        self.assertNotIn('- 단계: Earlier stage', text)

    def test_progress_requires_aware_recording_time(self):
        for stamp in (None, 123, '2026-10-14T10:00:00'):
            value = self.record(type='progress')
            if stamp is not None:
                value['recorded_at'] = stamp
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                self.apply([value])

    def test_evidence_hash_escape_and_symlink_refused(self):
        link = self.vault / 'link.json'
        link.symlink_to(self.source)
        for ref in ({'path': '../source.json', 'sha256': self.evidence['sha256']},
                    {'path': str(self.source), 'sha256': self.evidence['sha256']},
                    {'path': 'source.json', 'sha256': '0' * 64},
                    {'path': 'link.json', 'sha256': self.evidence['sha256']}):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self.apply([self.record(evidence=[ref])])

    def test_verified_record_requires_actual_successful_declared_execution(self):
        runner = execution.Runner(self.vault / '.gjc/evidence/daily-runs', self.vault)
        runner.init('test-run', ['verify', 'failed'])
        self.assertEqual(runner.run('test-run', 'verify', [sys.executable, '-c', 'print("verified fixture behavior")']), 0)
        receipt = self.vault / '.gjc/evidence/daily-runs/test-run/verify/attempt-1.json'
        value = self.record(status='verified', evidence=[self.reference(receipt)])
        self.apply([value])
        with self.assertRaisesRegex(ValueError, 'requires daily.step'):
            self.apply([self.record(id='fake', status='verified')])
        copied = self.vault / 'copied-receipt.json'
        copied.write_bytes(receipt.read_bytes())
        with self.assertRaisesRegex(ValueError, 'outside its declared'):
            self.apply([self.record(id='copied', status='verified', evidence=[self.reference(copied)])])
        self.assertEqual(runner.run('test-run', 'failed', [sys.executable, '-c', 'raise SystemExit(7)']), 7)
        failed = self.vault / '.gjc/evidence/daily-runs/test-run/failed/attempt-1.json'
        with self.assertRaisesRegex(ValueError, 'succeeded receipt'):
            self.apply([self.record(id='failed', status='verified', evidence=[self.reference(failed)])])

    def test_mutated_execution_output_cannot_verify_project(self):
        runner = execution.Runner(self.vault / '.gjc/evidence/daily-runs', self.vault)
        runner.init('output-test', ['verify'])
        runner.run('output-test', 'verify', [sys.executable, '-c', 'print("original")'])
        receipt = self.vault / '.gjc/evidence/daily-runs/output-test/verify/attempt-1.json'
        output = receipt.with_suffix('.stdout')
        output.write_text('edited output')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.apply([self.record(status='verified', evidence=[self.reference(receipt)])])

    def test_changed_evidence_or_inventory_after_plan_refused(self):
        plan = tracking.render_batch(self.vault, [self.record()], stage=self.stage)
        self.source.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'guard changed'):
            tracking.apply_batch(self.vault, plan, self.stage)
        self.source.write_text('{"source":"fixture"}')
        plan = tracking.render_batch(self.vault, [self.record()], stage=self.stage)
        extra = self.vault / 'Efforts/On/Herdr/records/decision/unknown.md'
        self.stage.write_text(extra, 'manual work')
        with self.assertRaisesRegex(ValueError, 'inventory changed'):
            tracking.apply_batch(self.vault, plan, self.stage)
        self.assertEqual(self.stage.read_text(extra), 'manual work')

    def test_secret_and_raw_conversation_refused_without_write(self):
        for summary in ('password=do-not-store', 'Bearer hidden-value', 'user: raw transcript',
                        'sk-' + 'x' * 32, '-----BEGIN PRIVATE KEY-----'):
            with self.subTest(summary=summary), self.assertRaisesRegex(ValueError, 'secret'):
                self.apply([self.record(summary=summary)])
        self.assertFalse(self.stage.exists(self.vault / 'Efforts/On/Herdr/records/decision/decision-1.md'))

    def test_cli_file_input_and_snapshot_import_are_local(self):
        payload = self.vault / 'record-input.json'
        payload.write_text(json.dumps(self.record(), ensure_ascii=False))
        snapshot = self.vault / 'snapshot.json'
        snapshot.write_text(json.dumps(globals()['snapshot']([row('travel')])))
        stage_args = ['--stage', str(self.stage_dir)]
        with patch.object(tracking, 'VAULT', self.vault), \
                patch.object(tracking.Stage, 'from_args', return_value=self.stage), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(tracking.main(['record', '--input', 'record-input.json', *stage_args]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result['projects'], ['Herdr'])
            output.seek(0)
            output.truncate(0)
            self.assertEqual(tracking.main(['sync', '--snapshot', 'snapshot.json', *stage_args]), 0)
            result = json.loads(output.getvalue())
            self.assertEqual(result['projects'], ['Travel'])

    def test_typed_recall_is_project_scoped_and_read_only(self):
        self.write_vault_records([self.record(), self.record(project='Travel', id='travel-decision'),
                                  self.record(type='troubleshooting', id='issue')])
        paths = list(self.vault.rglob('*.md'))
        before = {str(path): path.read_bytes() for path in paths}
        result = tracking.recall(self.vault, 'herdr', 'decision', 'LOCAL evidence')
        self.assertEqual(len(result['matches']), 1)
        self.assertIn('Efforts/On/Herdr/records/decision/', result['matches'][0]['path'])
        self.assertEqual(tracking.recall(self.vault, 'Travel', 'progress', 'missing')['matches'], [])
        self.assertEqual(before, {str(path): path.read_bytes() for path in paths})
        with patch.object(tracking, 'VAULT', self.vault), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(tracking.main(['recall', '--project', 'Herdr', '--type', 'decision', '--query', 'local']), 0)
            self.assertEqual(len(json.loads(output.getvalue())['matches']), 1)

    def test_recall_refuses_stale_proof_and_unsupported_types(self):
        self.write_vault_records([self.record()])
        self.source.write_text('changed source')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            tracking.recall(self.vault, 'Herdr', 'decision', 'local')
        with self.assertRaises(ValueError):
            tracking.recall(self.vault, '../escape', 'decision', 'local')
        with self.assertRaises(ValueError):
            tracking.recall(self.vault, 'Herdr', 'unknown', 'local')


if __name__ == '__main__':
    unittest.main()
