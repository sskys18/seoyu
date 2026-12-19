import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch
import yaml

ROOT = Path(__file__).resolve().parents[1]
PROJECT_SCRIPTS = ROOT.parents[2] / 'vault-scripts'

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(PROJECT_SCRIPTS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module

bucket = load('daily_bucket_test', ROOT / 'scripts/bucket_week.py')
index = load('daily_index_test', ROOT / 'scripts/update_index.py')
activity = load('daily_activity_test', PROJECT_SCRIPTS / 'write_activity.py')
enrich = load('daily_enrich_test', PROJECT_SCRIPTS / 'enrich.py')
day_inputs = load('daily_inputs_test', PROJECT_SCRIPTS / '_day_inputs.py')

class WeeklyReportTests(unittest.TestCase):
    def test_table_pipe_and_full_repo_are_parsed_without_losing_line_stats(self):
        commits, prs = bucket.parse_github_section('| Repo | Message | +/- |\n| --- | --- | --- |\n| owner/repo | fix \\| schema | +17 -3 |\n**owner/other** - 21 commits (+99 -4). Top: commit')
        self.assertEqual(commits[0], {'repo': 'repo', 'msg': 'fix | schema', 'plus': 17, 'minus': 3})
        self.assertEqual(commits[1]['repo'], 'other')
        self.assertEqual(commits[1]['count'], 21)
        self.assertEqual(prs, [])

    def test_compact_repo_lines_keep_commit_and_pr_counts(self):
        commits, prs = bucket.parse_github_section(
            "- **api** 3 commits +15 -2 \u00b7 1 PR opened (#4)\n- **big** 6 PR merged (#10-#15) \u00b7 2 PR closed (#20, #21)")
        self.assertEqual([(c['repo'], c['count'], c['plus'], c['minus']) for c in commits], [('api', 3, 15, 2)])
        linked, _prs = bucket.parse_github_section("- **[[Efforts/On/Quant/_index|kimp]]** 2 commits +5 -1")
        self.assertEqual([(c['repo'], c['count']) for c in linked], [('Quant', 2)])
        self.assertEqual([(p['repo'], p['num'], p['events'], p.get('count')) for p in prs],
                         [('api', 4, ['opened'], 1), ('big', '10-15', ['merged'], 6),
                          ('big', 20, ['closed'], 1), ('big', 21, ['closed'], 1)])

    def test_history_note_shows_link_text_and_never_breaks_the_table(self):
        self.assertEqual(index.table_text("**[[Project/Quant/_index|kimp]]** 선물 a|b"), "**kimp** 선물 a\\|b")
        self.assertEqual(index.table_text("[[Project/Quantus/_index]] 배포"), "Quantus 배포")

    def test_rerendered_week_replaces_its_history_row_with_the_summary_note(self):
        week = lambda tl: {"shipped": [], "opened_prs": [], "commits": [], "commit_count_by_repo": {}, "sessions": [],
                           "session_count": 0, "session_count_by_date": {}, "session_cost": 0.0, "slack_threads": [],
                           "slack_decisions": [], "slack_msgs": 0, "active_days": [], "timeline": tl}
        old = ("---\ntitle: Q\n---\n# Q\n\n## Weekly Log\n\n### This Week (26-W42) - 2026-10-12 → 2026-10-18\n\n*Idle this week.*\n\n"
               "### History\n\n" + index.HISTORY_TABLE_HEADER + "\n| 26-W41 | 9 | 0 | 0 | - | stale commit subject |\n")
        r41 = {"start": "2026-10-05", "end": "2026-10-11"}
        _, text = index.render_file(old, "Q", "26-W41", r41, week([{"date": "2026-10-06", "did": ["**A** 배포 완료 (abc1234)"], "next": None}]))
        _, text = index.render_file(text, "Q", "26-W42", {"start": "2026-10-12", "end": "2026-10-18"}, week([]))
        rows = [line for line in text.splitlines() if line.startswith("| 26-W41")]
        self.assertEqual(rows, ["| 26-W41 | 0 | 0 | 0 | - | **A** 배포 완료 (abc1234) |"])
        _, again = index.render_file(text, "Q", "26-W41", r41, week([]))
        self.assertEqual([l[:8] for l in again.splitlines() if l.startswith("| 26-")], ["| 26-W42"])
        _, back = index.render_file(again, "Q", "26-W43", {"start": "2026-10-19", "end": "2026-10-25"}, week([]))
        self.assertEqual([l[:8] for l in back.splitlines() if l.startswith("| 26-")], ["| 26-W42", "| 26-W41"])

    def test_summary_becomes_a_dated_timeline_per_canonical_project(self):
        section = ("Overview.\n\n### [[Efforts/On/Workflow/_index]]\n- **모델** 컨텍스트 272K로 축소 (session 01a0a295) (보고)\n"
                   "- Next: 세션 재시작 필요\n\n### ExampleCorp\n- **ExampleCorp** sample work (8e70b9e)\n\n### Unlisted\n- 무언가 (abc1234)\n")
        parsed = bucket.parse_summary_section(section, {'workflow': 'Workflow', 'examplecorp': 'ExampleCorp'})
        self.assertEqual(parsed['Workflow'], {'did': ['**모델** 컨텍스트 272K로 축소 (session 01a0a295) (보고)'],
                                              'next': '세션 재시작 필요'})
        self.assertEqual(parsed['ExampleCorp']['did'], ['**ExampleCorp** sample work (8e70b9e)'])
        self.assertEqual(parsed['Unlisted']['did'], ['무언가 (abc1234)'])
        week = {"shipped": [], "opened_prs": [], "commits": [], "commit_count_by_repo": {}, "sessions": [],
                "session_count": 0, "session_count_by_date": {}, "session_cost": 0.0, "slack_threads": [],
                "slack_decisions": [], "slack_msgs": 0, "active_days": ["2026-10-15"],
                "timeline": [{"date": "2026-10-15", **parsed['Workflow']}]}
        markdown, summary = index.compose_this_week('Workflow', '26-W42', {'start': '2026-10-12', 'end': '2026-10-18'}, week)
        self.assertIn("**한 일**:\n- 10/15 **모델** 컨텍스트 272K로 축소", markdown)
        self.assertIn("- Next: 세션 재시작 필요", markdown)
        self.assertTrue(summary['note'].startswith('**모델**'))
        rendered = activity.render('Workflow', '26-W42', {'start': '2026-10-12', 'end': '2026-10-18'}, week)
        self.assertIn("## Timeline\n\n### 2026-10-15\n- **모델** 컨텍스트 272K로 축소", rendered)

    def run_bucket(self, stats):
        record = {'origin': 'daily-import', 'outcomes': {'A': {'did': ['배포 (abc1234)']}},
                  'effort_matches': {'project_of': {'repo': 'A', 'slack dev': 'A',
                                      'session-aggregate cheap': 'A', 'session-aggregate cheap2': 'A',
                                      'session-aggregate expensive': 'B'}},
                  'sources': {'sessions': stats, 'slack': {'channels': {'dev': 5},
                              'threads': [{'channel': 'dev', 'topic': 'topic'}]},
                              'github': {'pull_requests': [{'repo': 'repo', 'num': 1, 'events': ['opened', 'merged', 'closed']},
                                                           {'repo': 'repo', 'num': 2, 'events': ['closed']}]}}}
        output = io.StringIO()
        aliases = {'cheap': 'A', 'cheap2': 'A', 'expensive': 'B', 'repo': 'A'}
        store = MagicMock()
        store.read.side_effect = lambda date: record if date == '261012' else None
        with patch.object(bucket, 'load_aliases', return_value=(aliases, {'dev': 'A'}, {'A': {}, 'B': {}})), patch.object(bucket.day_records, 'DayRecords', return_value=store), patch.object(bucket.sys, 'argv', ['bucket', '--week', '26-W42']), contextlib.redirect_stdout(output):
            bucket.main()
        return json.loads(output.getvalue())

    def test_frontmatter_exact_costs_collapsed_sessions_and_independent_events(self):
        stats = {'count': 3, 'cost': 10.2999, 'projects': {'cheap': 1, 'cheap2': 1, 'expensive': 1}, 'project_costs': {'cheap': '0.1', 'cheap2': '0.2', 'expensive': '9.9999'}}
        data = self.run_bucket(stats)
        a, b = data['projects']['A'], data['projects']['B']
        self.assertEqual((a['session_count'], a['session_cost']), (2, 0.3))
        self.assertEqual((b['session_count'], b['session_cost']), (1, 9.9999))
        self.assertEqual(a['slack_msgs'], 5)
        self.assertEqual(len(a['slack_threads']), 1)
        self.assertEqual(len(a['shipped']), 1)
        self.assertEqual(len(a['opened_prs']), 1)
        self.assertEqual(a['opened_prs'][0]['num'], 1)
        self.assertEqual(a['sessions'], [])
        self.assertEqual([e['did'] for e in a['timeline']], [['배포 (abc1234)']])
        self.assertEqual(set(data['projects']), {'A', 'B'})  # job-search summaries never get a Project bucket

    def test_missing_or_mismatched_exact_costs_fail_not_weighted_estimates(self):
        result = self.run_bucket({'count': 2, 'cost': 9, 'projects': {'cheap': 1}})
        self.assertEqual(result['projects']['A']['session_count'], 1)
        self.assertIsNone(result['projects']['A']['session_cost'])
        with self.assertRaises(ValueError):
            self.run_bucket({'count': 1, 'cost': 9, 'projects': {'cheap': 1}, 'project_costs': {'cheap': '1'}})

    def test_activity_reports_collapsed_session_totals_not_false_no_activity(self):
        value = activity.render('A', '26-W42', {'start': '2026-10-12', 'end': '2026-10-18'}, {'sessions': [], 'session_count': 12, 'session_cost': 9.5})
        self.assertIn('12 session-days', value)
        self.assertIn('$9.50', value)
        self.assertIn('collapsed groups', value)
        self.assertNotIn('No activity', value)

    def test_weekly_timeline_and_parser_preserve_new_session_day_scope(self):
        value = {"session_count_by_date": {"2026-10-12": 12}, "sessions": [],
                 "commits": [{"date": "2026-10-12", "count": 21}],
                 "slack_threads": [{"date": "2026-10-12"}]}
        timeline = index.compute_by_day(value, {"start": "2026-10-12", "end": "2026-10-18"})
        self.assertIn("10/12(34)", timeline)
        parsed = index.parse_existing_this_week_summary("### This Week (26-W42) - 2026-10-12 to 2026-10-18\n\n**Session-days** (12, ~$9.50)\n")
        self.assertEqual(parsed["sessions"], "12")
        self.assertEqual(parsed["cost"], "$9.50")

    def test_enrichment_counts_only_actual_thread_rows(self):
        record = {'effort_matches': {'project_of': {'slack dev': 'A'}},
                  'sources': {'slack': {'channels': {'dev': 5}, 'threads': [{'channel': 'dev'}],
                                        'decisions': [{'channel': 'dev'}]}}}
        self.assertEqual(day_inputs._contribution(record)['projects']['A']['threads'], 1)

if __name__ == '__main__':
    unittest.main()
