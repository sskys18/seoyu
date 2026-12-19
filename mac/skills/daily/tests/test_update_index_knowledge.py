import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / 'mac/skills/daily/scripts/update_index.py'
SPEC = importlib.util.spec_from_file_location('daily_update_index_test', SCRIPT)
update_index = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = update_index
SPEC.loader.exec_module(update_index)
CORE_PATH = ROOT / 'oci-gajaeway/knowledge/vault-pipeline/vault.py'
CORE_SPEC = importlib.util.spec_from_file_location('daily_update_index_core_test', CORE_PATH)
core = importlib.util.module_from_spec(CORE_SPEC)
sys.modules[CORE_SPEC.name] = core
CORE_SPEC.loader.exec_module(core)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class UpdateIndexKnowledgeTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / 'evidence/test-evidence/daily-index-tests'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.fixture = Path(self.temp.name)
        self.vault = self.fixture / 'vault'
        project = self.vault / 'Efforts' / 'On' / 'Acme'
        project.mkdir(parents=True)
        self.index = project / '_index.md'
        self.original = '---\ntype: project\ntitle: Acme\n---\n# Acme\n\nProject overview.\n\n## Generated Docs\n'
        self.index.write_text(self.original, encoding='utf-8')
        import subprocess
        subprocess.run(['git', '-C', str(self.vault), 'init', '-q'], check=True)
        subprocess.run(['git', '-C', str(self.vault), 'add', 'Efforts'], check=True)
        subprocess.run([
            'git', '-C', str(self.vault), '-c', 'user.name=Daily Test',
            '-c', 'user.email=daily-test@example.invalid', 'commit', '-qm', 'fixture',
        ], check=True)
        self.stage = None
        runtime = self.fixture / 'runtime'
        config = {
            'knowledge': {
                'runtime': str(runtime),
                'vault': str(self.vault),
                'search': str(runtime / 'bin' / 'knowledge'),
            }
        }
        self.config_path = self.fixture / 'config.json'
        self.config_path.write_text(json.dumps(config), encoding='utf-8')
        self.week_data = self.fixture / 'week.json'
        self.week_data.write_text(json.dumps({
            'week': '2026-W42',
            'provisional_revision': 'a' * 64,
            'range': {'start': '2026-10-19', 'end': '2026-10-25'},
            'projects': {
                'Acme': {
                    'shipped': [],
                    'opened_prs': [],
                    'commits': [],
                    'sessions': [],
                    'slack_threads': [],
                    'slack_decisions': [],
                    'session_count': 0,
                    'slack_msgs': 0,
                    'commit_count_by_repo': {},
                    'session_cost': 0,
                    'session_count_by_date': {},
                }
            },
        }), encoding='utf-8')

    def runtime(self, phase='active'):
        """A rehearsal runtime bound to the fixture vault (same layout as the installed one)."""
        import hashlib, subprocess, sys
        runtime = self.fixture / 'project' / '.gjc' / 'knowledge' / 'runtime'
        source = self.fixture / 'project' / 'oci-gajaeway' / 'knowledge'
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        config['knowledge'].update({'runtime': str(runtime), 'search': str(runtime / 'bin' / 'knowledge')})
        self.config_path.write_text(json.dumps(config), encoding='utf-8')
        (runtime / 'state').mkdir(parents=True, exist_ok=True)
        source.mkdir(parents=True, exist_ok=True)
        installed_core = source / 'vault-pipeline' / 'vault.py'
        installed_core.parent.mkdir(parents=True)
        installed_core.write_bytes(CORE_PATH.read_bytes())
        (source / 'pinned.txt').write_text('fixture\n', encoding='utf-8')
        install = {'schema': core.SCHEMA, 'release': 'index-test', 'project_root': str((self.fixture / 'project').resolve()),
                   'source_root': str(source.resolve()), 'vault': str(self.vault.resolve()),
                   'db': str((runtime / 'data/index.db').resolve()), 'python': sys.executable,
                   'files': {'vault-pipeline/vault.py': hashlib.sha256(installed_core.read_bytes()).hexdigest(),
                             'pinned.txt': hashlib.sha256(b'fixture\n').hexdigest()}, 'sources': None}
        (runtime / 'install.json').write_text(json.dumps(install), encoding='utf-8')
        (runtime / 'state/release.json').write_text(json.dumps({'schema': core.SCHEMA, 'release': 'index-test', 'epoch': 1,
                                                                 'phase': phase, 'manifest_sha256': core.install_manifest_sha256(install)}), encoding='utf-8')

    def _ensure_stage(self):
        if self.stage is not None:
            return
        config = json.loads(self.config_path.read_text(encoding='utf-8'))
        runtime = Path(config['knowledge']['runtime'])
        self.stage = self.vault / '.gjc/evidence/daily-261023/project-stage-test'
        (self.stage / 'files').mkdir(parents=True, exist_ok=True)
        metadata = {
            'schema': 'daily.project-stage.v1',
            'vault': str(self.vault),
            'runtime': str(runtime),
            'baseline': core._git_head(self.vault),
            'revision': 'a' * 64,
        }
        (self.stage / 'stage.json').write_text(json.dumps(metadata), encoding='utf-8')

    def _stage_api(self):
        vault = self.vault

        class FixtureStage:
            def __init__(self, directory):
                self.vault = vault
                self.directory = Path(directory)
                self.files = self.directory / 'files'

            @classmethod
            def from_args(cls, args):
                return cls(args.stage)

            def _staged(self, target):
                return self.files / Path(target).relative_to(self.vault)

            def exists(self, target):
                return self._staged(target).exists() or Path(target).exists()

            def read_text(self, target):
                staged = self._staged(target)
                return (staged if staged.exists() else Path(target)).read_text(encoding='utf-8')

            def write_text(self, target, text):
                staged = self._staged(target)
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_text(text, encoding='utf-8')

        return SimpleNamespace(Stage=FixtureStage)

    def run_update(self):
        self._ensure_stage()
        errors, output = io.StringIO(), io.StringIO()
        with patch.object(update_index, 'CONFIG_PATH', self.config_path), \
                patch.object(update_index, '_load_stage_api', return_value=self._stage_api()):
            with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(output):
                result = update_index.main([
                    '--project', 'Acme', '--week-data', str(self.week_data),
                    '--stage', str(self.stage), '--provisional', 'a' * 64,
                ])
        return result, output.getvalue() + errors.getvalue()

    def test_weekly_log_is_staged_without_writing_the_vault(self):
        self.runtime()
        result, message = self.run_update()
        self.assertEqual(result, 0, message)
        staged_index = self.stage / 'files/Efforts/On/Acme/_index.md'
        text = staged_index.read_text(encoding='utf-8')
        self.assertIn('## Weekly Log', text)
        self.assertIn('*Idle this week.*', text)
        # every byte outside the Weekly Log section is the owner's and unchanged
        self.assertTrue(text.startswith('---\ntype: project\ntitle: Acme\n---\n# Acme\n\nProject overview.\n'))
        self.assertTrue(text.rstrip().endswith('## Generated Docs'))
        self.assertEqual(self.index.read_text(encoding='utf-8'), self.original)
        self.assertEqual(message.strip(), 'staged: Efforts/On/Acme/_index.md')
        again, _ = self.run_update()
        self.assertEqual(again, 0)
        self.assertEqual(staged_index.read_text(encoding='utf-8'), text, 'unchanged week is a no-op')

    def test_core_refuses_changes_outside_the_weekly_log(self):
        before = self.original
        outside = before.replace('Project overview.', 'Rewritten overview.') + '## Weekly Log\nx\n'
        with self.assertRaises(core.KnowledgeError):
            core._validate_patch('Project/Acme/_index.md', 'daily', before, outside, 'patch')
        with self.assertRaises(core.KnowledgeError):
            core._validate_patch('Project/Acme/Notes.md', 'daily', before, before + 'x', 'patch')

    def test_blocked_release_does_not_write_the_vault(self):
        self.runtime('blocked')
        result, _message = self.run_update()
        self.assertEqual(result, 0)
        self.assertEqual(self.index.read_text(encoding='utf-8'), self.original)
        self.assertTrue((self.stage / 'files/Efforts/On/Acme/_index.md').is_file())

    def test_installed_script_uses_configured_binding_and_stages_output(self):
        self.runtime()
        skill = self.fixture / 'fake-home' / '.gjc' / 'skills' / 'daily'
        scripts = skill / 'scripts'
        scripts.mkdir(parents=True)
        copied_script = scripts / 'update_index.py'
        shutil.copyfile(SCRIPT, copied_script)
        (skill / 'config.json').write_text(
            self.config_path.read_text(encoding='utf-8'), encoding='utf-8'
        )
        installed_writer = load_module('daily_installed_update_index_test', copied_script)
        self._ensure_stage()
        with patch.object(installed_writer, '_load_stage_api', return_value=self._stage_api()):
            result = installed_writer.main([
                '--project', 'Acme', '--week-data', str(self.week_data),
                '--stage', str(self.stage), '--provisional', 'a' * 64,
            ])
        self.assertEqual(result, 0)
        self.assertTrue((self.stage / 'files/Efforts/On/Acme/_index.md').is_file())
        self.assertEqual(self.index.read_text(encoding='utf-8'), self.original)

    def test_runtime_manifest_and_core_source_hash_are_required_before_import(self):
        runtime = self.fixture / 'project' / '.gjc' / 'knowledge' / 'runtime'
        self.runtime()
        release_path = runtime / 'state' / 'release.json'
        original_release = release_path.read_bytes()
        release = json.loads(original_release)
        release['manifest_sha256'] = '0' * 64
        release_path.write_text(json.dumps(release), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'release manifest'):
            update_index._load_core(runtime)

        release_path.write_bytes(original_release)
        installed_core = runtime.parent.parent.parent / 'oci-gajaeway' / 'knowledge' / 'vault-pipeline' / 'vault.py'
        installed_core.write_text('not valid Python\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'does not match the install manifest'):
            update_index._load_core(runtime)

    def test_hub_snapshot_and_cross_refs_are_unchanged(self):
        before = (
            '---\ntype: project\ntitle: Acme\npeer_projects:\n'
            '  - Project/Peer/_index\n---\n# Acme\n\nProject overview.\n\n'
            '## Snapshot\n\nHand-maintained snapshot content.\n\n'
            '## Cross-References\n\n- [[Project/Existing/_index]]\n\n'
            '## Generated Docs\n'
        )
        self.index.write_text(before, encoding='utf-8')
        (self.index.parent / 'snapshot.md').write_text('Generated snapshot\n', encoding='utf-8')
        self.runtime()
        result, message = self.run_update()
        self.assertEqual(result, 0, message)
        after = (self.stage / 'files/Efforts/On/Acme/_index.md').read_text(encoding='utf-8')
        self.assertEqual(
            core._protected_bytes('Efforts/On/Acme/_index.md', before, 'daily'),
            core._protected_bytes('Efforts/On/Acme/_index.md', after, 'daily'),
        )
        self.assertEqual(after.count('## Snapshot\n\nHand-maintained snapshot content.\n'), 1)
        self.assertEqual(after.count('## Cross-References\n\n- [[Project/Existing/_index]]\n'), 1)
        self.assertEqual(self.index.read_text(encoding='utf-8'), before)

if __name__ == '__main__':
    unittest.main()
