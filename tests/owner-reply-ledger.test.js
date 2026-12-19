'use strict';

const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const {spawnSync} = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const RUN = '01a14d38-3828-738a-b68f-68b33aebb93f';
const SCRATCH = path.join(ROOT, '.gjc/evidence/trending', RUN, 'scratch-owner-reply');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const D = require(BS);
const SOURCE = path.join(ROOT, 'oci/tg/alert/ledger.js');
const SEND_SOURCE = path.join(ROOT, 'oci/tg/alert/send.js');
const VAULT_SOURCE = '/home/ubuntu/quartz-site/vault';

fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'ledger-'));
try {
  const tg = path.join(base, 'tg'), alert = path.join(tg, 'alert'), data = path.join(tg, 'data');
  fs.mkdirSync(alert, {recursive: true}); fs.mkdirSync(data, {recursive: true});

  const bare = path.join(base, 'vault-remote.git');
  const seed = path.join(base, 'vault-seed');
  const vault = path.join(base, 'vault-clone');
  const git = (...args) => {
    const result = spawnSync('git', args, {cwd: ROOT, encoding: 'utf8'});
    assert.strictEqual(result.status, 0, `${args.join(' ')}\n${result.stdout}\n${result.stderr}`);
    return result.stdout.trim();
  };
  const gitAt = (cwd, ...args) => git('-C', cwd, ...args);
  git('init', '--quiet', '--bare', '--initial-branch=main', bare);
  fs.mkdirSync(seed);
  git('init', '--quiet', '--initial-branch=main', seed);
  gitAt(seed, 'config', 'user.name', 'Owner reply ledger test');
  gitAt(seed, 'config', 'user.email', 'owner-reply-ledger@example.invalid');
  fs.writeFileSync(path.join(seed, 'README.md'), 'test vault\n');
  gitAt(seed, 'add', 'README.md');
  gitAt(seed, 'commit', '--quiet', '-m', 'initialize test vault');
  gitAt(seed, 'remote', 'add', 'origin', bare);
  gitAt(seed, 'push', '--quiet', '-u', 'origin', 'main');
  git('clone', '--quiet', bare, vault);
  gitAt(vault, 'config', 'user.name', 'Owner reply ledger test');
  gitAt(vault, 'config', 'user.email', 'owner-reply-ledger@example.invalid');
  gitAt(vault, 'remote', 'set-head', 'origin', 'main');

  const localize = source => source
    .split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS)
    .split('/workspace/tg').join(tg)
    .split(VAULT_SOURCE).join(vault);
  const ledger = path.join(alert, 'ledger.js'), send = path.join(alert, 'send.js');
  fs.writeFileSync(ledger, localize(fs.readFileSync(SOURCE, 'utf8')));
  fs.writeFileSync(send, localize(fs.readFileSync(SEND_SOURCE, 'utf8')));

  const dbPath = path.join(data, 'tg.db');
  const db = new D(dbPath);
  db.exec('create table messages(chat_id text,msg_id integer,sender_id text,date integer,text text,links text,reply_to integer,fwd_from text,grouped_id text)');
  db.close();
  const L = require(ledger), live = L.openDb(), out = path.join(alert, 'outbox');
  fs.mkdirSync(out);
  L.migrate(live);
  const initialized = Number(live.prepare("select v from alertd_state where k='owner_replies_start'").get().v);
  assert.ok(Math.abs(initialized - Math.floor(Date.now() / 1000)) < 5);
  const ownerStart = initialized - 60;
  live.prepare("update alertd_state set v=? where k='owner_replies_start'").run(String(ownerStart));
  L.migrate(live);
  assert.strictEqual(Number(live.prepare("select v from alertd_state where k='owner_replies_start'").get().v), ownerStart);
  const storyColumns = live.prepare('pragma table_info(stories)').all().map(column => column.name);
  assert.ok(storyColumns.includes('placeholder_message'));
  assert.strictEqual(storyColumns.filter(name => name === 'placeholder_message').length, 1);
  assert.deepStrictEqual(live.prepare('pragma table_info(owner_replies)').all().map(column => column.name),
    ['key', 'msg_key', 'msg_id', 'target_id', 'date', 'text', 'links', 'source_sha', 'revision', 'reply_revision', 'status',
      'reason', 'root_kind', 'root_key', 'capture', 'capture_commit', 'capture_sha256', 'sent_ts', 'updated']);

  const owner = 123456;
  const replyKey = (msgId, chatId = L.DUKSUA) => `reply:${chatId}:${msgId}`;
  const rootKey = 'research:' + L.sha256('https://example.org/root-research');
  const question = (msgId, replyTo, changes = {}) => ({chat_id: L.DUKSUA,
    sender_id: owner, msg_id: msgId, date: ownerStart, text: `owner question ${msgId}`, links: [], reply_to: replyTo, ...changes});
  const memberMessage = (msgId, replyTo, changes = {}) => ({chat_id: L.DUKSUA, sender_id: '987654321', msg_id: msgId,
    date: ownerStart, text: `@${L.BOT_USERNAME} question ${msgId}`, links: [], reply_to: replyTo, ...changes});
  const putStory = (key, kind, messageId, chatId = L.DUKSUA) => live.prepare(`insert into stories
    (key,kind,title,first_ts,last_ts,alerted,tg_message_id,tg_chat_id) values(?,?,?,?,?,1,?,?)`)
    .run(key, kind, 'Bot response', ownerStart, ownerStart, messageId, chatId);
  const putMessage = (msgId, senderId, chatId = L.DUKSUA, replyTo = null, text = 'stored message') =>
    live.prepare('insert into messages(chat_id,msg_id,sender_id,date,text,reply_to) values(?,?,?,?,?,?)')
      .run(chatId, msgId, senderId == null ? null : String(senderId), ownerStart, text, replyTo);
  const row = key => live.prepare('select * from owner_replies where key=?').get(key);
  const putUnresolvedReply = (msgId, targetId, date = ownerStart) => live.prepare(`insert into owner_replies
    (key,msg_key,msg_id,target_id,date,text,links,source_sha,revision,reply_revision,status,root_kind,root_key,updated)
    values(?,?,?,?,?,?,?,?,1,0,'unresolved','unkeyed',NULL,?)`)
    .run(replyKey(msgId), `${L.DUKSUA}:${msgId}`, msgId, targetId, date, 'legacy unresolved reply', '[]',
      L.sha256(`legacy-${msgId}`), date);

  putStory(rootKey, 'research', 600);
  putMessage(601, '1000000003');
  putMessage(602, 912345);
  assert.strictEqual(L.isBotReplyTarget(live, L.DUKSUA, 600), true);
  assert.strictEqual(L.isBotReplyTarget(live, L.DUKSUA, 601), true);
  assert.strictEqual(L.isBotReplyTarget(live, L.DUKSUA, 602), false);

  assert.strictEqual(L.queueOwnerReply(live, question(90, 600, {date: ownerStart - 1}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, question(90, 600), undefined), 0);
  assert.strictEqual(L.queueOwnerReply(live, question(90, 600, {sender_id: 0}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, question(90, 999), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, question(90, 600, {text: ' ', links: []}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, question(91, 602), owner), 0);
  assert.strictEqual(row(replyKey(91)), undefined);

  assert.strictEqual(L.queueOwnerReply(live, question(101, 600, {links: ['https://example.org/answer']}), owner), 1);
  assert.strictEqual(row(replyKey(101)).status, 'pending');
  assert.strictEqual(row(replyKey(101)).root_kind, 'research');
  assert.strictEqual(row(replyKey(101)).root_key, rootKey);
  assert.deepStrictEqual(JSON.parse(row(replyKey(101)).links), ['https://example.org/answer']);
  assert.strictEqual(L.queueOwnerReply(live, question(102, 601), owner), 1);
  assert.strictEqual(row(replyKey(102)).root_kind, 'unkeyed');

  putUnresolvedReply(103, 903);
  assert.strictEqual(row(replyKey(103)).status, 'unresolved');
  assert.strictEqual(L.resolveOwnerReplies(live, Math.floor(Date.now() / 1000)), 0);
  putMessage(903, '1000000003');
  assert.strictEqual(L.resolveOwnerReplies(live, Math.floor(Date.now() / 1000)), 1);
  assert.strictEqual(row(replyKey(103)).status, 'pending');
  assert.strictEqual(row(replyKey(103)).root_kind, 'unkeyed');
  putUnresolvedReply(107, 905);
  putMessage(905, 987654);
  assert.strictEqual(L.resolveOwnerReplies(live, Math.floor(Date.now() / 1000)), 1);
  assert.strictEqual(row(replyKey(107)).status, 'ignored');
  assert.strictEqual(row(replyKey(107)).reason, 'not a bot message');

  live.prepare(`insert into owner_replies(key,msg_key,msg_id,target_id,date,text,links,source_sha,revision,reply_revision,
    status,root_kind,root_key,updated) values(?,?,?,?,?,?,?,?,1,1,'sent','research',?,?)`)
    .run(replyKey(220), `${L.DUKSUA}:220`, 220, 600, ownerStart, 'prior owner question', '[]', L.sha256('prior'), rootKey, ownerStart);
  putStory(replyKey(220), 'reply', 620);
  assert.strictEqual(L.queueOwnerReply(live, question(104, 620), owner), 1);
  assert.strictEqual(row(replyKey(104)).root_kind, 'research');
  assert.strictEqual(row(replyKey(104)).root_key, rootKey);

  assert.strictEqual(L.queueOwnerReply(live, question(105, 600, {text: 'first version'}), owner), 1);
  live.prepare("update owner_replies set status='appended',reply_revision=1,capture='Resource/Old.md',capture_commit='old',capture_sha256='old' where key=?").run(replyKey(105));
  assert.strictEqual(L.queueOwnerReply(live, question(105, 600, {text: 'edited version'}), owner), 1);
  assert.strictEqual(row(replyKey(105)).revision, 2);
  assert.strictEqual(row(replyKey(105)).reply_revision, 1);
  assert.strictEqual(row(replyKey(105)).status, 'pending');
  assert.strictEqual(row(replyKey(105)).capture, null);
  assert.strictEqual(row(replyKey(105)).capture_commit, null);
  assert.strictEqual(row(replyKey(105)).capture_sha256, null);
  assert.strictEqual(L.queueOwnerReply(live, question(105, 600, {text: 'edited version'}), owner), 0);

  const expiryNow = Math.floor(Date.now() / 1000);
  const expiredDate = expiryNow - 901;
  putUnresolvedReply(106, 904, expiredDate);
  assert.strictEqual(L.resolveOwnerReplies(live, expiredDate + 899), 0);
  assert.strictEqual(row(replyKey(106)).status, 'unresolved');
  assert.strictEqual(L.resolveOwnerReplies(live, expiredDate + 900), 1);
  assert.strictEqual(row(replyKey(106)).status, 'ignored');
  assert.strictEqual(row(replyKey(106)).reason, 'target not found');
  const duRootKey = 'research:' + L.sha256(`${L.DUKSUA}\nhttps://example.org/duksua-root`);
  putStory(duRootKey, 'research', 650, L.DUKSUA);
  putMessage(651, '777777', L.DUKSUA);
  assert.strictEqual(L.isBotReplyTarget(live, L.DUKSUA, 650), true);
  assert.strictEqual(L.isBotReplyTarget(live, L.DUKSUA, 651), false);
  const duUnresolvedKey = replyKey(2000, L.DUKSUA);
  live.prepare(`insert into owner_replies(key,msg_key,msg_id,target_id,date,text,links,source_sha,revision,reply_revision,
    status,root_kind,root_key,updated) values(?,?,?,?,?,?,?,?,1,0,'unresolved','unkeyed',NULL,?)`)
    .run(duUnresolvedKey, `${L.DUKSUA}:2000`, 2000, 653, ownerStart, 'late Duksua target', '[]', L.sha256('late'), ownerStart);
  assert.strictEqual(L.resolveOwnerReplies(live, Math.floor(Date.now() / 1000)), 0);
  putMessage(653, L.OWN_BOT, L.DUKSUA);
  assert.strictEqual(L.resolveOwnerReplies(live, Math.floor(Date.now() / 1000)), 1);
  assert.strictEqual(row(duUnresolvedKey).status, 'pending');
  assert.strictEqual(row(duUnresolvedKey).root_kind, 'unkeyed');
  const duNoTarget = memberMessage(2001, null);
  const duNoTargetKey = replyKey(2001, L.DUKSUA);
  assert.strictEqual(L.queueOwnerReply(live, duNoTarget, owner), 1);
  assert.strictEqual(row(duNoTargetKey).status, 'pending');
  assert.strictEqual(row(duNoTargetKey).root_kind, 'question');
  assert.strictEqual(row(duNoTargetKey).root_key, null);
  assert.strictEqual(row(duNoTargetKey).target_id, null);
  const duTargetKey = replyKey(2002, L.DUKSUA);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2002, 651), owner), 1);
  assert.strictEqual(row(duTargetKey).root_kind, 'question');
  assert.strictEqual(row(duTargetKey).target_id, 651);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2003, null, {text: 'ordinary message'}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2004, 651, {text: `@${L.BOT_USERNAME} link`, links: ['https://example.org/link']}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2005, 650, {text: 'bot conversation'}), owner), 1);
  assert.strictEqual(row(replyKey(2005, L.DUKSUA)).root_kind, 'research');
  assert.strictEqual(row(replyKey(2005, L.DUKSUA)).root_key, duRootKey);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2006, null, {sender_id: L.OWN_BOT}), owner), 0);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2007, null, {sender_id: null}), owner), 0);
  const memberReplyKey = replyKey(2008);
  assert.strictEqual(L.queueOwnerReply(live, question(2008, 600,
    {sender_id: '777777', text: `@${L.BOT_USERNAME} question`}), owner), 1,
  'ordinary Duksua members may submit questions');
  assert.strictEqual(row(memberReplyKey).status, 'pending');
  assert.strictEqual(row(memberReplyKey).root_key, rootKey);
  assert.ok(L.KEY_RE.test(duNoTargetKey));
  assert.ok(!L.KEY_RE.test('reply:2001'));

  const storedDate = Math.floor(Date.now() / 1000);
  const storeDuksua = (msgId, sender, text, links = [], replyTo = null) => live.prepare(`insert into messages
    (chat_id,msg_id,sender_id,date,text,links,reply_to) values(?,?,?,?,?,?,?)`)
    .run(L.DUKSUA, msgId, sender, storedDate, text, JSON.stringify(links), replyTo);
  storeDuksua(2010, '888888', `@${L.BOT_USERNAME} research stored link`, ['https://example.org/stored'], null);
  assert.strictEqual(L.queueStoredMessage(live, L.DUKSUA, 2010, owner), 1);
  const storedResearchKey = 'research:' + L.sha256(`${L.DUKSUA}\nhttps://example.org/stored`);
  assert.ok(live.prepare('select 1 from link_research where key=? and msg_key=?').get(storedResearchKey, `${L.DUKSUA}:2010`));
  storeDuksua(2011, '888888', `@${L.BOT_USERNAME} stored question`);
  assert.strictEqual(L.queueStoredMessage(live, L.DUKSUA, 2011, owner), 1);
  assert.strictEqual(row(replyKey(2011, L.DUKSUA)).root_kind, 'question');
  storeDuksua(2012, '888888', `@${L.BOT_USERNAME} link reply`, ['https://example.org/skipped'], 650);
  assert.strictEqual(L.queueStoredMessage(live, L.DUKSUA, 2012, owner), 1,
    'replay keeps a bot reply in the conversation and skips link research');
  assert.strictEqual(row(replyKey(2012, L.DUKSUA)).root_key, duRootKey);
  assert.strictEqual(live.prepare("select count(*) n from link_research where url='https://example.org/skipped'").get().n, 0);
  assert.strictEqual(L.queueStoredMessage(live, '-1000000000001', 2010, owner), 0);

  const calls = path.join(base, 'telegram-calls.jsonl');
  fs.writeFileSync(path.join(alert, '.bot_token'), 'test-only');
  process.env.SEND_TOKEN_FILE = path.join(alert, '.bot_token');
  const preload = path.join(base, 'preload.js');
  fs.writeFileSync(preload, `const fs = require('fs');
const L = require(${JSON.stringify(ledger)});
L.releaseAdmission = () => ({ok:true,epoch:'9'});
global.fetch = async (url, options) => {
  const call = {url, body:JSON.parse(options.body)};
  fs.appendFileSync(process.env.TEST_CALLS, JSON.stringify(call)+'\\n');
  const count = fs.readFileSync(process.env.TEST_CALLS, 'utf8').trim().split('\\n').length;
  if (process.env.TEST_FETCH === 'delete-fail' && url.endsWith('/deleteMessage'))
    return {status:400,json:async()=>({ok:false,description:'Bad Request: message to delete not found'})};
  if (process.env.TEST_FETCH === 'deleted' && count === 1)
    return {status:400,json:async()=>({ok:false,description:'Bad Request: message to be replied not found'})};
  if (process.env.TEST_FETCH === 'connect') {
    const errors = [Object.assign(new Error('timeout'),{code:'ETIMEDOUT',syscall:'connect'}),
      Object.assign(new Error('unreachable'),{code:'EHOSTUNREACH',syscall:'connect'})];
    const cause = new AggregateError(errors,'autoselect failed'); cause.code = 'ETIMEDOUT';
    throw new TypeError('fetch failed',{cause});
  }
  if (process.env.TEST_FETCH === 'reset') {
    const cause = Object.assign(new Error('socket reset'),{code:'ECONNRESET',syscall:'read'});
    throw new TypeError('fetch failed',{cause});
  }
  return {status:200,json:async()=>({ok:true,result:{message_id:Number(process.env.TEST_MESSAGE_ID || '700')}})};
};
`);
  const clearCalls = () => { try { fs.unlinkSync(calls); } catch (error) { if (error.code !== 'ENOENT') throw error; } };
  const readCalls = () => fs.existsSync(calls) ? fs.readFileSync(calls, 'utf8').trim().split('\n').filter(Boolean).map(JSON.parse) : [];
  const runSend = (args, fetchMode = 'success', text = 'owner reply answer', messageId = 700) => spawnSync(process.execPath,
    ['-r', preload, send, ...args], {cwd: ROOT, encoding: 'utf8', input: text,
      env: {...process.env, TEST_CALLS: calls, TEST_FETCH: fetchMode, TEST_MESSAGE_ID: String(messageId), TRENDING_LEASE: '0'}});
  const runLedger = (args, input) => spawnSync(process.execPath, [ledger, ...args], {cwd: ROOT, encoding: 'utf8', input});
  const sendKey = replyKey(300);
  assert.strictEqual(L.queueOwnerReply(live, question(300, 600), owner), 1);
  clearCalls();
  let sent = runSend(['msg', '--story', sendKey, '--revision', '1'], 'success', 'first answer');
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  let sentCalls = readCalls();
  assert.strictEqual(sentCalls.length, 1);
  assert.strictEqual(sentCalls[0].url.endsWith('/sendMessage'), true);
  assert.strictEqual(sentCalls[0].body.chat_id, L.DUKSUA);
  assert.strictEqual(sentCalls[0].body.message_thread_id, undefined);
  assert.deepStrictEqual(sentCalls[0].body.reply_parameters, {message_id: 300});
  assert.strictEqual(row(sendKey).reply_revision, 1);

  sent = runSend(['msg', '--story', sendKey, '--revision', '1'], 'success', 'first answer');
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  assert.strictEqual(readCalls().length, 1, 'identical render made no Telegram call');
  sent = runSend(['edit', '--story', sendKey, '--revision', '1'], 'success', 'edited answer');
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  sentCalls = readCalls();
  assert.strictEqual(sentCalls.length, 2);
  assert.strictEqual(sentCalls[1].url.endsWith('/editMessageText'), true);
  assert.strictEqual(sentCalls[1].body.message_id, 700);
  assert.strictEqual(sentCalls[1].body.reply_parameters, undefined);

  assert.strictEqual(L.queueOwnerReply(live, question(300, 600, {text: 'edited owner question'}), owner), 1);
  assert.strictEqual(row(sendKey).revision, 2);
  assert.strictEqual(row(sendKey).reply_revision, 1);
  sent = runSend(['msg', '--story', sendKey, '--revision', '1'], 'success', 'stale answer');
  assert.notStrictEqual(sent.status, 0);
  assert.strictEqual(readCalls().length, 2, 'stale revision made no Telegram call');
  sent = runSend(['msg', '--story', sendKey, '--revision', '2'], 'success', 'answer for edited question');
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  sentCalls = readCalls();
  assert.strictEqual(sentCalls.length, 3);
  assert.strictEqual(sentCalls[2].url.endsWith('/editMessageText'), true);
  assert.strictEqual(sentCalls[2].body.message_id, 700);
  assert.strictEqual(row(sendKey).reply_revision, 2);

  const deletedKey = replyKey(310);
  assert.strictEqual(L.queueOwnerReply(live, question(310, 600), owner), 1);
  clearCalls();
  sent = runSend(['msg', '--story', deletedKey, '--revision', '1'], 'deleted', 'deleted target answer', 710);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  const deletedCalls = readCalls();
  assert.strictEqual(deletedCalls.length, 2);
  assert.deepStrictEqual(deletedCalls[0].body.reply_parameters, {message_id: 310});
  assert.strictEqual(deletedCalls[1].body.reply_parameters, undefined);
  assert.strictEqual(deletedCalls[1].url.endsWith('/sendMessage'), true);

  const connectKey = replyKey(320);
  assert.strictEqual(L.queueOwnerReply(live, question(320, 600), owner), 1);
  clearCalls();
  sent = runSend(['msg', '--story', connectKey, '--revision', '1'], 'connect');
  assert.strictEqual(sent.status, 3);
  assert.strictEqual(readCalls().length, 1);
  let delivery = L.getDeliv(live, connectKey);
  assert.strictEqual(delivery.uncertain, false);
  assert.ok(delivery.pending);
  assert.strictEqual(delivery.claim, null);
  sent = runSend(['msg', '--story', connectKey, '--revision', '1'], 'success', 'owner reply answer', 720);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  assert.strictEqual(readCalls().length, 2);
  assert.strictEqual(row(connectKey).reply_revision, 1);

  const resetKey = replyKey(321);
  assert.strictEqual(L.queueOwnerReply(live, question(321, 600), owner), 1);
  clearCalls();
  sent = runSend(['msg', '--story', resetKey, '--revision', '1'], 'reset');
  assert.strictEqual(sent.status, 4);
  assert.strictEqual(L.getDeliv(live, resetKey).uncertain, true);
  assert.strictEqual(readCalls().length, 1);
  sent = runSend(['msg', '--story', resetKey, '--revision', '1'], 'success');
  assert.strictEqual(sent.status, 4);
  assert.strictEqual(readCalls().length, 1, 'uncertain first send was not retried');

  const duksuaKey = replyKey(2400, L.DUKSUA);
  assert.strictEqual(L.queueOwnerReply(live, memberMessage(2400, 650, {text: 'member follow-up'}), owner), 1);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: duksuaKey, text: 'in progress', research_revision: 1, placeholder: true}).status, 'queued');
  clearCalls();
  sent = runSend(['flush'], 'success', '', 740);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  const duPlaceholder = readCalls()[0];
  assert.strictEqual(duPlaceholder.body.chat_id, L.DUKSUA);
  assert.strictEqual(duPlaceholder.body.message_thread_id, undefined);
  assert.deepStrictEqual(duPlaceholder.body.reply_parameters, {message_id: 2400});
  assert.strictEqual(duPlaceholder.body.disable_notification, false);
  clearCalls();
  sent = runSend(['msg', '--story', duksuaKey, '--revision', '1'], 'deleted', 'Duksua answer', 741);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  const duCalls = readCalls();
  assert.strictEqual(duCalls.length, 3);
  assert.strictEqual(duCalls[0].url.endsWith('/sendMessage'), true);
  assert.strictEqual(duCalls[0].body.chat_id, L.DUKSUA);
  assert.strictEqual(duCalls[0].body.message_thread_id, undefined);
  assert.deepStrictEqual(duCalls[0].body.reply_parameters, {message_id: 2400});
  assert.strictEqual(duCalls[0].body.disable_notification, false);
  assert.strictEqual(duCalls[1].url.endsWith('/sendMessage'), true, 'deleted reply target retries as a send without reply_parameters');
  assert.strictEqual(duCalls[1].body.message_thread_id, undefined);
  assert.strictEqual(duCalls[1].body.reply_parameters, undefined);
  assert.deepStrictEqual(duCalls[2].body, {chat_id: L.DUKSUA, message_id: 740});

  // Placeholder delivery notifies; the first answer is a new reply and deletes the placeholder.
  const holdKey = replyKey(330);
  assert.strictEqual(L.queueOwnerReply(live, question(330, 600), owner), 1);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: holdKey, text: 'in progress', research_revision: 1, placeholder: true}).status, 'queued');
  assert.strictEqual(L.enqueueRender(live, out, {story_key: holdKey, text: 'in progress again', research_revision: 1, placeholder: true}).status, 'skipped',
    'a second placeholder never replaces a queued render');
  clearCalls();
  sent = runSend(['flush'], 'success', '', 730);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  let holdCalls = readCalls();
  assert.strictEqual(holdCalls.length, 1);
  assert.deepStrictEqual(holdCalls[0].body.reply_parameters, {message_id: 330});
  assert.strictEqual(holdCalls[0].body.disable_notification, false);
  assert.strictEqual(L.getDeliv(live, holdKey).pending, null);
  let holdStory = live.prepare('select tg_message_id,placeholder_message from stories where key=?').get(holdKey);
  assert.deepStrictEqual(holdStory, {tg_message_id: 730, placeholder_message: 730});
  assert.strictEqual(row(holdKey).reply_revision, 0, 'a delivered placeholder is not an answer');
  assert.strictEqual(runLedger(['reply-mark', holdKey, 'answered', 'too early', '--revision', '1']).status, 2);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: holdKey, text: 'later placeholder', research_revision: 1, placeholder: true}).status, 'skipped',
    'no placeholder once a message exists');
  sent = runSend(['msg', '--story', holdKey, '--revision', '1'], 'success', 'real answer', 731);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  holdCalls = readCalls();
  assert.strictEqual(holdCalls.length, 3);
  assert.strictEqual(holdCalls[1].url.endsWith('/sendMessage'), true);
  assert.strictEqual(holdCalls[1].body.chat_id, L.DUKSUA);
  assert.strictEqual(holdCalls[1].body.message_thread_id, undefined);
  assert.deepStrictEqual(holdCalls[1].body.reply_parameters, {message_id: 330});
  assert.strictEqual(holdCalls[1].body.disable_notification, false);
  assert.strictEqual(holdCalls[2].url.endsWith('/deleteMessage'), true);
  assert.deepStrictEqual(holdCalls[2].body, {chat_id: L.DUKSUA, message_id: 730});
  holdStory = live.prepare('select tg_message_id,placeholder_message from stories where key=?').get(holdKey);
  assert.deepStrictEqual(holdStory, {tg_message_id: 731, placeholder_message: null});
  assert.strictEqual(row(holdKey).reply_revision, 1);
  sent = runSend(['msg', '--story', holdKey, '--revision', '1'], 'success', 'changed answer', 732);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  holdCalls = readCalls();
  assert.strictEqual(holdCalls.length, 4);
  assert.strictEqual(holdCalls[3].url.endsWith('/editMessageText'), true);
  assert.strictEqual(holdCalls[3].body.message_id, 731);
  sent = runSend(['msg', '--story', holdKey, '--revision', '1'], 'success', 'changed answer', 733);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  assert.strictEqual(readCalls().length, 4, 'identical answer makes no Telegram call');

  const deleteFailKey = replyKey(331);
  assert.strictEqual(L.queueOwnerReply(live, question(331, 600), owner), 1);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: deleteFailKey, text: 'in progress', research_revision: 1, placeholder: true}).status, 'queued');
  clearCalls();
  sent = runSend(['flush'], 'success', '', 740);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  clearCalls();
  sent = runSend(['msg', '--story', deleteFailKey, '--revision', '1'], 'delete-fail', 'answer despite delete failure', 741);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  // the placeholder is already gone (a button press deleted it): "not found" is not reported as a failure
  assert.doesNotMatch(sent.stdout, /placeholder delete failed/);
  assert.strictEqual(readCalls().length, 2);
  assert.strictEqual(readCalls()[1].url.endsWith('/deleteMessage'), true);
  assert.deepStrictEqual(live.prepare('select tg_message_id,placeholder_message from stories where key=?').get(deleteFailKey),
    {tg_message_id: 741, placeholder_message: null});
  assert.strictEqual(row(deleteFailKey).reply_revision, 1);

  const replaceConnectKey = replyKey(332);
  assert.strictEqual(L.queueOwnerReply(live, question(332, 600), owner), 1);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: replaceConnectKey, text: 'in progress', research_revision: 1, placeholder: true}).status, 'queued');
  clearCalls();
  sent = runSend(['flush'], 'success', '', 750);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  clearCalls();
  sent = runSend(['msg', '--story', replaceConnectKey, '--revision', '1'], 'connect');
  assert.strictEqual(sent.status, 3);
  assert.strictEqual(readCalls().length, 1);
  delivery = L.getDeliv(live, replaceConnectKey);
  assert.strictEqual(delivery.uncertain, false);
  assert.ok(delivery.pending);
  assert.strictEqual(delivery.claim, null);
  assert.deepStrictEqual(live.prepare('select tg_message_id,placeholder_message from stories where key=?').get(replaceConnectKey),
    {tg_message_id: 750, placeholder_message: 750});
  sent = runSend(['msg', '--story', replaceConnectKey, '--revision', '1'], 'success', 'answer after reconnect', 751);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  assert.strictEqual(readCalls().length, 3);

  const uncertainReplaceKey = replyKey(333);
  assert.strictEqual(L.queueOwnerReply(live, question(333, 600), owner), 1);
  assert.strictEqual(L.enqueueRender(live, out, {story_key: uncertainReplaceKey, text: 'in progress', research_revision: 1, placeholder: true}).status, 'queued');
  clearCalls();
  sent = runSend(['flush'], 'success', '', 760);
  assert.strictEqual(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  clearCalls();
  sent = runSend(['msg', '--story', uncertainReplaceKey, '--revision', '1'], 'reset', 'uncertain answer');
  assert.strictEqual(sent.status, 4);
  assert.strictEqual(L.getDeliv(live, uncertainReplaceKey).uncertain, true);
  assert.deepStrictEqual(live.prepare('select tg_message_id,placeholder_message from stories where key=?').get(uncertainReplaceKey),
    {tg_message_id: 760, placeholder_message: 760});
  assert.strictEqual(readCalls().length, 1);
  sent = runSend(['msg', '--story', uncertainReplaceKey, '--revision', '1'], 'success', 'uncertain answer');
  assert.strictEqual(sent.status, 4);
  assert.strictEqual(readCalls().length, 1, 'uncertain replacement is never resent');
  assert.throws(() => L.enqueueRender(live, out, {story_key: 'x-topic:5', text: 'x', placeholder: true}), /only for research and reply/);

  let cli = runLedger(['reply-mark', sendKey, 'answered', 'answered directly', '--revision', '2']);
  assert.strictEqual(cli.status, 0, `${cli.stdout}\n${cli.stderr}`);
  assert.strictEqual(row(sendKey).status, 'answered');
  assert.strictEqual(row(sendKey).capture, null);
  const listed = runLedger(['stories']);
  assert.strictEqual(listed.status, 0, `${listed.stdout}\n${listed.stderr}`);
  assert.strictEqual(JSON.parse(listed.stdout).some(story => story.key === sendKey), false);

  const rootCapture = 'Atlas/Sources/ai/26-10/261020_owner_reply.md';
  const rootUrl = 'https://example.org/research-root';
  live.prepare(`insert into link_research(key,url,msg_key,msg_id,reply_to,date,text,source_sha,revision,reply_revision,
    status,reason,capture,capture_commit,capture_sha256,sent_ts,updated)
    values(?,?,?,?,?,?,?,?,1,1,'appended',NULL,?,NULL,NULL,?,?)`)
    .run(rootKey, rootUrl, `${L.DUKSUA}:90`, 90, 90, ownerStart, 'research root', L.sha256('root'), rootCapture, ownerStart, ownerStart);
  const captureKey = replyKey(500);
  assert.strictEqual(L.queueOwnerReply(live, question(500, 600), owner), 1);
  const queued = L.enqueueRender(live, out, {story_key: captureKey, text: 'captured answer', research_revision: 1, release_epoch: '9'});
  const claim = L.claimNext(live, out, captureKey, {epoch: '9'});
  assert.strictEqual(claim.status, 'claimed');
  L.complete(live, out, captureKey, claim.claim, {kind: 'sent', message_id: 800});
  assert.strictEqual(row(captureKey).reply_revision, 1);
  assert.strictEqual(queued.status, 'queued');

  const sourceRef = documentId => ({document_id: documentId, path: null, locator: {kind: 'native'}, file_sha256: null,
    section_sha256: 'c'.repeat(64), parser: null, urls: [], published_at: null, observed_at: '2026-10-20T06:00:00Z'});
  const digest = content => crypto.createHash('sha256').update(content).digest('hex');
  // the capture keeps its root submission's typed SourceRef; a reply append cites its question in the body
  const commitNote = (relative, documentId, cited) => {
    const content = `---\ntype: capture\norigin: telegram/확산 그룹\nsource_refs: ${JSON.stringify([sourceRef(documentId)])}\n---\n\n# Owner reply capture\n\n## 2026-10-23 답장 대화\nSourceRef \`${cited}\`\n`;
    const absolute = path.join(vault, relative);
    fs.mkdirSync(path.dirname(absolute), {recursive: true});
    fs.writeFileSync(absolute, content);
    gitAt(vault, 'add', '--', relative);
    gitAt(vault, 'commit', '--quiet', '-m', 'capture owner reply');
    const reference = gitAt(vault, 'rev-parse', 'HEAD');
    gitAt(vault, 'push', '--quiet', 'origin', 'main');
    return {reference, after_sha256: digest(content)};
  };
  const receipt = (relative, evidence) => ({write_state: 'applied', sync: {state: 'succeeded', reference: evidence.reference},
    files: [{path: relative, after_sha256: evidence.after_sha256}]});
  const evidence = commitNote(rootCapture, `telegram/${L.DUKSUA}/90`, `telegram/${L.DUKSUA}/500`);
  cli = runLedger(['reply-mark', captureKey, 'appended', 'reject legacy path', 'Resource/Research/OwnerReply.md',
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(rootCapture, evidence)));
  assert.strictEqual(cli.status, 2);
  assert.match(cli.stderr, /valid source path/);
  cli = runLedger(['reply-mark', captureKey, 'appended', 'added answer to research note', rootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(rootCapture, evidence)));
  assert.strictEqual(cli.status, 0, `${cli.stdout}\n${cli.stderr}`);
  assert.strictEqual(row(captureKey).status, 'appended');
  assert.strictEqual(row(captureKey).capture, rootCapture);
  assert.strictEqual(row(captureKey).capture_commit, evidence.reference);
  assert.strictEqual(row(captureKey).capture_sha256, evidence.after_sha256);

  const duksuaRootCapture = 'Atlas/Sources/ai/26-10/261020_duksua_reply.md';
  live.prepare(`insert into link_research(key,url,msg_key,msg_id,reply_to,date,text,source_sha,revision,reply_revision,
    status,reason,capture,capture_commit,capture_sha256,sent_ts,updated)
    values(?,?,?,?,?,?,?,?,1,1,'appended',NULL,?,NULL,NULL,?,?)`)
    .run(duRootKey, 'https://example.org/duksua-root', `${L.DUKSUA}:650`, 650, 650, ownerStart,
      'Duksua research root', L.sha256('duksua-root'), duksuaRootCapture, ownerStart, ownerStart);
  const otherChat = '-1000000000001';
  const duRootWrongChat = commitNote(duksuaRootCapture, `telegram/${otherChat}/650`, `telegram/${L.DUKSUA}/2400`);
  cli = runLedger(['reply-mark', duksuaKey, 'appended', 'wrong root chat must be rejected', duksuaRootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(duksuaRootCapture, duRootWrongChat)));
  assert.strictEqual(cli.status, 2);
  const duReplyWrongChat = commitNote(duksuaRootCapture, `telegram/${L.DUKSUA}/650`, `telegram/${otherChat}/2400`);
  cli = runLedger(['reply-mark', duksuaKey, 'appended', 'wrong reply chat must be rejected', duksuaRootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(duksuaRootCapture, duReplyWrongChat)));
  assert.strictEqual(cli.status, 2);
  const duReplyEvidence = commitNote(duksuaRootCapture, `telegram/${L.DUKSUA}/650`, `telegram/${L.DUKSUA}/2400`);
  cli = runLedger(['reply-mark', duksuaKey, 'appended', 'verify both Duksua source ids', duksuaRootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(duksuaRootCapture, duReplyEvidence)));
  assert.strictEqual(cli.status, 0, `${cli.stdout}\n${cli.stderr}`);
  assert.strictEqual(row(duksuaKey).status, 'appended');

  const wrongKey = replyKey(501);
  assert.strictEqual(L.queueOwnerReply(live, question(501, 600), owner), 1);
  const wrongQueued = L.enqueueRender(live, out, {story_key: wrongKey, text: 'wrong source answer', research_revision: 1, release_epoch: '9'});
  const wrongClaim = L.claimNext(live, out, wrongKey, {epoch: '9'});
  assert.strictEqual(wrongQueued.status, 'queued');
  L.complete(live, out, wrongKey, wrongClaim.claim, {kind: 'sent', message_id: 801});
  const wrongEvidence = commitNote(rootCapture, `telegram/${L.DUKSUA}/999`, `telegram/${L.DUKSUA}/501`);
  cli = runLedger(['reply-mark', wrongKey, 'appended', 'wrong root source must be rejected', rootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(rootCapture, wrongEvidence)));
  assert.strictEqual(cli.status, 2);
  const uncitedEvidence = commitNote(rootCapture, `telegram/${L.DUKSUA}/90`, `telegram/${L.DUKSUA}/777`);
  cli = runLedger(['reply-mark', wrongKey, 'appended', 'append must cite its question', rootCapture,
    '--revision', '1', '--sync-receipt', '-'], JSON.stringify(receipt(rootCapture, uncitedEvidence)));
  assert.strictEqual(cli.status, 2);
  assert.strictEqual(row(wrongKey).status, 'pending');
  assert.strictEqual(row(wrongKey).capture_commit, null);

  live.close();
  console.log('owner reply ledger scenarios passed');
} finally {
  fs.rmSync(base, {recursive: true, force: true});
}
