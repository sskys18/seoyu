'use strict';

// Standalone: node tests/research-intake.test.js. No Telegram, subprocesses or network.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/group-261213/link-research');
const DUKSUA = '-1000000000101', OTHER = '-1009999999999', OWNER = '123456789';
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

async function collectorFixture(self = {self: true, bot: false, id: OWNER}, tracked = true) {
  const f = fixture(), calls = [], queued = [], handlers = [], exits = [], logs = [];
  const CONVO = Object.freeze({[DUKSUA]: null});
  if (!tracked) fs.writeFileSync(path.join(f.data, 'chats.json'), '[]');
  const client = {
    async connect() { calls.push('connect'); },
    async getMe() { calls.push('getMe'); return self; },
    async getDialogs() { calls.push('getDialogs'); return [{entity: {id: OTHER}, dialog: {}}, {entity: {id: DUKSUA}, dialog: {}}]; },
    async getMessages() { calls.push('getMessages'); return []; },
    addEventHandler(handler, event) { calls.push('handler'); handlers.push({handler, event: event.kind}); },
    invoke() { return deny('Telegram invoke'); },
  };
  const lib = {
    makeClient() { calls.push('makeClient'); return client; },
    utils: {getPeerId: peer => peer.id},
    sleep: () => new Promise(() => {}),
    withFlood: fn => fn(), Api: {},
  };
  const ledger = {
    DUKSUA,
    TRENDING: Object.freeze({chat: DUKSUA, thread: null}),
    CONVO,
    OWN_BOT: '1000000003',
    migrate(db) {
      calls.push('migrate');
      assert.ok(db.prepare("select 1 from sqlite_master where name='messages'").get());
    },
    queueOwnerReply() { return 0; },        // reply conversations are covered by owner-reply-intake.test.js
    isBotReplyTarget() { return false; },
    queueLinkResearch(db, message, ownerId) {
      if (!Object.hasOwn(CONVO, message.chat_id) || message.sender_id === '1000000003') return 0;
      const row = db.prepare('select * from messages where chat_id=? and msg_id=?').get(message.chat_id, message.msg_id);
      assert.ok(row, 'queue runs after the source message is stored');
      assert.strictEqual(row.text, message.text);
      assert.deepStrictEqual(JSON.parse(row.links), plain(message.links), 'edited links are persisted before enqueue');
      const storedFwd = row.fwd_from ? JSON.parse(row.fwd_from) : null;
      assert.deepStrictEqual(plain(message.fwd), storedFwd && storedFwd.peer !== null && storedFwd.post !== null
        ? {peer: storedFwd.peer, post: storedFwd.post} : null, 'forward identity comes from stored fwd_from');
      queued.push({message: plain(message), ownerId});
    },
  };
  const proc = {
    env: {TG_COLLECTOR: '1', TG_COLLECTOR_LOCKED: '1'}, pid: 10, ppid: 9,
    exit: code => exits.push(code), on() {},
  };
  let thrown;
  try {
    f.execute('oci/tg/collector.js', {
      './lib': lib, [path.join(f.tg, 'alert/ledger')]: ledger,
      [path.join(f.tg, 'gram/node_modules/telegram/events')]: {NewMessage: class { constructor() { this.kind = 'new'; } }},
      [path.join(f.tg, 'gram/node_modules/telegram/events/EditedMessage')]: {EditedMessage: class { constructor() { this.kind = 'edit'; } }},
      child_process: {execSync: () => Buffer.from('')},
    }, proc, logs);
  } catch (error) { thrown = error; }
  // Drain only promise continuations; collector sleeps and timers never run.
  for (let i = 0; i < 30; i++) await Promise.resolve();
  return {...f, calls, queued, handlers, exits, logs, thrown};
}

function message(id, replyTo, text = 'https://example.org/article', extra = {}) {
  return {className: 'Message', id, peerId: {id: DUKSUA}, fromId: {id: OWNER}, date: NOW,
    message: text, replyTo, ...extra};
}

