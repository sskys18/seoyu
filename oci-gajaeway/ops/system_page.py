"""Build the blog's System page locally. Only the completed HTML enters the site."""
import importlib.util
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

import system_catalog
import system_stats
import system_timeline


KST = timezone(timedelta(hours=9))
SECTIONS = [('timeline', 'Timeline'), ('architecture', 'Architecture'), ('automations', 'Automations'),
            ('infrastructure', 'Infrastructure'), ('ai-usage', 'AI & usage'), ('knowledge', 'Knowledge'),
            ('integrations', 'Integrations'), ('health', 'Health'), ('history', 'Changelog')]

# Each node describes a boundary. Opening a node never invokes the component.
LAYERS = [
    ('Inputs', [
        ('Telegram', 'Owner requests', 'The bot preserves the private conversation and its topic. A forwarded task authorizes that task alone. Reading a notification is not permission to deploy, send a reply or submit an application.', 'integrations'),
        ('Schedules', 'Time and events', 'Cron slots, webhooks and watched directories enter the gateway through different triggers. Native jobs handle routine checks without starting a model turn.', 'automations'),
        ('Collectors', 'Mail and feeds', 'Collectors keep source-specific cursors. They hand new items to triage rather than asking a model to reread each mailbox or channel.', 'integrations'),
    ]),
    ('Routing', [
        ('gajae-way', 'Event → decision → delivery', 'The gateway records each event, loads the relevant procedure and chooses where a result belongs. A completed silent run is distinct from a confirmed Telegram delivery. A failed run remains visible in Health.', 'health'),
    ]),
    ('Execution', [
        ('OCI', 'Always online', 'The server collects messages, maintains the index, reconciles receipts and evaluates health. A sleeping laptop does not stop these jobs or the bot.', 'infrastructure'),
        ('AI broker', 'Reasoning on demand', 'The broker supplies a model and session for work that needs judgment, such as prioritizing a brief. Model choice is separate from the destination of the answer.', 'ai-usage'),
        ('Mac', 'Local access', 'Coding, device inventory and signed-in browser work stay local. An approved new task waits on OCI if the Mac cannot be reached. A lost reply after a write needs review, not a second write.', 'infrastructure'),
    ]),
    ('Outputs', [
        ('Vault', 'Verified knowledge', 'Captures become source notes. A receipt ties a change to its content. Compilation prepares related notes for review and synthesis, not a blind rewrite of the vault.', 'knowledge'),
        ('Private reports', 'Delivery and receipts', 'The sender records accepted deliveries and protects against duplicate sends. Private reports and the published site are separate outputs. This dashboard never needs a message body.', 'integrations'),
        ('Blog', 'Published snapshots', 'The Mac prepares a site generation and OCI verifies and activates it. A separate five-minute job regenerates this report from aggregate local data without rebuilding the vault.', 'health'),
    ]),
]


def architecture():
    out = ['<section id="architecture" class="sys-section"><h2>Architecture</h2>',
           '<p>Open a component to see what it does. A task follows only the branches it needs.</p>']
    for i, (layer, nodes) in enumerate(LAYERS, 1):
        out.append(f'<div class="sys-layer"><div class="sys-index">0{i} / {layer}</div><div class="sys-nodes">')
        for title, subtitle, description, link in nodes:
            out.append(f'<details><summary><strong>{escape(title)}</strong><span>{escape(subtitle)}</span></summary>'
                       f'<p>{escape(description)}</p><a href="#{link}">See {escape(dict(SECTIONS)[link])} ↓</a></details>')
        out.append('</div></div>')
    out.append('</section>')
    return ''.join(out)


