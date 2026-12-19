"""Cross-release contracts shared by the site and independent reports."""

import json
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[2]
ui = runpy.run_path(str(ROOT / 'site/reader_ui.py'))
exporter = runpy.run_path(str(ROOT / 'site/sb_export.py'))
shell = runpy.run_path(str(ROOT / 'oci-gajaeway/ops/blog_shell.py'))


def test_report_supports_every_exported_section(tmp_path):
    pages = {directory + '/note.md': b'content' for directory, _ in exporter['SECTIONS']}
    nav = exporter['_nav'](pages)
    source = tmp_path / 'nav.json'
    source.write_text(json.dumps(nav))
    report = shell['wrap']('Health', 'health/index', '', '<h1>Health</h1>', source)
    for link in nav['header']:
        assert link['href'] in report
        assert link['label'] not in report
    assert '/reader.css' not in report and 'src="/reader.js"' not in report
    assert '/search.json' in report
    assert 'data-reader-search-open' in report


@pytest.mark.parametrize('entry', [None, {}, {'href': '//external.invalid/'}, {'href': '/malformed'}])
def test_reports_reject_unexpected_nav(tmp_path, entry):
    source = tmp_path / 'nav.json'
    source.write_text(json.dumps({'header': [entry], 'footer': []}))
    with pytest.raises(RuntimeError, match='invalid nav'):
        shell['wrap']('Health', 'health/index', '', '', source)


def test_error_documents_are_scoped_to_the_available_origin():
    missing = ui['error_page'](404)
    closed = ui['error_page'](503)
    assert 'Page not found' in missing and '/reader.css' in missing
    assert 'Vault unavailable' in closed and '/health/' in closed
    assert '/reader.css' not in closed and '<style' in closed
    for document in (missing, closed):
        assert '<script' not in document and '/search.json' not in document
        assert document.count('<h1') == 1