async function collectorTests() {
  const f = await collectorFixture();
  try {
    assert.ifError(f.thrown);
    assert.deepStrictEqual(f.exits, []);
    assert.deepStrictEqual(f.calls.slice(0, 5), ['migrate', 'makeClient', 'connect', 'getMe', 'getDialogs']);
    assert.deepStrictEqual(f.handlers.map(h => h.event), ['new', 'edit', 'new']);  // the last is inbox triage
    const emit = async (kind, m) => f.handlers.find(h => h.event === kind).handler({message: m});
    await emit('new', message(101, null, 'Read this', {
      entities: [{url: 'https://example.org/hidden'}],
    }));
    await emit('new', message(102, {replyToMsgId: 101}));
    await emit('new', message(103, {replyToMsgId: 102}));
    await emit('new', message(104, {replyToMsgId: 103}));
    await emit('new', message(105, null));
    await emit('new', message(106, {replyToMsgId: 104}, 'https://x.com/user/status/123 t.me/channel/45'));
    await emit('edit', message(101, null, 'https://example.org/edited', {
      editDate: NOW + 1, entities: [{url: 'https://example.org/hidden-edited'}, {url: 'https://example.org/edited'}],
    }));
    await emit('new', message(109, null, 'forwarded post', {
      fwdFrom: {fromId: {id: '-1000000000205'}, channelPost: 44905},
    }));
    await emit('new', message(110, null, 'other group link https://example.org/other', {peerId: {id: OTHER}}));
    assert.deepStrictEqual(f.queued.map(q => q.message.reply_to), [null, 101, 102, 103, null, 104, null, null]);
    assert.ok(f.queued.every(q => q.ownerId === OWNER && q.message.sender_id === OWNER));
    assert.deepStrictEqual(f.queued[7].message.fwd, {peer: '-1000000000205', post: 44905});
    assert.ok(f.queued.slice(0, 7).every(q => q.message.fwd === null));
    assert.deepStrictEqual(f.queued[0].message.links, ['https://example.org/hidden']);
    assert.deepStrictEqual(f.queued[5].message.links, ['https://x.com/user/status/123', 't.me/channel/45']);
    assert.deepStrictEqual(f.queued[6].message.links, ['https://example.org/edited', 'https://example.org/hidden-edited']);
    const db = f.open();
    const stored = db.prepare('select * from messages where chat_id=? and msg_id=101').get(DUKSUA);
    assert.strictEqual(stored.edit_date, NOW + 1);
    assert.strictEqual(stored.sender_id, OWNER);
    assert.strictEqual(stored.reply_to, null);
    assert.strictEqual(db.prepare('select count(*) n from messages').get().n, 8);
    assert.ok(db.prepare('select 1 from messages where chat_id=? and msg_id=110').get(OTHER));
    assert.ok(!f.queued.some(q => q.message.chat_id === OTHER));
    const before = f.queued.length;
    await emit('new', message(107, null, 'ignored', {className: 'MessageService'}));
    await emit('new', message(108, null, 'untracked', {peerId: {id: '-1008888888'}}));
    assert.strictEqual(f.queued.length, before);
    assert.strictEqual(f.calls.filter(c => c === 'makeClient').length, 1, 'one collector client only');
    assert.strictEqual(f.calls.filter(c => c === 'connect').length, 1);
    assert.strictEqual(f.calls.filter(c => c === 'getMe').length, 1);
  } finally { f.close(); }

  for (const self of [
    {self: true, bot: true, id: OWNER}, {self: false, bot: false, id: OWNER},
    {bot: false, id: OWNER}, {self: true, bot: false, id: '0'},
    {self: true, bot: false, id: '-1'}, {self: true, bot: false, id: 'not-an-id'},
  ]) {
    const invalid = await collectorFixture(self);
    try {
      assert.deepStrictEqual(invalid.exits, [1]);
      assert.match(invalid.logs.join('\n'), /authenticated personal Telegram account/);
      assert.strictEqual(invalid.handlers.length, 0);
      assert.strictEqual(invalid.queued.length, 0);
      assert.ok(!invalid.calls.includes('getDialogs'));
    } finally { invalid.close(); }
  }
  const missing = await collectorFixture(undefined, false);
  try {
    assert.match(String(missing.thrown), /requires 확산 그룹/);
    assert.ok(!missing.calls.includes('makeClient'));
  } finally { missing.close(); }
}

