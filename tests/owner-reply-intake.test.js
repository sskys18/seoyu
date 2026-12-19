'use strict';

// Standalone: node tests/owner-reply-intake.test.js. No Telegram or network.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/group-261213/owner-reply-intake');
const DUKSUA = '-1000000000101', OTHER = '-1009999999999', FORUM = '-1000000000201';
const OWNER = '123456789', BOT = '1000000003';
const NOW = 1792728000;
const fixtures = [];
let Database;
class FixedDate extends Date {
  constructor(...args) { super(...(args.length ? args : [NOW * 1000])); }
  static now() { return NOW * 1000; }
}
const plain = value => JSON.parse(JSON.stringify(value));
const source = file => fs.readFileSync(path.join(ROOT, file), 'utf8');
const deny = name => { throw new Error('Unexpected external operation: ' + name); };

function fixture() {
  fs.mkdirSync(SCRATCH, {recursive: true});
  const base = fs.mkdtempSync(path.join(SCRATCH, 'intake-'));
  fixtures.push(base);
  const tg = path.join(base, 'tg'), data = path.join(tg, 'data'), alert = path.join(tg, 'alert');
  fs.mkdirSync(data, {recursive: true});
  fs.mkdirSync(path.join(alert, 'outbox'), {recursive: true});
  fs.writeFileSync(path.join(data, 'chats.json'), JSON.stringify([
    {id: OTHER, title: 'Other group', type: 'supergroup'}, {id: DUKSUA, title: '확산 그룹', type: 'supergroup'},
    {id: FORUM, title: 'Seoyu forum', type: 'supergroup'},
  ]));
  const handles = [];
  function LocalDatabase(...args) {
    const db = new Database(...args);
    handles.push(db);
    return db;
  }
  const open = () => new LocalDatabase(path.join(data, 'tg.db'));
  const localize = text => text.replaceAll('/workspace/tg/gram/node_modules/better-sqlite3', BS)
    .replaceAll('/workspace/tg', tg);
  function execute(file, mocks, processStub, logs = []) {
    const module = {exports: {}};
    const filename = path.join(tg, file.replace(/^oci\/tg\//, ''));
    const localRequire = name => {
      if (name === BS) return LocalDatabase;
      if (Object.hasOwn(mocks, name)) return mocks[name];
      if (['fs', 'path', 'crypto'].includes(name)) return require(name);
      return deny('require ' + name);
    };
    vm.runInNewContext(localize(source(file)), {
      require: localRequire, module, exports: module.exports, __dirname: path.dirname(filename), __filename: filename,
      process: {...processStub, env: {...process.env, ...processStub.env}}, Date: FixedDate, URL, Buffer,
      console: {log: (...args) => logs.push(args.join(' ')), error: (...args) => logs.push(args.join(' '))},
      setInterval: () => 0, setTimeout: () => 0,
      fetch: () => deny('fetch'),
    }, {filename, timeout: 5000});
    return module.exports;
  }
  const close = () => { for (const db of handles) if (db.open) db.close(); };
  return {base, tg, data, alert, open, execute, close};
}

async function collectorFixture() {
  const f = fixture(), calls = [], ownerReplies = [], linkResearch = [], handlers = [], exits = [], logs = [];
  const CONVO = Object.freeze({[DUKSUA]: null});
  const botTargets = new Set([`${DUKSUA}:901`]);
  const client = {
    async connect() { calls.push('connect'); },
    async getMe() { calls.push('getMe'); return {self: true, bot: false, id: OWNER}; },
    async getDialogs() { calls.push('getDialogs'); return [{entity: {id: OTHER}, dialog: {}}, {entity: {id: DUKSUA}, dialog: {}}]; },
    async getMessages() { return []; },
    addEventHandler(handler, event) { handlers.push({handler, event: event.kind}); },
    invoke() { return deny('Telegram invoke'); },
  };
  const lib = {makeClient: () => client, utils: {getPeerId: peer => peer.id}, sleep: () => new Promise(() => {}),
    withFlood: fn => fn(), Api: {}};
  const ledger = {
    DUKSUA,
    TRENDING: Object.freeze({chat: DUKSUA, thread: null}),
    CONVO,
    OWN_BOT: BOT,
    migrate(db) { calls.push('migrate'); assert.ok(db.prepare("select 1 from sqlite_master where name='messages'").get()); },
    queueOwnerReply(db, message, ownerId) {
      if (!Object.hasOwn(CONVO, message.chat_id) || message.sender_id === BOT) return 0;
      const row = db.prepare('select * from messages where chat_id=? and msg_id=?').get(message.chat_id, message.msg_id);
      assert.ok(row, 'owner reply is queued after storage');
      assert.strictEqual(row.text, message.text);
      calls.push('owner:' + message.msg_id);
      ownerReplies.push({message: plain(message), ownerId});
    },
    isBotReplyTarget(db, chatId, target) {
      calls.push(`bot-check:${chatId}:${target}`);
      return botTargets.has(`${chatId}:${target}`);
    },
    queueLinkResearch(db, message, ownerId) {
      if (!Object.hasOwn(CONVO, message.chat_id) || message.sender_id === BOT) return 0;
      const row = db.prepare('select * from messages where chat_id=? and msg_id=?').get(message.chat_id, message.msg_id);
      assert.ok(row, 'link research is queued after storage');
      calls.push('link:' + message.msg_id);
      linkResearch.push({message: plain(message), ownerId});
    },
  };
  const proc = {env: {TG_COLLECTOR: '1', TG_COLLECTOR_LOCKED: '1'}, pid: 10, ppid: 9,
    exit: code => exits.push(code), on() {}};
  let thrown;
  try {
    f.execute('oci/tg/collector.js', {
      './lib': lib, [path.join(f.tg, 'alert/ledger')]: ledger,
      [path.join(f.tg, 'gram/node_modules/telegram/events')]: {NewMessage: class { constructor() { this.kind = 'new'; } }},
      [path.join(f.tg, 'gram/node_modules/telegram/events/EditedMessage')]: {EditedMessage: class { constructor() { this.kind = 'edit'; } }},
      child_process: {execSync: () => Buffer.from('')},
    }, proc, logs);
  } catch (error) { thrown = error; }
  for (let i = 0; i < 30; i++) await Promise.resolve();
  return {...f, calls, ownerReplies, linkResearch, handlers, exits, logs, thrown};
}

function telegramMessage(id, replyTo, text = 'Reply text', chatId = DUKSUA) {
  return {className: 'Message', id, peerId: {id: chatId}, fromId: {id: OWNER}, date: NOW, message: text, replyTo};
}

async function collectorTests() {
  const f = await collectorFixture();
  try {
    assert.ifError(f.thrown);
    assert.deepStrictEqual(f.exits, []);
    const emit = async m => f.handlers.find(h => h.event === 'new').handler({message: m});
    await emit(telegramMessage(101, null, 'direct group post'));
    await emit(telegramMessage(102, {replyToMsgId: 901}, 'bot conversation with https://example.org/bot'));
    await emit(telegramMessage(103, {replyToMsgId: 902}, 'owner conversation with https://example.org/owner'));
    await emit(telegramMessage(104, {replyToMsgId: 903}, 'ordinary reply with https://example.org/ordinary'));
    await emit(telegramMessage(105, {replyToMsgId: 901}, '@another_bot reply with https://example.org/bot', DUKSUA));
    await emit(telegramMessage(106, {replyToMsgId: 902}, '@another_bot what is this?', DUKSUA));
    await emit(telegramMessage(107, null, '@another_bot research https://example.org/duksua', DUKSUA));
    await emit(telegramMessage(108, {replyToMsgId: 903}, 'Duksua ordinary reply https://example.org/reply', DUKSUA));
    await emit(telegramMessage(109, null, 'other group post https://example.org/other', OTHER));
    await emit(telegramMessage(110, {replyToMsgId: 200, replyToTopId: 6}, 'Price topic test', FORUM));
    assert.deepStrictEqual(f.ownerReplies.map(r => [r.message.chat_id, r.message.reply_to]), [
      [DUKSUA, null], [DUKSUA, 901], [DUKSUA, 902], [DUKSUA, 903], [DUKSUA, 901], [DUKSUA, 902], [DUKSUA, null], [DUKSUA, 903],
    ]);
    assert.deepStrictEqual(f.ownerReplies.map(r => r.ownerId), Array(8).fill(OWNER));
    assert.deepStrictEqual(f.linkResearch.map(r => r.message.msg_id), [101, 103, 104, 106, 107, 108],
      'bot replies bypass link research while owner replies can still request research');
    assert.deepStrictEqual(f.calls.filter(c => /^(owner|bot-check|link):/.test(c)), [
      'owner:101', 'link:101', 'owner:102', `bot-check:${DUKSUA}:901`, 'owner:103', `bot-check:${DUKSUA}:902`, 'link:103',
      'owner:104', `bot-check:${DUKSUA}:903`, 'link:104', 'owner:105', `bot-check:${DUKSUA}:901`,
      'owner:106', `bot-check:${DUKSUA}:902`,
      'link:106', 'owner:107', 'link:107', 'owner:108', `bot-check:${DUKSUA}:903`, 'link:108',
      `bot-check:${FORUM}:200`,
    ]);
    const db = f.open();
    for (const [chat, id] of [[DUKSUA, 101], [DUKSUA, 102], [DUKSUA, 103], [DUKSUA, 104], [DUKSUA, 105], [DUKSUA, 106], [DUKSUA, 107], [DUKSUA, 108]])
      assert.ok(db.prepare('select 1 from messages where chat_id=? and msg_id=?').get(chat, id));
    assert.ok(db.prepare('select 1 from messages where chat_id=? and msg_id=109').get(OTHER));
    assert.strictEqual(db.prepare('select top_id from messages where chat_id=? and msg_id=110').get(FORUM).top_id, 6,
      'the topic root is stored separately from the direct reply target');
    assert.ok(!f.ownerReplies.some(r => r.message.chat_id === OTHER));
    assert.ok(!f.linkResearch.some(r => r.message.chat_id === OTHER));
    // inbox triage capture: every chat, raw flags only (inbox-triage.py classifies); the owner's own message records
    // last_out; a chat that is neither DM, Company nor a mention is not captured
    const triage = f.handlers.filter(h => h.event === 'new')[1].handler;
    const person = {firstName: 'Kim', bot: false}, bot = {username: 'x_bot', bot: true};
    const tm = (id, peerId, extra) => ({className: 'Message', id, peerId, fromId: {id: '55'}, date: NOW, message: 'hello ' + id,
      getSender: async () => person, getChat: async () => ({title: 'Room'}), ...extra});
    await triage({message: tm(201, {id: '-100777', className: 'PeerChannel'}, {mentioned: true})});
    await triage({message: tm(202, {id: '55', className: 'PeerUser'}, {getChat: async () => person})});
    await triage({message: tm(203, {id: '56', className: 'PeerUser'}, {getSender: async () => bot})});
    await triage({message: tm(204, {id: '-100777', className: 'PeerChannel'})});
    await triage({message: tm(205, {id: '-100777', className: 'PeerChannel'}, {out: true})});
    await triage({message: tm(201, {id: '-100777', className: 'PeerChannel'}, {mentioned: true, message: 'edited'})});
    assert.deepStrictEqual(db.prepare('select chat_id,msg_id,mentioned,private,bot,company,chat_title,sender,text,link from tg_incoming order by msg_id').all().map(plain), [
      {chat_id: '-100777', msg_id: 201, mentioned: 1, private: 0, bot: 0, company: 0, chat_title: 'Room', sender: 'Kim', text: 'hello 201', link: 'https://t.me/c/777/201'},
      {chat_id: '55', msg_id: 202, mentioned: 0, private: 1, bot: 0, company: 0, chat_title: 'Kim', sender: 'Kim', text: 'hello 202', link: null},
      {chat_id: '56', msg_id: 203, mentioned: 0, private: 1, bot: 1, company: 0, chat_title: 'Room', sender: 'x_bot', text: 'hello 203', link: null},
    ]);
    const d = db.prepare('select last_out,seen_id from tg_dialogs where peer=?').get('-100777');
    assert.strictEqual(d.last_out, NOW); assert.strictEqual(d.seen_id, 205);
  } finally { f.close(); }
}

function alertFixture() {
  const f = fixture(), hooks = [], logs = [];
  let response = {status: 0, stdout: '202', stderr: ''}, duringHook = null;
  const proc = {env: {}, argv: [], exit: code => { throw {fixtureExit: code}; }};
  f.senderModes = [];
  const subprocess = {
    spawnSync(command, args, options) {
      if (command === 'flock') return {status: 0};
      if (command === 'ps') return {status: 0, stdout: 'fixture-start\n'};
      // Record sender modes without contacting Telegram.
      if (command === 'node' && /alert\/send\.js$/.test(args[0]) && ['typing', 'flush'].includes(args[1])) {
        f.senderModes.push(args[1]);
        return {status: 0, stdout: '', stderr: ''};
      }
      if (command !== 'curl') return deny('spawn ' + command);
      const payload = JSON.parse(options.input);
      hooks.push({args: plain(args), payload});
      if (duringHook) { const fn = duringHook; duringHook = null; fn(payload); }
      return response;
    },
    execFileSync: () => deny('execFileSync'),
    // the button poller (send.js buttons) always runs (inbox cards, owner 2026-12-03); never run it here
    spawn() { const on = () => child; const child = {stdout: {on}, stderr: {on}, on, kill() {}}; return child; },
  };
  const L = f.execute('oci/tg/alert/ledger.js', {child_process: subprocess}, proc);
  const ledger = {...L, releaseAdmission: () => ({ok: true, epoch: 'fixture'})};
  const db = f.open();
  db.exec(`create table messages(chat_id text,msg_id integer,username text,title text,chat_type text,date integer,
    edit_date integer,text text,views integer,forwards integer,reactions text,fwd_from text,links text,
    first_seen integer,updated integer,is_core integer default 0,sender_id text,reply_to integer,
    media_type text,grouped_id text,primary key(chat_id,msg_id));`);
  L.migrate(db);
  db.prepare('insert into alertd_state values(?,?)').run('duksua_rowid', '0');
  fs.writeFileSync(path.join(f.alert, '.webhooks.json'), JSON.stringify({
    research: {url: 'https://example.invalid/owner-replies', header: 'x-fixture', key: 'not-a-secret'},
  }));
  const gate = state => fs.writeFileSync(path.join(f.data, 'knowledge-dispatch.json'), JSON.stringify({
    state, reason: 'fixture', since: new FixedDate().toISOString(),
  }));
  const addMessage = (id, sender = BOT, replyTo = null, text = 'stored message', chatId = DUKSUA) => db.prepare(`insert into messages
    (chat_id,msg_id,date,text,links,sender_id,reply_to) values(?,?,?,?,?,?,?)`).run(chatId, id, NOW, text, '[]', sender, replyTo);
  const queue = ({id, target, text = 'Owner response', links = []}) => {
    const message = {chat_id: DUKSUA, msg_id: id, date: NOW, text, links, sender_id: OWNER, reply_to: target};
    addMessage(id, OWNER, target, text);
    assert.strictEqual(L.queueOwnerReply(db, message, OWNER), 1);
    return db.prepare('select * from owner_replies where msg_id=?').get(id);
  };
  const story = ({key, kind, target, title}) => {
    db.prepare(`insert into stories(key,kind,title,first_ts,last_ts,alerted,tg_message_id,tg_chat_id)
      values(?,?,?,?,?,1,?,?)`).run(key, kind, title, NOW, NOW, target, DUKSUA);
    addMessage(target, BOT);
  };
  const run = (mode = '--pass', expectedError = null) => {
    proc.argv = ['node', 'alertd.js', mode];
    const start = logs.length;
    let exit;
    try {
      f.execute('oci/tg/alert/alertd.js', {
        child_process: subprocess, [path.join(f.tg, 'alert/ledger')]: ledger,
        [path.join(f.tg, 'story')]: {
          cluster: () => [], describe: () => deny('spread describe'), tickersOf: () => [],
          isSpam: () => false, isMuted: () => false, MAJORS: new Set(), normUrl: value => value,
          link: ({id}, msgId) => 'https://t.me/c/' + String(id).replace(/^-100/, '') + '/' + msgId,
        },
      }, proc, logs);
    } catch (error) {
      if (!Object.hasOwn(error, 'fixtureExit')) throw error;
      exit = error.fixtureExit;
    }
    assert.strictEqual(exit, 0, logs.slice(start).join('\n'));
    const output = logs.slice(start).join('\n');
    if (expectedError) assert.match(output, expectedError);
    else assert.doesNotMatch(output, /(?:duksua|link research|owner replies|spread) error/);
  };
  return {...f, L, db, hooks, logs, gate, addMessage, queue, story, run,
    response: value => { response = value; }, duringHook: fn => { duringHook = fn; }};
}

function seedRootedReplies(f) {
  const researchKey = 'research:' + 'a'.repeat(64);
  f.story({key: researchKey, kind: 'research', target: 901, title: 'Research root'});
  f.db.prepare(`insert into link_research(key,url,msg_key,msg_id,reply_to,date,text,source_sha,revision,reply_revision,status,capture,updated)
    values(?,?,?,?,?,?,?,?,1,0,'appended',?,?)`).run(researchKey, 'https://example.org/research', DUKSUA + ':901', 901, null,
      NOW, 'research root', 'source', 'Resource/Research.md', NOW);
  f.queue({id: 1101, target: 901, text: 'research reply'});

  f.story({key: 'story:abc', kind: 'story', target: 902, title: 'Story title'});
  f.queue({id: 1102, target: 902, text: 'story reply'});

  f.story({key: 'x-topic:123', kind: 'x-topic', target: 903, title: 'X topic title'});
  f.queue({id: 1103, target: 903, text: 'x-topic reply'});

  f.addMessage(904);
  f.queue({id: 1104, target: 904, text: 'unkeyed reply'});

  for (let i = 0; i < 15; i++) f.addMessage(300 + i, i % 2 === 0 ? BOT : OWNER, i ? 299 + i : null,
    i === 4 ? 'long chain text '.repeat(300) : 'chain ' + i);
  f.queue({id: 400, target: 314, text: 'long chain question'});

  // A mention-only question is accepted even when its reply target has not been collected yet.
  f.queue({id: 1105, target: 777, text: '@another_bot late target question'});
  f.addMessage(777);
  return {researchKey};
}

function ownerReplyDispatchTests() {
  const f = alertFixture();
  try {
    f.gate('open');
    const {researchKey} = seedRootedReplies(f);
    assert.strictEqual(f.db.prepare("select status from owner_replies where msg_id=1105").get().status, 'pending');
    f.run();
    assert.strictEqual(f.hooks.length, 1);
    const {payload, args} = f.hooks[0];
    assert.ok(args.includes('https://example.invalid/owner-replies'));
    assert.strictEqual(payload.kind, 'owner_reply_batch');
    const byId = new Map(payload.items.map(item => [item.msg_id, item]));
    assert.strictEqual(payload.count, 6);
    assert.strictEqual(byId.get(1101).root_kind, 'research');
    assert.strictEqual(byId.get(1101).root_key, researchKey);
    assert.deepStrictEqual(plain(byId.get(1101).root), {
      url: 'https://example.org/research', capture: 'Resource/Research.md', status: 'appended',
    });
    assert.deepStrictEqual(plain(byId.get(1102).root), {title: 'Story title', kind: 'story'});
    assert.deepStrictEqual(plain(byId.get(1103).root), {title: 'X topic title', kind: 'x-topic'});
    assert.strictEqual(byId.get(1104).root_kind, 'unkeyed');
    assert.strictEqual(byId.get(1104).root, null);
    assert.strictEqual(byId.get(1104).target_id, 904);
    assert.strictEqual(byId.get(1105).root_kind, 'question');
    assert.strictEqual(byId.get(1105).target_id, 777);
    assert.strictEqual(byId.get(1101).link, 'https://t.me/c/0000000101/1101');

    const chain = byId.get(400).chain;
    assert.strictEqual(chain.length, 12);
    assert.deepStrictEqual(chain.map(m => m.msg_id), [304, 305, 306, 307, 308, 309, 310, 311, 312, 313, 314, 400]);
    assert.deepStrictEqual(chain.map(m => m.role), ['bot', 'owner', 'bot', 'owner', 'bot', 'owner', 'bot', 'owner', 'bot', 'owner', 'bot', 'owner']);
    assert.ok(chain.every(m => m.text.length <= 3000));
    assert.strictEqual(chain[0].text.length, 3000);
    const dispatched = f.db.prepare('select status from owner_replies where msg_id=1105').get();
    assert.strictEqual(dispatched.status, 'sent', 'accepted mention-only questions dispatch without a bot target');
    assert.ok(f.db.prepare('select 1 from owner_replies where msg_id=1105 and target_id=777').get());
    assert.strictEqual(f.db.prepare("select count(*) n from owner_replies where status='sent'").get().n, 6);
  } finally { f.close(); }
}

function duksuaQuestionDispatchTests() {
  const f = alertFixture();
  try {
    f.gate('open');
    const questionText = '@another_bot what does this mean?';
    f.addMessage(951, '777777', null, 'ordinary target message', DUKSUA);
    f.addMessage(952, BOT, null, 'bot response', DUKSUA);
    f.addMessage(1201, '987654321', 951, questionText, DUKSUA);
    f.addMessage(1202, '87654321', 952, 'member follow-up without mention', DUKSUA);
    f.addMessage(1203, BOT, null, 'alert bot answer', DUKSUA);
    f.addMessage(1204, '7654321', null, 'A normal Duksua post remains queued for its batch.', DUKSUA);

    const queued = (msgId, senderId, text, replyTo) => ({chat_id: DUKSUA, msg_id: msgId, date: NOW,
      text, links: [], sender_id: senderId, reply_to: replyTo});
    assert.strictEqual(f.L.queueOwnerReply(f.db, queued(1201, '987654321', questionText, 951), OWNER), 1);
    assert.strictEqual(f.L.queueOwnerReply(f.db, queued(1202, '87654321', 'member follow-up without mention', 952), OWNER), 1);

    f.run();
    assert.strictEqual(f.hooks.length, 1);
    const {payload} = f.hooks[0];
    assert.strictEqual(payload.kind, 'owner_reply_batch');
    const byId = new Map(payload.items.map(item => [item.msg_id, item]));
    const question = byId.get(1201);
    assert.strictEqual(question.reply_key, `reply:${DUKSUA}:1201`);
    assert.strictEqual(question.chat_id, DUKSUA);
    assert.strictEqual(question.chat, 'duksua');
    assert.strictEqual(question.link, 'https://t.me/c/0000000101/1201');
    assert.strictEqual(question.depth, 'deep');
    assert.strictEqual(question.root_kind, 'question');
    assert.strictEqual(question.root_key, null);
    assert.deepStrictEqual(plain(question.root), {target_text: 'ordinary target message', target_sender: '777777'});
    assert.deepStrictEqual(question.chain.map(item => item.msg_id), [951, 1201]);
    assert.strictEqual(byId.get(1202).root_kind, 'unkeyed');

    assert.deepStrictEqual(f.senderModes, ['typing']);
    assert.deepStrictEqual(fs.readdirSync(path.join(f.alert, 'outbox')), []);
    const dispositions = new Map(f.db.prepare('select msg_id,status,reason from duksua_ledger').all().map(row => [row.msg_id, row]));
    assert.strictEqual(dispositions.get(952).reason, 'alert bot message');
    assert.strictEqual(dispositions.get(1203).reason, 'alert bot message');
    assert.strictEqual(dispositions.get(1201).reason, 'bot conversation, answered in chat');
    assert.strictEqual(dispositions.get(1202).reason, 'bot conversation, answered in chat');
    assert.strictEqual(dispositions.get(1204).status, 'pending');
  } finally { f.close(); }
}

function gateAndFailureTests() {
  for (const state of ['closed', 'missing']) {
    const f = alertFixture();
    try {
      f.addMessage(901);
      const row = f.queue({id: 1101, target: 901});
      if (state === 'closed') f.gate(state);
      f.run('--pass', state === 'missing' ? /knowledge dispatch gate file is missing/ : null);
      assert.strictEqual(f.hooks.length, 0);
      assert.strictEqual(f.db.prepare('select status from owner_replies where key=?').get(row.key).status, 'pending');
      f.gate('open');
      f.run();
      assert.strictEqual(f.hooks.length, 1, 'opening the knowledge gate resumes pending replies');
      assert.strictEqual(f.db.prepare('select status from owner_replies where key=?').get(row.key).status, 'sent');
      assert.ok(row.key);
    } finally { f.close(); }
  }

  const f = alertFixture();
  try {
    f.gate('open');
    f.addMessage(901);
    f.queue({id: 1101, target: 901});
    f.response({status: 7, stdout: '', stderr: 'fixture connection failure'});
    f.run();
    assert.strictEqual(f.db.prepare('select status from owner_replies').get().status, 'pending');
    assert.strictEqual(f.db.prepare('select ok from webhook_log').get().ok, 0);
    f.response({status: 0, stdout: '202', stderr: ''});
    f.run();
    assert.strictEqual(f.db.prepare('select status from owner_replies').get().status, 'sent');
  } finally { f.close(); }
}

function casAndRetryTests() {
  const f = alertFixture();
  try {
    f.gate('open');
    f.addMessage(901);
    const first = f.queue({id: 1101, target: 901, text: 'initial'});
    f.duringHook(() => {
      f.db.prepare('update messages set text=? where chat_id=? and msg_id=?').run('edited during webhook', DUKSUA, 1101);
      assert.strictEqual(f.L.queueOwnerReply(f.db, {chat_id: DUKSUA, msg_id: 1101, date: NOW,
        text: 'edited during webhook', links: [], sender_id: OWNER, reply_to: 901}, OWNER), 1);
    });
    f.run();
    const newer = f.db.prepare('select * from owner_replies where key=?').get(first.key);
    assert.strictEqual(f.hooks[0].payload.items[0].revision, 1);
    assert.strictEqual(newer.revision, 2);
    assert.strictEqual(newer.status, 'pending', 'an accepted older revision cannot mark the edited reply sent');
    f.run();
    assert.strictEqual(f.hooks[1].payload.items[0].revision, 2);
    assert.strictEqual(f.db.prepare('select status from owner_replies where key=?').get(first.key).status, 'sent');
    assert.strictEqual(f.db.prepare('select sent_ts from owner_replies where key=?').get(first.key).sent_ts, NOW);

    f.run();
    assert.strictEqual(f.hooks.length, 2, 'recently sent replies are not repeated');
    f.db.prepare('update owner_replies set sent_ts=? where key=?').run(NOW - 7199, first.key);
    f.run();
    assert.strictEqual(f.hooks.length, 2, 'retry waits for the full two-hour interval');
    f.db.prepare('update owner_replies set sent_ts=? where key=?').run(NOW - 7200, first.key);
    f.run();
    assert.strictEqual(f.hooks.length, 3, 'sent reply is retried at two hours');
    assert.strictEqual(f.hooks[2].payload.items[0].retry, true);
    assert.strictEqual(f.db.prepare('select status from owner_replies where key=?').get(first.key).status, 'sent');

    f.db.prepare("update owner_replies set status='answered', sent_ts=? where key=?").run(NOW - 20000, first.key);
    f.run();
    assert.strictEqual(f.hooks.length, 3, 'answered replies are excluded from retries');
    assert.strictEqual(f.db.prepare('select status from owner_replies where key=?').get(first.key).status, 'answered');
  } finally { f.close(); }
}

async function main() {
  assert.ok(fs.existsSync(BS), 'Missing real better-sqlite3 fixture dependency: ' + BS);
  Database = require(BS);
  try {
    await collectorTests();
    ownerReplyDispatchTests();
    duksuaQuestionDispatchTests();
    gateAndFailureTests();
    casAndRetryTests();
    console.log('owner reply intake scenarios passed');
  } finally {
    for (const base of fixtures) fs.rmSync(base, {recursive: true, force: true});
  }
}

main().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
