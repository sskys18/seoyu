// alertd: Telegram trending (one signal: the same story spreading across chats) + spread-group research trigger
// No LLM tokens. A single channel's own view/forward growth is deliberately not a signal.
// Launched only by alert/watchdog.sh -> alert/dispatch.sh (singleton flock + release lease). Reads tg.db (written by
// collector.js). Each trending article owns ONE Telegram message: the first eligible pass sends it, later passes edit
// it in place when the rendered text changes (ledger.js keyed delivery, delivered by `send.js flush`).
//
//   node alert/alertd.js            run forever
//   node alert/alertd.js --once     one pass (testing), no sends, no DB writes survive
//   node alert/alertd.js --pass     one real pass including delivery, then exit
const fs = require('fs'), path = require('path'), {execFileSync, spawnSync} = require('child_process');
const D = require('/workspace/tg/gram/node_modules/better-sqlite3');
const {cluster, describe, tickersOf, isSpam, isMuted, link, normUrl} = require('/workspace/tg/story');
const L = require('/workspace/tg/alert/ledger');

const DIR = __dirname, OUT = path.join(DIR, 'outbox'), TG = '/workspace/tg';
const PROFILE = JSON.parse(fs.readFileSync(process.env.SEOYU_PROFILE, 'utf8'));
const setting = key => {
  if (!Object.prototype.hasOwnProperty.call(PROFILE, key)) throw new Error(`SEOYU_PROFILE missing key: ${key}`);
  return PROFILE[key];
};
const DUKSUA = String(setting('spread_chat_id'));
const ONCE = process.argv.includes('--once'), SINGLE = process.argv.includes('--pass');
const SPREAD_CHATS = 5;
// Owner 2026-10-27: only fast or strong spreads are sent, and every sent one is researched; weak ones are tracked only.
// FAST: 8+ chats within 15 min or 4+ core chats, sent at once with a notification. STRONG: 12+ chats over 6 h,
// sent silently as the research anchor. The research answer replaces the alert as a new notified message.
// Replayed on the live 24h of 2026-10-27: about 11 events a day (5 chats / 2 core would have been about 40).
const FAST_WINDOW = 15 * 60, FAST_CHATS = 8, FAST_CORE = 4, STRONG_CHATS = 12, STRONG_WINDOW = 6 * 3600;   // SPREAD: minimum chats, core or not; LOUD: notifies, and passes quiet hours
// Spread-group vault capture goes to Grok once a day at DUKSUA_HOUR KST (alertd_state duksua_hour overrides it); an unacknowledged item
// is re-sent on the next two daily runs, then skipped
const DUKSUA_HOUR = 22, DUKSUA_BATCH_MAX = 20, DUKSUA_RETRY = 2 * 3600, DUKSUA_CAPTURE_RETRY = 20 * 3600, DUKSUA_RETRY_FOR = 3 * 86400;

const db = new D(`${TG}/data/tg.db`); db.pragma('journal_mode=WAL'); db.pragma('busy_timeout=5000');
L.migrate(db);
db.exec(`
create table if not exists duksua_ledger(msg_key text primary key, msg_id integer, date integer, text text, links text,
  status text, reason text, capture text, sent_ts integer, updated integer);
create table if not exists webhook_log(id integer primary key autoincrement, name text, ts integer, ok integer, info text);`);
const st = {
  get: k => (db.prepare('select v from alertd_state where k=?').get(k) || {}).v,
  set: (k, v) => db.prepare('insert into alertd_state values(?,?) on conflict(k) do update set v=excluded.v').run(k, String(v)),
};
const now = () => Math.floor(Date.now() / 1000);
const kstHour = () => new Date(Date.now() + 9 * 3600e3).getUTCHours();
const quiet = () => kstHour() < 7;
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const clip = (s, n) => { const c = Array.from(String(s ?? '').replace(/\s+/g, ' ').trim()); return c.length > n ? c.slice(0, n).join('') + '…' : c.join(''); };
const log = (...a) => console.log(new Date().toISOString(), ...a);
const chats = () => JSON.parse(fs.readFileSync(`${TG}/data/chats.json`, 'utf8'));
const coreSet = () => new Set(chats().filter(c => c.is_core).map(c => String(c.id)));