function alertFixture(storyOverrides = {}) {
  const f = fixture(), hooks = [], processes = [], logs = [];
  let response = {status: 0, stdout: '200', stderr: ''}, duringHook;
  const proc = {env: {}, argv: [], exit: code => { throw {fixtureExit: code}; }};
  f.senderModes = [];
  const subprocess = {
    spawnSync(command, args, options) {
      processes.push(command);
      if (command === 'flock') return {status: 0}; // OS locking is covered by knowledge-gate.test.js.
      if (command === 'ps') return {status: 0, stdout: 'fixture-start\n'};
      // Record sender modes without contacting Telegram.
      if (command === 'node' && /alert\/send\.js$/.test(args[0]) && ['typing', 'flush'].includes(args[1])) {
        f.senderModes.push(args[1]);
        return {status: 0, stdout: '', stderr: ''};
      }
      if (command !== 'curl') return deny('spawn ' + command);
      const payload = JSON.parse(options.input);
      hooks.push({args: plain(args), payload});
      if (duringHook) duringHook(payload);
      return response;
    },
    execFileSync: () => deny('execFileSync'),
    // the button poller (send.js buttons) always runs (inbox cards, owner 2026-12-03); record it, never run it
    spawn(command, args) {
      processes.push(command + ' ' + (args || []).join(' '));
      const on = () => child;
      const child = {stdout: {on}, stderr: {on}, on, kill() {}};
      return child;
    },
  };
  const L = f.execute('oci/tg/alert/ledger.js', {child_process: subprocess}, proc);
  // Release admission is unrelated to intake. All migration, gate, queue and CAS SQL remain real.
  let admissions = 0;
  const ledger = {...L, releaseAdmission: () => { admissions++; return {ok: true, epoch: 'fixture'}; }};
  const db = f.open();
  db.exec(`create table messages(chat_id text,msg_id integer,username text,title text,chat_type text,date integer,
    edit_date integer,text text,views integer,forwards integer,reactions text,fwd_from text,links text,
    first_seen integer,updated integer,is_core integer default 0,sender_id text,reply_to integer,
    media_type text,grouped_id text,primary key(chat_id,msg_id));`);
  L.migrate(db);
  db.prepare('insert into alertd_state values(?,?)').run('duksua_rowid', '0');
  fs.writeFileSync(path.join(f.alert, '.webhooks.json'), JSON.stringify({
    duksua: {url: 'https://example.invalid/existing-duksua', header: 'x-fixture', key: 'not-a-secret'},
    research: {url: 'https://example.invalid/research', header: 'x-fixture', key: 'not-a-secret'},
  }));
  const gate = state => fs.writeFileSync(path.join(f.data, 'knowledge-dispatch.json'), JSON.stringify({
    state, reason: 'fixture', since: new FixedDate().toISOString(),
  }));
  const queue = (id = 201, url = 'https://example.org/research') => {
    const links = Array.isArray(url) ? url : [url];
    assert.strictEqual(L.queueLinkResearch(db, {chat_id: DUKSUA, msg_id: id, date: NOW,
      sender_id: OWNER, text: '@another_bot research request ' + id, links}, OWNER), 1);
    return db.prepare('select * from link_research where msg_id=?').get(id);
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
          ...storyOverrides,
        },
      }, proc, logs);
    } catch (error) {
      if (!Object.hasOwn(error, 'fixtureExit')) throw error;
      exit = error.fixtureExit;
    }
    assert.strictEqual(exit, 0, logs.slice(start).join('\n'));
    const output = logs.slice(start).join('\n');
    if (expectedError) assert.match(output, expectedError);
    else assert.doesNotMatch(output, /(?:duksua|link research|spread) error/, 'pass must not swallow fixture failures');
  };
  return {...f, db, L, hooks, processes, queue, gate, run, logs,
    response: value => { response = value; }, duringHook: fn => { duringHook = fn; }, admissions: () => admissions};
}

