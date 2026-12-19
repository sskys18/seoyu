'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {spawnSync} = require('child_process');
const ROOT = path.resolve(__dirname, '..');
const SCRATCH = path.join(ROOT, '.gjc/evidence/trending/01a14d38-3828-738a-b68f-68b33aebb93f/scratch-research');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const D = require(BS);
fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'ledger-'));
try {
  const tg = path.join(base, 'tg'), alert = path.join(tg, 'alert'), data = path.join(tg, 'data');
  fs.mkdirSync(alert, {recursive: true}); fs.mkdirSync(data, {recursive: true});
  const localize = source => source.split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS).split('/workspace/tg').join(tg);
  const ledgerPath = path.join(alert, 'ledger.js'), sendPath = path.join(alert, 'send.js');
  fs.writeFileSync(ledgerPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/ledger.js'), 'utf8')));
  fs.writeFileSync(sendPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/send.js'), 'utf8')));
  const L = require(ledgerPath), db = L.openDb(), out = path.join(alert, 'outbox');
  fs.mkdirSync(out); L.migrate(db);
  const start = Number(db.prepare("select v from alertd_state where k='link_research_start'").get().v);
  assert.ok(Math.abs(start - Math.floor(Date.now() / 1000)) < 5);
  db.prepare("update alertd_state set v=? where k='link_research_start'").run(String(start - 1));
  L.migrate(db);
  assert.strictEqual(Number(db.prepare("select v from alertd_state where k='link_research_start'").get().v), start - 1);
  assert.deepStrictEqual(db.prepare('pragma table_info(link_research)').all().map(c => c.name),
    ['key', 'url', 'msg_key', 'msg_id', 'reply_to', 'date', 'text', 'source_sha', 'revision', 'reply_revision', 'status', 'reason', 'capture', 'capture_commit', 'capture_sha256', 'sent_ts', 'updated', 'links', 'origin', 'story_key', 'depth', 'tag_id']);
  const legacyDb = new D(path.join(base, 'legacy.db'));
  legacyDb.exec(`create table link_research(key text primary key, url text, msg_key text, msg_id integer,
    reply_to integer, date integer, text text, source_sha text, revision integer, reply_revision integer default 0,
    status text, reason text, capture text, capture_commit text, capture_sha256 text, sent_ts integer, updated integer)`);
  legacyDb.prepare('insert into link_research(key,url) values(?,?)').run('legacy', 'https://example.org/legacy');
  L.migrate(legacyDb);
  assert.strictEqual(legacyDb.prepare('select links from link_research where key=?').get('legacy').links,
    JSON.stringify(['https://example.org/legacy']));
  const legacyBackfill = legacyDb.prepare('select * from link_research where key=?').get('legacy');
  L.migrate(legacyDb);
  assert.deepStrictEqual(legacyDb.prepare('select * from link_research where key=?').get('legacy'), legacyBackfill,
    'legacy link backfill is idempotent');
  legacyDb.close();
  const owner = 123456;
  const message = {chat_id: L.DUKSUA, sender_id: owner,
    msg_id: 100, date: start, text: `@${L.BOT_USERNAME} Research this`, links: ['https://www.twitter.com/Owner/status/12345?utm_source=t#fragment']};
  const queue = (changes = {}, identity = owner) => L.queueLinkResearch(db, {...message, ...changes}, identity);
  const key = 'research:' + L.sha256(`${L.DUKSUA}\nhttps://x.com/i/status/12345`);
  const row = (k = key) => db.prepare('select * from link_research where key=?').get(k);
  for (const identity of [null, 0, -1, 'abc', 1.5, Number.MAX_SAFE_INTEGER + 1]) assert.strictEqual(queue({}, identity), 0);
  assert.strictEqual(L.queueLinkResearch(db, message, undefined), 0);
  for (const changes of [{sender_id: 0}, {chat_id: '1000000001'}, {chat_id: '-1000000000001'},
    {date: start - 2}, {date: NaN}, {msg_id: -1}, {msg_id: 1.5}, {links: null}]) assert.strictEqual(queue(changes), 0);
  assert.strictEqual(queue({links: ['ftp://example.org/a', 'javascript:alert(1)', 'https://user:pass@example.org/a', 'https://user@example.org/a', 'not a URL', 'https://', 'https://exa mple.org/a']}), 0);
  assert.strictEqual(db.prepare('select count(*) n from link_research').get().n, 0);
  assert.strictEqual(queue({links: [...message.links, 'https://mobile.twitter.com/Other/status/12345', 'https://m.twitter.com/Other/status/12345', 'http://www.x.com/i/status/12345/photo/1']}), 1);
  assert.strictEqual(row().url, 'https://x.com/i/status/12345');
  assert.strictEqual(row().key, key, 'single-link key remains the canonical URL hash');
  assert.deepStrictEqual(JSON.parse(row().links), ['https://x.com/i/status/12345']);
  assert.strictEqual(row().msg_key, `${L.DUKSUA}:100`);
  assert.strictEqual(row().reply_to, 100); assert.strictEqual(row().revision, 1);
  assert.strictEqual(row().reply_revision, 0); assert.strictEqual(row().status, 'pending'); assert.strictEqual(row().sent_ts, null);
  const original = row();
  assert.strictEqual(queue(), 0); assert.deepStrictEqual(row(), original);
  assert.strictEqual(queue({msg_id: 99, text: 'older'}), 0);
  const ordinary = ['https://Example.org/Article?Q=Value&utm_source=TG&fbclid=abc&igshid=def#part',
    'https://example.org/article?Q=Value', 'https://example.org/Article?q=Value', 't.me/Owner/123?utm_medium=t',
    'https://t.me/s/OWNER/123'];
  assert.strictEqual(queue({links: ordinary}), 1);
  const multiKey = 'research:' + L.sha256(`${L.DUKSUA}\nmsg:${message.msg_id}`);
  const multi = db.prepare('select * from link_research where key=?').get(multiKey);
  assert.strictEqual(multi.url, 'https://example.org/Article?Q=Value');
  assert.deepStrictEqual(JSON.parse(multi.links), ['https://example.org/Article?Q=Value', 'https://example.org/article?Q=Value',
    'https://example.org/Article?q=Value', 'https://t.me/owner/123']);
  assert.strictEqual(queue({msg_id: 110, links: ['t.me/s/OWNER/123?mode=Full&utm_source=t', 'https://t.me/owner/123?mode=Full']}), 1);
  assert.ok(db.prepare('select key from link_research where url=?').get('https://t.me/owner/123?mode=Full'));
  assert.strictEqual(queue({msg_id: 111, links: ['https://example.org/Article?mode=Full', 'https://example.org/Article?mode=full']}), 1);
  const twoLinkKey = 'research:' + L.sha256(`${L.DUKSUA}\nmsg:111`);
  assert.deepStrictEqual(JSON.parse(db.prepare('select links from link_research where key=?').get(twoLinkKey).links),
    ['https://example.org/Article?mode=Full', 'https://example.org/Article?mode=full']);

  const forwarded = {peer: '-1000000000205', post: 44905};
  const forwardedLinks = ['https://ethena.fi/blog/ethena', 'https://x.com/i/status/12345', 'https://x.com/i/status/67890'];
  const forwardedKey = 'research:' + L.sha256(`${L.DUKSUA}\nfwd:${forwarded.peer}/${forwarded.post}`);
  assert.strictEqual(queue({msg_id: 120, text: `@${L.BOT_USERNAME} forwarded source`, links: forwardedLinks, fwd: forwarded}), 1);
  const forwardedRow = () => db.prepare('select * from link_research where key=?').get(forwardedKey);
  assert.deepStrictEqual(JSON.parse(forwardedRow().links), forwardedLinks);
  assert.strictEqual(forwardedRow().msg_id, 120);
  assert.strictEqual(queue({msg_id: 121, text: `@${L.BOT_USERNAME} forwarded source`, links: forwardedLinks, fwd: forwarded}), 1);
  assert.strictEqual(forwardedRow().revision, 2, 'the same forwarded post refreshes across message IDs');
  assert.strictEqual(forwardedRow().msg_id, 121);
  assert.strictEqual(queue({msg_id: 121, text: `@${L.BOT_USERNAME} forwarded source changed`, links: forwardedLinks, fwd: forwarded}), 1);
  assert.strictEqual(forwardedRow().revision, 3, 'changed text bumps the same forwarded request');
  assert.strictEqual(queue({msg_id: 121, text: `@${L.BOT_USERNAME} forwarded source changed`, links: [...forwardedLinks, 'https://x.com/new/status/24680'], fwd: forwarded}), 1);
  assert.strictEqual(forwardedRow().revision, 4, 'changed links bump the same forwarded request');

  const duksuaUrl = 'https://example.org/duksua-ledger';
  const legacyKey = 'research:' + L.sha256(duksuaUrl);
  db.prepare(`insert into link_research(key,url,msg_key,msg_id,reply_to,date,text,source_sha,revision,reply_revision,status,updated)
    values(?,?,?,?,?,?,?,?,1,0,'captured',?)`).run(legacyKey, duksuaUrl, `${L.DUKSUA}:99`, 99, 99, start,
      'historical row', L.sha256('historical'), start);
  const legacyRow = db.prepare('select * from link_research where key=?').get(legacyKey);
  L.migrate(db);
  const backfilled = db.prepare('select * from link_research where key=?').get(legacyKey);
  assert.strictEqual(backfilled.links, JSON.stringify([duksuaUrl]));
  assert.deepStrictEqual({...backfilled, links: null}, legacyRow, 'the old URL-only key remains untouched history');
  const duksuaMessage = {...message, sender_id: '987654321', msg_id: 113,
    text: `@${L.BOT_USERNAME} please research this`, links: [duksuaUrl]};
  assert.strictEqual(L.queueLinkResearch(db, duksuaMessage, owner), 1);
  const duksuaKey = 'research:' + L.sha256(`${L.DUKSUA}\n${duksuaUrl}`);
  const duksuaRow = row(duksuaKey);
  assert.strictEqual(duksuaRow.msg_key, `${L.DUKSUA}:113`);
  assert.strictEqual(duksuaRow.reply_to, 113);
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, text: 'link but no bot mention', msg_id: 114}, owner), 0);
  db.prepare(`insert into stories(key,kind,title,first_ts,last_ts,alerted,tg_message_id,tg_chat_id)
    values('story:duksua-bot','story','Duksua bot answer',?,?,1,600,?)`).run(start, start, L.DUKSUA);
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, msg_id: 115, reply_to: 600}, owner), 0,
    'link research is suppressed for replies to a bot message in the request chat');
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, sender_id: L.OWN_BOT, msg_id: 114}, owner), 0);
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, sender_id: '1000000003', msg_id: 114}, owner), 0,
    'messages from a retired bot still count as our own');
  // The retired alert chat is no longer an ingress for either member research or owner replies.
  const forumMessage = {...duksuaMessage, chat_id: L.RETIRED_ALERT_CHAT, msg_id: 116};
  assert.strictEqual(L.queueLinkResearch(db, {...forumMessage, sender_id: '555555'}, owner), 0);
  assert.strictEqual(L.queueLinkResearch(db, {...forumMessage, sender_id: String(owner)}, owner), 0);
  assert.strictEqual(L.queueOwnerReply(db, {...forumMessage, sender_id: String(owner)}, owner), 0);
  assert.ok(L.isOwnBot('1000000003') && L.isOwnBot('1000000004') && L.isOwnBot('1000000002') && !L.isOwnBot('1000000001') && !L.isOwnBot(null));
  assert.ok(L.BOT_MENTION.test('@service_bot hi') && L.BOT_MENTION.test('@another_bot hi') && !L.BOT_MENTION.test('@service_bot_trend hi'));
  assert.strictEqual(L.BOT_USERNAME, 'service_bot');
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, sender_id: null, msg_id: 114}, owner), 0);
  assert.ok(L.KEY_RE.test(key)); assert.ok(!L.KEY_RE.test('research:' + 'A'.repeat(64))); assert.ok(!L.KEY_RE.test('research:abc'));
  assert.ok(L.KEY_RE.test(`reply:${L.DUKSUA}:113`));
  assert.ok(!L.KEY_RE.test('reply:113'));
  assert.throws(() => L.enqueueRender(db, out, {story_key: 'research:' + 'a'.repeat(64), text: 'unknown', research_revision: 1}), /revision/);
  assert.strictEqual(db.prepare("select count(*) n from stories where key=?").get('research:' + 'a'.repeat(64)).n, 0);
  assert.throws(() => L.enqueueRender(db, out, {story_key: key, text: 'missing revision'}), /revision/);
  const enqueue = (text, revision = row().revision, k = key) => L.enqueueRender(db, out, {story_key: k, text, research_revision: revision, release_epoch: '9'});
  enqueue('first result');
  assert.strictEqual(enqueue('first result').status, 'pending');
  const first = L.claimNext(db, out, key, {epoch: '9'});
  assert.strictEqual(first.status, 'claimed'); assert.strictEqual(first.claim.op, 'send');
  assert.strictEqual(first.claim.reply_to, 100); assert.strictEqual(first.claim.chat, L.DUKSUA); assert.strictEqual(first.claim.thread, null);
  assert.strictEqual(first.envelope.research_revision, 1);
  assert.strictEqual(queue({msg_id: 101, text: `@${L.BOT_USERNAME} new context`}), 1);
  assert.throws(() => enqueue('stale', 1), /revision/);
  L.complete(db, out, key, first.claim, {kind: 'sent', message_id: 500});
  assert.strictEqual(row().reply_revision, 0, 'an in-flight old success records ID but cannot acknowledge current revision');
  assert.strictEqual(row().reply_to, 100); assert.strictEqual(row().revision, 2);
  assert.strictEqual(enqueue('first result').status, 'unchanged');
  assert.strictEqual(row().reply_revision, 2);
  enqueue('second result');
  const second = L.claimNext(db, out, key, {epoch: '9'});
  assert.strictEqual(second.claim.op, 'edit'); assert.strictEqual(second.claim.message_id, 500);
  assert.strictEqual(second.claim.chat, L.DUKSUA); assert.strictEqual(second.claim.reply_to, undefined);
  L.complete(db, out, key, second.claim, {kind: 'not_modified'});
  assert.strictEqual(row().reply_revision, 2);
  enqueue('stale pending');
  queue({msg_id: 102});
  assert.strictEqual(L.claimNext(db, out, key, {epoch: '9'}).status, 'stale');
  assert.strictEqual(row().reply_revision, 2);
  assert.strictEqual(L.getDeliv(db, key).pending, null);
  enqueue('third result');
  const third = L.claimNext(db, out, key, {epoch: '9'});
  L.complete(db, out, key, third.claim, {kind: 'edited'});
  assert.strictEqual(row().reply_revision, 3);
  assert.strictEqual(L.complete(db, out, key, third.claim, {kind: 'edited'}).status, 'stale');
  db.prepare("update link_research set capture='Resource/Old.md',capture_commit='old',capture_sha256='old',status='captured' where key=?").run(key);
  queue({msg_id: 102, text: `@${L.BOT_USERNAME} changed text`});
  assert.strictEqual(row().revision, 4); assert.strictEqual(row().reply_revision, 3);
  assert.strictEqual(row().capture, null); assert.strictEqual(row().capture_commit, null); assert.strictEqual(row().capture_sha256, null);
  assert.strictEqual(row().reply_to, 100);
  db.prepare('update stories set tg_message_id=0 where key=?').run(key);
  assert.strictEqual(enqueue('third result').status, 'unchanged');
  assert.strictEqual(row().reply_revision, 3, 'unchanged cannot acknowledge an invalid delivered ID');
  db.prepare('update stories set tg_message_id=500 where key=?').run(key);
  // Existing spread thresholds and DUKSUA suppression still apply only to ordinary spread stories.
  db.exec('create table messages(chat_id text,msg_id integer,date integer,fwd_from text,sender_id text,grouped_id text)');
  // owner 2026-11-06: a forward (album photos included) asks nothing until the bot is tagged
  db.prepare("insert into messages(chat_id,msg_id,date,sender_id,grouped_id) values(?,?,?,?,'album1')").run(L.DUKSUA, 700, start, String(owner));
  const albumFwd = {peer: '-1000000000206', post: 2541};
  assert.strictEqual(queue({msg_id: 700, text: 'album caption', links: [], fwd: albumFwd, grouped_id: 'album1'}), 0,
    'an untagged forward asks nothing');
  db.prepare("insert into messages(chat_id,msg_id,date,sender_id,grouped_id) values(?,?,?,?,'album1')").run(L.DUKSUA, 701, start, String(owner));
  assert.strictEqual(queue({msg_id: 701, text: '', links: [], fwd: {...albumFwd, post: 2542}, grouped_id: 'album1'}), 0,
    'second photo of the same forwarded album asks nothing');
  db.exec("delete from messages");
  db.prepare("insert into stories(key,kind,duksua) values('story:spread','spread',0)").run();
  const addSpread = i => {
    db.prepare('insert into messages values(?,?,?,NULL,?,NULL)').run(String(i), i, start, '123456');
    db.prepare('insert into story_msgs values(?,?)').run(`${i}:${i}`, 'story:spread');
  };
  for (let i = 1; i <= 4; i++) addSpread(i);
  assert.strictEqual(L.stillEligible(db, 'story:spread'), false);
  addSpread(5); assert.strictEqual(L.stillEligible(db, 'story:spread'), true);
  db.prepare('insert into messages values(?,999,?,NULL,?,NULL)').run(L.DUKSUA, start, L.OWN_BOT);
  db.prepare('insert into story_msgs values(?,\'story:spread\')').run(`${L.DUKSUA}:999`);
  assert.strictEqual(L.stillEligible(db, 'story:spread'), true, 'bot replies in Duksua do not suppress trending');
  db.prepare('update messages set sender_id=\'123456\' where chat_id=? and msg_id=999').run(L.DUKSUA);
  assert.strictEqual(L.stillEligible(db, 'story:spread'), false);
  db.prepare('delete from story_msgs where msg_key=?').run(`${L.DUKSUA}:999`);
  db.prepare('update messages set sender_id=?,fwd_from=? where chat_id=? and msg_id=999')
    .run(L.OWN_BOT, JSON.stringify({peer: '1', post: 1}), L.DUKSUA);
  assert.strictEqual(L.stillEligible(db, 'story:spread'), true, 'bot-authored forwards in Duksua do not suppress trending');
  db.prepare('update messages set sender_id=\'123456\' where chat_id=? and msg_id=999').run(L.DUKSUA);
  assert.strictEqual(L.stillEligible(db, 'story:spread'), false);
  assert.strictEqual(L.stillEligible(db, key), true);
  // A trending alert goes to the owner DM; research replies above stay in the spread group.
  db.prepare('delete from messages where chat_id=?').run(L.DUKSUA);
  L.enqueueRender(db, out, {story_key: 'story:spread', text: '<b>[TG 트렌딩]</b> spread', release_epoch: '9'});
  const trend = L.claimNext(db, out, 'story:spread', {epoch: '9'});
  assert.strictEqual(trend.status, 'claimed'); assert.strictEqual(trend.claim.chat, L.OWNER); assert.strictEqual(trend.claim.thread, null);
  assert.strictEqual(trend.claim.reply_to, undefined);
  assert.deepStrictEqual(Object.keys(L.CONVO), [L.DUKSUA], 'only the spread group remains a research conversation');
  L.complete(db, out, 'story:spread', trend.claim, {kind: 'sent', message_id: 900});
  const legacyStoryKey = 'story:retired-destination';
  db.prepare(`insert into stories(key,kind,title,first_ts,last_ts,alerted,tg_message_id,tg_chat_id,last_render_sha)
    values(?,'spread','historic alert',?,?,1,901,?,'old-render')`).run(legacyStoryKey, start, start, L.RETIRED_ALERT_CHAT);
  const legacyBefore = db.prepare('select tg_message_id,tg_chat_id,last_render_sha,edit_dead from stories where key=?').get(legacyStoryKey);
  assert.strictEqual(L.enqueueRender(db, out, {story_key: legacyStoryKey, text: 'changed render'}).status, 'retired-destination');
  assert.strictEqual(L.claimNext(db, out, legacyStoryKey, {epoch: '9'}).status, 'retired-destination');
  assert.deepStrictEqual(db.prepare('select tg_message_id,tg_chat_id,last_render_sha,edit_dead from stories where key=?').get(legacyStoryKey), legacyBefore,
    'historical destination and message identity remain unchanged');
  const legacyPlaceholderKey = 'research:' + 'f'.repeat(64);
  db.prepare("insert into link_research(key,status) values(?,'skipped')").run(legacyPlaceholderKey);
  db.prepare(`insert into stories(key,kind,first_ts,last_ts,alerted,tg_message_id,tg_chat_id,placeholder_message,edit_dead)
    values(?,'research',?,?,1,902,?,902,0)`).run(legacyPlaceholderKey, start, start, L.RETIRED_ALERT_CHAT);
  assert.strictEqual(L.enqueueRender(db, out, {story_key: legacyPlaceholderKey, text: 'replacement', research_revision: 1}).status, 'retired-destination');
  assert.strictEqual(db.prepare('select last_ts from stories where key=?').get(legacyPlaceholderKey).last_ts, start,
    'historical research delivery is not rewritten by a pending render');
  assert.strictEqual(L.hasLeftoverPlaceholders(db), false);
  assert.deepStrictEqual(L.leftoverPlaceholders(db), []);
  assert.strictEqual(db.prepare('select edit_dead from stories where key=?').get(legacyPlaceholderKey).edit_dead, 0,
    'historical placeholder is not marked dead or deleted');
  // an alert already posted in 확산 그룹 is detached at migration and re-sent once to the owner
  db.prepare("update stories set tg_chat_id=? where key='story:spread'").run(L.DUKSUA);
  L.migrate(db);
  assert.strictEqual(db.prepare("select tg_message_id from stories where key='story:spread'").get().tg_message_id, null);
  assert.notStrictEqual(db.prepare('select tg_chat_id from stories where key=?').get(key).tg_chat_id, null, 'a research reply stays attached');
  const makeRequest = (id, url) => {
    queue({msg_id: id, links: [url]}); return 'research:' + L.sha256(`${L.DUKSUA}\n${url}`);
  };
  const uncertain = makeRequest(200, 'https://example.org/uncertain');
  enqueue('uncertain result', 1, uncertain);
  const uc = L.claimNext(db, out, uncertain, {epoch: '9'});
  L.complete(db, out, uncertain, uc.claim, {kind: 'uncertain', reason: 'timeout'});
  assert.strictEqual(enqueue('updated', 1, uncertain).status, 'delivery-uncertain');
  assert.strictEqual(L.claimNext(db, out, uncertain, {epoch: '9'}).status, 'delivery-uncertain');
  const dead = makeRequest(201, 'https://example.org/dead');
  enqueue('dead result', 1, dead);
  const dc = L.claimNext(db, out, dead, {epoch: '9'});
  L.complete(db, out, dead, dc.claim, {kind: 'sent', message_id: 501});
  enqueue('dead edit', 1, dead);
  const de = L.claimNext(db, out, dead, {epoch: '9'});
  L.complete(db, out, dead, de.claim, {kind: 'dead', reason: 'deleted'});
  assert.strictEqual(enqueue('replacement forbidden', 1, dead).status, 'edit-dead');
  assert.strictEqual(row(dead).reply_to, 201);

  // Run the actual CLI with a localized ledger and a fake transport, never a live Telegram request.
  const preload = path.join(base, 'preload.js'), calls = path.join(base, 'calls.jsonl');
  fs.writeFileSync(path.join(alert, '.bot_token'), 'test-only');
  process.env.SEND_TOKEN_FILE = path.join(alert, '.bot_token');
  fs.writeFileSync(preload, `const fs = require('fs');
const L = require(${JSON.stringify(ledgerPath)});
if (process.env.TEST_ADMIT === '1') L.releaseAdmission = () => ({ok:true,epoch:'9'});
global.fetch = async (url, options) => {
  fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify({url, body:JSON.parse(options.body)})+'\\n');
  return {status:200,json:async()=>({ok:true,result:{message_id:Number(process.env.TEST_MESSAGE_ID || '700')}})};
};
`);
  const clearCalls = () => { try { fs.unlinkSync(calls); } catch (error) { if (error.code !== 'ENOENT') throw error; } };
  const readCalls = () => fs.existsSync(calls) ? fs.readFileSync(calls, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) : [];
  const runSend = (args, admitted = true, text = 'safe research reply', messageId = 700) => spawnSync(process.execPath, ['-r', preload, sendPath, ...args], {
    cwd: ROOT, encoding: 'utf8', input: text, env: {...process.env, TEST_ADMIT: admitted ? '1' : '0', TEST_MESSAGE_ID: String(messageId), TRENDING_LEASE: '0'},
  });
  const sendKey = makeRequest(300, 'https://example.org/cli');
  assert.strictEqual(runSend(['msg', '--story', sendKey]).status, 2);
  assert.strictEqual(runSend(['msg', '--story', sendKey, '--revision', '1'], false).status, 75);
  assert.strictEqual(fs.existsSync(calls), false);
  assert.strictEqual(runSend(['msg', '--story', sendKey, '--revision', '2']).status, 1);
  assert.strictEqual(fs.existsSync(calls), false);
  let sent = runSend(['msg', '--story', sendKey, '--revision', '1']);
  assert.strictEqual(sent.status, 0, sent.stderr);
  const firstBody = JSON.parse(fs.readFileSync(calls, 'utf8').trim()).body;
  assert.deepStrictEqual(firstBody.reply_parameters, {message_id: 300});
  assert.strictEqual(firstBody.chat_id, L.DUKSUA); assert.strictEqual(firstBody.message_thread_id, undefined);
  assert.strictEqual(Object.hasOwn(firstBody.reply_parameters, 'allow_sending_without_reply'), false);
  sent = runSend(['edit', '--story', sendKey, '--revision', '1'], true, 'edited research');
  assert.strictEqual(sent.status, 0, sent.stderr);
  const callList = fs.readFileSync(calls, 'utf8').trim().split('\n').map(JSON.parse);
  assert.strictEqual(callList.length, 2); assert.ok(callList[1].url.endsWith('/editMessageText'));
  // answered (gajae-way research, 2026-10-29): only after the keyed reply was delivered, never with a capture
  const mark = (...args) => spawnSync(process.execPath, [ledgerPath, 'research-mark', ...args], {encoding: 'utf8'});
  assert.strictEqual(mark(sendKey, 'answered', 'reply only', '--revision', '2').status, 2, 'stale revision refused');
  assert.strictEqual(mark(sendKey, 'answered', 'reply only', 'Resource/x.md', '--revision', '1').status, 2, 'no capture with answered');
  const answered = mark(sendKey, 'answered', 'reply only', '--revision', '1');
  assert.strictEqual(answered.status, 0, answered.stderr);
  assert.strictEqual(db.prepare('select status from link_research where key=?').get(sendKey).status, 'answered');
  assert.strictEqual(spawnSync(process.execPath, [ledgerPath, 'mark', `${L.DUKSUA}:1`, 'answered', 'x'], {encoding: 'utf8'}).status, 2,
    'Duksua capture items have no answered status');
  assert.strictEqual(callList[1].body.message_id, 700); assert.strictEqual(callList[1].body.reply_parameters, undefined);
  sent = runSend(['msg', '--story', sendKey, '--revision', '1'], true, 'edited research');
  assert.strictEqual(sent.status, 0, sent.stderr);
  assert.strictEqual(readCalls().length, 2);

  const sendUrl = 'https://example.org/duksua-send';
  const sendMessage = {...duksuaMessage, msg_id: 301, text: `@${L.BOT_USERNAME} research this`, links: [sendUrl]};
  assert.strictEqual(L.queueLinkResearch(db, sendMessage, owner), 1);
  const duksuaSendKey = 'research:' + L.sha256(`${L.DUKSUA}\n${sendUrl}`);
  sent = runSend(['msg', '--story', duksuaSendKey, '--revision', '1']);
  assert.strictEqual(sent.status, 0, sent.stderr);
  let duCalls = fs.readFileSync(calls, 'utf8').trim().split('\n').map(JSON.parse);
  const duFirst = duCalls[duCalls.length - 1].body;
  assert.strictEqual(duFirst.chat_id, L.DUKSUA);
  assert.strictEqual(duFirst.message_thread_id, undefined);
  assert.deepStrictEqual(duFirst.reply_parameters, {message_id: 301});
  sent = runSend(['edit', '--story', duksuaSendKey, '--revision', '1'], true, 'edited Duksua research');
  assert.strictEqual(sent.status, 0, sent.stderr);
  duCalls = fs.readFileSync(calls, 'utf8').trim().split('\n').map(JSON.parse);
  assert.strictEqual(duCalls[duCalls.length - 1].body.chat_id, L.DUKSUA);
  assert.strictEqual(duCalls[duCalls.length - 1].body.message_thread_id, undefined);
  assert.strictEqual(duCalls[duCalls.length - 1].body.message_id, 700);

  const duksuaReplaceUrl = 'https://example.org/duksua-placeholder';
  const duksuaReplaceMessage = {...duksuaMessage, msg_id: 302, links: [duksuaReplaceUrl]};
  assert.strictEqual(L.queueLinkResearch(db, duksuaReplaceMessage, owner), 1);
  const duksuaReplaceKey = 'research:' + L.sha256(`${L.DUKSUA}\n${duksuaReplaceUrl}`);
  assert.strictEqual(L.enqueueRender(db, out, {story_key: duksuaReplaceKey, text: 'research in progress', research_revision: 1, placeholder: true}).status, 'queued');
  clearCalls();
  sent = runSend(['flush'], true, '', 701);
  assert.strictEqual(sent.status, 0, sent.stderr);
  let replaceCalls = readCalls();
  assert.strictEqual(replaceCalls.length, 1);
  assert.strictEqual(replaceCalls[0].body.chat_id, L.DUKSUA);
  assert.strictEqual(replaceCalls[0].body.message_thread_id, undefined);
  assert.deepStrictEqual(replaceCalls[0].body.reply_parameters, {message_id: 302});
  assert.strictEqual(replaceCalls[0].body.disable_notification, false);
  assert.deepStrictEqual(db.prepare('select tg_message_id,placeholder_message from stories where key=?').get(duksuaReplaceKey),
    {tg_message_id: 701, placeholder_message: 701});
  sent = runSend(['msg', '--story', duksuaReplaceKey, '--revision', '1'], true, 'Duksua research answer', 702);
  assert.strictEqual(sent.status, 0, sent.stderr);
  replaceCalls = readCalls();
  assert.strictEqual(replaceCalls.length, 3);
  assert.strictEqual(replaceCalls[1].url.endsWith('/sendMessage'), true);
  assert.strictEqual(replaceCalls[1].body.chat_id, L.DUKSUA);
  assert.strictEqual(replaceCalls[1].body.message_thread_id, undefined);
  assert.deepStrictEqual(replaceCalls[1].body.reply_parameters, {message_id: 302});
  assert.strictEqual(replaceCalls[1].body.disable_notification, false);
  assert.strictEqual(replaceCalls[2].url.endsWith('/deleteMessage'), true);
  assert.deepStrictEqual(replaceCalls[2].body, {chat_id: L.DUKSUA, message_id: 701});
  assert.deepStrictEqual(db.prepare('select tg_message_id,placeholder_message from stories where key=?').get(duksuaReplaceKey),
    {tg_message_id: 702, placeholder_message: null});
  assert.strictEqual(row(duksuaReplaceKey).reply_revision, 1);

  // a request closed without an answer (skipped) has its Working… note removed on the next flush, once
  const skipUrl = 'https://example.org/duksua-skipped';
  assert.strictEqual(L.queueLinkResearch(db, {...duksuaMessage, msg_id: 303, links: [skipUrl]}, owner), 1);
  const skipKey = 'research:' + L.sha256(`${L.DUKSUA}\n${skipUrl}`);
  assert.strictEqual(L.enqueueRender(db, out, {story_key: skipKey, text: 'research in progress', research_revision: 1, placeholder: true}).status, 'queued');
  assert.strictEqual(runSend(['flush'], true, '', 703).status, 0);
  db.prepare("update link_research set status='skipped', reason='owner pass' where key=?").run(skipKey);
  clearCalls();
  sent = runSend(['flush'], true, '', 704);
  assert.strictEqual(sent.status, 0, sent.stderr);
  assert.deepStrictEqual(readCalls().map(c => [c.url.split('/').pop(), c.body.message_id]), [['deleteMessage', 703]]);
  assert.strictEqual(db.prepare('select edit_dead from stories where key=?').get(skipKey).edit_dead, 1);
  clearCalls();
  assert.strictEqual(runSend(['flush'], true, '', 705).status, 0);
  assert.strictEqual(readCalls().length, 0, 'a removed note is not deleted twice');
  db.close();
  console.log('research ledger scenarios passed');
} finally {
  fs.rmSync(base, {recursive: true, force: true});
}