INTEGRATIONS = '''<section class="sys-section" id="integrations"><h2>Integrations</h2>
<p>Three examples show how work crosses the diagram.</p>
<div class="sys-stories">
<div><h3>01 / An unread request</h3><p>Slack collection and inbox checks run each minute. Telegram collects continuously. After five minutes, unread questions and requests can trigger one card per conversation. Read or answered messages do not get reminders. The morning brief covers calendar, operations and open mail, not chat summaries.</p></div>
<div><h3>02 / Research to publication</h3><p>Research requests and digest candidates arrive on OCI. Authenticated articles wait for the Mac browser. A verified capture can feed Atlas and the blog; a private reply is not a publication.</p></div>
<div><h3>03 / An offline workstation</h3><p>Approved dispatches wait in SQLite. One worker checks every five minutes, skips busy repositories and submits eligible work. A successful submission is remembered for 24 hours. Session events report results separately; events lost during a disconnect are not replayed.</p></div>
</div><details><summary>Delivery routes and permissions</summary>
<p>Operations carries incidents, Research carries findings, Development carries session results, Career carries opportunities and Personal carries the daily brief. General is for direct conversation. The private bot keeps these topics separate from group traffic.</p>
<p>GitHub reviews cover new stars only. Job discovery captures postings; analysis and application packages require a request. Submission remains a human action. Slack access is read-only. YouTube subscriptions sync on OCI; collaboration detection uses the Mac’s signed-in feed.</p></details>
<details><summary>Failure detection and recovery</summary><p>Prometheus samples services and resources. Alertmanager routes infrastructure alerts. The separate health gate reports new and cleared problems instead of repeating the same finding. Confirmed Mac sleep suppresses freshness warnings, not provider outages. After wake, each signal has time to refresh.</p>
<p>Deployments compare live hashes with receipts, back up replaced files and verify uploads. A guarded release can hold outgoing Telegram work during an update. A service being up does not prove an individual job succeeded.</p></details></section>'''

FILTER = '''<script>
(() => {
  const section = document.getElementById('automations');
  const jobs = Array.from(section.querySelectorAll('details.sys-job'));
  if (!jobs.length) return;
  const bar = document.createElement('div');
  bar.className = 'sys-search';
  const input = document.createElement('input');
  input.type = 'search';
  input.placeholder = 'Find a job, source or dependency';
  input.setAttribute('aria-label', 'Filter automations');
  const count = document.createElement('output');
  count.setAttribute('aria-live', 'polite');
  bar.append(input, count);
  section.querySelector('h2').after(bar);
  const groups = Array.from(section.querySelectorAll('h3'), heading => {
    const rows = [];
    let el = heading.nextElementSibling;
    while (el && el.tagName !== 'H3') {
      rows.push(el);
      el = el.nextElementSibling;
    }
    return {heading, rows};
  });
  const entries = jobs.map(job => [job, job.textContent.toLowerCase()]);
  function filter() {
    const query = input.value.trim().toLowerCase();
    let matches = 0;
    for (const [job, text] of entries) {
      job.hidden = !text.includes(query);
      if (!job.hidden) matches++;
    }
    for (const {heading, rows} of groups)
      heading.hidden = rows.length > 0 && rows.every(row => row.hidden);
    count.textContent = matches + ' of ' + jobs.length;
  }
  input.addEventListener('input', filter);
  filter();
})();
</script>'''


HISTORY = '''<section id="history" class="sys-section"><h2>Changelog</h2>
<p>Selected architecture decisions, not a live deployment log.</p>
<dl class="sys-history"><dt>13 Dec 2026</dt><dd>Consolidated the morning schedule and moved routine health and memory work outside model turns. Added durable dispatch so the Mac can sleep.</dd>
<dt>13 Dec 2026</dt><dd>Restored a single gajae-way runtime. Reports use permanent private topics; the former forum is no longer a delivery route.</dd>
<dt>12 Dec 2026</dt><dd>Separated the digest from account timeline collection so missing coverage does not block other sources.</dd>
<dt>03 Dec 2026</dt><dd>Consolidated notifications under one bot and introduced the operations dashboard.</dd></dl>
<a href="#overview">Back to overview ↑</a></section>'''