function alertTests() {
  const f = alertFixture();
  try {
    f.gate('open');
    const row = f.queue(201, ['https://example.org/research', 'https://example.org/second']);
    // A just-arrived Duksua post holds its own batch for ten minutes. Explicit requests do not wait.
    f.db.prepare('insert into messages(chat_id,msg_id,date,text,links) values(?,?,?,?,?)')
      .run('-1000000000101', 301, NOW, 'Recent Duksua post with enough substance remains debounced', '[]');
    f.run();
    assert.strictEqual(f.hooks.length, 1);
    const {args, payload} = f.hooks[0];
    assert.ok(args.includes('https://example.invalid/research'), 'link research goes to the gajae-way research hook');
    assert.strictEqual(payload.kind, 'link_research_batch');
    assert.strictEqual(payload.count, 1);
    const item = payload.items[0];
    assert.match(item.research_key, /^research:[0-9a-f]{64}$/);
    assert.strictEqual(item.research_key, row.key);
    assert.strictEqual(item.revision, 1);
    assert.strictEqual(item.msg_key, DUKSUA + ':201');
    assert.strictEqual(item.chat_id, DUKSUA);
    assert.strictEqual(item.chat, 'duksua');
    assert.strictEqual(item.msg_id, 201);
    assert.strictEqual(item.reply_to, 201);
    assert.strictEqual(item.url, row.url);
    assert.deepStrictEqual(item.links, ['https://example.org/research', 'https://example.org/second']);
    assert.strictEqual(item.link, 'https://t.me/c/0000000101/201');
    assert.strictEqual(item.text, '@another_bot research request 201');
    assert.strictEqual(item.date_kst, new Date((NOW + 9 * 3600) * 1000).toISOString().slice(0, 16));
    assert.strictEqual(item.forced, true);
    assert.strictEqual(item.depth, 'deep', 'a member gets the full research standard');
    assert.strictEqual(item.retry, false);
    assert.strictEqual(item.status, 'pending');
    const outbox = path.join(f.alert, 'outbox');
    assert.deepStrictEqual(f.senderModes, ['typing']);
    assert.deepStrictEqual(fs.readdirSync(path.join(f.alert, 'outbox')), []);
    const sent = f.db.prepare('select * from link_research').get();
    assert.strictEqual(sent.status, 'sent');
    assert.strictEqual(sent.sent_ts, NOW);
    assert.strictEqual(sent.updated, NOW);
    assert.strictEqual(f.db.prepare('select status from duksua_ledger').get().status, 'pending');
    f.run();
    assert.strictEqual(f.hooks.length, 1, 'accepted requests are not immediately repeated');
    assert.ok(f.processes.every(command => ['curl', 'flock', 'node'].includes(command) || /send\.js buttons$/.test(command)));
    assert.deepStrictEqual(f.senderModes, ['typing'], 'no second action on the next pass');
    assert.strictEqual(f.db.prepare("select count(*) n from stories where kind='research'").get().n, 0, 'no preparation post');
  } finally { f.close(); }

  for (const state of ['closed', 'missing']) {
    const held = alertFixture();
    try {
      const row = held.queue();
      if (state === 'closed') held.gate(state);
      held.run('--pass', state === 'missing' ? /knowledge dispatch gate file is missing/ : null);
      assert.strictEqual(held.hooks.length, 0);
      assert.strictEqual(held.db.prepare('select status from link_research where key=?').get(row.key).status, 'pending');
      held.gate('open');
      held.run();
      assert.strictEqual(held.hooks.length, 1, 'opening gate resumes queued work');
    } finally { held.close(); }
  }

  for (const failure of [{status: 0, stdout: '503', stderr: ''}, {status: 7, stdout: '', stderr: 'fixture connection failure'}]) {
    const failed = alertFixture();
    try {
      failed.gate('open');
      failed.queue();
      failed.response(failure);
      failed.run();
      assert.deepStrictEqual(plain(failed.db.prepare('select status,sent_ts from link_research').get()), {status: 'pending', sent_ts: null});
      assert.strictEqual(failed.db.prepare('select ok from webhook_log').get().ok, 0);
      failed.response({status: 0, stdout: '202', stderr: ''});
      failed.run();
      assert.strictEqual(failed.db.prepare('select status from link_research').get().status, 'sent');
    } finally { failed.close(); }
  }

  const cas = alertFixture();
  try {
    cas.gate('open');
    const first = cas.queue();
    cas.duringHook(() => cas.queue(202));
    cas.run();
    const newer = cas.db.prepare('select * from link_research where key=?').get(first.key);
    assert.strictEqual(cas.hooks[0].payload.items[0].revision, 1);
    assert.strictEqual(newer.revision, 2);
    assert.strictEqual(newer.msg_key, DUKSUA + ':202');
    assert.strictEqual(newer.reply_to, 201, 'reposts retain the original reply target');
    assert.strictEqual(newer.status, 'pending', 'old webhook acceptance cannot acknowledge a newer revision');
    assert.strictEqual(newer.sent_ts, null);
    cas.duringHook(null);
    cas.run();
    assert.strictEqual(cas.hooks[1].payload.items[0].revision, 2);
    assert.strictEqual(cas.db.prepare('select status from link_research').get().status, 'sent');
  } finally { cas.close(); }

  const retry = alertFixture();
  try {
    retry.gate('open');
    const cases = [
      ['pending', null, true], ['sent', NOW - 7200, true], ['sent', NOW - 7199, false],
      ['capture-pending', NOW - 7201, true], ['capture-pending', NOW - 7199, false],
      ['captured', NOW - 9000, false], ['appended', NOW - 9000, false], ['skipped', null, false],
      ['sent', null, true],
    ];
    const expected = [];
    for (let i = 0; i < cases.length; i++) {
      const [status, timestamp, include] = cases[i];
      const row = retry.queue(400 + i, 'https://example.org/retry/' + i);
      retry.db.prepare('update link_research set status=?,sent_ts=?,capture=?,capture_commit=?,capture_sha256=? where key=?')
        .run(status, timestamp, 'Resource/fixture.md', 'a'.repeat(40), 'b'.repeat(64), row.key);
      if (include) expected.push(row.key);
    }
    retry.run();
    const items = retry.hooks[0].payload.items;
    assert.deepStrictEqual(items.map(item => item.research_key).sort(), expected.sort());
    assert.ok(items.filter(item => item.status !== 'pending').every(item => item.retry));
    const capture = items.find(item => item.status === 'capture-pending');
    assert.strictEqual(capture.capture, 'Resource/fixture.md');
    assert.strictEqual(capture.capture_commit, 'a'.repeat(40));
    assert.strictEqual(capture.capture_sha256, 'b'.repeat(64));
    const retained = retry.db.prepare('select status,sent_ts from link_research where key=?').get(capture.research_key);
    assert.strictEqual(retained.status, 'capture-pending');
    assert.strictEqual(retained.sent_ts, NOW);
  } finally { retry.close(); }

  const dry = alertFixture();
  try {
    dry.gate('open');
    dry.queue();
    const before = dry.db.prepare('select * from link_research').all();
    dry.run('--once');
    assert.deepStrictEqual(dry.db.prepare('select * from link_research').all(), before, '--once rolls back acceptance');
    assert.strictEqual(dry.hooks.length, 0);
    assert.strictEqual(dry.processes.length, 1, 'only the mocked gate lock is acquired');
    assert.strictEqual(dry.admissions(), 0);
    assert.match(dry.logs.join('\n'), /would POST webhook research/);
    assert.strictEqual(dry.db.prepare('select count(*) n from webhook_log').get().n, 0);
  } finally { dry.close(); }
}

