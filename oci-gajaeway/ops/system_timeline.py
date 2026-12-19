"""Read-only timeline for the private System report. No commands or message contents in HTML."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
import json
import sqlite3
import subprocess

import system_catalog as catalog
import system_stats

KST = timezone(timedelta(hours=9))
DAY = 86400
STAGES = {'authored_no_delivery': 'Silent', 'delivered': 'Delivered', 'skipped': 'Skipped',
          'failed': 'Failed', 'failed_no_retry': 'Failed', 'contract_unmet': 'Failed',
          'admitted': 'Admitted', 'batched': 'Batched', 'dispatched': 'Dispatched', 'authored': 'Authored'}
HOST = {entry[1]: entry[0] for entry in catalog._HOST_JOBS}


def stamp(ts):
    return datetime.fromtimestamp(ts, KST).strftime('%Y-%m-%d %H:%M:%S')


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def gateway(path, start, now, end):
    rows = []
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
        events = db.execute('''SELECT m.name,e.stage,e.fired_at,e.updated_at,
            (SELECT count(*) FROM monitor_failures f WHERE f.event_id=e.event_id AND f.code!='operator_settled'),
            EXISTS (SELECT 1 FROM monitor_failures f WHERE f.event_id=e.event_id AND f.code='operator_settled')
            FROM monitor_events e JOIN monitors m USING(monitor_id)
            WHERE e.fired_at BETWEEN ? AND ?''', (iso(start), iso(now)))
        for name, stage, fired, updated, failures, settled in events:
            if name not in catalog._MONITORS:
                continue
            at = catalog._parse_timestamp(fired)
            last = catalog._parse_timestamp(updated)
            if not at:
                continue
            outcome = STAGES.get(stage, 'Other')
            note = []
            if last and last > at:
                note.append('Updated ' + stamp(last.timestamp())[5:] + ' · +' + str(int((last-at).total_seconds())) + 's')
            if settled:
                outcome = 'Settled'
            elif failures and stage in ('delivered', 'authored_no_delivery'):
                note.append(outcome)
                outcome = 'Recovered'
            if failures:
                note.append(f'Failure records: {failures}')
            rows.append((stamp(at.timestamp()), 'Gateway', catalog._MONITORS[name][0], outcome, ' · '.join(note)))
        for name, raw in db.execute('SELECT name,trigger_json FROM monitors WHERE enabled=1'):
            if name not in catalog._MONITORS:
                continue
            trigger = json.loads(raw)
            if trigger.get('kind') != 'cron':
                continue
            zone = catalog._timezone(trigger.get('timezone'))
            if zone:
                rows.extend(slots(trigger['schedule'], zone[0], now, end, 'Gateway', catalog._MONITORS[name][0]))
        for at, state, attempts in db.execute('SELECT updated_at,state,attempts FROM deliveries WHERE updated_at BETWEEN ? AND ?', (iso(start), iso(now))):
            when = catalog._parse_timestamp(at)
            if when and state in ('confirmed', 'expired', 'failed'):
                rows.append((stamp(when.timestamp()), 'Delivery', 'Gateway delivery', state.title(), f'Attempts: {int(attempts)}'))
    return rows


def slots(expression, zone, now, end, source, title):
    # All current host jobs are daily; generate the entire day in one pass rather
    # than asking for the next occurrence hundreds of times per refresh.
    parsed = catalog._parse_cron(expression)
    if not parsed:
        return
    if expression.split()[2:] == ['*', '*', '*']:
        date = datetime.fromtimestamp(now, zone).date()
        while date <= datetime.fromtimestamp(end, zone).date():
            for hour in sorted(parsed[1][0]):
                for minute in sorted(parsed[0][0]):
                    ts = datetime(date.year, date.month, date.day, hour, minute, tzinfo=zone).timestamp()
                    if now < ts < end:
                        yield stamp(ts), source, title, 'Planned', ''
            date += timedelta(days=1)
    else:
        while (slot := catalog._next_cron(expression, zone, now)) and slot.timestamp() < end:
            now = slot.timestamp()
            yield stamp(now), source, title, 'Planned', ''


def host_launches(start, now):
    try:
        result = subprocess.run(['journalctl', '-q', '-t', 'CRON', '--no-pager', '--since', f'@{int(start)}',
                                 '--until', f'@{int(now)}', '-o', 'json', '--output-fields=MESSAGE',
                                 '--grep=^\\(ubuntu\\) CMD \\('], timeout=8, check=True, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in result.stdout.splitlines():
        entry = json.loads(line)
        message = entry.get('MESSAGE')
        if not isinstance(message, str) or not message.startswith('(ubuntu) CMD (') or not message.endswith(')'):
            continue
        title = HOST.get(' '.join(message[14:-1].split()))
        if title:
            rows.append((stamp(int(entry['__REALTIME_TIMESTAMP']) / 1e6), 'Host', title, 'Launched', ''))
    return rows


def render(db, now):
    midnight = datetime.fromtimestamp(now, KST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    start, end = midnight - 6*DAY, midnight + 8*DAY
    rows = gateway(db, start, now, end)
    signals = {'ai-work.db': 'AI usage', 'sessions-events': 'Session listener',
               'alive': 'Session search', 'youtube-collab': 'YouTube collaboration', 'mac-daily.json': 'Daily report'}
    for path, _ in system_stats.MAC_SIGNALS:
        try:
            updated = path.stat().st_mtime
        except OSError:
            continue
        if path.name in signals and start <= updated <= now:
            rows.append((stamp(updated), 'Mac', signals[path.name], 'Observed', 'Latest signal on OCI'))
    launches = host_launches(midnight - DAY, now)
    rows.extend(launches or [])
    cron = catalog._read_crontab()
    for line in cron or []:
        job = catalog._cron_line(line)
        if job and job[1] in HOST and not job[0].startswith('@'):
            rows.extend(slots(job[0], timezone.utc, now, midnight+2*DAY, 'Host', HOST[job[1]]))
    rows.sort()
    counts = Counter(r[3] for r in rows if r[1] == 'Gateway' and r[0][:10] == stamp(now)[:10])
    recent = [row for row in rows if row[1]=='Gateway' and row[3]!='Planned'][-3:]
    upcoming = [row for row in rows if row[1]=='Gateway' and row[3]=='Planned'][:3]
    def summary(title, items):
        lines = ''.join(f'<li><time>{at[5:16]}</time> {escape(name)} <small>{state}</small></li>'
                        for at, _, name, state, _ in items)
        return f'<div><h3>{title}</h3><ul>{lines or "<li>No records in this window</li>"}</ul></div>'
    # Dictionary-encode recurring titles; all displayed fields are bounded or allowlisted.
    labels = list(dict.fromkeys(r[2] for r in rows))
    index = {title: i for i, title in enumerate(labels)}
    payload = json.dumps({'now': stamp(now), 'labels': labels,
                          'days': [stamp(midnight + d*DAY)[:10] for d in range(-6, 8)],
                          'rows': [[ts, kind, index[title], state, detail] for ts, kind, title, state, detail in rows]},
                         separators=(',', ':')).replace('<', r'\u003c')
    alerts = '' if launches else '<p>No recognized host launches available in the journal.</p>'
    if cron is None:
        alerts += '<p>Host schedules unavailable.</p>'
    return (f'<section class="sys-section" id="timeline"><h2>Timeline <small>Seoul · KST</small></h2>'
            f'<p>Today so far: {sum(counts.values())-counts["Planned"]} gateway events · {counts["Failed"]} failed · '
            f'{counts["Skipped"]} skipped · {counts["Planned"]} scheduled slots left.</p><div class="tl-pair">'
            + summary('Latest gateway activity', reversed(recent)) + summary('Next scheduled runs', upcoming) + '</div>'
            + alerts + '<div id="tl-controls" hidden><div class="tl-toolbar"><button id="tl-prev" aria-label="Previous day">←</button>'
            '<select id="tl-date" aria-label="Timeline day"></select><button id="tl-next" aria-label="Next day">→</button>'
            '<button id="tl-today">Today</button><select id="tl-source" aria-label="Timeline source">'
            '<option>Gateway</option><option value="Host">Host cron</option><option value="Delivery">Deliveries</option><option value="Mac">Mac signals</option><option value="All">All sources</option></select>'
            '<select id="tl-mode" aria-label="Timeline events"><option>Entire day</option><option>Recorded</option>'
            '<option>Upcoming</option><option>Issues</option><option>Skipped</option></select>'
            '<input type="search" id="tl-search" placeholder="Find a job" aria-label="Search timeline"></div>'
            '<div class="tl-hours" id="tl-hours"></div><div class="tl-key">Select an hour to narrow the list. '
            'Solid bars: recorded · Outlined: planned · Red: failed or expired.</div>'
            '<div class="tl-toolbar"><button id="tl-reset">All hours</button><output aria-live="polite" id="tl-count"></output>'
            '<button id="tl-jump">Jump to now</button></div><div id="tl-list" tabindex="0" aria-label="Chronological events"></div>'
            '<button id="tl-more">Show more</button></div>'
            '<details><summary>What the times mean</summary><p>Gateway shows trigger time and the latest recorded state, not the time a message was read. '
            'Silent means the run finished without a gateway reply. Settled means an operator closed the event. Delivery shows the last update of a separate delivery record. Do not add these counts together.</p>'
            '<p>Gateway: six past dates, today and seven upcoming dates. Only enabled schedules have forecasts. Webhooks and watchers have no predictable start time. '
            'Host: yesterday through tomorrow, from cron launch logs and the current UTC schedule. A launch is not proof of completion. '
            'Mac shows the latest observed signal per source, not complete run history. Launch intervals depend on wake time; see the automation catalog. All times are KST. Reload for the next five-minute snapshot.</p></details>'
            f'<script type="application/json" id="tl-data">{payload}</script>' + SCRIPT + '</section>')


SCRIPT = '''<script>
(() => {
 const el = id => document.getElementById('tl-'+id);
 const {now,labels,days,rows} = JSON.parse(el('data').textContent);
 const date=el('date'), source=el('source'), mode=el('mode'), search=el('search'), list=el('list');
 const today=now.slice(0,10), bad=s=>s==='Failed'||s==='Expired';
 let hour=null, limit=60;
 for (const d of days) date.add(new Option(d+(d===today?' · Today':''),d));
 date.value=today;
 function node(tag,text,cls='') {
   const n=document.createElement(tag); n.textContent=text; n.className=cls; return n;
 }
 function draw(jump=false,more=false){
   const query=search.value.trim().toLowerCase();
   const matches=rows.filter(([ts,kind,i,s])=>ts.startsWith(date.value) &&
     (source.value==='All'||kind===source.value) && labels[i].toLowerCase().includes(query) &&
     (mode.value==='Entire day'||(mode.value==='Recorded'&&s!=='Planned')||
     (mode.value==='Upcoming'&&s==='Planned')||(mode.value==='Issues'&&bad(s))||s===mode.value));
   const counts=Array.from({length:24},()=>[0,0,0]);
   for (const [ts,,,s] of matches) counts[+ts.slice(11,13)][bad(s)?2:s==='Planned'?1:0]++;
   const max=Math.max(1,...counts.map(c=>c[0]+c[1]+c[2]));
   const bars=el('hours'); bars.replaceChildren();
   counts.forEach((c,h)=>{
     const label=String(h).padStart(2,'0'), n=c[0]+c[1]+c[2];
     const b=node('button','','tl-bar'); b.title=label+':00 KST · '+n+' events';
     b.setAttribute('aria-label',b.title);b.setAttribute('aria-pressed',String(hour===h));
     if(date.value===today && label===now.slice(11,13)) b.classList.add('tl-current');
     const graph=node('span','','tl-stack');
     c.forEach((v,k)=>{if(v){const part=node('i','','tl-c'+k);part.style.height=(v*100/max)+'%';graph.append(part)}});
     b.append(graph,node('span',label));b.onclick=()=>{hour=hour===h?null:h;draw();bars.children[h].focus({preventScroll:true})};bars.append(b);
   });
   const filtered=matches.filter(([ts])=>hour===null||+ts.slice(11,13)===hour);
   let pos=filtered.findIndex(r=>r[0]>now);if(pos<0)pos=filtered.length;
   if(!more)limit=jump?Math.max(60,pos+10):60;
   const scroll=list.scrollTop;list.replaceChildren();
   let marker;
   const addNow=()=>{marker=node('div','Snapshot · '+now.slice(11)+' KST','tl-now');list.append(marker)};
   const hasNow=date.value===today && (hour===null||hour===+now.slice(11,13));
   filtered.slice(0,limit).forEach(([ts,kind,i,s,detail],j)=>{
     if(hasNow&&pos===j)addNow();
     const row=node('div','','tl-row');const title=node('div',labels[i]);
     title.append(node('small',kind+(detail?' · '+detail:'')));
     row.append(node('time',ts.slice(11)),title,node('span',s,bad(s)?'tl-error':s==='Planned'?'tl-plan':''));list.append(row);
   });
   if(hasNow && pos===filtered.length && pos<=limit)addNow();
   if(!filtered.length)list.append(node('p','No matching records or planned slots in this window.'));
   el('count').textContent=filtered.length+(filtered.length===1?' event · ':' events · ')+(hour===null?'all hours':String(hour).padStart(2,'0')+':00 KST');
   el('more').hidden=filtered.length<=limit;el('prev').disabled=date.selectedIndex===0;el('next').disabled=date.selectedIndex===days.length-1;
   list.scrollTop=more?scroll:jump&&marker?marker.offsetTop-list.clientHeight/2:0;
 }
 for(const input of [source,mode,date,search])input.oninput=()=>{hour=null;draw()};
 el('prev').onclick=()=>{date.selectedIndex--;hour=null;draw()};el('next').onclick=()=>{date.selectedIndex++;hour=null;draw()};
 el('today').onclick=()=>{date.value=today;hour=null;draw()};el('reset').onclick=()=>{hour=null;draw()};
 el('jump').onclick=()=>{date.value=today;hour=null;mode.selectedIndex=0;draw(true)};
 el('more').onclick=()=>{limit+=100;draw(false,true)};
 el('controls').hidden=false;draw(true);
})();
</script>'''

STYLE = '''
#timeline{--issue:#bc3945;--ink:var(--fg,inherit);font-variant-numeric:tabular-nums}
#timeline h2 small,.tl-key,#timeline small{font-size:.82rem;color:var(--muted);font-weight:400}
.tl-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem;margin-bottom:1rem}
.tl-pair>div{padding:1rem;background:var(--wash);border-radius:.75rem}
#timeline ul{list-style:none;margin:0;padding:0}#timeline li{padding:.42rem 0;border-top:1px solid var(--edge);font-size:.9rem}
#timeline time{font:500 .82rem ui-monospace,monospace;color:var(--accent);white-space:nowrap;margin-right:.5rem}
#timeline li small{display:block}.tl-toolbar{display:flex;gap:.45rem;align-items:center;flex-wrap:wrap;margin:.85rem 0}
#timeline :is(button,input,select){padding:.48rem .65rem;border:1px solid var(--edge);background:var(--bg,transparent);color:inherit;font:inherit;font-size:.88rem;border-radius:.4rem;max-width:100%}
#timeline input{min-width:8rem;flex:1}#timeline button{cursor:pointer}#timeline button:disabled{opacity:.45}
#timeline :focus-visible{outline:2px solid var(--accent);outline-offset:1px}
#timeline button:hover,#timeline [aria-pressed=true]{background:var(--wash);border-color:var(--accent)}
#timeline .tl-hours{display:grid;grid-template-columns:repeat(24,minmax(0,1fr));gap:2px}
#timeline button.tl-bar{padding:3px 1px;border-color:transparent;font: .72rem ui-monospace,monospace}
#timeline .tl-bar.tl-current{border-bottom:3px solid var(--accent)}#timeline .tl-bar[aria-pressed=true]{border-color:var(--accent)}
.tl-stack{height:4rem;display:flex;flex-direction:column-reverse;border-bottom:1px solid var(--edge);margin-bottom:.4rem}
.tl-stack i{box-sizing:border-box;min-height:3px}.tl-c0{background:var(--accent)}.tl-c1{border:1px solid var(--accent)}.tl-c2{background:var(--issue)}
#tl-list{position:relative;max-height:23rem;overflow:auto;overscroll-behavior:contain;border-block:1px solid var(--edge);margin-bottom:1rem}
#tl-count{flex:1;font-size:.85rem}.tl-now{color:var(--accent);font-weight:bold;background:var(--wash);padding:.35rem .5rem;font-size:.83rem}
.tl-row{display:grid;grid-template-columns:5rem 1fr auto;gap:.5rem;padding:.65rem .3rem;border-bottom:1px solid var(--edge);align-items:baseline;font-size:.95rem}
.tl-row small{display:block}.tl-row>span{color:var(--accent);font-size:.84rem}.tl-row .tl-error{color:var(--issue);font-weight:bold}.tl-row .tl-plan{color:var(--muted)}
@media(prefers-color-scheme:dark){#timeline{--issue:#ffa3a3}}
@media(max-width:740px){.tl-pair{grid-template-columns:1fr}#timeline .tl-hours{grid-template-columns:repeat(12,minmax(0,1fr))}.tl-stack{height:2.5rem}.tl-row{grid-template-columns:4.2rem 1fr auto;gap:.3rem;font-size:.86rem}#timeline time{font-size:.75rem}}
'''
