// Shared tg.db ledger: spread-group dispositions, the story ledger and keyed trending delivery (one Telegram message per
// article, edited in place). alertd.js and send.js require this module; running it is the CLI below.
//   node alert/ledger.js mark <msg_key> captured|appended|skipped "<reason>" [vault path]
//   node alert/ledger.js research-mark <research:key> captured|appended "<reason>" <vault path> --revision N [--sync-receipt -]
//   node alert/ledger.js reply-mark <reply:key> answered|appended "<reason>" [source path] --revision N [--sync-receipt -]
//   node alert/ledger.js list [--since YYYY-MM-DD]      dispositions as JSON (for the digest)
//   node alert/ledger.js stories [--hours N]            recent stories (TG alerted / in spread group) for X dedupe
//   node alert/ledger.js anchors [--apply]              derive article anchors for retained stories (release inventory)
//   node alert/ledger.js knowledge-gate init|open|close|status [reason]  durable knowledge webhook gate (init creates it open once)
//
// Delivery model. tg.db owns each story's accepted Telegram message ID, accepted render hash and edit-dead flag.
// A render is published as an immutable outbox envelope `outbox/<key-hash>.g<generation>.json`; the per-story record
// `alertd_state['deliv:<key>']` points at the latest pending generation and at most one active claim. A claim is
// fenced by (generation, token, release epoch); only the matching completion may commit an ID/hash or delete that
// generation's envelope. An initial send without a durable response becomes delivery-uncertain and is never resent.
const fs = require('fs'), path = require('path'), crypto = require('crypto'), {spawnSync} = require('child_process');
const PROFILE = JSON.parse(fs.readFileSync(process.env.SEOYU_PROFILE, 'utf8'));
const setting = key => {
  if (!Object.prototype.hasOwnProperty.call(PROFILE, key)) throw new Error(`SEOYU_PROFILE missing key: ${key}`);
  return PROFILE[key];
};