// ---------------------------------------------------------------- sending
// One render per story per pass. Pending work expires before the next spread pass; the sender rechecks it.
const SPREAD_EVERY = 120;
let EPOCH = null;
function enqueue(key, text, silent) {
  if (ONCE) { console.log(`--- would deliver ${key}` + (silent ? ' (silent)' : '') + '\n' + text); return; }
  const r = L.enqueueRender(db, OUT, {story_key: key, text, silent, expires_at: now() + SPREAD_EVERY + 10, release_epoch: EPOCH});
  if (r.status !== 'unchanged' && r.status !== 'pending') log('render', key, r.status, r.generation || '');
}
// the sender inherits this process's release lease descriptor (see alert/dispatch.sh)
function sender(mode) {
  const fd = Number(process.env.TRENDING_LEASE_FD), stdio = ['ignore', 'pipe', 'pipe'];
  if (Number.isInteger(fd) && fd > 2) { while (stdio.length < fd) stdio.push('ignore'); stdio[fd] = fd; }
  const r = spawnSync('node', [path.join(DIR, 'send.js'), mode], {cwd: TG, encoding: 'utf8', timeout: mode === 'typing' ? 3000 : 300e3, stdio});
  if (r.status !== 0) log(`${mode} incomplete`, r.status, ((r.stdout || '') + (r.stderr || '')).slice(-400));
}
function flush() {
  if (ONCE || (!L.pendingKeys(db).length && !L.hasLeftoverPlaceholders(db))) return;
  sender('flush');
}
// ---------------------------------------------------------------- webhooks
// Not configured yet (no file or no entry) = skip and keep items queued; logged once per process per name.
const HOOK_FILE = path.join(DIR, '.webhooks.json'), hookWarned = new Set();
let knowledgeGateWarned = false;
const HOOKS = () => fs.existsSync(HOOK_FILE) ? JSON.parse(fs.readFileSync(HOOK_FILE, 'utf8')) : {};
function postHook(name, payload) {
  if (ONCE) { console.log(`--- would POST webhook ${name}\n` + JSON.stringify(payload).slice(0, 600)); return true; }
  const h = HOOKS()[name];
  if (!h) { if (!hookWarned.has(name)) log('webhook missing config', name); hookWarned.add(name); return false; }
  hookWarned.delete(name);
  const body = JSON.stringify(payload);
  const r = spawnSync('curl', ['-sS', '-m', '20', '-o', '/dev/null', '-w', '%{http_code}', '-X', 'POST', h.url,
    '-H', 'content-type: application/json', '-H', `${h.header}: ${h.key}`, '--data-binary', '@-'],
    {input: body, encoding: 'utf8', timeout: 30e3});
  const code = (r.stdout || '').trim();
  const ok = r.status === 0 && /^2\d\d$/.test(code);
  db.prepare('insert into webhook_log(name,ts,ok,info) values(?,?,?,?)').run(name, now(), ok ? 1 : 0, code + ' ' + (r.stderr || '').slice(0, 200));
  log('webhook', name, ok ? 'ok' : 'FAIL', code);
  return ok;
}

// hook: 'duksua' (Grok knowledge capture) or 'research' (link research and reply conversations).
function postKnowledgeHook(hook, payload, accepted, beforeDispatch) {
  const unlock = L.lockKnowledgeDispatch(true);
  try {
    const gate = L.knowledgeDispatchStatus();
    if (gate.state === 'closed') {
      if (!knowledgeGateWarned) log('knowledge webhook dispatch gate closed', gate.reason);
      knowledgeGateWarned = true;
      return;
    }
    knowledgeGateWarned = false;
    if (beforeDispatch) beforeDispatch();
    if (postHook(hook, payload)) accepted();
  } finally { unlock(); }
}