function duksuaRequestAndDispositionTests() {
  const f = alertFixture();
  try {
    f.gate('open');
    const insert = (msgId, senderId, text, links = [], replyTo = null, forwarded = null) => f.db.prepare(`insert into messages
      (chat_id,msg_id,title,chat_type,date,text,links,sender_id,reply_to,fwd_from) values(?,?,?,?,?,?,?,?,?,?)`)
      .run(DUKSUA, msgId, '확산 그룹', 'supergroup', NOW, text, JSON.stringify(links), senderId, replyTo,
        forwarded ? JSON.stringify(forwarded) : null);
    insert(301, '1000000003', 'Alert bot response');
    insert(302, '777777', '@another_bot what does this mean?');
    insert(303, '888888', 'member reply to bot', [], 301);
    insert(304, '999999', 'A normal Duksua post remains queued for its batch.');
    insert(305, '666666', '@another_bot research https://example.org/duksua', ['https://example.org/duksua']);
    const question = {chat_id: DUKSUA, msg_id: 302, date: NOW, text: '@another_bot what does this mean?',
      links: [], sender_id: '777777', reply_to: null};
    const conversation = {chat_id: DUKSUA, msg_id: 303, date: NOW, text: 'member reply to bot',
      links: [], sender_id: '888888', reply_to: 301};
    const linkRequest = {chat_id: DUKSUA, msg_id: 305, date: NOW, text: '@another_bot research https://example.org/duksua',
      links: ['https://example.org/duksua'], sender_id: '666666', reply_to: null};
    const unmentionedRequest = {...linkRequest, msg_id: 306, text: 'research https://example.org/unmentioned',
      links: ['https://example.org/unmentioned']};
    const botRequest = {...linkRequest, msg_id: 307, sender_id: '1000000003'};
    const unmentionedQuestion = {chat_id: DUKSUA, msg_id: 308, date: NOW, text: 'what does this mean?',
      links: [], sender_id: '777777', reply_to: null};
    assert.strictEqual(f.L.queueOwnerReply(f.db, question, OWNER), 1);
    assert.strictEqual(f.L.queueOwnerReply(f.db, conversation, OWNER), 1);
    assert.strictEqual(f.L.queueOwnerReply(f.db, linkRequest, OWNER), 0);
    assert.strictEqual(f.L.queueOwnerReply(f.db, unmentionedQuestion, OWNER), 0, 'unreplied questions require the bot mention');
    assert.strictEqual(f.L.queueOwnerReply(f.db, botRequest, OWNER), 0, 'own-bot messages are not owner replies');
    assert.strictEqual(f.L.queueLinkResearch(f.db, linkRequest, OWNER), 1);
    assert.strictEqual(f.L.queueLinkResearch(f.db, unmentionedRequest, OWNER), 0, 'link research requires the bot mention');
    assert.strictEqual(f.L.queueLinkResearch(f.db, botRequest, OWNER), 0, 'own-bot messages cannot request link research');

    f.run();
    const linkBatch = f.hooks.find(hook => hook.payload.kind === 'link_research_batch').payload;
    const research = linkBatch.items[0];
    assert.strictEqual(research.chat_id, DUKSUA);
    assert.strictEqual(research.chat, 'duksua');
    assert.strictEqual(research.msg_key, `${DUKSUA}:305`);
    assert.strictEqual(research.link, 'https://t.me/c/0000000101/305');
    const replyBatch = f.hooks.find(hook => hook.payload.kind === 'owner_reply_batch').payload;
    assert.ok(replyBatch.items.every(item => item.chat_id === DUKSUA && item.chat === 'duksua'));
    const dispositions = new Map(f.db.prepare('select msg_id,status,reason from duksua_ledger').all().map(row => [row.msg_id, row]));
    assert.strictEqual(dispositions.get(301).reason, 'alert bot message');
    assert.strictEqual(dispositions.get(302).reason, 'bot conversation, answered in chat');
    assert.strictEqual(dispositions.get(303).reason, 'bot conversation, answered in chat');
    assert.strictEqual(dispositions.get(305).reason, 'bot conversation, answered in chat');
    assert.strictEqual(dispositions.get(304).status, 'pending');

    const researchKey = research.research_key, replyKey = `reply:${DUKSUA}:302`;
    for (const key of [researchKey, replyKey]) {
      const claim = f.L.claimNext(f.db, path.join(f.alert, 'outbox'), key, {epoch: 'fixture'});
      assert.strictEqual(claim.status, 'idle');
    }
    assert.deepStrictEqual(f.senderModes, ['typing'], 'coalesce concurrent batches in the same group');

    const forwardedLinks = ['https://example.org/first', 'https://example.org/second', 'https://example.org/third'];
    insert(306, '777777', '@another_bot research these sources', forwardedLinks, null,
      {peer: '-1000000000205', post: 44905});
    assert.strictEqual(f.L.queueStoredMessage(f.db, DUKSUA, 306, OWNER), 1);
    const forwardedKey = 'research:' + f.L.sha256(`${DUKSUA}\nfwd:-1000000000205/44905`);
    const forwarded = f.db.prepare('select * from link_research where key=?').get(forwardedKey);
    assert.strictEqual(forwarded.depth, 'deep');
    assert.strictEqual(forwarded.msg_id, 306);
    assert.deepStrictEqual(JSON.parse(forwarded.links), forwardedLinks);
  } finally { f.close(); }
}