const TG = '/workspace/tg', DB_PATH = `${TG}/data/tg.db`, RELEASE = `${TG}/data/trending-release.json`;
const KNOWLEDGE_DISPATCH = `${TG}/data/knowledge-dispatch.json`, KNOWLEDGE_DISPATCH_LOCK = `${TG}/data/knowledge-dispatch.lock`;
const RELEASE_LOCK = `${TG}/data/trending-release.lock`, DUKSUA = String(setting('spread_chat_id')), SPREAD_CHATS = 5;
// Keep the retired destination only to protect its historical delivery records from edits or deletion.
const RETIRED_ALERT_CHAT = String(setting('retired_alert_chat_id'));
// The site build's checkout of the same vault remote is the OCI authority for pushed capture commits.
const VAULT_CHECKOUT = '/home/ubuntu/quartz-site/vault';
// Core ACE path contract: oci-gajaeway/knowledge/vault-pipeline/ace-paths.md.
const SOURCES_PREFIX = 'Atlas/Sources/';
// The owner's account, the collector's authenticated user (collector.js self.id).
const OWNER = String(setting('owner_chat_id'));
// The spread group carries research and reply keys. New trending alerts go to the owner's DM.
const TRENDING = Object.freeze({chat: OWNER, thread: null});
const CONVO = Object.freeze({[DUKSUA]: null});
// Messages sent by this service's bots count as ours when reading history.
const OPS_BOT = String(setting('ops_bot_id'));
const OWN_BOTS = new Set(setting('own_bot_ids').map(String));
const OWN_BOT = [...OWN_BOTS][0];
const isOwnBot = (id) => OWN_BOTS.has(String(id ?? ''));
// Members ask by mentioning the configured ops bot account.
const BOT_USERNAME = String(setting('ops_bot_username'));
const BOT_MENTION = new RegExp('@(' + setting('mention_bot_usernames').map(String)
  .map(name => name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')\\b', 'i');
const LIMIT = 4096;   // Telegram: characters after entity parsing (UTF-16 units, tags excluded)
const KEY_RE = /^(story:[^\s]{1,200}|x-topic:[1-9][0-9]{0,24}|research:[0-9a-f]{64}|reply:-?[1-9][0-9]{0,19}:[1-9][0-9]{0,15})$/;
const sha256 = s => crypto.createHash('sha256').update(s).digest('hex');
const now = () => Math.floor(Date.now() / 1000);
const visible = html => html.replace(/<[^>]*>/g, '').replace(/&(lt|gt|quot|amp);/g, 'x');

function lockKnowledgeDispatch(shared) {
  fs.mkdirSync(path.dirname(KNOWLEDGE_DISPATCH_LOCK), {recursive: true});
  const flags = fs.constants.O_CREAT | fs.constants.O_RDWR | (fs.constants.O_NOFOLLOW || 0);
  const fd = fs.openSync(KNOWLEDGE_DISPATCH_LOCK, flags, 0o600);
  try {
    if (!fs.fstatSync(fd).isFile()) throw new Error('knowledge dispatch lock is not a regular file');
    const stdio = ['ignore', 'ignore', 'ignore'];
    while (stdio.length <= fd) stdio.push('ignore');
    stdio[fd] = fd;
    const lock = spawnSync('flock', [shared ? '-s' : '-x', String(fd)], {stdio});
    if (lock.error || lock.status !== 0) throw lock.error || new Error('flock failed for knowledge dispatch lock');
  } catch (e) {
    fs.closeSync(fd);
    throw e;
  }
  let locked = true;
  return () => {
    if (!locked) return;
    locked = false;
    fs.closeSync(fd);
  };
}

function knowledgeDispatchStatus() {
  let state;
  try { state = JSON.parse(fs.readFileSync(KNOWLEDGE_DISPATCH, 'utf8')); }
  catch (e) {
    if (e.code === 'ENOENT') throw new Error('knowledge dispatch gate file is missing; run: node alert/ledger.js knowledge-gate init');
    throw e;
  }
  if (!state || typeof state !== 'object' || Array.isArray(state)
    || !['open', 'closed'].includes(state.state) || typeof state.reason !== 'string' || typeof state.since !== 'string')
    throw new Error('knowledge dispatch gate state is invalid');
  return state;
}

function setKnowledgeDispatch(state, reason) {
  if (!['open', 'closed'].includes(state) || typeof reason !== 'string' || !reason.trim())
    throw new Error('knowledge dispatch gate state and reason are required');
  const value = {state, reason: reason.trim(), since: new Date().toISOString()};
  const directory = path.dirname(KNOWLEDGE_DISPATCH);
  fs.mkdirSync(directory, {recursive: true});
  const temporary = `${KNOWLEDGE_DISPATCH}.${process.pid}.${crypto.randomBytes(8).toString('hex')}.tmp`;
  let fd = null;
  let directoryFd = null;
  try {
    fd = fs.openSync(temporary, 'wx', 0o600);
    fs.writeFileSync(fd, JSON.stringify(value) + '\n');
    fs.fsyncSync(fd);
    fs.closeSync(fd); fd = null;
    fs.renameSync(temporary, KNOWLEDGE_DISPATCH);
    directoryFd = fs.openSync(directory, fs.constants.O_RDONLY);
    fs.fsyncSync(directoryFd);
  } catch (e) {
    if (fd !== null) { try { fs.closeSync(fd); } catch {} }
    try { fs.unlinkSync(temporary); } catch {}
    throw e;
  } finally {
    if (directoryFd !== null) fs.closeSync(directoryFd);
  }
  return value;
}

function openDb() {
  const D = require('/workspace/tg/gram/node_modules/better-sqlite3');
  const db = new D(DB_PATH); db.pragma('journal_mode=WAL'); db.pragma('busy_timeout=5000');
  return db;
}

// Idempotent: fresh creation and upgrade converge; a second call changes nothing. Failures propagate.
function migrate(db) {
  db.exec(`
create table if not exists stories(key text primary key, kind text, title text, tickers text, links text,
  n_chats integer, first_ts integer, last_ts integer, alerted integer default 0, duksua integer default 0, x_checked integer default 0);
create table if not exists story_msgs(msg_key text primary key, story_key text);
create table if not exists alertd_state(k text primary key, v text);`);
  db.exec('BEGIN IMMEDIATE');
  try {
    db.exec(`create table if not exists link_research(key text primary key, url text, msg_key text, msg_id integer,
      reply_to integer, date integer, text text, source_sha text, revision integer, reply_revision integer default 0,
      status text, reason text, capture text, capture_commit text, capture_sha256 text, sent_ts integer, updated integer,
      links text)`);
    const researchColumns = new Set(db.prepare('pragma table_info(link_research)').all().map(column => column.name));
    if (!researchColumns.has('links')) db.exec('alter table link_research add column links text');
    // origin: mention (member asked), forward (owner forwarded a post), trending (strong spread alert)
    if (!researchColumns.has('origin')) db.exec("alter table link_research add column origin text not null default 'mention'");
    const storyColumns = new Set(db.prepare('pragma table_info(stories)').all().map(column => column.name));
    if (!storyColumns.has('auto_research')) db.exec('alter table stories add column auto_research integer not null default 0');
    // absorbed: the story's research answer replaced its alert, so the alert is gone and never edited again
    if (!storyColumns.has('absorbed')) db.exec('alter table stories add column absorbed integer not null default 0');
    if (!storyColumns.has('auto_silent')) db.exec('alter table stories add column auto_silent integer not null default 0');
    if (!researchColumns.has('story_key')) db.exec('alter table link_research add column story_key text');
    // depth: research depth at intake
    if (!researchColumns.has('depth')) db.exec('alter table link_research add column depth text');
    // tag_id: the newest message that tagged the bot for this request; replay and older tags are ignored (owner 2026-11-06)
    if (!researchColumns.has('tag_id')) db.exec('alter table link_research add column tag_id integer');
    // exposure_checked: a spreading security story was sent for the device exposure check.
    if (!storyColumns.has('exposure_checked')) db.exec('alter table stories add column exposure_checked integer not null default 0');
    db.exec('update link_research set links=json_array(url) where links is null');
    db.prepare("insert into alertd_state(k,v) values('link_research_start',?) on conflict(k) do nothing").run(String(now()));
    db.exec(`create table if not exists owner_replies(key text primary key, msg_key text, msg_id integer, target_id integer,
      date integer, text text, links text, source_sha text, revision integer, reply_revision integer default 0,
      status text, reason text, root_kind text, root_key text, capture text, capture_commit text, capture_sha256 text,
      sent_ts integer, updated integer)`);
    db.prepare("insert into alertd_state(k,v) values('owner_replies_start',?) on conflict(k) do nothing").run(String(now()));
    const have = new Set(db.prepare('pragma table_info(stories)').all().map(c => c.name));
    for (const [name, decl] of [['tg_message_id', 'integer'], ['last_render_sha', 'text'], ['edit_dead', 'integer not null default 0'], ['tg_chat_id', 'text'], ['placeholder_message', 'integer']]) {
      if (!have.has(name)) db.exec(`alter table stories add column ${name} ${decl}`);
    }
    // A trending alert already posted in the spread group is detached from it: its next changed render is sent once
    // to the owner's chat and edited there; the prior message is never touched again. Replies (research:, reply:) stay.
    db.prepare(`update stories set tg_message_id=null, tg_chat_id=null, last_render_sha=null
      where tg_chat_id=? and key not like 'research:%' and key not like 'reply:%'`).run(DUKSUA);
    // Rows alerted before message IDs were recorded stay deduped and uneditable; marked once, at the upgrade.
    if (!have.has('tg_message_id')) {
      const mark = db.prepare("insert into alertd_state values(?,?) on conflict(k) do nothing");
      for (const {key} of db.prepare('select key from stories where alerted=1').all()) mark.run('deliv:' + key, JSON.stringify({legacy: true}));
    }
    const duksua = db.prepare('pragma table_info(duksua_ledger)').all();
    if (duksua.length && !duksua.some(c => c.name === 'capture_commit')) db.exec('alter table duksua_ledger add column capture_commit text');
    if (duksua.length && !duksua.some(c => c.name === 'capture_sha256')) db.exec('alter table duksua_ledger add column capture_sha256 text');
    db.exec(`create table if not exists story_anchors(namespace text not null, kind text not null, value text not null,
      story_key text not null, primary key(namespace, kind, value))`);
    db.exec('COMMIT');
  } catch (e) { db.exec('ROLLBACK'); throw e; }
}

function canonicalResearchUrl(value) {
  if (typeof value !== 'string' || !value || /[\s\x00-\x1f\x7f]/.test(value)) return null;
  if (/^t\.me\//i.test(value)) value = 'https://' + value;
  if (!/^https?:\/\//i.test(value)) return null;
  try {
    const u = new URL(value);
    if (!u.hostname || u.username || u.password) return null;
    u.hash = '';
    for (const name of [...u.searchParams.keys()]) {
      if (/^(utm_|fbclid$|igshid$)/i.test(name)) u.searchParams.delete(name);
    }
    if (/^(?:(?:www|mobile|m)\.)?(?:twitter\.com|x\.com)$/.test(u.hostname)) {
      const post = /^\/(?:[^/]+\/status|i\/status)\/([1-9][0-9]*)(?:\/.*)?$/.exec(u.pathname);
      if (post) return `https://x.com/i/status/${post[1]}`;
      u.hostname = 'x.com'; u.protocol = 'https:'; u.port = '';
    }
    if (u.hostname === 't.me') {
      u.protocol = 'https:'; u.port = '';
      const post = /^\/(?:s\/)?([A-Za-z][A-Za-z0-9_]*)\/([1-9][0-9]*)\/?$/.exec(u.pathname);
      if (post) u.pathname = `/${post[1].toLowerCase()}/${post[2]}`;
    }
    return u.href;
  } catch { return null; }
}

function researchForward(value) {
  if (!value || typeof value !== 'object' || value.peer === null || value.peer === undefined
    || value.post === null || value.post === undefined) return null;
  const peer = String(value.peer), post = String(value.post);
  return peer && post ? {peer, post} : null;
}

const positiveId = value => /^[1-9][0-9]*$/.test(String(value)) && Number.isSafeInteger(Number(value));
const ownerReplyRow = (db, key) => db.prepare('select * from owner_replies where key=?').get(key);

function requestChatId(request) {
  if (!request || typeof request.msg_key !== 'string') return null;
  const match = /^(-?[1-9][0-9]{0,19}):([1-9][0-9]{0,15})$/.exec(request.msg_key);
  if (!match || !Object.hasOwn(CONVO, match[1]) || String(request.msg_id) !== match[2]) return null;
  return match[1];
}

function eligibleSender(chatId, senderId) {
  if (!positiveId(senderId)) return false;
  return chatId === DUKSUA && !isOwnBot(senderId);
}

// Owner 2026-11-06: a forward alone is never researched; tagging the bot is the request. A tag that replies to a stored
// forward or link message, or a bare tag sent within 5 minutes after the same sender's own forward/link message, asks
// about that message. Returns the target message row, or null.
const MENTION_TARGET_WINDOW = 300;
function mentionTarget(db, message) {
  if (!BOT_MENTION.test(message.text) || message.fwd || message.links.length) return null;
  const usable = m => m && !isOwnBot(m.sender_id) && (m.fwd_from || JSON.parse(m.links || '[]').length) ? m : null;
  const pick = 'select msg_id,sender_id,date,text,links,fwd_from from messages where chat_id=? and ';
  if (positiveId(message.reply_to)) {
    if (isBotReplyTarget(db, message.chat_id, message.reply_to)) return null;
    return usable(db.prepare(pick + 'msg_id=?').get(message.chat_id, Number(message.reply_to)));
  }
  if (message.text.replace(BOT_MENTION, '').trim()) return null;
  return usable(db.prepare(pick + 'sender_id=? and msg_id<? and date>=? order by msg_id desc limit 1')
    .get(message.chat_id, String(message.sender_id), Number(message.msg_id), message.date - MENTION_TARGET_WINDOW));
}

function queueLinkResearch(db, message, ownerId) {
  const start = db.prepare("select v from alertd_state where k='link_research_start'").get();
  if (!positiveId(ownerId) || !message || typeof message.chat_id !== 'string' || !Object.hasOwn(CONVO, message.chat_id)
    || !eligibleSender(message.chat_id, message.sender_id) || !positiveId(message.msg_id)
    || !Number.isSafeInteger(message.date) || !start || !positiveId(start.v) || message.date < Number(start.v)
    || typeof message.text !== 'string' || !Array.isArray(message.links)) return 0;
  if (positiveId(message.reply_to) && isBotReplyTarget(db, message.chat_id, message.reply_to)) return 0;
  if (!BOT_MENTION.test(message.text)) return 0;
  const target = mentionTarget(db, message);
  let fwdSource = message.fwd;
  if (target) {
    try { fwdSource = JSON.parse(target.fwd_from || 'null'); } catch { fwdSource = null; }
  }
  const forwarded = researchForward(fwdSource);
  // owner 2026-11-07: tagging the bot on a forward means Deep research right away (no Light/Deep/Pass question, one
  // answer replying to the tag); tagged links use the same depth
  const origin = forwarded ? 'forward' : 'mention';
  const sourceLinks = target ? JSON.parse(target.links || '[]') : message.links;
  const links = [...new Set(sourceLinks.map(canonicalResearchUrl).filter(Boolean))];
  if (!links.length && forwarded) links.push(forwardLink(forwarded));
  if (!links.length) return 0;
  const identity = forwarded ? `fwd:${forwarded.peer}/${forwarded.post}`
    : links.length === 1 ? links[0] : `msg:${message.msg_id}`;
  const key = 'research:' + sha256(`${message.chat_id}\n${identity}`);
  // the request is the tagged message itself, or the forward/link message the tag points at; the answer replies to the tag
  const sourceId = target ? Number(target.msg_id) : Number(message.msg_id);
  const text = target ? [message.text, target.text || ''].filter(Boolean).join('\n\n') : message.text;
  const sourceSha = sha256(JSON.stringify([text, links])), t = now();
  return db.transaction(() => {
    const prior = db.prepare('select * from link_research where key=?').get(key);
    const lastTag = prior ? (prior.tag_id ?? prior.reply_to) : null;
    if (prior && (Number(message.msg_id) < lastTag || (Number(message.msg_id) === lastTag && sourceSha === prior.source_sha))) return 0;
    // a tagged forward's question replies to the newest tag; a plain link request keeps its original reply target
    db.prepare(`insert into link_research(key,url,msg_key,msg_id,reply_to,tag_id,date,text,source_sha,revision,status,sent_ts,updated,links,origin,depth)
      values(?,?,?,?,?,?,?,?,?,1,'pending',NULL,?,?,?,?) on conflict(key) do update set
        url=excluded.url,links=excluded.links,msg_key=excluded.msg_key,msg_id=excluded.msg_id,tag_id=excluded.tag_id,
        reply_to=case when excluded.origin='forward' then excluded.reply_to else link_research.reply_to end,date=excluded.date,text=excluded.text,source_sha=excluded.source_sha,
        origin=excluded.origin,depth=excluded.depth,
        revision=link_research.revision+1,status='pending',reason=NULL,capture=NULL,capture_commit=NULL,capture_sha256=NULL,sent_ts=NULL,updated=excluded.updated`)
      .run(key, links[0], `${message.chat_id}:${sourceId}`, sourceId, Number(message.msg_id), Number(message.msg_id), message.date,
        text, sourceSha, t, JSON.stringify(links), origin, 'deep');
    return 1;
  }).immediate();
}

function forwardLink(fwd) {
  return `https://t.me/c/${String(fwd.peer).replace(/^-100/, '')}/${fwd.post}`;
}

// Supported-chat [Research] questions and Working… notes that ended skipped: each is returned once and deleted exactly once.
const LEFTOVER = `from stories s join link_research r on r.key=s.key
  where r.status='skipped' and s.placeholder_message=s.tg_message_id and s.tg_message_id>0 and s.edit_dead=0
    and s.tg_chat_id<>?`;
function hasLeftoverPlaceholders(db) { return !!db.prepare(`select 1 ${LEFTOVER} limit 1`).get(RETIRED_ALERT_CHAT); }
function leftoverPlaceholders(db) {
  const rows = db.prepare(`select s.key, s.tg_chat_id chat, s.tg_message_id message_id ${LEFTOVER}`).all(RETIRED_ALERT_CHAT);
  const mark = db.prepare('update stories set edit_dead=1 where key=? and tg_message_id=?');
  for (const s of rows) mark.run(s.key, s.message_id);
  return rows.map(({chat, message_id}) => ({chat, message_id}));
}

// Same event, different wording (owner 2026-10-27: overlapping alerts must not arrive): a sent spread alert of the last
// 6 hours whose headline shares most character bigrams with this one. Media-only headlines carry no wording to compare.
const bigrams = text => {
  const t = String(text || '').slice(0, 80).toLowerCase().replace(/https?:\/\/\S+/g, '').replace(/[^\p{L}\p{N}]+/gu, '');
  const out = new Set();
  for (let i = 0; i + 2 <= t.length; i++) out.add(t.slice(i, i + 2));
  return out;
};
const SAME_EVENT = 0.45, SAME_EVENT_MIN = 12;
// asset tokens named in a headline: $TICKER, #TICKER, (TICKER). Listings share a template, so different tokens differ.
const assetTokens = text => new Set([...String(text || '').matchAll(/[$#(]([A-Z][A-Z0-9]{1,9})\b/g)].map(m => m[1]));
function sameEventStory(db, key, headline, current = now()) {
  if (/^\(미디어\)/.test(headline || '')) return null;
  const mine = bigrams(headline);
  if (mine.size < SAME_EVENT_MIN) return null;
  for (const s of db.prepare(`select key,title from stories where kind='spread' and alerted=1 and key<>? and first_ts>=?
      order by first_ts desc`).all(key, current - 6 * 3600)) {
    if (/^\(미디어\)/.test(s.title || '')) continue;
    const theirs = bigrams(s.title);
    if (theirs.size < SAME_EVENT_MIN) continue;
    const ta = assetTokens(headline), tb = assetTokens(s.title);
    if (ta.size && tb.size && ![...ta].some(x => tb.has(x))) continue;
    let shared = 0;
    for (const g of mine) if (theirs.has(g)) shared++;
    if (shared / Math.min(mine.size, theirs.size) >= SAME_EVENT) return s.key;
  }
  return null;
}

// Links already researched in the last 6 hours: a new spread repeating one is the same event and is not sent again.
function researchedLinks(db, current = now()) {
  const out = new Set();
  for (const r of db.prepare("select links from link_research where date>=? and status<>'skipped'").all(current - 6 * 3600)) {
    try { for (const u of JSON.parse(r.links || '[]')) { const c = canonicalResearchUrl(u); if (c) out.add(c); } } catch {}
  }
  return out;
}

function ownerReplyRoot(db, story) {
  if (story.kind === 'research' || story.kind === 'story' || story.kind === 'spread' || story.kind === 'x-topic')
    return {root_kind: story.kind === 'spread' ? 'story' : story.kind, root_key: story.key};
  if (story.kind === 'reply') {
    const prior = ownerReplyRow(db, story.key);
    if (prior && prior.root_kind) return {root_kind: prior.root_kind, root_key: prior.root_key};
  }
  return {root_kind: 'unkeyed', root_key: null};
}

function ownerReplyTarget(db, chatId, replyTo) {
  if (!Object.hasOwn(CONVO, chatId) || !positiveId(replyTo)) return {state: 'unknown'};
  const story = db.prepare('select key,kind from stories where tg_chat_id=? and tg_message_id=?')
    .get(chatId, Number(replyTo));
  if (story) return {state: 'bot', root: ownerReplyRoot(db, story)};
  const messagesTable = db.prepare("select 1 from sqlite_master where type='table' and name='messages'").get();
  if (!messagesTable) return {state: 'unknown'};
  const message = db.prepare('select sender_id from messages where chat_id=? and msg_id=?')
    .get(chatId, Number(replyTo));
  if (!message) return {state: 'unknown'};
  return isOwnBot(message.sender_id)
    ? {state: 'bot', root: {root_kind: 'unkeyed', root_key: null}}
    : {state: 'other'};
}

function isBotReplyTarget(db, chatId, replyTo) {
  return ownerReplyTarget(db, String(chatId), replyTo).state === 'bot';
}

function queueOwnerReply(db, message, ownerId) {
  const start = db.prepare("select v from alertd_state where k='owner_replies_start'").get();
  if (!positiveId(ownerId) || !message || typeof message.chat_id !== 'string' || !Object.hasOwn(CONVO, message.chat_id)
    || !eligibleSender(message.chat_id, message.sender_id) || !positiveId(message.msg_id)
    || !Number.isSafeInteger(message.date) || !start || !positiveId(start.v)
    || message.date < Number(start.v) || typeof message.text !== 'string' || !Array.isArray(message.links)) return 0;
  const chatId = message.chat_id, mentioned = BOT_MENTION.test(message.text);
  const replyToMissing = message.reply_to === null || message.reply_to === undefined;
  if (!replyToMissing && !positiveId(message.reply_to)) return 0;
  const links = [...new Set(message.links.map(canonicalResearchUrl).filter(Boolean))].sort();
  if (!message.text.trim() && !links.length) return 0;
  const target = positiveId(message.reply_to) ? ownerReplyTarget(db, chatId, message.reply_to) : {state: 'unknown'};
  if (target.state !== 'bot' && (!mentioned || links.length)) return 0;
  // a tag that points at a forward/link is handled by link research only; answering it too sent [Answer] and [Research]
  if (target.state !== 'bot' && mentionTarget(db, message)) return 0;
  const key = `reply:${chatId}:${message.msg_id}`, msgKey = `${chatId}:${message.msg_id}`;
  const sourceSha = sha256(JSON.stringify([message.text, links])), t = now();
  const root = target.state === 'bot' ? target.root
    : mentioned ? {root_kind: 'question', root_key: null}
      : {root_kind: 'unkeyed', root_key: null};
  const targetId = positiveId(message.reply_to) ? Number(message.reply_to) : null;
  const status = 'pending';
  return db.transaction(() => {
    const prior = ownerReplyRow(db, key);
    if (prior && prior.source_sha === sourceSha) return 0;
    if (prior) {
      db.prepare(`update owner_replies set msg_key=?, msg_id=?, target_id=?, date=?, text=?, links=?, source_sha=?,
        revision=revision+1, status=?, reason=NULL, root_kind=?, root_key=?, capture=NULL, capture_commit=NULL,
        capture_sha256=NULL, sent_ts=NULL, updated=? where key=?`)
        .run(msgKey, Number(message.msg_id), targetId, message.date, message.text, JSON.stringify(links), sourceSha,
          status, root.root_kind, root.root_key, t, key);
    } else {
      db.prepare(`insert into owner_replies(key,msg_key,msg_id,target_id,date,text,links,source_sha,revision,reply_revision,
        status,reason,root_kind,root_key,capture,capture_commit,capture_sha256,sent_ts,updated)
        values(?,?,?,?,?,?,?,?,1,0,?,NULL,?,?,NULL,NULL,NULL,NULL,?)`)
        .run(key, msgKey, Number(message.msg_id), targetId, message.date, message.text, JSON.stringify(links), sourceSha,
          status, root.root_kind, root.root_key, t);
    }
    return 1;
  }).immediate();
}

function queueStoredMessage(db, chatId, msgId, ownerId) {
  chatId = String(chatId);
  if (chatId !== DUKSUA || !positiveId(msgId)) return 0;
  const stored = db.prepare('select text,links,sender_id,reply_to,date,fwd_from,grouped_id from messages where chat_id=? and msg_id=?')
    .get(chatId, Number(msgId));
  if (!stored) return 0;
  let links;
  try { links = JSON.parse(stored.links || '[]'); } catch { links = []; }
  if (!Array.isArray(links)) links = [];
  let fwd = null;
  try { fwd = researchForward(JSON.parse(stored.fwd_from || 'null')); } catch {}
  const message = {chat_id: chatId, msg_id: Number(msgId), text: stored.text || '', links,
    sender_id: stored.sender_id, reply_to: stored.reply_to, date: stored.date, fwd, grouped_id: stored.grouped_id};
  const replies = queueOwnerReply(db, message, ownerId);
  const botReply = positiveId(message.reply_to) && isBotReplyTarget(db, chatId, message.reply_to);
  const research = botReply ? 0 : queueLinkResearch(db, message, ownerId);
  return replies + research;
}

function resolveOwnerReplies(db, current = now()) {
  if (!Number.isSafeInteger(current)) throw new Error('invalid owner reply resolution time');
  return db.transaction(() => {
    let resolved = 0;
    for (const row of db.prepare("select * from owner_replies where status='unresolved' order by date,key").all()) {
      const target = ownerReplyTarget(db, requestChatId(row), row.target_id);
      let status = null, reason = null, rootKind = row.root_kind, rootKey = row.root_key;
      if (target.state === 'bot') {
        status = 'pending'; reason = null; rootKind = target.root.root_kind; rootKey = target.root.root_key;
      } else if (target.state === 'other') {
        status = 'ignored'; reason = 'not a bot message';
      } else if (current - row.date >= 15 * 60) {
        status = 'ignored'; reason = 'target not found';
      }
      if (!status) continue;
      resolved += db.prepare(`update owner_replies set status=?, reason=?, root_kind=?, root_key=?, updated=?
        where key=? and revision=? and status='unresolved'`)
        .run(status, reason, rootKind, rootKey, current, row.key, row.revision).changes;
    }
    return resolved;
  }).immediate();
}

const researchRow = (db, key) => db.prepare('select * from link_research where key=?').get(key);
const deliveredRequest = (db, key, request) => {
  const s = storyRow(db, key), chatId = requestChatId(request);
  return !!chatId && s && Number.isSafeInteger(s.tg_message_id) && s.tg_message_id > 0 && s.tg_chat_id === chatId && !s.edit_dead;
};
function acknowledgeResearch(db, key, revision) {
  const request = researchRow(db, key);
  if (deliveredRequest(db, key, request)) db.prepare('update link_research set reply_revision=? where key=? and revision=?').run(revision, key, revision);
}
function acknowledgeOwnerReply(db, key, revision) {
  const request = ownerReplyRow(db, key);
  if (deliveredRequest(db, key, request)) db.prepare('update owner_replies set reply_revision=? where key=? and revision=?').run(revision, key, revision);
}
const revisionRow = (db, key) => key.startsWith('research:') ? researchRow(db, key) : ownerReplyRow(db, key);
const requiresRevision = key => key.startsWith('research:') || key.startsWith('reply:');
function acknowledgeRevision(db, key, revision) {
  if (key.startsWith('research:')) acknowledgeResearch(db, key, revision);
  else if (key.startsWith('reply:')) acknowledgeOwnerReply(db, key, revision);
}

// ---------------------------------------------------------------- article anchors
const SHORT_HOSTS = new Set(['t.co', 'bit.ly', 'goo.gl', 'tinyurl.com', 'ow.ly', 'buff.ly', 'lnkd.in', 'dlvr.it', 'is.gd',
  'cutt.ly', 'rebrand.ly', 'shorturl.at', 'tiny.cc']);
const TICKER_HOSTS = new Set(['coinmarketcap.com', 'coingecko.com', 'tradingview.com', 'dexscreener.com', 'dextools.io',
  'birdeye.so', 'geckoterminal.com']);
const GENERIC_LAST = /^(search|feed|feeds|tag|tags|hashtag|explore|home|category|categories|topic|topics|news|latest|market|markets|index(\.html?)?|rss|live)$/;
// A normalized URL (story.normUrl output) that names one article/post. Unclassified shapes are not anchors.
function specificUrl(n) {
  if (!n) return false;
  const [hostPath] = n.split('?'), parts = hostPath.split('/'), host = parts[0], segs = parts.slice(1).filter(Boolean);
  if (SHORT_HOSTS.has(host) || TICKER_HOSTS.has(host) || !segs.length) return false;
  if (host === 't.me') return segs[0] === 'c' ? segs.length === 3 && /^\d+$/.test(segs[2]) : segs.length === 2 && /^\d+$/.test(segs[1]);
  if (host === 'x.com') return segs.length === 3 && segs[0] === 'i' && segs[1] === 'status' && /^\d+$/.test(segs[2]);
  const last = segs[segs.length - 1];
  if (GENERIC_LAST.test(last)) return false;
  return /[a-z0-9]+(-[a-z0-9]+){2,}/.test(last) || /\d{5,}/.test(last);
}
const forwardOf = r => {
  if (!r.fwd_from) return null;
  try { const f = JSON.parse(r.fwd_from); return /^-?\d+$/.test(String(f.peer)) && Number.isInteger(f.post) && f.post > 0 ? `${f.peer}/${f.post}` : null; }
  catch { return null; }
};
// Trusted anchors of one cluster: a unique forwarded origin, and a primary article URL that is either the cluster's
// sole specific URL or the sole one co-observed with that origin. Anything ambiguous yields no anchor of that kind,
// but every candidate origin/URL is still returned so a delivered owner is never mistaken for a new article.
function anchorsOf(rows, normUrl) {
  const origins = new Set(rows.map(forwardOf).filter(Boolean));
  const origin = origins.size === 1 ? [...origins][0] : null;
  const urlsOf = r => { let L = []; try { L = JSON.parse(r.links || '[]'); } catch {} return L.map(normUrl).filter(specificUrl); };
  const all = new Set(rows.flatMap(urlsOf));
  let url = all.size === 1 ? [...all][0] : null;
  if (!url && origin) {
    const co = new Set(rows.filter(r => forwardOf(r) === origin).flatMap(urlsOf));
    if (co.size === 1) url = [...co][0];
  }
  return {
    anchors: [...(origin ? [{kind: 'forward', value: origin}] : []), ...(url ? [{kind: 'url', value: url}] : [])],
    candidates: [...[...origins].map(value => ({kind: 'forward', value})), ...[...all].map(value => ({kind: 'url', value}))],
  };
}
const anchorOwner = (db, a) => (db.prepare("select story_key from story_anchors where namespace='tg' and kind=? and value=?").get(a.kind, a.value) || {}).story_key || null;
function bindAnchors(db, key, anchors) {
  const ins = db.prepare("insert into story_anchors(namespace,kind,value,story_key) values('tg',?,?,?) on conflict do nothing");
  for (const a of anchors) {
    ins.run(a.kind, a.value, key);
    const owner = anchorOwner(db, a);
    if (owner !== key) throw new Error(`anchor conflict ${a.kind}:${a.value} owned by ${owner}`);
  }
}
const articleKey = a => 'story:article:' + sha256(`${a.kind}:${a.value}`);

// ---------------------------------------------------------------- delivery state
const getDeliv = (db, key) => { const r = db.prepare('select v from alertd_state where k=?').get('deliv:' + key); return r ? JSON.parse(r.v) : null; };
const putDeliv = (db, key, d) => db.prepare('insert into alertd_state values(?,?) on conflict(k) do update set v=excluded.v').run('deliv:' + key, JSON.stringify(d));
const storyRow = (db, key) => db.prepare('select * from stories where key=?').get(key);
const envName = (key, gen) => `${sha256(key).slice(0, 24)}.g${String(gen).padStart(8, '0')}.json`;
const unlinkGen = (outDir, key, gen) => { try { fs.unlinkSync(path.join(outDir, envName(key, gen))); } catch (e) { if (e.code !== 'ENOENT') throw e; } };
function readEnvelope(outDir, key, gen) {
  try {
    const e = JSON.parse(fs.readFileSync(path.join(outDir, envName(key, gen)), 'utf8'));
    return e.story_key === key && e.generation === gen && typeof e.text === 'string' && sha256(e.text) === e.render_sha ? e : null;
  } catch { return null; }
}
// Why a story cannot be delivered at all, or null. Dead, uncertain, legacy and retired destinations never get replaced.
function blockOf(s, d) {
  if (!s) return null;
  if (s.edit_dead) return 'edit-dead';
  if (s.tg_chat_id === RETIRED_ALERT_CHAT) return 'retired-destination';
  if (d && d.legacy) return 'legacy-ID-unavailable';
  if (d && d.uncertain) return 'delivery-uncertain';
  return null;
}
function validText(text) {
  if (typeof text !== 'string' || !text.trim()) return 'empty message';
  const n = visible(text).length;
  return n > LIMIT ? `message too long: ${n} visible characters, Telegram limit ${LIMIT}` : null;
}

// Publish one immutable render for a story. Returns {status, generation?}; 'unchanged' means zero API calls needed.
// placeholder: a research/reply "in progress" message sent at dispatch, only while the story has no message and no
// queued or in-flight render; the first answer replaces it with a newly sent message. Its delivery never acknowledges the request revision.
function enqueueRender(db, outDir, {story_key, text, silent = false, expires_at = null, release_epoch = null, research_revision = null, placeholder = false, buttons = null}) {
  if (!KEY_RE.test(story_key)) throw new Error('invalid story key');
  if (placeholder && !requiresRevision(story_key)) throw new Error('placeholders are only for research and reply keys');
  const bad = validText(text); if (bad) throw new Error(bad);
  const render_sha = sha256(text), t = now();
  let superseded = null;
  const result = db.transaction(() => {
    const priorStory = storyRow(db, story_key);
    if (priorStory && priorStory.tg_chat_id === RETIRED_ALERT_CHAT) return {status: 'retired-destination'};
    if (story_key.startsWith('research:')) {
      const request = researchRow(db, story_key);
      if (!Number.isSafeInteger(research_revision) || research_revision <= 0 || !request || request.revision !== research_revision)
        throw new Error('invalid or stale research revision');
      db.prepare("insert into stories(key,kind,title,first_ts,last_ts,alerted) values(?,'research',?,?,?,1) on conflict(key) do update set last_ts=excluded.last_ts")
        .run(story_key, visible(text).split('\n')[0].slice(0, 200), t, t);
    }
    if (story_key.startsWith('reply:')) {
      const request = ownerReplyRow(db, story_key);
      if (!Number.isSafeInteger(research_revision) || research_revision <= 0 || !request || request.revision !== research_revision)
        throw new Error('invalid or stale owner reply revision');
      db.prepare("insert into stories(key,kind,title,first_ts,last_ts,alerted) values(?,'reply',?,?,?,1) on conflict(key) do update set last_ts=excluded.last_ts")
        .run(story_key, visible(text).split('\n')[0].slice(0, 200), t, t);
    }
    if (story_key.startsWith('x-topic:')) {
      db.prepare("insert into stories(key,kind,title,first_ts,last_ts,alerted) values(?,'x-topic',?,?,?,1) on conflict(key) do update set last_ts=excluded.last_ts")
        .run(story_key, visible(text).split('\n')[0].slice(0, 200), t, t);
    }
    const s = storyRow(db, story_key);
    if (!s) throw new Error('unknown story key ' + story_key);
    const d = getDeliv(db, story_key) || {next: 1, pending: null, claim: null, accepted: 0, uncertain: false, error: null, not_before: 0};
    const block = blockOf(s, d);
    if (block) return {status: block};
    if (placeholder && (s.tg_message_id || d.pending || d.claim)) return {status: 'skipped'};
    const pendingEnv = d.pending ? readEnvelope(outDir, story_key, d.pending) : null;
    // Same text already pending: reuse it unless this eligible pass must extend its expiry (a fresh generation).
    if (pendingEnv && (!requiresRevision(story_key) || pendingEnv.research_revision === research_revision) && pendingEnv.render_sha === render_sha && !(expires_at && pendingEnv.expires_at && pendingEnv.expires_at < expires_at))
      return {status: 'pending', generation: d.pending};
    if (!d.pending && !(d.claim) && s.last_render_sha === render_sha) {
      acknowledgeRevision(db, story_key, research_revision);
      return {status: 'unchanged'};
    }
    const gen = d.next;
    const env = {story_key, generation: gen, release_epoch, ...(requiresRevision(story_key) ? {research_revision} : {}), ...(placeholder ? {placeholder: true} : {}), ...(buttons ? {buttons} : {}), mode: s.tg_message_id ? 'edit' : 'send', text, render_sha, silent: !!silent, pass_time: t, expires_at};
    const file = path.join(outDir, envName(story_key, gen)), tmp = file + '.tmp';
    fs.writeFileSync(tmp, JSON.stringify(env)); fs.renameSync(tmp, file);
    if (d.pending && !(d.claim && d.claim.gen === d.pending)) superseded = d.pending;
    putDeliv(db, story_key, {...d, next: gen + 1, pending: gen});
    return {status: 'queued', generation: gen};
  }).immediate();
  if (superseded) unlinkGen(outDir, story_key, superseded);
  return result;
}

function procStart(pid) {
  try { return fs.readFileSync(`/proc/${pid}/stat`, 'utf8').split(') ')[1].split(' ')[19]; } catch {}
  const r = spawnSync('ps', ['-o', 'lstart=', '-p', String(pid)], {encoding: 'utf8'});
  return r.status === 0 && r.stdout.trim() ? r.stdout.trim() : null;
}
const claimAlive = c => !!c && procStart(c.pid) === c.pid_start;

// Claim the latest pending render of a story for one API attempt. No network or sleep happens inside.
function claimNext(db, outDir, key, {epoch}) {
  const drop = [];
  const result = db.transaction(() => {
    const s = storyRow(db, key), d = getDeliv(db, key);
    if (!s) return {status: 'idle'};
    if (!d) return {status: blockOf(s, d) || 'idle'};
    if (d.claim) {
      if (claimAlive(d.claim)) return {status: 'busy'};
      const c = d.claim;   // the prior worker provably exited
      if (c.op === 'send' || c.op === 'replace') { putDeliv(db, key, {...d, claim: null, uncertain: true, error: 'initial send ended without a durable response'}); return {status: 'delivery-uncertain'}; }
      if (d.pending && d.pending > c.gen) drop.push(c.gen);
      d.pending = d.pending && d.pending > c.gen ? d.pending : c.gen;
      d.claim = null;
    }
    const block = blockOf(s, d);
    if (block) { putDeliv(db, key, d); return {status: block}; }
    if (!d.pending) { putDeliv(db, key, d); return {status: 'idle'}; }
    if ((d.not_before || 0) > now()) { putDeliv(db, key, d); return {status: 'deferred', not_before: d.not_before}; }
    const gen = d.pending, env = readEnvelope(outDir, key, gen);
    if (!env) { putDeliv(db, key, {...d, error: `envelope g${gen} missing or corrupt`}); return {status: 'blocked', reason: 'envelope-invalid'}; }
    const cancel = status => { drop.push(gen); putDeliv(db, key, {...d, pending: null}); return {status, generation: gen}; };
    const request = requiresRevision(key) ? revisionRow(db, key) : null;
    if (requiresRevision(key) && (!request || request.revision !== env.research_revision)) return cancel('stale');
    if (s.duksua) return cancel('suppressed');
    if (env.expires_at && now() > env.expires_at) return cancel('expired');
    if (!stillEligible(db, key)) return cancel('no-longer-eligible');
    if (env.render_sha === s.last_render_sha) { if (request && !env.placeholder) acknowledgeRevision(db, key, env.research_revision); drop.push(gen); putDeliv(db, key, {...d, pending: null, accepted: Math.max(d.accepted || 0, gen)}); return {status: 'unchanged', generation: gen}; }
    if (s.tg_message_id && !s.tg_chat_id) { putDeliv(db, key, {...d, error: 'delivered message has no recorded chat'}); return {status: 'blocked', reason: 'chat-unknown'}; }
    const replacesPlaceholder = requiresRevision(key) && !env.placeholder && s.placeholder_message !== null
      && s.placeholder_message === s.tg_message_id;
    const requestChat = request && (!s.tg_message_id || replacesPlaceholder) ? requestChatId(request) : null;
    if (request && (!s.tg_message_id || replacesPlaceholder) && !requestChat) {
      putDeliv(db, key, {...d, error: 'request chat is invalid or unsupported'});
      return {status: 'blocked', reason: 'request-chat'};
    }
    const claim = {gen, token: crypto.randomUUID(), epoch: String(epoch), op: replacesPlaceholder ? 'replace' : s.tg_message_id ? 'edit' : 'send',
      chat: s.tg_message_id ? s.tg_chat_id : request ? requestChat : TRENDING.chat,
      thread: replacesPlaceholder ? CONVO[s.tg_chat_id] : s.tg_message_id ? null : request ? CONVO[requestChat] : TRENDING.thread,
      message_id: s.tg_message_id || null, ...(replacesPlaceholder ? {old_message_id: s.tg_message_id} : {}),
      ...(request && (!s.tg_message_id || replacesPlaceholder) ? {reply_to: key.startsWith('reply:') ? request.msg_id : request.reply_to} : {}),
      pid: process.pid, pid_start: procStart(process.pid), at: now()};
    putDeliv(db, key, {...d, pending: null, claim, error: null});
    return {status: 'claimed', claim, envelope: env};
  }).immediate();
  for (const g of drop) unlinkGen(outDir, key, g);
  return result;
}

// Fenced completion of one claimed attempt. A stale or duplicate completion changes nothing and deletes nothing.
// outcome.kind: sent | replaced | edited | not_modified | dead | retry | uncertain | rejected
function complete(db, outDir, key, claim, outcome) {
  const drop = [];
  const result = db.transaction(() => {
    const d = getDeliv(db, key), c = d && d.claim;
    if (!c || c.token !== claim.token || c.epoch !== claim.epoch || c.gen !== claim.gen) return {status: 'stale'};
    const env = readEnvelope(outDir, key, c.gen);
    const next = {...d, claim: null};
    switch (outcome.kind) {
      case 'sent': {
        const id = outcome.message_id;
        if (c.op !== 'send' || !c.chat || !Number.isInteger(id) || id <= 0) throw new Error('invalid send completion');
        db.prepare('update stories set tg_message_id=?, tg_chat_id=?, last_render_sha=?, placeholder_message=? where key=? and tg_message_id is null')
          .run(id, c.chat, env ? env.render_sha : null, env && env.placeholder ? id : null, key);
        Object.assign(next, {accepted: Math.max(d.accepted || 0, c.gen), error: null, not_before: 0}); drop.push(c.gen); break;
      }
      case 'replaced': {
        const id = outcome.message_id;
        if (c.op !== 'replace' || !c.chat || !Number.isInteger(id) || id <= 0 || !Number.isInteger(c.old_message_id) || c.old_message_id <= 0)
          throw new Error('invalid placeholder replacement completion');
        const update = db.prepare('update stories set tg_message_id=?, last_render_sha=?, placeholder_message=null where key=? and tg_message_id=?')
          .run(id, env ? env.render_sha : null, key, c.old_message_id);
        if (update.changes !== 1) throw new Error('placeholder replacement target changed');
        Object.assign(next, {accepted: Math.max(d.accepted || 0, c.gen), error: null, not_before: 0}); drop.push(c.gen); break;
      }
      case 'edited': case 'not_modified':
        if (c.gen > (d.accepted || 0) && env) db.prepare('update stories set last_render_sha=? where key=?').run(env.render_sha, key);
        Object.assign(next, {accepted: Math.max(d.accepted || 0, c.gen), error: null, not_before: 0}); drop.push(c.gen); break;
      case 'dead':
        db.prepare('update stories set edit_dead=1 where key=?').run(key);
        drop.push(c.gen); if (d.pending) drop.push(d.pending);
        Object.assign(next, {pending: null, error: outcome.reason}); break;
      case 'retry':
        if (d.pending) drop.push(c.gen); else next.pending = c.gen;
        Object.assign(next, {error: outcome.reason, not_before: outcome.not_before || 0}); break;
      case 'uncertain':
        Object.assign(next, {uncertain: true, error: outcome.reason}); break;   // envelope kept as evidence
      case 'rejected':
        drop.push(c.gen); next.error = outcome.reason; break;
      default: throw new Error('unknown outcome ' + outcome.kind);
    }
    if (requiresRevision(key) && env && !env.placeholder && ['sent', 'replaced', 'edited', 'not_modified'].includes(outcome.kind)) acknowledgeRevision(db, key, env.research_revision);
    putDeliv(db, key, next);
    return {status: outcome.kind};
  }).immediate();
  for (const g of drop) unlinkGen(outDir, key, g);
  return result;
}

// A TG trending story may be delivered only while its recorded messages still span the unchanged signal:
// 5+ distinct non-spread-group chats within the last 6 hours (the strong window), not absorbed into its research answer,
// and no spread-group suppression. X topics have no TG signal.
function stillEligible(db, key) {
  if (!key.startsWith('story:')) return true;
  const s = storyRow(db, key);
  if (!s || s.duksua || s.absorbed) return false;
  // Spread-group coverage recorded since the pass (48h forwards of the story's messages, or the story in that group).
  const keys = new Set(db.prepare('select msg_key from story_msgs where story_key=?').all(key).map(r => r.msg_key));
  const direct = db.prepare(`select 1 from story_msgs sm left join messages m on sm.msg_key=m.chat_id || ':' || m.msg_id
    where sm.story_key=? and sm.msg_key like ? and coalesce(m.sender_id,'') not in (?, ?, ?) limit 1`).get(key, `${DUKSUA}:%`, ...OWN_BOTS);
  if (direct) return false;
  for (const r of db.prepare(`select fwd_from from messages where chat_id=? and date>? and fwd_from is not null
    and coalesce(sender_id,'') not in (?, ?, ?)`).all(DUKSUA, now() - 48 * 3600, ...OWN_BOTS)) {
    try { const f = JSON.parse(r.fwd_from); if (f.peer && f.post && keys.has(`${f.peer}:${f.post}`)) return false; } catch {}
  }
  const n = db.prepare(`select count(distinct m.chat_id) n from story_msgs sm join messages m on sm.msg_key = m.chat_id || ':' || m.msg_id
    where sm.story_key=? and m.date>=? and m.chat_id<>?`).get(key, now() - 6 * 3600, DUKSUA).n;
  return n >= SPREAD_CHATS;
}

const pendingKeys = db => db.prepare("select k, v from alertd_state where k like 'deliv:%'").all()
  .filter(r => { const d = JSON.parse(r.v); return d.pending || d.claim; }).map(r => r.k.slice(6));

// Sender admission: an active trending release whose epoch matches the lease the guard handed this process.
function releaseAdmission() {
  if (process.env.TRENDING_LEASE !== '1') return {ok: false, reason: 'no release lease (start through alert/dispatch.sh)'};
  // The lease is a shared flock on the release lock, held through the descriptor dispatch.sh handed down. Taking
  // the shared lock on that same descriptor is a no-op when it is held and fails while a release step holds it
  // exclusively, so this process provably owns the lease before any side effect.
  try {
    const fd = Number(process.env.TRENDING_LEASE_FD);
    if (!Number.isInteger(fd) || fd < 3) throw new Error('no lease descriptor');
    const held = fs.fstatSync(fd), lock = fs.statSync(RELEASE_LOCK);
    if (held.ino !== lock.ino || held.dev !== lock.dev) throw new Error('lease descriptor mismatch');
    const stdio = ['ignore', 'ignore', 'ignore']; while (stdio.length < fd) stdio.push('ignore'); stdio[fd] = fd;
    if (spawnSync('flock', ['-s', '-n', String(fd)], {stdio}).status !== 0) throw new Error('lease not held');
  } catch { return {ok: false, reason: 'release lease not held (start through alert/dispatch.sh)'}; }
  let s; try { s = JSON.parse(fs.readFileSync(RELEASE, 'utf8')); } catch { return {ok: false, reason: 'release state missing or malformed'}; }
  if (s.phase !== 'active') return {ok: false, reason: 'release held'};
  if (String(s.epoch) !== process.env.TRENDING_RELEASE_EPOCH || !/^[0-9a-f]{64}$/.test(String(s.manifest_sha256))) return {ok: false, reason: 'release epoch mismatch'};
  return {ok: true, epoch: String(s.epoch)};
}

// Security topics that warrant a device exposure check when they spread (owner 2026-11-02: CVE-2026-98432 spread
// across 6+ chats and was only checked when someone researched it in the spread group.
// Crypto incidents count too (owner 2026-11-09: the Keplr/Web3Auth key breach spread across 19 chats on 11-07 and was
// never checked): exchange, wallet, custody and protocol hacks, drains, key compromises and unauthorized transactions.
// The operations system checks them against the wallets, exchanges and providers in its inventory.
const SECURITY_RE = /\bCVE-\d{4}-\d{4,}\b|\bzero[- ]?day\b|\b0-?day\b|\bRCE\b|remote code execution|supply[- ]chain attack|malicious (npm|pypi|package|extension)|원격 ?코드 ?실행|악성 ?(패키지|확장)|공급망 ?공격|제로데이/i;
const CRYPTO_RE = /\b(hack(ed)?|exploit(ed|er)?|drain(ed|er)?|breach(ed)?|compromised?)\b|private[- ]keys? (leak|breach|compromise)|unauthori[sz]ed (transactions?|withdrawals?|transfers?)|address poisoning|해킹|탈취|키 ?유출|무단 ?(거래|출금|이체)|비정상 ?거래|개인키/i;
const CRYPTO_CONTEXT_RE = /\b(crypto|wallets?|exchange|defi|bridge|validator|staking|custody|seed phrase|private key|tokens?|on-?chain|stablecoin|BTC|ETH|SOL|USDT|USDC|binance|bybit|bitget|okx|coinbase|kraken|upbit|bithumb|keplr|metamask|rabby|phantom|ledger|trezor|web3auth|blockdaemon|fireblocks|circle|cosmos|solana|ethereum)\b|바이낸스|업비트|빗썸|케플러|메타마스크|코인|가상자산|지갑|거래소|스테이킹|브릿지|토큰/i;
const isCryptoIncident = text => CRYPTO_RE.test(text) && CRYPTO_CONTEXT_RE.test(text);
const isSecurityText = text => { const s = String(text || ''); return SECURITY_RE.test(s) || isCryptoIncident(s); };
const cvesOf = text => [...new Set((String(text || '').match(/\bCVE-\d{4}-\d{4,}\b/gi) || []).map(c => c.toUpperCase()))];

module.exports = {isSecurityText, cvesOf, openDb, migrate, OWNER, RETIRED_ALERT_CHAT, queueLinkResearch,
  leftoverPlaceholders, hasLeftoverPlaceholders, sameEventStory, researchedLinks, canonicalResearchUrl, queueOwnerReply, queueStoredMessage, isBotReplyTarget, requestChatId, resolveOwnerReplies,
  specificUrl, anchorsOf, anchorOwner, bindAnchors, articleKey, getDeliv, blockOf, validText,
  enqueueRender, claimNext, complete, pendingKeys, releaseAdmission, stillEligible, visible, sha256, KEY_RE, LIMIT, TRENDING,
  CONVO, DUKSUA, OWN_BOT, OWN_BOTS, isOwnBot, BOT_USERNAME, BOT_MENTION,
  lockKnowledgeDispatch, knowledgeDispatchStatus};

function isoTimestamp(value) {
  if (value === null) return true;
  if (typeof value !== 'string') return false;
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(Z|[+-]\d{2}:?\d{2})?)?$/.exec(value);
  if (!match) return false;
  const [, year, month, day, hour, minute, second, , zone] = match;
  const date = `${year}-${month}-${day}`;
  const parsedDate = new Date(`${date}T00:00:00.000Z`);
  if (Number(year) < 1 || Number.isNaN(parsedDate.getTime()) || parsedDate.toISOString().slice(0, 10) !== date) return false;
  if (hour === undefined) return true;
  if (+hour > 23 || +minute > 59 || (second !== undefined && +second > 59)) return false;
  if (zone && zone !== 'Z') {
    const offset = /([+-])(\d{2}):?(\d{2})$/.exec(zone);
    if (!offset || +offset[2] > 23 || +offset[3] > 59) return false;
  }
  return true;
}

// Mirrors the native SourceRef branch of oci-gajaeway/knowledge/vault-pipeline/vault.py::_valid_source_ref.
function validNativeSourceRef(ref, documentId) {
  const fields = ['document_id', 'path', 'locator', 'file_sha256', 'section_sha256', 'parser', 'urls', 'published_at', 'observed_at'];
  return !!ref && typeof ref === 'object' && !Array.isArray(ref)
    && Object.keys(ref).length === fields.length && fields.every(field => Object.hasOwn(ref, field))
    && ref.document_id === documentId && ref.path === null
    && !!ref.locator && typeof ref.locator === 'object' && !Array.isArray(ref.locator)
    && Object.keys(ref.locator).length === 1 && ref.locator.kind === 'native'
    && ref.file_sha256 === null && typeof ref.section_sha256 === 'string' && /^[0-9a-f]{64}$/.test(ref.section_sha256)
    && (ref.parser === null || typeof ref.parser === 'string')
    && Array.isArray(ref.urls) && ref.urls.every(url => typeof url === 'string')
    && isoTimestamp(ref.published_at) && isoTimestamp(ref.observed_at);
}

// citation: text the committed file must also contain (a reply append cites its question there; Core appends cannot
// change frontmatter, so the typed SourceRef checked is the capture's own).
function verifiedCapture(receipt, capture, afterSha, documentId, citation = null) {
  if (typeof capture !== 'string' || !capture.startsWith(SOURCES_PREFIX) || !capture.endsWith('.md')
    || capture.includes('\\') || /[\0-\x1f\x7f]/.test(capture)
    || capture.split('/').some(part => !part || part === '.' || part === '..')) return false;
  const git = args => spawnSync('git', ['-C', VAULT_CHECKOUT, ...args], {timeout: 30_000, maxBuffer: 8 * 1024 * 1024});
  const fetched = git(['fetch', '-q', 'origin']);
  if (fetched.error || fetched.status !== 0) return false;
  const branchResult = git(['symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD']);
  if (branchResult.error || branchResult.status !== 0) return false;
  const branch = branchResult.stdout.toString('utf8').trim();
  if (!/^origin\/[A-Za-z0-9._/-]+$/.test(branch)) return false;
  const reachable = git(['merge-base', '--is-ancestor', receipt.sync.reference, branch]);
  if (reachable.error || reachable.status !== 0) return false;
  const shown = git(['show', '--no-ext-diff', '--no-textconv', '--format=', `${receipt.sync.reference}:${capture}`]);
  if (shown.error || shown.status !== 0 || !Buffer.isBuffer(shown.stdout)
    || crypto.createHash('sha256').update(shown.stdout).digest('hex') !== afterSha) return false;
  if (citation !== null && !shown.stdout.toString('utf8').includes(citation)) return false;
  const parser = String.raw`import json, re, sys, yaml
raw = sys.stdin.buffer.read().decode("utf-8")
match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", raw, re.S)
metadata = yaml.safe_load(match.group(1)) if match else None
refs = metadata.get("source_refs") if isinstance(metadata, dict) else None
if not isinstance(refs, list):
    raise SystemExit(1)
print(json.dumps(refs))
`;
  const parsed = spawnSync('python3', ['-c', parser], {
    input: shown.stdout, timeout: 5_000, maxBuffer: 1024 * 1024,
  });
  if (parsed.error || parsed.status !== 0) return false;
  try {
    const refs = JSON.parse(parsed.stdout.toString('utf8'));
    // documentId null: an append to an existing capture, whose frontmatter keeps the capture's own SourceRef;
    // the appended request is proven by its citation in the committed body instead.
    if (documentId === null) return Array.isArray(refs) && refs.length > 0 && refs.every(ref => validNativeSourceRef(ref, ref && ref.document_id));
    const matching = Array.isArray(refs) ? refs.filter(ref => ref && ref.document_id === documentId) : [];
    return matching.length === 1 && validNativeSourceRef(matching[0], documentId);
  } catch { return false; }
}

// ---------------------------------------------------------------- CLI
if (require.main === module) {
  const db = openDb(); migrate(db);
  const [cmd, ...a] = process.argv.slice(2);
  const STATUSES = ['captured', 'appended', 'skipped'];
  if (cmd === 'reply-mark') {
    const [key, status, reason, ...tail] = a;
    let capture = null, revision = null, syncReceiptRequested = false;
    if (tail.length && !tail[0].startsWith('--')) capture = tail.shift();
    const revisionAt = tail.indexOf('--revision');
    if (revisionAt >= 0 && /^[1-9][0-9]*$/.test(tail[revisionAt + 1] || '')
      && Number.isSafeInteger(Number(tail[revisionAt + 1]))) revision = Number(tail.splice(revisionAt, 2)[1]);
    if (tail.length === 2 && tail[0] === '--sync-receipt' && tail[1] === '-') syncReceiptRequested = true;
    else if (tail.length) {
      console.error('usage: ledger.js reply-mark <reply:key> answered|appended "<reason>" [source path] --revision N [--sync-receipt -]'); process.exit(2);
    }
    if (!/^reply:-?[1-9][0-9]{0,19}:[1-9][0-9]{0,15}$/.test(key || '') || !['answered', 'appended'].includes(status)
      || !reason || !reason.trim() || !revision) {
      console.error('usage: ledger.js reply-mark <reply:key> answered|appended "<reason>" [source path] --revision N [--sync-receipt -]'); process.exit(2);
    }
    if (status === 'answered' && (capture || syncReceiptRequested)) {
      console.error('answered does not take a capture or sync receipt'); process.exit(2);
    }
    if (status === 'appended' && (!capture || !syncReceiptRequested)) {
      console.error('appended requires a source path and --sync-receipt -'); process.exit(2);
    }
    if (status === 'appended' && (!capture.startsWith(SOURCES_PREFIX) || !capture.endsWith('.md') || capture.includes('\\')
      || /[\0-\x1f\x7f]/.test(capture) || capture.split('/').some(part => !part || part === '.' || part === '..'))) {
      console.error('appended requires a valid source path'); process.exit(2);
    }
    const request = ownerReplyRow(db, key), story = storyRow(db, key), requestChat = requestChatId(request);
    if (!request || request.revision !== revision || request.reply_revision !== revision
      || !requestChat || !deliveredRequest(db, key, request) || blockOf(story, getDeliv(db, key))) {
      console.error('owner reply revision has no matching delivered reply'); process.exit(2);
    }
    let nextStatus = status, commit = null, captureSha = null;
    if (status === 'appended') {
      if (request.root_kind !== 'research' || !/^research:[0-9a-f]{64}$/.test(request.root_key || '')) {
        console.error('appended requires a research-rooted reply'); process.exit(2);
      }
      const root = researchRow(db, request.root_key);
      const rootChat = requestChatId(root);
      if (!root || !rootChat || !root.capture || root.capture !== capture || !Number.isSafeInteger(root.msg_id) || root.msg_id <= 0) {
        console.error('capture path does not match the captured research root'); process.exit(2);
      }
      let receipt;
      try { receipt = JSON.parse(fs.readFileSync(0, 'utf8')); } catch {}
      const matching = receipt && Array.isArray(receipt.files)
        ? receipt.files.filter(file => file && typeof file === 'object' && !Array.isArray(file) && file.path === capture)
        : [];
      const reference = receipt && receipt.sync && receipt.sync.reference;
      const afterSha = matching.length === 1 ? matching[0].after_sha256 : null;
      const receiptValid = !!receipt && typeof receipt === 'object' && !Array.isArray(receipt)
        && receipt.write_state === 'applied' && receipt.sync && receipt.sync.state === 'succeeded'
        && typeof reference === 'string' && /^[0-9a-fA-F]{40}$/.test(reference) && !/^0{40}$/.test(reference)
        && matching.length === 1 && typeof afterSha === 'string' && /^[0-9a-fA-F]{64}$/.test(afterSha) && !/^0{64}$/.test(afterSha);
      if (!receiptValid) nextStatus = 'capture-pending';
      else if (verifiedCapture(receipt, capture, afterSha, `telegram/${rootChat}/${root.msg_id}`, `telegram/${requestChat}/${request.msg_id}`)) {
        commit = reference;
        captureSha = afterSha;
      } else {
        console.error('sync receipt could not be verified against the pushed vault'); process.exit(2);
      }
    }
    const updated = db.transaction(() => {
      const current = ownerReplyRow(db, key), currentStory = storyRow(db, key);
      if (!current || current.revision !== revision || current.reply_revision !== revision
        || !deliveredRequest(db, key, current) || blockOf(currentStory, getDeliv(db, key))) return 0;
      if (status === 'appended') {
        const currentRoot = researchRow(db, current.root_key);
        if (currentRoot && currentRoot.capture && currentRoot.capture !== capture) return 0;
      }
      return db.prepare(`update owner_replies set status=?, reason=?, capture=?, capture_commit=?, capture_sha256=?, updated=?
        where key=? and revision=? and reply_revision=? and exists(
          select 1 from stories where key=? and tg_message_id>0 and tg_chat_id=? and edit_dead=0)`)
        .run(nextStatus, reason.trim(), status === 'answered' ? null : capture, commit, captureSha, now(),
          key, revision, revision, key, requestChat).changes;
    }).immediate();
    if (!updated) { console.error('owner reply revision changed before it could be marked'); process.exit(2); }
    console.log('ok');
  } else if (cmd === 'mark' || cmd === 'research-mark') {
    const research = cmd === 'research-mark';
    const [key, status, reason, ...tail] = a;
    let capture = null, syncReceiptRequested = false, commit = null, captureSha = null, revision = null;
    if (tail.length && !tail[0].startsWith('--')) capture = tail.shift();
    if (research) {
      if (tail[0] !== '--revision' || !/^[1-9][0-9]*$/.test(tail[1] || '') || !Number.isSafeInteger(Number(tail[1]))) {
        console.error('research-mark requires --revision <positive integer>'); process.exit(2);
      }
      revision = Number(tail.splice(0, 2)[1]);
    }
    if (tail.length) {
      if (tail.length !== 2 || tail[0] !== '--sync-receipt' || tail[1] !== '-') {
        console.error('usage: ledger.js mark <msg_key> captured|appended|skipped "<reason>" [vault path] [--sync-receipt -]'); process.exit(2);
      }
      syncReceiptRequested = true;
    }
    if (!key || !(STATUSES.includes(status) || (research && status === 'answered')) || !reason) {
      console.error('usage: ledger.js mark <msg_key> captured|appended|skipped "<reason>" [vault path] [--sync-receipt -]\n'
        + '       ledger.js research-mark <research:key> captured|appended|skipped|answered "<reason>" [vault path] --revision N [--sync-receipt -]');
      process.exit(2);
    }
    if (research && !/^research:[0-9a-f]{64}$/.test(key)) {
      console.error('research-mark requires a research key'); process.exit(2);
    }
    const request = research ? researchRow(db, key) : null;
    const requestChat = requestChatId(request);
    // an automatic request (owner forward or strong trending) judged not worth researching is closed without a reply
    if (research && status === 'skipped') {
      if (!request || request.revision !== revision || (request.origin || 'mention') === 'mention' || capture || syncReceiptRequested) {
        console.error('only an automatic research request at its current revision can be skipped, without capture'); process.exit(2);
      }
      const skipped = db.prepare(`update link_research set status='skipped', reason=?, updated=? where key=? and revision=?
        and status in ('pending','sent')`).run(reason, now(), key, revision);
      if (!skipped.changes) { console.error('research request changed before it could be skipped'); process.exit(2); }
      console.log('ok'); process.exit(0);
    }
    if (research && (!request || request.revision !== revision || request.reply_revision !== revision || !requestChat
      || !deliveredRequest(db, key, request) || blockOf(storyRow(db, key), getDeliv(db, key)))) {
      console.error('research revision has no matching delivered reply'); process.exit(2);
    }
    // answered: the keyed reply was delivered and nothing was captured into the vault.
    if (status === 'answered') {
      if (!research || capture || syncReceiptRequested) {
        console.error('answered is only for research-mark, without capture or sync receipt'); process.exit(2);
      }
      const done = db.prepare(`update link_research set status='answered', reason=?, updated=? where key=? and revision=?
        and reply_revision=? and status in ('pending','sent')`).run(reason, now(), key, revision, revision);
      if (!done.changes) { console.error('research request changed before it could be marked answered'); process.exit(2); }
      console.log('ok'); process.exit(0);
    }
    if ((status === 'captured' || status === 'appended') && !capture) { console.error(`${status} needs the vault path`); process.exit(2); }
    if (syncReceiptRequested) {
      if (status === 'skipped') { console.error('--sync-receipt is valid only for captured/appended'); process.exit(2); }
      let receipt;
      try { receipt = JSON.parse(fs.readFileSync(0, 'utf8')); }
      catch { console.error('missing or invalid sync receipt on stdin'); process.exit(2); }
      const matching = receipt && Array.isArray(receipt.files)
        ? receipt.files.filter(file => file && typeof file === 'object' && !Array.isArray(file) && file.path === capture)
        : [];
      const reference = receipt && receipt.sync && receipt.sync.reference;
      const afterSha = matching.length === 1 ? matching[0].after_sha256 : null;
      if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt)
        || receipt.write_state !== 'applied' || !receipt.sync || receipt.sync.state !== 'succeeded'
        || typeof reference !== 'string' || !/^[0-9a-fA-F]{40}$/.test(reference) || /^0{40}$/.test(reference)
        || matching.length !== 1 || typeof afterSha !== 'string' || !/^[0-9a-fA-F]{64}$/.test(afterSha) || /^0{64}$/.test(afterSha)) {
        console.error('sync receipt does not prove the applied capture was pushed'); process.exit(2);
      }
      const item = research ? request : db.prepare('select msg_id from duksua_ledger where msg_key=?').get(key);
      if (!item || !Number.isSafeInteger(item.msg_id) || item.msg_id <= 0
        || !(research && status === 'appended'
          ? verifiedCapture(receipt, capture, afterSha, null, `telegram/${requestChat}/${item.msg_id}`)
          : verifiedCapture(receipt, capture, afterSha, `telegram/${research ? requestChat : DUKSUA}/${item.msg_id}`))) {
        console.error('sync receipt could not be verified against the pushed vault; capture remains pending'); process.exit(2);
      }
      commit = reference;
      captureSha = afterSha;
    }
    const r = research
      ? db.prepare(`update link_research set status=?, reason=?, capture=?, capture_commit=?, capture_sha256=?, updated=?
        where key=? and revision=? and reply_revision=? and exists(select 1 from stories where key=? and tg_message_id>0 and tg_chat_id=? and edit_dead=0)`)
        .run(commit ? status : 'capture-pending', reason, capture, commit, captureSha, now(), key, revision, revision, key, requestChat)
      : status === 'skipped'
      ? db.prepare('update duksua_ledger set status=?, reason=?, capture=?, capture_commit=NULL, capture_sha256=NULL, updated=? where msg_key=?')
        .run(status, reason, capture || 'none', now(), key)
      : db.prepare('update duksua_ledger set status=?, reason=?, capture=?, capture_commit=?, capture_sha256=?, updated=? where msg_key=?')
        .run(commit ? status : 'capture-pending', reason, capture, commit, captureSha, now(), key);
    if (!r.changes) { console.error('unknown msg_key ' + key); process.exit(1); }
    console.log('ok');
  } else if (cmd === 'list') {
    const i = a.indexOf('--since');
    const since = i >= 0 ? Date.parse(a[i + 1] + 'T00:00:00+09:00') / 1000 : now() - 86400;
    const rows = db.prepare('select msg_key,msg_id,date,status,reason,capture,capture_commit,capture_sha256,substr(text,1,160) text from duksua_ledger where date>=? order by date').all(since);
    const counts = {}; rows.forEach(r => { counts[r.status] = (counts[r.status] || 0) + 1; });
    console.log(JSON.stringify({counts, items: rows.map(r => ({...r, link: `https://t.me/c/${DUKSUA.replace(/^-100/, '')}/${r.msg_id}`}))}, null, 1));
  } else if (cmd === 'stories') {
    const i = a.indexOf('--hours'), h = i >= 0 ? +a[i + 1] : 12;
    // Spread stories only: X topics and owner research must not deduplicate unrelated TG/X spread alerts.
    const rows = db.prepare("select key,kind,title,tickers,links,n_chats,alerted,duksua,last_ts,tg_message_id,edit_dead from stories where last_ts>=? and kind not in ('x-topic','research','reply') order by last_ts desc")
      .all(now() - h * 3600);
    console.log(JSON.stringify(rows.map(r => ({...r, tickers: JSON.parse(r.tickers || '[]'), links: JSON.parse(r.links || '[]'),
      blocked: blockOf(r, getDeliv(db, r.key)), last_kst: new Date((r.last_ts + 9 * 3600) * 1000).toISOString().slice(0, 16)})), null, 1));
  } else if (cmd === 'anchors') {
    // Retained stories only: anchors come from story_msgs joined to actual message rows, never from titles or display links.
    const {normUrl} = require('/workspace/tg/story');
    const apply = a.includes('--apply'), report = {bound: 0, conflicts: [], none: 0};
    const msgs = db.prepare('select m.* from story_msgs s join messages m on s.msg_key = m.chat_id || \':\' || m.msg_id where s.story_key=?');
    for (const {key} of db.prepare("select key from stories where kind='spread' order by first_ts").all()) {
      const {anchors} = anchorsOf(msgs.all(key), normUrl);
      if (!anchors.length) { report.none++; continue; }
      const other = anchors.map(x => anchorOwner(db, x)).filter(o => o && o !== key);
      if (other.length) { report.conflicts.push({key, owners: [...new Set(other)]}); continue; }
      if (apply) db.transaction(() => bindAnchors(db, key, anchors))();
      report.bound++;
    }
    console.log(JSON.stringify({apply, ...report}, null, 1));
    if (report.conflicts.length) process.exitCode = 1;
  } else if (cmd === 'knowledge-gate') {
    const [command, ...reasonParts] = a;
    if (command === 'status' && !reasonParts.length) {
      const unlock = lockKnowledgeDispatch(true);
      try { console.log(JSON.stringify(knowledgeDispatchStatus(), null, 2)); }
      finally { unlock(); }
    } else if (command === 'init' && !reasonParts.length) {
      // deployment creates the gate once; an existing (possibly closed) gate is never overwritten
      const unlock = lockKnowledgeDispatch(false);
      try {
        if (fs.existsSync(KNOWLEDGE_DISPATCH)) console.log(JSON.stringify(knowledgeDispatchStatus(), null, 2));
        else console.log(JSON.stringify(setKnowledgeDispatch('open', 'initialized by deployment'), null, 2));
      } finally { unlock(); }
    } else if (['open', 'close'].includes(command)) {
      const unlock = lockKnowledgeDispatch(false);
      try {
        const state = command === 'close' ? 'closed' : 'open';
        const reason = reasonParts.join(' ').trim() || `changed to ${state} by ledger CLI`;
        console.log(JSON.stringify(setKnowledgeDispatch(state, reason), null, 2));
      } finally { unlock(); }
    } else {
      console.error('usage: ledger.js knowledge-gate init|open|close|status [reason]'); process.exit(2);
    }
  } else { console.error('usage: ledger.js mark|research-mark|reply-mark|list|stories|anchors|knowledge-gate'); process.exit(2); }
}