// ---------------------------------------------------------------- spread-group overlap
// A post is "in the spread group" when that group forwarded it or linked to it in the last 48h.
function duksuaCovers(msgKeys, links) {
  const since = now() - 48 * 3600;
  const rows = db.prepare('select sender_id, fwd_from, links from messages where chat_id=? and date>?').all(DUKSUA, since);
  const keys = new Set(msgKeys), ls = new Set((links || []).map(u => u.replace(/^https?:\/\//, '').toLowerCase()));
  for (const r of rows) {
    if (L.isOwnBot(r.sender_id)) continue;
    if (r.fwd_from) { const f = JSON.parse(r.fwd_from); if (f.peer && f.post && keys.has(`${f.peer}:${f.post}`)) return true; }
    for (const u of JSON.parse(r.links || '[]')) if (ls.has(u.replace(/^https?:\/\//, '').toLowerCase())) return true;
  }
  return false;
}

// ---------------------------------------------------------------- story ledger
const storyOf = db.prepare('select story_key from story_msgs where msg_key=?');
const storySize = db.prepare('select count(*) n from story_msgs where story_key=?');
// Same story when the overlap covers 30% of either side: a 3-message story that later grows into a
// 15-message cluster is still the same story (3/3 of the stored side), so it never alerts twice.
// A tie between two owners is ambiguous, never a first-match pick.
function matchStory(msgKeys) {
  const hit = new Map();
  for (const k of msgKeys) { const s = storyOf.get(k); if (s) hit.set(s.story_key, (hit.get(s.story_key) || 0) + 1); }
  const covers = [...hit].map(([k, n]) => [k, Math.max(n / msgKeys.length, n / storySize.get(k).n)]).filter(x => x[1] >= 0.3)
    .sort((a, b) => b[1] - a[1]);
  if (!covers.length) return null;
  return covers.length > 1 && covers[1][1] === covers[0][1] ? {ambiguous: true} : {key: covers[0][0]};
}
// Delivery identity of an eligible cluster: durable article anchors first, overlap second, else a new key.
// Conflicting evidence returns {conflict} and nothing is sent or edited for that cluster.
function associate(d, {anchors, candidates}) {
  // owners of ANY candidate origin/URL count, even when the cluster's evidence is too ambiguous to bind new anchors
  const owners = new Set(candidates.map(a => L.anchorOwner(db, a)).filter(Boolean));
  const overlap = matchStory(d.msg_keys);
  if (overlap && overlap.ambiguous) return {conflict: 'overlap-ambiguous'};
  if (owners.size > 1) return {conflict: 'anchor-owners'};
  // Only admitted anchors (a unique forwarded origin, the primary article URL) are ever bound. Ambiguous evidence
  // binds nothing: such a story is delivered like an anchorless one (owner 2026-10-19: keep alerting; a later
  // zero-overlap cohort may get a second message) rather than withheld or merged by an incidental link.
  const bindable = anchors.filter(a => !L.anchorOwner(db, a));
  if (owners.size === 1) {
    const owner = [...owners][0];
    if (overlap && overlap.key !== owner) return {conflict: 'anchor-overlap-mismatch'};
    return {key: owner, bind: bindable};
  }
  if (overlap) return {key: overlap.key, bind: bindable};
  if (anchors.length) return {key: L.articleKey(anchors.find(a => a.kind === 'forward') || anchors[0]), bind: bindable};
  // anchorless (owner 2026-10-19): alerts, later overlap edits it; a zero-overlap repeat without shared origins may resend
  return {key: 'story:' + d.msg_keys[0], bind: bindable};
}
function recordStory(key, kind, d, msgKeys, flags, anchors = []) {
  db.transaction(() => {
    db.prepare(`insert into stories(key,kind,title,tickers,links,n_chats,first_ts,last_ts,alerted,duksua) values(?,?,?,?,?,?,?,?,?,?)
      on conflict(key) do update set n_chats=max(n_chats,excluded.n_chats), last_ts=excluded.last_ts, links=excluded.links,
        alerted=max(alerted,excluded.alerted), duksua=max(duksua,excluded.duksua)`)
      .run(key, kind, clip(d.snippet, 200), JSON.stringify(d.tickers || []), JSON.stringify(d.links || []), d.n_chats || 1,
        now(), now(), flags.alerted ? 1 : 0, flags.duksua ? 1 : 0);
    const ins = db.prepare('insert or ignore into story_msgs values(?,?)');
    msgKeys.forEach(k => ins.run(k, key));
    L.bindAnchors(db, key, anchors);
  })();
}
// Recorded forward counters of the current 3h group: per non-spread-group chat over distinct messages, null when unknown.
function forwardsByChat(g) {
  const by = new Map();
  for (const m of g) {
    if (String(m.chat_id) === DUKSUA) continue;
    const e = by.get(String(m.chat_id)) || {sum: 0, known: 0, unknown: 0};
    if (Number.isInteger(m.forwards) && m.forwards >= 0) { e.sum += m.forwards; e.known++; } else e.unknown++;
    by.set(String(m.chat_id), e);
  }
  return by;
}
// Deterministic render: no wall-clock, stable order, escaped, one message within Telegram's limit.
function render(d, g, core) {
  const others = d.chats.filter(c => String(c.id) !== DUKSUA);
  const nCore = d.chats.filter(c => core.has(String(c.id))).length;
  const fw = forwardsByChat(g);
  const rows = others.map(c => ({c, core: core.has(String(c.id)), f: fw.get(String(c.id)) || {sum: 0, known: 0, unknown: 1}}))
    .sort((a, b) => (b.core - a.core) || (String(a.c.id) < String(b.c.id) ? -1 : String(a.c.id) > String(b.c.id) ? 1 : 0));
  const total = rows.reduce((s, r) => s + r.f.sum, 0), partial = rows.some(r => r.f.unknown);
  const fmt = r => `• ${r.core ? '코어 · ' : ''}${esc(clip(r.c.title, 40))} · ` +
    (r.f.known ? `${r.f.sum}회${r.f.unknown ? ' 이상' : ''}` : '미확인');
  // The source excerpt leads the notification; counts and collection times belong below it.
  const head = `<b>[TG 트렌딩] ${esc(clip(d.snippet, 100))}</b>`;
  const sources = d.links.map(u => {
    const m = g.find(m => link({id: m.chat_id, username: m.username}, m.msg_id) === u);
    return `• <a href="${esc(u).replace(/"/g, '&quot;')}">${esc(clip(m.title, 40))} 원문</a>`;
  }).join('\n');
  const spread = `${others.length}개 채널${nCore ? ` · 코어 ${nCore}` : ''} · 전달 ${total}회${partial ? ' (일부 미확인)' : ''}` +
    (d.tickers.length ? '\n' + esc(d.tickers.map(x => '$' + x).join(' ')) : '');
  const list = rows.slice(0, 3).map(fmt).join('\n') + (rows.length > 3 ? `\n외 ${rows.length - 3}개 채널` : '');
  // headline and spread stay visible; sources, per-chat counts and times fold into an expandable quote
  return head + `\n${spread}` +
    `\n<blockquote expandable>${sources ? `<b>출처</b>\n${sources}\n\n` : ''}<b>채널별 전달</b>\n${list}` +
    `\n\n<i>최근 3시간 기록 · ${esc(d.first)}~${esc(d.last)}\n최초 ${esc(clip(d.first_chat, 40))}</i></blockquote>`;
}

// distinct non-spread-group chats across every message recorded for a story since `since`
function storyChats(key, since) {
  return db.prepare(`select count(distinct m.chat_id) n from story_msgs sm join messages m on sm.msg_key = m.chat_id || ':' || m.msg_id
    where sm.story_key=? and m.date>=? and m.chat_id<>?`).get(key, since, DUKSUA).n;
}

// One 'media' request per batch at a time; a photo already on disk is not asked for again.
const MEDIA = path.join(TG, 'data', 'media'), mediaPath = id => path.join(MEDIA, DUKSUA, id + '.jpg');
function requestDuksuaMedia(batch) {
  if (ONCE || !db.prepare("select 1 from sqlite_master where type='table' and name='tg_requests'").get()) return;
  if (db.prepare("select 1 from tg_requests where type='media' and status in ('pending','running')").get()) return;
  // a photo that cannot be downloaded (gone, too large) is asked for at most every 30 min, not every pass
  if (now() - Number(st.get('duksua_media_at') || 0) < 1800) return;
  st.set('duksua_media_at', now());
  // photos older than 14 days are removed: an item is captured or skipped within 3 daily runs of its first send
  if (fs.existsSync(path.join(MEDIA, DUKSUA)))
    for (const f of fs.readdirSync(path.join(MEDIA, DUKSUA)))
      if (Date.now() - fs.statSync(path.join(MEDIA, DUKSUA, f)).mtimeMs > 14 * 864e5) fs.unlinkSync(path.join(MEDIA, DUKSUA, f));
  const photo = db.prepare("select 1 from messages where chat_id=? and msg_id=? and media_type='MessageMediaPhoto'");
  const ids = batch.map(r => r.msg_id).filter(id => photo.get(DUKSUA, id) && !fs.existsSync(mediaPath(id)));
  if (ids.length) db.prepare("insert into tg_requests(type,params) values('media',?)").run(JSON.stringify({chat: DUKSUA, ids}));
}

// ---------------------------------------------------------------- live forward counters (owner 2026-10-19)
// The sole collector serves `counts` requests from tg_requests (one getMessages per request). At most one
// outstanding request per channel, none within 10 min of that channel's error, at most COUNTS_CAP outstanding;
// rotation cursors in alertd_state make every continuously eligible channel/ID get refreshed in turn.
const COUNTS_CAP = 20, COUNTS_IDS = 100;
function enqueueCounts(perChat) {
  if (ONCE || !perChat.size || !db.prepare("select 1 from sqlite_master where type='table' and name='tg_requests'").get()) return;
  const t = now();
  let open = db.prepare("select count(*) n from tg_requests where type='counts' and status in ('pending','running')").get().n;
  const busy = db.prepare("select 1 from tg_requests where type='counts' and json_extract(params,'$.chat')=? and (status in ('pending','running') or (status='error' and done>?))");
  const ins = db.prepare("insert into tg_requests(type,params) values('counts',?)");
  const chatIds = [...perChat.keys()].sort(), cur = st.get('counts_chat_cursor') || '';
  const start = chatIds.findIndex(c => c > cur), order = start < 0 ? chatIds : chatIds.slice(start).concat(chatIds.slice(0, start));
  for (const chat of order) {
    if (open >= COUNTS_CAP) break;
    if (busy.get(chat, t - 600)) continue;
    const ids = [...perChat.get(chat)].sort((a, b) => a - b), ck = 'counts_id_cursor:' + chat, last = +(st.get(ck) || 0);
    let batch = ids.filter(i => i > last).slice(0, COUNTS_IDS);
    if (batch.length < Math.min(COUNTS_IDS, ids.length)) batch = batch.concat(ids.filter(i => i <= last).slice(0, COUNTS_IDS - batch.length));
    ins.run(JSON.stringify({chat, ids: batch}));
    st.set(ck, ids.length > COUNTS_IDS ? batch[batch.length - 1] : 0); st.set('counts_chat_cursor', chat); open++;
  }
}

// Owner 2026-11-20: a story the owner already read in any source chat is not sent. tg_dialogs.read_in is the owner
// account's readInboxMaxId per chat (collector getDialogs, every 3 minutes); read means read_in >= the post's msg_id.
// The collector fills tg_dialogs; created here with the collector's DDL so alertd also starts before the first collector run.
db.exec('create table if not exists tg_dialogs(peer text primary key,title text,is_user integer,muted integer,read_in integer,unread integer,draft_date integer,top_id integer,last_out integer,seen_id integer,updated integer)');
const readIn = db.prepare('select read_in from tg_dialogs where peer=?');
function ownerRead(g) {
  return g.some(m => String(m.chat_id) !== DUKSUA && (readIn.get(String(m.chat_id))?.read_in || 0) >= m.msg_id);
}

// ---------------------------------------------------------------- 1) trending = cross-chat spread
function spreadPass() {
  const t = now(), rows = db.prepare('select * from messages where date>=?').all(t - 3 * 3600).filter(r => !isSpam(r) && !isMuted(r));
  const core = coreSet(), counted = new Map(), security = [];
  const countMe = g => { for (const m of g) if (m.chat_type === 'channel' && String(m.chat_id) !== DUKSUA) {
    if (!counted.has(String(m.chat_id))) counted.set(String(m.chat_id), new Set()); counted.get(String(m.chat_id)).add(m.msg_id); } };
  for (const g of cluster(rows)) {
    const d = describe(g);
    const nCore = d.chats.filter(c => core.has(String(c.id))).length;
    const others = d.chats.filter(c => String(c.id) !== DUKSUA);
    if (others.length < SPREAD_CHATS) continue;
    const inDuksua = d.chats.some(c => String(c.id) === DUKSUA) || duksuaCovers(d.msg_keys, d.links);
    const ev = L.anchorsOf(g, normUrl), a = associate(d, ev);
    if (a.conflict) { log('identity-conflict', a.conflict, d.msg_keys[0], ev.candidates.map(x => x.kind + ':' + x.value).join(' ')); continue; }
    const key = a.key, s = db.prepare('select * from stories where key=?').get(key);
    if (L.isSecurityText(g.map(m => m.text).join('\n'))) security.push({key, d, g});
    if (s && (s.alerted || s.duksua || s.absorbed || inDuksua)) {
      recordStory(key, s.kind, d, d.msg_keys, {duksua: inDuksua}, a.bind);
      if (s.duksua || s.absorbed || inDuksua || !s.alerted) continue;      // sticky spread-group suppression; absorbed into research
      const block = L.blockOf({...s}, L.getDeliv(db, key));
      if (block) { log('update blocked', key, block); continue; }          // never a replacement message
      enqueue(key, render(d, g, core), s.auto_silent === 1);             // edits the original message if the text changed
      countMe(g);
      continue;
    }
    if (inDuksua) { recordStory(key, 'spread', d, d.msg_keys, {duksua: 1}, a.bind); continue; }
    recordStory(key, 'spread', d, d.msg_keys, {}, a.bind);              // tracked from the first pass, sent only when fast/strong
    const fastChats = new Set(g.filter(m => m.date >= t - FAST_WINDOW && String(m.chat_id) !== DUKSUA).map(m => String(m.chat_id))).size;
    const fast = nCore >= FAST_CORE || fastChats >= FAST_CHATS;
    const strong = fast || storyChats(key, t - STRONG_WINDOW) >= STRONG_CHATS;
    if (!strong) continue;
    const seen = L.researchedLinks(db, t);
    if (d.links.some(u => seen.has(L.canonicalResearchUrl(u)))) {
      db.prepare('update stories set absorbed=1 where key=?').run(key); log('same event already researched', key); continue;
    }
    const twin = L.sameEventStory(db, key, d.snippet, t);
    if (twin) { db.prepare('update stories set absorbed=1 where key=?').run(key); log('same event as', twin, key); continue; }
    if (quiet() && !fast) continue;    // 00-07 KST: slow spreads wait for 07:00 if still in the window
    if (ownerRead(g)) { log('owner already read', key); continue; }
    if (d.contentless) { log('held: no text says what it is', key, others.length); continue; }   // owner 2026-12-03
    db.prepare('update stories set alerted=1, auto_silent=? where key=?').run(fast ? 0 : 1, key);
    enqueue(key, render(d, g, core), !fast);
    countMe(g);
    log('spread alert', key, fast ? 'fast' : 'strong', others.length);
  }
  enqueueCounts(counted);
  securitySpread(security);
}

// A security story spreading across 5+ chats is written to the security inbox, which checks our machines and alerts. Once per story; the same
// CVE in a second story (another wording or link) is the same check for 7 days.
const SECURITY_INBOX = '/home/ubuntu/.gajaeway/workspace/data/security-inbox';
function writeSecurityBatch(tag, items) {
  const body = JSON.stringify({kind: 'security_batch', items}, null, 1);
  if (ONCE) { console.log('--- would write security batch\n' + body.slice(0, 600)); return false; }
  fs.mkdirSync(SECURITY_INBOX, {recursive: true});
  const name = path.join(SECURITY_INBOX, `${new Date().toISOString().replace(/[-:]/g, '').slice(0, 15)}-${tag}.json`);
  fs.writeFileSync(name + '.tmp', body); fs.renameSync(name + '.tmp', name);
  return true;
}
function securitySpread(found) {
  const t = now(), seen = JSON.parse(st.get('exposure_cves') || '{}');
  const checked = key => (db.prepare('select exposure_checked from stories where key=?').get(key) || {}).exposure_checked;
  const due = [], mark = [];
  for (const f of found) {
    if (checked(f.key)) continue;
    const cves = L.cvesOf(f.g.map(m => m.text).join('\n'));
    if (cves.length && cves.every(c => seen[c] > t - 7 * 86400)) { mark.push(f); continue; }
    due.push(f);
  }
  const up = db.prepare('update stories set exposure_checked=1 where key=?');
  if (!ONCE && mark.length) db.transaction(() => mark.forEach(({key}) => up.run(key)))();
  if (!due.length) return;
  const items = due.map(({key, d, g}) => {
    const lead = g.find(m => (m.text || '').length >= 40) || g[0];
    return {source: 'telegram', key, url: d.links[0], links: [...new Set(g.flatMap(m => JSON.parse(m.links || '[]')))].slice(0, 5),
      text: clip(lead.text, 1500), cves: L.cvesOf(g.map(m => m.text).join('\n')), n_chats: d.n_chats};
  });
  if (!writeSecurityBatch('tg', items)) return;
  db.transaction(() => due.forEach(({key}) => up.run(key)))();
  for (const it of items) for (const c of it.cves) seen[c] = t;
  for (const c of Object.keys(seen)) if (seen[c] <= t - 7 * 86400) delete seen[c];
  st.set('exposure_cves', JSON.stringify(seen));
  log('security batch written', items.length);
}

// ---------------------------------------------------------------- 2) spread-group research trigger (event, debounced)
function duksuaPass() {
  if (st.get('duksua_rowid') == null) {   // first run: continue from when the scheduled research was paused
    const start = Date.parse(st.get('duksua_start') || '2026-10-16T15:00:00+09:00') / 1000;
    st.set('duksua_rowid', (db.prepare('select max(rowid) r from messages where chat_id=? and date<?').get(DUKSUA, start).r) || 0);
  }
  const last = +st.get('duksua_rowid');
  const fresh = db.prepare('select rowid _r, * from messages where chat_id=? and rowid>? order by rowid').all(DUKSUA, last);
  if (fresh.length) st.set('duksua_rowid', fresh[fresh.length - 1]._r);
  const ins = db.prepare(`insert or ignore into duksua_ledger(msg_key,msg_id,date,text,links,status,reason,updated) values(?,?,?,?,?,?,?,?)`);
  for (const m of fresh) {
    const text = (m.text || '').trim(), links = JSON.parse(m.links || '[]');
    const force = /#(리서치|r)(?![\p{L}\p{N}_])/iu.test(text);   // \b treats Hangul as non-word, so it never matched #리서치
    let status = 'pending', reason = null;
    const sender = String(m.sender_id || '');
    const botSender = L.isOwnBot(sender);
    const humanSender = /^[1-9][0-9]*$/.test(sender) && !L.isOwnBot(sender);
    const botConversation = humanSender && (L.BOT_MENTION.test(text)
      || (m.reply_to != null && L.isBotReplyTarget(db, DUKSUA, m.reply_to)));
    if (botSender) { status = 'skipped'; reason = 'alert bot message'; }
    else if (botConversation) { status = 'skipped'; reason = 'bot conversation, answered in chat'; }
    else if (!force) {
      if (isSpam(m)) { status = 'skipped'; reason = 'spam/referral'; }
      else if (text.length < 15 && !links.length && !m.fwd_from && !m.media_type) { status = 'skipped'; reason = 'short chat'; }
      // research intensity "none" (owner 2026-10-28): plain chat with no link, forward or media is never research;
      // 7-day replay: none of these were ever captured, and they were most of Grok's own skips
      else if (text.length < 40 && !links.length && !m.fwd_from && !m.media_type) { status = 'skipped'; reason = 'chat, no source'; }
    }
    ins.run(`${m.chat_id}:${m.msg_id}`, m.msg_id, m.date, text.slice(0, 2000), m.links || '[]', status, force ? 'forced #리서치' : reason, now());
  }
  const t = now();
  const pending = db.prepare("select * from duksua_ledger where status='pending' order by date").all();
  // capture-pending: captured but not yet backed by a pushed vault commit, so it is not acknowledged and returns
  // Grok quota (2026-10-30): an unacknowledged item was re-sent every 2 h forever, so 101 dead items cost ~260 Grok
  // runs a day. A sent item gets DUKSUA_RETRY_FOR from its first send (sent_ts keeps the first send; keyed on the message date, a
  // backlogged or re-queued item was dropped right after its first send, 2026-11-13) to be acknowledged (two re-sends, owner rule 2026-10-30); after that it is skipped, never re-sent.
  db.prepare(`update duksua_ledger set status='skipped', reason='no capture ack after 3 daily runs', updated=?
    where status='sent' and capture is null and sent_ts<?`).run(t, t - DUKSUA_RETRY_FOR);
  const stale = db.prepare("select * from duksua_ledger where ((status='sent' and capture is null) or status='capture-pending') and sent_ts<? order by date").all(t - DUKSUA_CAPTURE_RETRY);
  const day = new Date((t + 9 * 3600) * 1000).toISOString().slice(0, 10), hour = new Date((t + 9 * 3600) * 1000).getUTCHours();
  // 20 items fit one processing turn; larger batches exceeded the runtime limit.
  const batch = pending.concat(stale).slice(0, DUKSUA_BATCH_MAX);
  // Photos were most held items (13 of 20 a night: the agent saw only the caption). Before the batch, the collector
  // downloads the batch's photos into data/media/<chat>/<msg_id>.jpg; each item then carries that path (owner 2026-11-14).
  if (st.get('duksua_day') !== day) requestDuksuaMedia(batch);
  // the batch runs on the first pass at or after DUKSUA_HOUR each KST day
  if (hour < Number(st.get('duksua_hour') ?? DUKSUA_HOUR) || st.get('duksua_day') === day) return;
  if (!batch.length) { st.set('duksua_day', day); return; }
  const items = batch.map(r => {
    const m = db.prepare('select * from messages where chat_id=? and msg_id=?').get(DUKSUA, r.msg_id) || {};
    const fw = m.fwd_from ? JSON.parse(m.fwd_from) : null;
    return {msg_key: r.msg_key, chat_id: DUKSUA, chat: 'duksua', link: link({id: DUKSUA}, r.msg_id), date_kst: new Date((r.date + 9 * 3600) * 1000).toISOString().slice(0, 16),
      text: r.text, links: JSON.parse(r.links || '[]'), forwarded_from: fw && (fw.name || fw.peer), media: m.media_type || null,
      image: fs.existsSync(mediaPath(r.msg_id)) ? mediaPath(r.msg_id) : null,
      forced: r.reason === 'forced #리서치', retry: r.status === 'sent', depth: 'deep'};
  });
  postKnowledgeHook('duksua', {kind: 'duksua_batch', count: items.length, items}, () => {
    // a re-dispatched capture-pending item stays capture-pending until a durable commit acknowledges it
    const up = db.prepare("update duksua_ledger set status=case when status='capture-pending' then status else 'sent' end, sent_ts=coalesce(sent_ts, ?), updated=? where msg_key=?");
    db.transaction(() => batch.forEach(r => up.run(t, t, r.msg_key)))();
    st.set('duksua_day', day);
    log('duksua batch sent', items.length);
  });
}

// One ephemeral action per accepted batch, never a preparation post or a retry notification.
const typingRequests = new Map();
function trackTyping(batch) {
  if (ONCE || SINGLE) return;
  for (const r of batch) {
    if (r.status !== 'pending' || L.requestChatId(r) !== DUKSUA) continue;
    typingRequests.set(r.key, {revision: r.revision, until: now() + 300});
  }
}
function refreshTyping() {
  if (!typingRequests.size) return;
  try {
    for (const [key, request] of typingRequests) {
      const table = key.startsWith('research:') ? 'link_research' : 'owner_replies';
      if (now() >= request.until || !db.prepare(`select 1 from ${table} where key=? and revision=? and status='sent' and coalesce(reply_revision,0)<>revision`).get(key, request.revision)) typingRequests.delete(key);
    }
    if (typingRequests.size) sender('typing');
  } catch (error) { log('typing status failed', error.message); }
}
let typingSent = false;
function indicateTyping(batch) {
  if (ONCE || typingSent || !batch.some(r => r.status === 'pending' && L.requestChatId(r) === DUKSUA)) return;
  typingSent = true;
  sender('typing');
}

// Owner-submitted URLs are explicit research requests, independent of spread and group debounce/filter rules.
function forwardedResearch(r, chatId) {
  const row = db.prepare('select fwd_from from messages where chat_id=? and msg_id=?').get(chatId, r.msg_id);
  if (!row || !row.fwd_from) return null;
  let fwd;
  try { fwd = JSON.parse(row.fwd_from); } catch { return null; }
  if (!fwd || fwd.peer === null || fwd.peer === undefined || fwd.post === null || fwd.post === undefined) return null;
  const identity = `fwd:${fwd.peer}/${fwd.post}`;
  return r.key === 'research:' + L.sha256(`${chatId}\n${identity}`) ? {peer: fwd.peer, post: fwd.post} : null;
}

function linkResearchPass() {
  const t = now();
  const batch = db.prepare(`select * from link_research where (status='pending'
    or (status in ('sent','capture-pending') and coalesce(sent_ts,0)<=?))
    order by date,key limit 25`).all(t - DUKSUA_RETRY);
  if (!batch.length) return;
  const items = batch.map(r => {
    const chatId = L.requestChatId(r);
    if (!chatId) throw new Error(`link research request has an invalid chat: ${r.key}`);
    const links = JSON.parse(r.links);
    const forwarded = forwardedResearch(r, chatId);
    return {research_key: r.key, revision: r.revision, msg_key: r.msg_key, msg_id: r.msg_id,
      chat_id: chatId, chat: 'duksua',
      link: link({id: chatId}, r.msg_id), url: r.url, links, ...(forwarded ? {forwarded} : {}), text: r.text, reply_to: r.reply_to,
      date_kst: new Date((r.date + 9 * 3600) * 1000).toISOString().slice(0, 16), origin: r.origin || 'mention',
      depth: 'deep', forced: true, retry: r.status !== 'pending', status: r.status, capture: r.capture,
      capture_commit: r.capture_commit, capture_sha256: r.capture_sha256};
  });
  sendResearch('research', batch, items, t);
}

function sendResearch(hook, batch, items, t) {
  postKnowledgeHook(hook, {kind: 'link_research_batch', count: items.length, items}, () => {
    const up = db.prepare(`update link_research set status=case when status='capture-pending' then status else 'sent' end,
      sent_ts=?, updated=? where key=? and revision=? and status in ('pending','sent','capture-pending')`);
    db.transaction(() => batch.forEach(r => up.run(t, t, r.key, r.revision)))();
    log('link research batch sent', hook, items.length);
    trackTyping(batch);
  }, () => indicateTyping(batch));
}

// Group questions and bot replies share one chat-scoped owner reply pipeline.
function ownerReplyChain(chatId, questionId) {
  const chain = [], seen = new Set();
  let id = questionId;
  while (Number.isSafeInteger(id) && id > 0 && chain.length < 12 && !seen.has(id)) {
    seen.add(id);
    const m = db.prepare('select msg_id,sender_id,date,text,reply_to from messages where chat_id=? and msg_id=?')
      .get(chatId, id);
    if (!m) break;
    chain.push({msg_id: m.msg_id, role: L.isOwnBot(m.sender_id) ? 'bot' : 'owner',
      date_kst: new Date((m.date + 9 * 3600) * 1000).toISOString().slice(0, 16), text: clip(m.text, 2999)});
    id = m.reply_to;
  }
  return chain.reverse();
}

function ownerReplyPass() {
  const t = now();
  L.resolveOwnerReplies(db, t);
  const batch = db.prepare(`select * from owner_replies where status='pending'
    or (status in ('sent','capture-pending') and coalesce(sent_ts,0)<=?) order by date,key limit 25`).all(t - DUKSUA_RETRY);
  if (!batch.length) return;
  const items = batch.map(r => {
    const chatId = L.requestChatId(r);
    if (!chatId) throw new Error(`owner reply request has an invalid chat: ${r.key}`);
    let root = null;
    if (r.root_kind === 'research' && r.root_key) {
      root = db.prepare('select url,capture,status from link_research where key=?').get(r.root_key) || null;
    } else if ((r.root_kind === 'story' || r.root_kind === 'x-topic') && r.root_key) {
      root = db.prepare('select title,kind from stories where key=?').get(r.root_key) || null;
    } else if (r.root_kind === 'question') {
      const target = Number.isSafeInteger(r.target_id) && r.target_id > 0
        ? db.prepare('select text,sender_id from messages where chat_id=? and msg_id=?').get(chatId, r.target_id)
        : null;
      root = target ? {target_text: target.text, target_sender: target.sender_id} : null;
    }
    return {depth: 'deep', reply_key: r.key, revision: r.revision, msg_key: r.msg_key, msg_id: r.msg_id,
      chat_id: chatId, chat: 'duksua',
      link: link({id: chatId}, r.msg_id), text: r.text, links: JSON.parse(r.links || '[]'),
      target_id: r.target_id, root_kind: r.root_kind, root_key: r.root_key, root,
      chain: ownerReplyChain(chatId, r.msg_id), retry: r.status !== 'pending', status: r.status, capture: r.capture};
  });
  // Every reply and question, including the owner's own, goes to the knowledge service.
  sendOwnerReplies('research', batch, items, t);
}

function sendOwnerReplies(hook, batch, items, t) {
  postKnowledgeHook(hook, {kind: 'owner_reply_batch', count: items.length, items}, () => {
    const up = db.prepare(`update owner_replies set status=case when status='capture-pending' then status else 'sent' end,
      sent_ts=?, updated=? where key=? and revision=? and status in ('pending','sent','capture-pending')`);
    db.transaction(() => batch.forEach(r => up.run(t, t, r.key, r.revision)))();
    log('owner reply batch sent', hook, items.length);
    trackTyping(batch);
  }, () => indicateTyping(batch));
}

// ---------------------------------------------------------------- loop
function pass(withSpread) {
  typingSent = false;
  for (const [name, fn] of [...(withSpread ? [['spread', spreadPass]] : []), ['duksua', duksuaPass], ['link research', linkResearchPass], ['owner replies', ownerReplyPass]]) {
    try { fn(); } catch (e) { log(name, 'error', e.stack || e); }
  }
  flush();
}
if (ONCE) { db.exec('BEGIN'); pass(true); db.exec('ROLLBACK'); process.exit(0); }   // dry run: no DB writes survive
{ const a = L.releaseAdmission(); if (!a.ok) { log('alertd not admitted:', a.reason); process.exit(75); } EPOCH = a.epoch; }
if (SINGLE) { pass(true); process.exit(0); }
log('alertd start', process.pid);
setInterval(refreshTyping, 4000);
let tick = 0;
(function loop() {
  pass(tick % 6 === 0);            // trending clustering every 2 min, spread-group capture every 20 s
  // loop heartbeat: health.sh flags alert.log stale after 30 min of no mtime change; quiet hours log nothing
  if (tick % 15 === 0) { const t = new Date(); fs.utimesSync('/workspace/tg/data/alert.log', t, t); }
  tick++;
  setTimeout(loop, 20e3);
})();