function duksuaCoverageTests() {
  const channelRows = Array.from({length: 8}, (_, i) => ({chat_id: `-100${i + 1}`, msg_id: i + 1,   // a fast spread (8 chats)
    title: `channel ${i + 1}`, chat_type: 'channel', date: NOW, text: 'shared story', links: '[]'}));
  const f = alertFixture({
    cluster: rows => [rows.filter(row => String(row.chat_id) !== DUKSUA)],
    describe: rows => {
      const chats = rows.map(row => ({id: row.chat_id, title: row.title}));
      return {msg_keys: rows.map(row => `${row.chat_id}:${row.msg_id}`), chats, snippet: 'shared story',
        first: '15:00', last: '15:00', first_chat: chats[0].title, tickers: [], links: [], n_chats: chats.length};
    },
  });
  try {
    f.gate('open');
    const insert = f.db.prepare(`insert into messages(chat_id,msg_id,title,chat_type,date,text,links,fwd_from,sender_id)
      values(?,?,?,?,?,?,?,?,?)`);
    for (const row of channelRows) insert.run(row.chat_id, row.msg_id, row.title, row.chat_type, row.date, row.text, row.links, null, null);
    insert.run(DUKSUA, 990, '확산 그룹', 'supergroup', NOW, 'bot answer', '[]', JSON.stringify({peer: '-1001', post: 1}), '1000000003');
    f.run();
    const story = f.db.prepare("select * from stories where key='story:-1001:1'").get();
    assert.ok(story);
    assert.strictEqual(story.duksua, 0, 'a bot-authored forward does not count as Duksua coverage');
    assert.ok(f.L.pendingKeys(f.db).includes('story:-1001:1'));
    assert.strictEqual(f.L.stillEligible(f.db, 'story:-1001:1'), true);
  } finally { f.close(); }

  const link = 'https://example.org/already-posted';
  const linked = alertFixture({
    cluster: rows => [rows.filter(row => String(row.chat_id) !== DUKSUA)],
    describe: rows => {
      const chats = rows.map(row => ({id: row.chat_id, title: row.title}));
      return {msg_keys: rows.map(row => `${row.chat_id}:${row.msg_id}`), chats, snippet: 'shared story',
        first: '15:00', last: '15:00', first_chat: chats[0].title, tickers: [], links: [link], n_chats: chats.length};
    },
  });
  try {
    linked.gate('open');
    const insert = linked.db.prepare(`insert into messages(chat_id,msg_id,title,chat_type,date,text,links,sender_id)
      values(?,?,?,?,?,?,?,?)`);
    for (const row of channelRows) insert.run(row.chat_id, row.msg_id, row.title, row.chat_type, row.date, row.text, row.links, null);
    insert.run(DUKSUA, 991, '확산 그룹', 'supergroup', NOW, 'Shared source already posted here', JSON.stringify([link]), '777777');
    linked.run();
    const story = linked.db.prepare("select * from stories where key='story:-1001:1'").get();
    assert.ok(story);
    assert.strictEqual(story.duksua, 1, 'a recent non-bot 확산 그룹 link counts as coverage');
    assert.strictEqual(story.alerted, 0, 'spread already present in 확산 그룹 is suppressed');
    assert.ok(!linked.L.pendingKeys(linked.db).includes('story:-1001:1'));
    assert.doesNotMatch(linked.logs.join('\n'), /spread alert/);
  } finally { linked.close(); }
}

