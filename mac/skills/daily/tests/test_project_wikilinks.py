import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location('linked_bucket', Path(__file__).resolve().parents[1] / 'scripts/bucket_week.py')
bucket = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bucket)
RENDER_SPEC = importlib.util.spec_from_file_location('render_daily', Path(__file__).resolve().parents[1] / 'scripts/render_daily.py')
daily = importlib.util.module_from_spec(RENDER_SPEC)
RENDER_SPEC.loader.exec_module(daily)

class ProjectWikilinkTests(unittest.TestCase):
    def test_explicit_canonical_index_routes_to_the_project(self):
        aliases = {'herdr': 'Herdr', 'travel': 'Travel'}
        for name, expected in [('Efforts/On/Herdr/_index', 'Herdr'), ('[[Efforts/Ongoing/Travel/_index]]', 'Travel'), ('herdr', 'Herdr')]:
            with self.subTest(name=name):
                self.assertEqual(bucket.route_session(name, aliases), expected)

    def test_unrelated_repo_paths_are_not_reclassified(self):
        self.assertIsNone(bucket.route_session('org/herdr', {'herdr': 'Herdr'}))
        self.assertIsNone(bucket.route_session('Other/Herdr/_index', {'herdr': 'Herdr'}))

    def test_linked_session_heading_retains_detail_and_usage(self):
        source = '### 10:00 - [[Efforts/On/Herdr/_index]] (30m, ~$1.25)\nImplemented the stated change.\n'
        rows = bucket.parse_sessions_section(source)
        self.assertEqual(len(rows), 1)
        self.assertEqual(bucket.route_session(rows[0]['project_raw'], {'herdr': 'Herdr'}), 'Herdr')
        self.assertEqual(rows[0]['cost'], 1.25)
        self.assertEqual(rows[0]['summary'], 'Implemented the stated change.')

    def test_canonical_links_preserve_commit_rows_and_collapsed_counts(self):
        source = '| [[Efforts/On/Herdr/_index]] | fix runtime | +3 -1 |\n**[[Efforts/On/Herdr/_index]]** - 2 commits (+10 -4)\n- **herdr#3** Change - `merged`; events: opened, merged (+2 -1)\n'
        commits, prs = bucket.parse_github_section(source)
        self.assertEqual([c['repo'] for c in commits], ['Herdr', 'Herdr'])
        self.assertEqual(sum(c.get('count', 1) for c in commits), 3)
        self.assertEqual(prs[0]['repo'], 'herdr')
        self.assertEqual(prs[0]['events'], ['opened', 'merged'])

    def test_daily_insights_preserve_frozen_sources_without_claiming_resolution(self):
        def source_ref(path):
            return {
                'document_id': f'vault:{path}',
                'path': path,
                'locator': {'kind': 'authored-section', 'headings': ['Design'], 'occurrence': 1, 'part': 1},
                'file_sha256': 'a' * 64,
                'section_sha256': 'b' * 64,
                'parser': 'markdown/1',
                'urls': [],
                'published_at': None,
                'observed_at': None,
            }

        design_ref = source_ref('Project/Herdr/Design.md')
        history_ref = source_ref('Project/Herdr/History.md')
        snapshot = {
            'insights': {'headline': 'Context', 'narrative': 'Grounded facts.', 'action': 'Review.'},
            'dates': ['261014'],
            'knowledge_links': [{
                'topic_path': 'Project/Herdr/_index',
                'reason': 'The selected session concerns this authored work.',
                'source_refs': [design_ref, history_ref],
            }],
        }
        daily._validate_knowledge_links(snapshot['knowledge_links'])
        self.assertEqual(snapshot['knowledge_links'][0]['source_refs'], [design_ref, history_ref])

    def test_knowledge_links_require_direct_canonical_source_refs(self):
        snapshot = {
            'insights': {'headline': 'Context', 'narrative': 'Grounded facts.', 'action': 'Review.'},
            'dates': ['261014'],
            'knowledge_links': [],
        }
        daily._validate_knowledge_links(snapshot['knowledge_links'])
        with self.assertRaisesRegex(ValueError, 'canonical nine-field SourceRefs'):
            daily._validate_knowledge_links([{
                'topic_path': 'Project/Herdr/_index',
                'source_refs': [{
                    'source_ref': {'document_id': 'vault:Project/Herdr/Design.md'},
                    'resolution': 'revision-unavailable',
                }],
                'reason': 'Frozen source context.',
            }])

if __name__ == '__main__':
    unittest.main()
