"""Guard the blog templates against decorative treatments banned by the design."""

import copy
import importlib.util
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_report_pages_translate_published_nav_without_reader(tmp_path):
    spec = importlib.util.spec_from_file_location("blog_shell", ROOT / "oci-gajaeway/ops/blog_shell.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    nav = tmp_path / "nav.json"
    nav.write_text('{"header":[{"href":"/Atlas/Notes","label":"위키"},{"href":"/usage/","label":"사용량"},'
                   '{"href":"/health/","label":"<상태>"}],"footer":[{"href":"/Atlas/Notes","label":"위키"}]}')
    for title, slug in (("AI usage", "usage/index"), ("System & health", "health/index")):
        page = module.wrap(title, slug, ".ai-page{}", '<div class=lead><h1>Report</h1></div>', nav)
        assert title.replace("&", "&amp;") in page
        assert 'href="/Atlas/Notes"' in page and "Wiki" in page
        assert 'href="/usage/"' in page and "AI usage" in page
        assert 'href="/health/"' in page and "Health" in page
        assert f'<body data-slug="{slug}">' in page
        assert ".ai-page{}" in page
        assert '<div class=lead><h1>Report</h1></div>' in page


def test_report_page_rejects_unknown_exported_route(tmp_path):
    spec = importlib.util.spec_from_file_location("blog_shell", ROOT / "oci-gajaeway/ops/blog_shell.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    nav = tmp_path / "nav.json"
    nav.write_text('{"header":[{"href":"/not-exported","label":"Unknown"}],"footer":[]}')
    import pytest
    with pytest.raises(RuntimeError, match="invalid nav entry"):
        module.wrap("t", "s", "", "", nav)


def test_usage_report_uses_neutral_labels_instead_of_session_titles(monkeypatch):
    spec = importlib.util.spec_from_file_location("ai_work_page", ROOT / "oci-gajaeway/ops/ai-work-page.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "wrap", lambda title, slug, style, body: body)
    now = datetime(2026, 12, 13, 17, 0, tzinfo=module.KST).timestamp()

    def session(identity, title, ask):
        return {
            "tool": "GJC", "id": identity, "project": "Vault", "company": 0,
            "title": title, "ask": ask,
            "start": "2026-12-11T23:50:00+09:00", "end": "2026-12-12T00:20:00+09:00",
            "requests": 1, "tools": json.dumps({"read": 1}), "subagents": 0, "browser": 0,
            "skills": "[]", "models": json.dumps({"openai-codex/model": 1}),
            "tokens": 1000, "active": 1800, "days": json.dumps({"2026-12-11": 600, "2026-12-12": 1200}),
            "day_usage": json.dumps({
                "2026-12-11": {"tokens": 0, "cost": None, "errors": None, "models": ["openai-codex/model"]},
                "2026-12-12": {"tokens": 1000, "cost": None, "errors": None, "models": ["openai-codex/model"]},
            }),
        }

    sessions = [session("one", "비공개 제목 하나", "비공개 프롬프트 하나"),
                session("two", "비공개 제목 둘", "비공개 프롬프트 둘")]
    before = copy.deepcopy(sessions)
    page = module.render(sessions, [], int(now - 60), now)
    assert "Session 1" in page and "Session 2" in page
    assert "비공개 제목" not in page and "비공개 프롬프트" not in page
    assert sessions == before
    rows = list(module.mac_rows(sessions, module.kst(now).date()))
    assert sum(r.get('missingCost', 0) for r in rows) == 4
    assert sum(r['hours'] or 0 for r in rows) == 1
    assert sum(r['requests'] or 0 for r in rows) == 2
    assert not any(r['day'] == '2026-12-05' for r in rows)
    assert any(r['tokens'] == 0 for r in rows)

    sessions[0]["day_usage"] = json.dumps({
        "2026-12-11": {"tokens": 0, "cost": 0, "models": ["test"]},
        "2026-12-12": {"tokens": 1000, "cost": 12.5, "models": ["a", "b"]},
    })
    sessions[0]['project'] = '</script><script>attack()</script>'
    sessions[1].update(company=1, project='private-company-name')
    page = module.render(sessions, [], int(now - 60), now)
    assert '<script>attack()' not in page and 'private-company-name' not in page
    rows = list(module.mac_rows(sessions, module.kst(now).date()))
    assert sum(r['cost'] or 0 for r in rows) == 12.5
    assert [r['model'] for r in rows if r['cost']] == ['Mixed or unknown']
    assert sum(r.get('missingCost', 0) for r in rows) == 2


def test_oci_costs_reconcile_components_and_exclude_partial_today(tmp_path):
    from datetime import date
    spec = importlib.util.spec_from_file_location("ai_work_page", ROOT / "oci-gajaeway/ops/ai-work-page.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "broker"
    root.mkdir()
    days = [date(2026, 12, i) for i in range(13, 6, -1)]
    rows = []
    for day in days:
        cost = dict(input=1, output=1, cacheRead=1, cacheWrite=0, total=3 if day != days[0] else 9)
        rows.append(json.dumps(dict(timestamp=f"{day}T00:00:00+09:00",
                                    message=dict(role="assistant", model="test", usage=dict(cost=cost)))))
    (root / "fixture.jsonl").write_text("\n".join(rows))
    data = module.oci_usage(tmp_path, 0, datetime(2026, 12, 14, tzinfo=module.KST).timestamp())
    assert sum(row.get('itemized', 0) for row in data) == 6
    assert sum(row['parts']['cacheRead'] for row in data if row['parts']) == 6
    assert sum(row['cost'] for row in data) == 27
    assert sum(row['cost'] for row in data if row['day'] != days[0].isoformat()) == 18
    assert sum(row['calls'] for row in data) == 7
    assert all(row['hours'] is None and row['tokens'] is None for row in data)


def test_cache_pricing_and_receiver_reconciliation():
    import pytest
    import runpy
    ops = ROOT / "oci-gajaeway/ops"
    page = runpy.run_path(str(ops / "ai-work-page.py"))
    receiver = runpy.run_path(str(ops / "ai-work-recv.py"))
    groups = {}
    turn = dict(input=10, output=5, cacheRead=80, cacheWrite=10, totalTokens=105,
                cost=dict(input=1, output=2, cacheRead=0.8, cacheWrite=1.5, total=5.3))
    page["accumulate"](groups, "model", turn)
    validate = receiver["validate_components"]
    validate(groups, 5.3, 105, ["model"])
    with pytest.raises(ValueError):
        validate(groups, 5, 105, ["model"])
    with pytest.raises(ValueError):
        validate(groups, 5.3, 104, ["model"])
    rows = [page['record']('day', platform, platform, 'model', detail=groups['model'])
            for platform in ('Mac', 'OCI')]
    assert sum(r['savings'] for r in rows) == pytest.approx(13.4)
    assert sum(r['parts']['cacheWrite'] for r in rows) == 3
    assert sum(r['priced'] for r in rows) == 2
    assert rows[0]['counts']['cacheRead'] == 80
    page["accumulate"](groups, "model", dict(turn, totalTokens=1))
    assert groups["model"]["measured"] == 1
    page["accumulate"](groups, "model", dict(turn, cost=dict(turn["cost"], input=0, total=4.3)))
    assert groups["model"]["priced"] == 1
    assert groups["model"]["measured"] == 2


def test_model_and_project_drilldowns_do_not_double_count():
    from datetime import date
    import runpy
    module = runpy.run_path(str(ROOT / 'oci-gajaeway/ops/ai-work-page.py'))
    groups = {}
    for name in ('vendor/a', 'vendor/b'):
        module['accumulate'](groups, name, dict(input=1, output=1, cacheRead=8, cacheWrite=0,
            totalTokens=10, cost=dict(input=1, output=1, cacheRead=1, cacheWrite=0, total=3)))
    day = '2026-12-13'
    session = dict(start=day+'T00:00:00+09:00', end=day+'T01:00:00+09:00', project='Example',
                   company=False, tool='GJC', requests=2, subagents=0, browser=0, tools='{}', skills='[]',
                   days=json.dumps({day:3600}), day_usage=json.dumps({day: dict(cost=7, tokens=25,
                   models=['vendor/a', 'vendor/b'], components=groups)}))
    rows = list(module['mac_rows']([session], date.fromisoformat(day)))
    assert sum(r['tokens'] or 0 for r in rows) == 25
    assert sum(r['cost'] or 0 for r in rows) == 7
    assert sum(r['hours'] or 0 for r in rows) == 1
    assert sum(r['requests'] or 0 for r in rows) == 2
    assert [r['model'] for r in rows] == ['', 'a', 'b', 'Mixed or unknown']
    assert rows[-1]['tokens'] == 5 and rows[-1]['cost'] == 1
    assert not list(module['mac_rows']([session], date(2027, 1, 12)))