function deepToGajaewayTests() {
  const f = alertFixture();
  try {
    f.gate('closed');
    const text = '@another_bot research https://example.org/deep';
    f.db.prepare(`insert into messages(chat_id,msg_id,title,chat_type,date,text,links,sender_id) values(?,?,?,?,?,?,?,?)`)
      .run(DUKSUA, 401, '확산 그룹', 'supergroup', NOW, text, JSON.stringify(['https://example.org/deep']), f.L.OWNER);
    assert.strictEqual(f.L.queueLinkResearch(f.db, {chat_id: DUKSUA, msg_id: 401, date: NOW, sender_id: f.L.OWNER, text,
      links: ['https://example.org/deep'], reply_to: null}, OWNER), 1);
    // 11-01 regression: while the knowledge gate is closed nothing goes out, however many passes run
    f.run(); f.run(); f.run();
    assert.strictEqual(f.hooks.length, 0, 'a closed gate sends nothing');
    f.gate('open');
    f.run();
    const sent = f.hooks.filter(h => h.payload.kind === 'link_research_batch');
    assert.strictEqual(sent.length, 1, 'owner deep research is sent once');
    assert.ok(sent[0].args.includes('https://example.invalid/research'), 'to gajae-way, not Grok (owner 2026-11-03)');
    assert.ok(sent[0].payload.items.every(it => it.depth === 'deep' && it.shadow === undefined));
    assert.ok(!f.hooks.some(h => h.args.includes('https://example.invalid/existing-duksua')), 'Grok is never called');
  } finally { f.close(); }
}

async function main() {
  assert.ok(fs.existsSync(BS), 'Missing real better-sqlite3 fixture dependency: ' + BS);
  Database = require(BS);
  try {
    await collectorTests();
    alertTests();
    duksuaRequestAndDispositionTests();
    duksuaCoverageTests();
    deepToGajaewayTests();
    console.log('research intake scenarios passed');
  } finally {
    // Never remove the shared evidence root or another test run's scratch.
    for (const base of fixtures) fs.rmSync(base, {recursive: true, force: true});
  }
}

main().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
