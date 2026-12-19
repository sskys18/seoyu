// The only Telegram sender. Must run under a trending release lease (alert/dispatch.sh) unless --dry. Trending, security,
// and digest alerts go to the owner's DM; research and reply keys first-send in their request chat.
//   node alert/send.js msg [--story KEY] [--dry]   Telegram-HTML on stdin (<b> <i> <a href> <code> <blockquote expandable> only; escape & < >
//        elsewhere), ONE message, never split. Without --story: a single unkeyed message, [Security]/[보안] only;
//        any other headline (errors, reminders, reports) goes to the gateway ops inbox, never to the spread group;
//        [TG 트렌딩]/[X 트렌딩] content is refused without a key. With --story (x-topic:<seed post id> for X topics):
//        without a placeholder, the first delivery sends and later ones edit it; the first answer after a placeholder
//        sends a notified replacement and deletes the placeholder, then later revisions edit the answer.
//        Research and reply keys require --revision N. Research replies target the submission; owner replies target the question.
//   node alert/send.js edit --story KEY            like msg --story, but requires an existing delivery or placeholder
//   node alert/send.js rich [--dry]                Telegram rich Markdown on stdin (headings, lists, tables, quotes,
//        <details>), up to 32,768 characters, ONE unkeyed article-style message (sendRichMessage); never split.
//        Trending alerts are refused. A send without a definite Telegram response exits 4: never resend it.
//   node alert/send.js flush                       deliver pending keyed renders written by alertd
//   node alert/send.js press                       apply one press as JSON on stdin (Telegram adapter callbackCommand); prints the toast
//   node alert/send.js test                        one unkeyed connectivity message
// Exit codes: 0 delivered/already current; 1 Telegram rejected the text (fix it, resend with the same key);
// 3 not delivered yet (busy/rate limited, retry later with the same key); 4 blocked for good (edit-dead, uncertain
// send, legacy alert without ID: never resend under a new key); 75 release held (temporary, retry later).
const fs = require('fs'), path = require('path');
require('net').setDefaultAutoSelectFamilyAttemptTimeout(2000);
const L = require('/workspace/tg/alert/ledger');
const DIR = __dirname, OUT = path.join(DIR, 'outbox');
const TO = {chat_id: L.TRENDING.chat};   // owner DM for unkeyed alerts and rich digests
// The spread group carries only the bot's replies to members (keyed research:/reply: deliveries). An unkeyed message whose headline
// is not one of these is an operational note (errors, blocked runs, reminders, sync reports): it goes to the
// gateway ops inbox for triage.
const ALERT_MSG = /^\[(보안|Security)\]/, ALERT_RICH = /^\[(다이제스트|AI 다이제스트|포필러스|Digest|AI digest)\]/;
const OPS_INBOX = '/workspace/tg/data/ops-inbox';
function toOps(kind, title, text) {
  fs.mkdirSync(OPS_INBOX, {recursive: true});
  const at = new Date().toISOString(), name = `${at.replace(/[:.]/g, '-')}-${require('crypto').randomBytes(4).toString('hex')}.json`;
  const tmp = path.join(OPS_INBOX, '.' + name);
  fs.writeFileSync(tmp, JSON.stringify({at, kind, title, text}));
  fs.renameSync(tmp, path.join(OPS_INBOX, name));
  alertLog(`ops routed ${kind}: ${clip(title, 80)}`);
  if (!structured) console.log(`routed to the gateway ops inbox (${name}); spread group carries research only`);
}
const mode = process.argv[2], dry = process.argv.includes('--dry');
const structured = mode === 'rich' && process.argv.includes('--result-json');
const arg = name => { const i = process.argv.indexOf(name); return i < 0 ? null : process.argv[i + 1]; };
const si = process.argv.indexOf('--story'), KEY = si >= 0 ? process.argv[si + 1] : null;
const ri = process.argv.indexOf('--revision'), REVISION = ri >= 0 && /^[1-9][0-9]*$/.test(process.argv[ri + 1] || '') ? Number(process.argv[ri + 1]) : null;
const clip = (s, n) => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n) + '…' : s; };
const log = (...a) => (structured ? console.error : console.log)(new Date().toISOString(), mode, ...a);
const alertLog = line => fs.appendFileSync('/workspace/tg/data/alert.log', `${new Date().toISOString()} ${line}\n`);
const fail = (code, msg) => { const e = new Error(msg); e.exit = code; return e; };
const sleep = ms => new Promise(s => setTimeout(s, ms));
// The configured ops bot sends every message, including to the spread group. The Telegram adapter owns
// its updates and hands button presses to `send.js press`. Messages a retired bot sent cannot be edited
// by this bot: such an edit fails as dead (never resent), the same as any edit-dead story.
const TOKEN_FILE = process.env.SEND_TOKEN_FILE || '/home/ubuntu/.gajaeway/secrets/telegram-token';
const token = () => fs.readFileSync(TOKEN_FILE, 'utf8').trim();
function admit() {
  const a = L.releaseAdmission();
  if (!a.ok) throw fail(75, `send: not admitted: ${a.reason}; nothing was sent, retry later with the same command`);
  return a.epoch;
}
async function api(method, body) {
  try {
    const r = await fetch(`https://api.telegram.org/bot${token()}/${method}`, {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body)});
    const j = await r.json().catch(() => null);
    return {status: r.status, j};
  } catch (e) {
    const cause = e && e.cause;
    const code = String((cause && cause.code) || (e && e.code) || '');
    const connectErrors = cause && Array.isArray(cause.errors) ? cause.errors : null;
    const not_connected = !!(e && e.syscall === 'connect') || !!(cause && cause.syscall === 'connect')
      || !!(connectErrors && connectErrors.length && connectErrors.every(error => error && error.syscall === 'connect'));
    return {status: 0, j: null, code, not_connected, network: `${String(e && e.message || e)}${code ? ' ' + code : ''}`};
  }
}
// fetch failures that happen before a connection to Telegram exists: the request provably was not sent
const NOT_CONNECTED = new Set(['ENOTFOUND', 'EAI_AGAIN', 'ECONNREFUSED', 'ENETUNREACH', 'EHOSTUNREACH', 'UND_ERR_CONNECT_TIMEOUT']);
// unkeyed msg/rich: a send that never connected is retried in place, since nothing reached Telegram
const OFFLINE_RETRIES = 3, OFFLINE_WAIT_MS = 10000;
// One Bot API attempt classified per the delivery contract. The claim names the target chat.
async function attempt(claim, text, silent, buttons) {
  if (claim.chat === L.RETIRED_ALERT_CHAT) return {kind: 'rejected', reason: 'retired destination blocked'};
  const op = claim.op;
  const body = op === 'send' || op === 'replace'
    ? {chat_id: claim.chat, ...(claim.reply_to ? {reply_parameters: {message_id: claim.reply_to}} : {}), text, parse_mode: 'HTML', link_preview_options: {is_disabled: true}, disable_notification: op === 'replace' ? false : !!silent, ...(buttons ? {reply_markup: {inline_keyboard: buttons}} : {})}
    : {chat_id: claim.chat, message_id: claim.message_id, text, parse_mode: 'HTML', link_preview_options: {is_disabled: true}};
  const {status, j, code, not_connected, network} = await api(op === 'send' || op === 'replace' ? 'sendMessage' : 'editMessageText', body);
  if (!j && (not_connected || NOT_CONNECTED.has(code))) return {kind: 'retry', reason: `not sent: ${network}`};
  if (j && j.ok) return op === 'send' ? {kind: 'sent', message_id: j.result && j.result.message_id}
    : op === 'replace' ? {kind: 'replaced', message_id: j.result && j.result.message_id} : {kind: 'edited'};
  const desc = String(j && j.description || '');
  if ((op === 'send' || op === 'replace') && claim.reply_to && status === 400 && /message to be replied not found|replied message not found/i.test(desc))
    return {kind: 'reply-target-gone', reason: `${status} ${desc}`};
  if (j && j.parameters && j.parameters.retry_after) return {kind: 'rate', retry_after: +j.parameters.retry_after, reason: `${status} ${desc}`};
  if (!j || status >= 500) {
    const why = network ? `${status} ${network}` : String(status);
    return op === 'send' || op === 'replace' ? {kind: 'uncertain', reason: `no definite response (${why})`} : {kind: 'retry', reason: `transient ${why}`};
  }
  if (op === 'edit' && /message is not modified/i.test(desc)) return {kind: 'not_modified'};
  if (op === 'edit' && /message to edit not found|message_id_invalid|message can't be edited|message can not be edited|not found/i.test(desc)) return {kind: 'dead', reason: `${status} ${desc}`};
  return {kind: 'rejected', reason: `${status} ${desc}`};
}

// Deliver one claimed generation: at most one rate-limit wait; retries repeat the same send or edit operation.
async function deliver(db, key, c) {
  const {claim, envelope} = c;
  let replyTargetGone = false;
  for (let n = 0; ; n++) {
    if (key.startsWith('research:') || key.startsWith('reply:')) {
      const table = key.startsWith('research:') ? 'link_research' : 'owner_replies';
      const request = db.prepare(`select revision from ${table} where key=?`).get(key);
      if (!request || request.revision !== envelope.research_revision)
        return L.complete(db, OUT, key, claim, {kind: 'rejected', reason: `stale ${key.startsWith('reply:') ? 'owner reply' : 'research'} revision`});
    }
    const a = L.releaseAdmission();
    if (!a.ok || a.epoch !== claim.epoch) return L.complete(db, OUT, key, claim, {kind: 'retry', reason: 'release held'}) && {status: 'held'};
    let r = await attempt(replyTargetGone ? {...claim, reply_to: null} : claim, envelope.text, envelope.silent, envelope.buttons);
    if (r.kind === 'reply-target-gone') {
      replyTargetGone = true;
      log('reply target gone', key, `g${claim.gen}`);
      alertLog(`reply target gone ${key} g${claim.gen} ${claim.reply_to}`);
      r = await attempt({...claim, reply_to: null}, envelope.text, envelope.silent, envelope.buttons);
    }
    if (r.kind === 'rate' && n === 0) {
      await sleep((r.retry_after + 1) * 1000);
      const s = db.prepare('select duksua, edit_dead from stories where key=?').get(key);
      if (s.duksua || s.edit_dead || !L.stillEligible(db, key) || (envelope.expires_at && Math.floor(Date.now() / 1000) > envelope.expires_at)) {
        L.complete(db, OUT, key, claim, {kind: 'rejected', reason: 'no longer eligible after rate-limit wait'}); return {status: 'cancelled'};
      }
      continue;
    }
    if (r.kind === 'rate') r = {kind: 'retry', reason: r.reason, not_before: Math.floor(Date.now() / 1000) + r.retry_after};
    if ((r.kind === 'sent' || r.kind === 'replaced') && !(Number.isInteger(r.message_id) && r.message_id > 0))
      r = {kind: 'uncertain', reason: 'send accepted without a valid message_id'};
    const done = L.complete(db, OUT, key, claim, r);
    alertLog(`deliver ${key} g${claim.gen} ${claim.op} -> ${r.kind}${r.message_id ? ' id ' + r.message_id : ''} ${envelope.render_sha.slice(0, 12)}${replyTargetGone ? ' reply target gone' : ''}${r.reason ? ' ' + clip(r.reason, 120) : ''}${done.status === 'stale' ? ' (stale completion ignored)' : ''}`);
    if (r.kind === 'replaced' && done.status === 'replaced') {
      const deleted = await api('deleteMessage', {chat_id: claim.chat, message_id: claim.old_message_id});
      if (!(deleted.j && deleted.j.ok) && !/message to delete not found/i.test(String(deleted.j && deleted.j.description || ''))) {
        const description = String(deleted.j && deleted.j.description || deleted.network || deleted.status);
        log('placeholder delete failed', key, claim.old_message_id, description);
        try { alertLog(`placeholder delete failed ${key} ${claim.old_message_id} ${description}`); } catch {}
      }
    }
    return {status: r.kind, reason: r.reason};
  }
}

async function dropMessage(key, {chat, message_id}) {
  if (String(chat) === L.RETIRED_ALERT_CHAT) {
    alertLog(`drop alert ${key} ${message_id} skipped: retired destination`);
    return;
  }
  const r = await api('deleteMessage', {chat_id: chat, message_id});
  const ok = r.j && r.j.ok;
  alertLog(`drop alert ${key} ${message_id} ${ok ? 'deleted' : String(r.j && r.j.description || r.network || r.status)}`);
}

const TRIAGE = '/home/ubuntu/.gajaeway/workspace/ops/inbox-triage.py';
// Owner presses on [Research] questions (Light / Deep / Pass) and on inbox cards (Investigate / Ignore / Read).
// Returns the toast text. `press` receives one press on stdin from the Telegram adapter (callbackCommand).
async function applyPress(p) {
  if (String(p.chatId) === L.RETIRED_ALERT_CHAT) return '';
  const owner = String(p.fromId) === L.OWNER, data = String(p.data || '');
  const t = /^t:([1-9][0-9]{0,11}):(inv|ign|read)$/.exec(data);
  if (t && owner) {
    // inbox card (owner 2026-12-03): ops/inbox-triage.py press applies it and prints the short answer
    const r = require('child_process').spawnSync('/usr/bin/python3', [TRIAGE, 'press', t[1], t[2]], {encoding: 'utf8', timeout: 140e3});
    if (r.status) alertLog(`inbox press ${t[1]} ${t[2]} failed: ${clip(r.stderr, 160)}`);
    return clip(String(r.stdout || '').trim().split('\n').pop() || (r.status ? 'Failed' : 'Done'), 180);
  }
  if (owner && data === 'ping') return 'ops bot buttons work';   // connectivity check (send.js test)
  return '';
}
async function press() {
  const p = JSON.parse(fs.readFileSync(0, 'utf8'));
  console.log(await applyPress(p));
}
async function flush() {
  if (fs.existsSync(OUT)) {
    const anon = fs.readdirSync(OUT).filter(f => f.endsWith('.html'));
    if (anon.length) log(`anonymous outbox files not sent (need an exact disposition): ${anon.length}`);
  }
  const epoch = admit();
  const db = L.openDb(); L.migrate(db);
  let worst = 0;   // 75 held > 4 blocked > 1 rejected > 3 not yet; 0 when every pending story converged or was cancelled
  const rank = code => ({75: 4, 4: 3, 1: 2, 3: 1, 0: 0}[code] ?? 1);
  const note = status => { const code = EXIT[status] ?? 3; if (rank(code) > rank(worst)) worst = code; };
  // a research request closed without an answer (skipped) must not leave its [Research] question or Working… note behind
  for (const old of L.leftoverPlaceholders(db)) await dropMessage('skipped research', old);
  for (const key of L.pendingKeys(db)) {
    const c = L.claimNext(db, OUT, key, {epoch});
    if (c.status !== 'claimed') {
      if (c.status !== 'idle') log(key, c.status);
      if (!['idle', 'unchanged', 'expired', 'suppressed', 'no-longer-eligible'].includes(c.status)) note(c.status);
      continue;
    }
    const r = await deliver(db, key, c);
    log(key, `g${c.claim.gen}`, c.claim.op, r.status);
    note(r.status);
    await sleep(1100);
  }
  process.exitCode = worst;
}

const EXIT = {sent: 0, replaced: 0, edited: 0, not_modified: 0, unchanged: 0, rejected: 1, retry: 3, held: 75, busy: 3, deferred: 3, cancelled: 3,
  pending: 3, dead: 4, uncertain: 4, 'edit-dead': 4, 'delivery-uncertain': 4, 'legacy-ID-unavailable': 4, 'retired-destination': 4, blocked: 4, suppressed: 4,
  expired: 3, 'no-longer-eligible': 3};
async function keyed(text, editOnly) {
  if (!L.KEY_RE.test(KEY || '')) throw fail(2, 'send: invalid --story key (story:..., x-topic:<seed post id>, research:<sha256>, or reply:<chat id>:<message id>)');
  if ((KEY.startsWith('research:') || KEY.startsWith('reply:')) && (!Number.isSafeInteger(REVISION) || REVISION <= 0))
    throw fail(2, 'send: research and reply keys require --revision <positive integer>');
  const bad = L.validText(text);
  if (bad) throw fail(1, `${bad}. Do NOT split it into several messages: shorten it and send it again with the same --story key.`);
  if (dry) { console.log(text + `\n--- ${L.visible(text).length} visible characters, story ${KEY}`); return; }
  const epoch = admit();
  const db = L.openDb(); L.migrate(db);
  const s = db.prepare('select tg_message_id from stories where key=?').get(KEY);
  if (editOnly && !(s && s.tg_message_id)) throw fail(4, `send: ${KEY} has no delivered message to edit`);
  const q = L.enqueueRender(db, OUT, {story_key: KEY, text, release_epoch: epoch, research_revision: REVISION});
  let status = q.status, reason = null;
  if (status === 'queued' || status === 'pending') {
    const c = L.claimNext(db, OUT, KEY, {epoch});
    if (c.status === 'claimed' && c.claim.gen === q.generation) ({status, reason} = await deliver(db, KEY, c));
    else if (c.status === 'claimed') { await deliver(db, KEY, c); status = 'pending'; }   // an older render went first
    else status = c.status;
  }
  log(KEY, status, reason || '');
  const code = EXIT[status] ?? 3;
  if (code === 0) { console.log(`${KEY}: ${status}`); return; }
  throw fail(code, `send: ${KEY} ${status}${reason ? ': ' + reason : ''}` + (code === 4 ? ' (blocked: do not resend under another key)' : ' (retry later with the same --story key)'));
}
async function msg() {
  const text = fs.readFileSync(0, 'utf8').trim();
  if (KEY || mode === 'edit') return keyed(text, mode === 'edit');
  const bad = L.validText(text);
  if (bad) throw fail(1, `${bad}. Do NOT split it into several messages: shorten it (trim the lowest-priority sections) and send it again as one message.`);
  const head = L.visible(text).split('\n')[0].trim();
  if (/\[(TG|X) 트렌딩\]/.test(head)) throw fail(2, 'send: trending alerts need --story <key> so later updates edit the same message');
  if (dry) { console.log(text + `\n--- ${L.visible(text).length} visible characters${ALERT_MSG.test(head) ? '' : ', routes to ops'}`); return; }
  if (!ALERT_MSG.test(head)) return toOps('msg', head, text);
  admit();
  for (let n = 0, offline = 0; ; n++) {
    const {status, j, code, not_connected, network} = await api('sendMessage', {...TO, text, parse_mode: 'HTML', link_preview_options: {is_disabled: true}});
    if (j && j.ok) break;
    if (j && j.parameters && j.parameters.retry_after && n === 0) { await sleep((j.parameters.retry_after + 1) * 1000); admit(); continue; }
    if (!j && (not_connected || NOT_CONNECTED.has(code)) && offline++ < OFFLINE_RETRIES) { await sleep(OFFLINE_WAIT_MS); admit(); continue; }   // never reached Telegram
    const why = `${status} ${(j && j.description) || network || ''}`;
    alertLog(`msg failed: ${clip(why, 160)}: ${clip(text.split('\n')[0].replace(/<[^>]+>/g, ''), 80)}`);
    if (!j && !(not_connected || NOT_CONNECTED.has(code)) || status >= 500) throw fail(4, `send: message delivery uncertain (${why}); it may have been delivered, do not resend`);
    throw fail(1, `telegram rejected message: ${why}`);
  }
  log('sent', L.visible(text).length, 'chars');
  alertLog(`msg sent ${L.visible(text).length} chars: ${clip(text.split('\n')[0].replace(/<[^>]+>/g, ''), 80)}`);
}
const RICH_LIMIT = 32768;
async function rich() {
  const md = fs.readFileSync(0, 'utf8').trim();
  const slot = arg('--slot'), expectedHash = arg('--draft-sha256');
  const hash = require('crypto').createHash('sha256').update(md, 'utf8').digest('hex');
  const result = (outcome, route, chat_id = null, message_id = null, thread_id = null, sender_id = null) => console.log(JSON.stringify({outcome, route, chat_id, message_id, thread_id, sender_id, slot, draft_sha256: hash, confirmed_at: new Date().toISOString()}));
  if (structured && (dry || !slot || !/^[0-9a-f]{64}$/.test(expectedHash || '') || expectedHash !== hash))
    throw fail(2, 'send: structured rich requires --slot and matching --draft-sha256, without --dry');
  if (!md) throw fail(1, 'send: empty rich message');
  const n = [...md].length;
  if (n > RICH_LIMIT) throw fail(1, `rich message too long: ${n} characters, Telegram limit ${RICH_LIMIT}. Do NOT split it: shorten it and send it again as one message.`);
  const title = md.split('\n')[0].replace(/^#+\s*/, '').replace(/[*_`=~|]/g, '');
  if (/\[(TG|X) 트렌딩\]/.test(title)) throw fail(2, 'send: trending alerts use msg --story <key>, not rich');
  if (dry) { console.log(md + `\n--- ${n} characters (rich Markdown)${ALERT_RICH.test(title.trim()) ? '' : ', routes to ops'}`); return; }
  if (!ALERT_RICH.test(title.trim())) {
    toOps('rich', title.trim(), md);
    if (structured) result('routed_ops', 'ops');
    return;
  }
  admit();
  for (let k = 0, offline = 0; ; k++) {
    const {status, j, code, not_connected, network} = await api('sendRichMessage', {...TO, rich_message: {markdown: md}});
    if (j && j.ok === true) {
      if (structured) {
        const message = j.result;
        const chat = message && message.chat && message.chat.id;
        const id = message && message.message_id;
        const thread = (message && message.message_thread_id) ?? null;
        const sender = message && message.from && message.from.id;
        if (String(chat) !== L.TRENDING.chat || !Number.isSafeInteger(id) || id <= 0 ||
            thread !== L.TRENDING.thread || sender !== Number(L.OPS_BOT)) {
          result('uncertain', 'telegram', chat ?? null, id ?? null, thread ?? null, sender ?? null);
          throw fail(4, 'send: rich response lacks expected delivery identity; do not resend');
        }
        result('delivered', 'telegram', chat, id, thread, sender);
      }
      break;
    }
    if (j && j.parameters && j.parameters.retry_after && k === 0) { await sleep((j.parameters.retry_after + 1) * 1000); admit(); continue; }
    if (!j && (not_connected || NOT_CONNECTED.has(code)) && offline++ < OFFLINE_RETRIES) { await sleep(OFFLINE_WAIT_MS); admit(); continue; }   // never reached Telegram
    const why = `${status} ${(j && j.description) || network || ''}`;
    alertLog(`rich failed ${n} chars: ${clip(why, 160)}: ${clip(title, 80)}`);
    if (!j && (not_connected || NOT_CONNECTED.has(code))) throw fail(1, `send: rich message not sent, Telegram unreachable (${why}); send it again later`);
    if (!j || status >= 500) throw fail(4, `send: rich message delivery uncertain (${why}); it may have been delivered, do not resend`);
    throw fail(1, `telegram rejected rich message: ${why}`);
  }
  log('sent rich', n, 'chars');
  alertLog(`rich sent ${n} chars: ${clip(title, 80)}`);
}
(async () => {
  if (mode === 'msg' || mode === 'edit') return msg();
  if (mode === 'rich') return rich();
  if (mode === 'flush') return flush();
  if (mode === 'press') return press();
  if (mode === 'typing') {
    if (dry) return;
    admit();
    const {j} = await api('sendChatAction', {chat_id: L.DUKSUA, action: 'typing'});
    if (!j?.ok) throw fail(1, 'telegram rejected typing action');
    return;
  }
  if (mode === 'test') {
    if (dry) return;
    admit();
    const {j} = await api('sendMessage', {...TO, text: '<b>[Test] Seoyu Ops</b> 봇 연결됨.', parse_mode: 'HTML'});
    if (!(j && j.ok)) throw fail(1, 'telegram rejected test message');
    return;
  }
  console.error('usage: send.js msg [--story KEY]|edit --story KEY|rich|flush|typing|buttons|test [--revision N] [--dry]'); process.exit(2);
})().catch(e => { console.error(e.message || e); if (!e.exit) log('error', e.stack || e); process.exit(e.exit || 1); });