def health_module():
    spec = importlib.util.spec_from_file_location('system_health', Path(__file__).with_name('health-page.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def safe_health(data):
    # Do not pass through free-form Prometheus annotations, peer addresses or account names.
    result = dict(data)
    result['agy'] = dict(data['agy'], login=['Signed in'] if data['agy'].get('signed_in') else [])
    result['alerts'] = []
    for alert in data['alerts']:
        labels = {k: v for k, v in alert['labels'].items() if k in ('source', 'severity', 'alertname', 'monitor', 'service')
                  and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,80}', v)}
        result['alerts'].append(dict(alert, labels=labels, annotations={}))
    return result


def reliability(db, now):
    """Count terminal outcomes per firing date, not attempts or alert notifications."""
    today = datetime.fromtimestamp(now, KST).date()
    start = datetime.combine(today - timedelta(days=6), datetime.min.time(), KST)
    with sqlite3.connect(f'file:{db}?mode=ro', timeout=3, uri=True) as con:
        rows = con.execute("""
            SELECT date(e.fired_at, '+9 hours') AS day,
              sum(e.stage IN ('delivered','authored_no_delivery')),
              sum(e.stage IN ('failed','failed_no_retry','contract_unmet')),
              sum(e.stage='skipped'),
              sum(e.stage IN ('delivered','authored_no_delivery') AND EXISTS (
                  SELECT 1 FROM monitor_failures f WHERE f.event_id=e.event_id))
            FROM monitor_events e WHERE e.fired_at >= ? AND e.fired_at <= ?
            GROUP BY day ORDER BY day DESC
        """, tuple(d.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
                   for d in (start, datetime.fromtimestamp(now, KST)))).fetchall()
    out = ['<section class="sys-section" id="reliability"><h2>Seven days of runs</h2>',
           '<p>By start date in Korea, including now-paused monitors. Today is in progress. '
           'Recovered runs finished after a recorded failure and are included in Completed. '
           'Historical failures are not necessarily open incidents.</p>']
    if not rows:
        return ''.join(out) + '<p>No recorded events in this window.</p></section>'
    out.append('<div class="sys-scroll" tabindex="0"><table><thead><tr><th>KST</th><th>Completed</th>'
               '<th>Recovered</th><th>Failed</th><th>Skipped</th></tr></thead><tbody>')
    for day, done, failed, skipped, recovered in rows:
        out.append(f'<tr><th scope="row">{escape(day)}</th><td data-label="Completed">{done:,}</td>'
                   f'<td data-label="Recovered">{recovered:,}</td><td data-label="Failed">{failed:,}</td>'
                   f'<td data-label="Skipped">{skipped:,}</td></tr>')
    return ''.join(out) + '</tbody></table></div></section>'


def body(health, now):
    data = safe_health(health.collect(now))
    usage = system_stats.load_usage()
    stamp = datetime.fromtimestamp(now, KST).strftime('%d %b %Y · %H:%M KST')
    alerts = sum(a.get('state') == 'firing' for a in data['alerts'])
    links = ''.join(f'<a href="#{key}">{escape(title)}</a>' for key, title in SECTIONS)
    report = health.render(data, now).replace('<h1>System health</h1>', '<h2>System health</h2>')
    return (f'<div class="sys-guide" id="overview"><header class="sys-cover"><div class="sys-index">System / {stamp}</div>'
            '<h1>How the system works</h1><p>OCI runs the daily workload. The Mac handles local access. '
            'The gateway connects them and records what happened.</p>'
            f'<a class="sys-live" href="#health">{alerts} firing alert{"s" if alerts != 1 else ""} · {len(data["monitors"])} enabled monitors · View health ↓</a>'
            f'</header><nav aria-label="System sections" class="sys-links">{links}</nav>'
            + system_timeline.render(health.GATEWAY_DB, now) + architecture() + system_catalog.render(health.GATEWAY_DB, now, usage) + FILTER + system_stats.render(now, usage)
            + INTEGRATIONS + '</div><section id="health" aria-label="Live system health"><h2>Live operations</h2>' + report
            + '</section><div class="sys-guide">' + reliability(health.GATEWAY_DB, now) + HISTORY + '</div>')


def main():
    health = health_module()
    page = health.wrap('System', 'health/index', health.STYLE + STYLE, body(health, time.time()))
    health.OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=health.OUT, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(page)
            f.close()
            tmp.chmod(0o644)
            os.replace(tmp, health.OUT / 'index.html')
        finally:
            tmp.unlink(missing_ok=True)


STYLE = system_timeline.STYLE + '''
.sys-guide{--accent:#14685f;--wash:color-mix(in srgb,var(--accent) 6%,transparent);--edge:var(--line,#ccc);font-variant-numeric:tabular-nums;overflow-wrap:anywhere;line-height:1.55}
@media(prefers-color-scheme:dark){.sys-guide{--accent:#81ddc9}}
.sys-guide .sys-cover{display:block;padding:1.6rem 0 1rem;border:0}
.sys-guide h1,.sys-guide h2,.sys-guide h3{letter-spacing:-.025em;line-height:1.2;margin:.5em 0}
.sys-guide h1{font-size:clamp(1.9rem,5vw,3.4rem)}.sys-guide h2{font-size:1.55rem}.sys-guide h3{font-size:1.06rem}
.sys-guide p{max-width:74ch;margin:.65em 0 1em}.sys-guide .sys-index{font:600 .76rem/1.5 ui-monospace,monospace;letter-spacing:.06em;text-transform:uppercase;color:var(--accent)}
.sys-guide a{color:var(--accent);text-underline-offset:.22em}.sys-guide .sys-live{font-weight:600}
.sys-guide .sys-links{display:flex;flex-wrap:wrap;gap:.4rem 1.1rem;padding:1rem 0;font-size:.92rem}
.sys-guide .sys-section,#health{border-top:1px solid var(--line,#ccc);padding:1.6rem 0;scroll-margin-top:5rem}
.sys-guide .sys-section:target h2{color:var(--accent)}.sys-guide details{padding:.85rem 0;border-top:1px solid var(--edge)}
.sys-guide summary{cursor:pointer;font-weight:600}.sys-guide summary::marker{color:var(--accent)}
.sys-guide summary:focus-visible,.sys-guide a:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.sys-guide .sys-layer{display:grid;grid-template-columns:9rem minmax(0,1fr);gap:.65rem;position:relative;padding:.5rem 0}
.sys-guide .sys-layer .sys-index{padding:.8rem 0}.sys-layer+.sys-layer:before{content:'↓';position:absolute;left:calc(50% + 4rem);top:-.75rem;color:var(--accent)}
.sys-guide .sys-nodes,.sys-guide .sys-stories,.sys-guide .sys-facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,11rem),1fr));gap:.65rem;align-items:start}
.sys-guide .sys-nodes details,.sys-guide .sys-facts>div{border:1px solid var(--edge);border-radius:.55rem;padding:.9rem;background:var(--wash);font-size:.91rem}
.sys-guide .sys-nodes details[open]{border-color:var(--accent)}.sys-guide .sys-nodes summary span{display:block;font-size:.83rem;font-weight:400;margin-top:.3rem}
.sys-guide .sys-stories{gap:1.4rem}.sys-guide .sys-history{display:grid;grid-template-columns:auto 1fr;gap:1rem}.sys-guide dd{margin:0}.sys-guide dt{font-weight:600}
.sys-guide .sys-scroll{overflow:auto}.sys-guide table{width:100%;border-collapse:collapse}
.sys-guide .sys-search{display:flex;align-items:center;gap:1rem;margin:1rem 0}
.sys-guide .sys-search input{font:inherit;flex:1;min-width:0;border-radius:.5rem;padding:.6rem .8rem;border:1px solid var(--edge);color:inherit;background:var(--wash)}
.sys-guide .sys-search output{color:var(--accent);font-size:.87rem}
.sys-guide #automations h3{margin-top:1.7rem;color:var(--accent)}
.sys-guide .sys-job summary code{font-size:.75rem;font-weight:400;background:var(--wash);padding:.2rem .4rem}
.sys-guide .sys-job p{font-size:.94rem;margin:.55rem 0}
.sys-guide .sys-job[open]{border-left:3px solid var(--accent);padding-left:1rem}
.sys-guide .sys-facts{align-items:stretch}
.sys-guide .sys-fact>*{display:block}
.sys-guide .sys-fact strong{font-size:1.15rem;line-height:1.3;margin:.35rem 0}
.sys-guide .sys-fact small,.sys-guide .sys-snapshot{color:var(--muted);font-size:.82rem}
.sys-guide .sys-section>details.sys-job:not([open]){padding:.62rem 0}
.sys-guide .sys-job summary:hover{color:var(--accent)}
.sys-guide .sys-section>details.sys-job summary{font-size:.95rem}
.sys-guide .sys-section>details.sys-job[open] summary{margin-bottom:1rem}
.sys-guide [hidden]{display:none!important}
.sys-guide th,.sys-guide td{text-align:right;padding:.65rem;border-bottom:1px solid var(--edge);white-space:nowrap}
.sys-guide th:first-child{text-align:left}.sys-guide tbody tr:hover{background:var(--wash)}
.sys-guide thead th{background:var(--surface);font-weight:600;color:var(--muted)}
@media(max-width:620px){
  #reliability thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
  #reliability tbody{display:block}
  #reliability tbody tr{display:grid;grid-template-columns:1fr 1fr;gap:8px 16px;padding:16px 0;border-top:1px solid var(--line)}
  #reliability th,#reliability td{padding:0;border:0;white-space:normal}
  #reliability th{grid-column:1/-1;font-size:1rem}
  #reliability td{display:flex;justify-content:space-between;gap:4px;font-size:.875rem}
  #reliability td:before{content:attr(data-label);color:var(--muted)}
}
@media(max-width:700px){.sys-guide .sys-layer,.sys-guide .sys-history,.sys-guide .sys-stories{grid-template-columns:1fr;gap:.4rem}.sys-guide .sys-layer .sys-index{padding:.5rem 0}.sys-guide .sys-layer+.sys-layer:before{left:auto;right:1rem;top:.8rem}.sys-guide .sys-nodes{grid-template-columns:1fr}}
'''

if __name__ == '__main__':
    main()
