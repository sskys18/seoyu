"""Render independent, self-contained reports with the Vault publisher's UI."""

import json
from pathlib import Path
import runpy

SITE = Path('/home/ubuntu/sb-site')
NAV = SITE / 'current/web/nav.json'
# The workspace mirror and site publisher are separate release targets on OCI.
WORKSPACE = Path(__file__).resolve().parents[1]
APP = SITE / 'app' if WORKSPACE == Path('/home/ubuntu/.gajaeway/workspace') else WORKSPACE.parent
_report = runpy.run_path(str(APP / 'site/reader_ui.py'))['report']

# Export navigation is keyed by canonical paths, never translated identifiers.
LABELS = {
    '/Atlas/Notes': 'Wiki', '/Atlas/Sources': 'Research', '/Atlas/Sources/career': 'Career',
    '/Atlas/Maps': 'Hubs', '/Efforts/On': 'Projects', '/Calendar/Daily': 'Daily',
    '/Efforts/Ongoing': 'Ongoing', '/Efforts/Simmering': 'Someday',
    '/Calendar/Weekly': 'Weekly', '/Efforts/Sleeping': 'Archive',
    '/usage/': 'AI usage', '/health/': 'Health', '/tags': 'Tags',
}


def wrap(title: str, slug: str, style: str, body: str, nav: Path = NAV) -> str:
    sections = json.loads(nav.read_text(encoding='utf-8'))
    if not isinstance(sections, dict) or not all(isinstance(sections.get(k), list) for k in ('header', 'footer')):
        raise RuntimeError(f'invalid nav file {nav}')
    for region in ('header', 'footer'):
        for link in sections[region]:
            if not isinstance(link, dict) or not isinstance(link.get('href'), str) or link['href'] not in LABELS:
                raise RuntimeError(f'invalid nav entry in {nav}')
            link['label'] = LABELS[link['href']]
    return _report(title, slug, style, body, sections)
