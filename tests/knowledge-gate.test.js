'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {spawn, spawnSync} = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const RUN = '01a14d38-3828-738a-b68f-68b33aebb93f';
const SCRATCH = path.join(ROOT, 'evidence/research-261213', RUN, 'scratch-capture');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const ALERTD_SOURCE = path.join(ROOT, 'oci/tg/alert/alertd.js');
const LEDGER_SOURCE = path.join(ROOT, 'oci/tg/alert/ledger.js');
const fixtures = [];

const STORY_STUB = `
'use strict';
const DUKSUA = '-1000000000101';
module.exports = {
  cluster(rows) {
    const spread = rows.filter(row => String(row.chat_id) !== DUKSUA);
    return spread.length ? [spread] : [];
  },
  describe(rows) {
    const byId = new Map(rows.map(row => [String(row.chat_id), {id: String(row.chat_id), title: 'Chat ' + row.chat_id}]));
    const chats = [...byId.values()];
    return {
      chats,
      msg_keys: rows.map(row => String(row.chat_id) + ':' + row.msg_id),
      n_chats: chats.length,
      snippet: 'fixture trending story',
      first: '2026-10-21 14:00',
      last: '2026-10-21 14:00',
      first_chat: chats[0].title,
      tickers: [],
      links: [],
    };
  },
  tickersOf: () => [],
  isSpam: () => false,
  isMuted: () => false,
  MAJORS: new Set(),
  link: ({id}, msgId) => 'https://t.me/c/' + String(id).replace(/^-100/, '') + '/' + msgId,
  normUrl: value => String(value || ''),
};
`;

function localize(source, tg) {
  return source
    .replace('/workspace/tg/gram/node_modules/better-sqlite3', BS)
    .replaceAll('/workspace/tg', tg)
}

const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

function childResult(child) {
  let output = '';
  child.stdout.on('data', chunk => { output += chunk; });
  child.stderr.on('data', chunk => { output += chunk; });
  return new Promise(resolve => child.once('close', (status, signal) => resolve({status, signal, output})));
}

async function waitForFile(file, child, label) {
  const until = Date.now() + 10_000;
  while (Date.now() < until) {
    if (fs.existsSync(file)) return;
    if (child.exitCode !== null) throw new Error(`${label} exited before creating ${file}: ${child.exitCode}`);
    await delay(10);
  }
  throw new Error(`timed out waiting for ${label} to create ${file}`);
}

function makeFixture() {
  fs.mkdirSync(SCRATCH, {recursive: true});
  const base = fs.mkdtempSync(path.join(SCRATCH, 'knowledge-gate-'));
  fixtures.push(base);
  const tg = path.join(base, 'tg');
  const data = path.join(tg, 'data');
  const alert = path.join(tg, 'alert');
  const bin = path.join(base, 'bin');
  fs.mkdirSync(data, {recursive: true});
  fs.mkdirSync(alert, {recursive: true});
  fs.mkdirSync(path.join(alert, 'outbox'), {recursive: true});
  fs.mkdirSync(bin, {recursive: true});

  const ledger = path.join(alert, 'ledger.js');
  const alertd = path.join(alert, 'alertd.js');
  const hookLog = path.join(base, 'webhook-calls.log');
  const hookBodies = path.join(base, 'webhook-bodies.log');
  const gateFile = path.join(data, 'knowledge-dispatch.json');
  const dbPath = path.join(data, 'tg.db');
  let ledgerSource = localize(fs.readFileSync(LEDGER_SOURCE, 'utf8'), tg);
  const ledgerExports = '  lockKnowledgeDispatch, knowledgeDispatchStatus};';
  assert.ok(ledgerSource.includes(ledgerExports));
  ledgerSource = ledgerSource.replace(ledgerExports, `${ledgerExports}\nif (process.env.KNOWLEDGE_GATE_TEST === '1') module.exports.releaseAdmission = () => ({ok: true, epoch: 'fixture'});`);
  fs.writeFileSync(ledger, ledgerSource);
  fs.writeFileSync(alertd, localize(fs.readFileSync(ALERTD_SOURCE, 'utf8'), tg));
  fs.writeFileSync(path.join(tg, 'story.js'), STORY_STUB);
  fs.writeFileSync(path.join(alert, 'send.js'), 'process.exit(0);\n');
  fs.writeFileSync(path.join(alert, '.webhooks.json'), JSON.stringify({
    duksua: {url: 'https://example.invalid/duksua', header: 'x-test', key: 'fixture-only'},
    xcheck: {url: 'https://example.invalid/xcheck', header: 'x-test', key: 'fixture-only'},
  }));
  fs.writeFileSync(path.join(data, 'chats.json'), JSON.stringify([{id: '-1000000001', is_core: true}]));
  const curl = path.join(bin, 'curl');
  fs.writeFileSync(curl, `#!/bin/sh
if [ -n "\${WEBHOOK_STARTED:-}" ]; then : > "$WEBHOOK_STARTED"; fi
if [ -n "\${WEBHOOK_RELEASE:-}" ]; then
  while [ ! -e "$WEBHOOK_RELEASE" ]; do sleep 0.01; done
fi
printf '%s\\n' "$*" >> "$WEBHOOK_LOG"
if [ -n "\${WEBHOOK_BODIES:-}" ]; then cat >> "$WEBHOOK_BODIES"; printf '\\n' >> "$WEBHOOK_BODIES"; fi
printf '200'
`);
  fs.chmodSync(curl, 0o755);
  const flock = path.join(bin, 'flock');
  fs.writeFileSync(flock, `#!/usr/bin/env python3
import fcntl
import sys

mode, descriptor = sys.argv[1], int(sys.argv[2])
fcntl.flock(descriptor, fcntl.LOCK_SH if mode == '-s' else fcntl.LOCK_EX)
`);
  fs.chmodSync(flock, 0o755);
  fs.writeFileSync(hookLog, '');

  const db = new (require(BS))(dbPath);
  db.exec(`create table messages(
    chat_id text, msg_id integer, username text, title text, chat_type text, date integer, edit_date integer,
    text text, views integer, forwards integer, reactions text, fwd_from text, links text, first_seen integer,
    updated integer, is_core integer default 0, sender_id text, reply_to integer, media_type text, grouped_id text,
    primary key(chat_id, msg_id)
  ); create table alertd_state(k text primary key, v text);`);
  db.prepare('insert into alertd_state values(?, ?)').run('duksua_rowid', '0');
  db.prepare('insert into alertd_state values(?, ?)').run('duksua_hour', '0');   // daily batch due at any hour
  const date = Math.floor(Date.now() / 1000) - 3600;
  const insert = (chatId, msgId, chatType, text, forwards, at = date) => {
    const writer = new (require(BS))(dbPath);
    try {
      return writer.prepare(`insert into messages(chat_id,msg_id,chat_type,date,text,forwards,links,fwd_from)
        values(?,?,?,?,?,?,?,?)`).run(chatId, msgId, chatType, at, text, forwards, '[]', null);
    } finally { writer.close(); }
  };
  const addDuksua = id => insert('-1000000000101', id, 'supergroup',
    'A valid pending knowledge capture fixture ' + id, 0);
  const addTrending = () => {
    for (let i = 1; i <= 8; i++) insert('-10000000' + String(i).padStart(2, '0'), i, 'channel',
      'Fixture story appearing in tracked channels', i, date + 3540);   // fast spread: 8 chats within 15 min
  };
  db.close();

  const runLedger = (...args) => {
    const result = spawnSync(process.execPath, [ledger, 'knowledge-gate', ...args], {
      cwd: ROOT, encoding: 'utf8', env: {...process.env, PATH: `${bin}:${process.env.PATH}`},
    });
    assert.strictEqual(result.status, 0, `${result.stdout}\n${result.stderr}`);
    return JSON.parse(result.stdout);
  };
  const startLedger = (...args) => spawn(process.execPath, [ledger, 'knowledge-gate', ...args], {
    cwd: ROOT, env: {...process.env, PATH: `${bin}:${process.env.PATH}`},
  });
  let lastAlertOutput = '';
  const runAlert = () => {
    const result = spawnSync(process.execPath, [alertd, '--pass'], {
      cwd: ROOT,
      encoding: 'utf8',
      env: {...process.env, KNOWLEDGE_GATE_TEST: '1', PATH: `${bin}:${process.env.PATH}`, WEBHOOK_LOG: hookLog, WEBHOOK_BODIES: hookBodies},
    });
    lastAlertOutput = `${result.stdout}\n${result.stderr}`;
    assert.strictEqual(result.status, 0, `${result.stdout}\n${result.stderr}`);
  };
  const startAlert = extraEnv => spawn(process.execPath, [alertd, '--pass'], {
    cwd: ROOT,
    env: {...process.env, KNOWLEDGE_GATE_TEST: '1', PATH: `${bin}:${process.env.PATH}`, WEBHOOK_LOG: hookLog, ...extraEnv},
  });
  const read = query => {
    const reader = new (require(BS))(dbPath, {readonly: true});
    try { return reader.prepare(query).all(); }
    finally { reader.close(); }
  };
  return {base, data, alert, gateFile, hookLog, hookBodies, dbPath, insert, addDuksua, addTrending, runLedger, startLedger, runAlert, startAlert, read,
    alertOutput: () => lastAlertOutput};
}

async function main() {
try {
  assert.ok(fs.existsSync(BS), `better-sqlite3 test module missing: ${BS}`);

  const closed = makeFixture();
  closed.addDuksua(101);
  closed.addTrending();
  const closedState = closed.runLedger('close', 'knowledge install in progress');
  assert.strictEqual(closedState.state, 'closed');
  assert.strictEqual(closedState.reason, 'knowledge install in progress');
  assert.ok(Number.isFinite(Date.parse(closedState.since)));
  assert.ok(fs.statSync(path.join(closed.data, 'knowledge-dispatch.lock')).isFile());
  assert.deepStrictEqual(fs.readdirSync(closed.data).filter(name => name.startsWith('knowledge-dispatch.json.')), []);

  closed.runAlert();
  assert.strictEqual(fs.readFileSync(closed.hookLog, 'utf8').trim(), '');
  assert.strictEqual(closed.read('select status from duksua_ledger').map(row => row.status)[0], 'pending');
  const stories = closed.read('select alerted,duksua from stories');
  assert.deepStrictEqual(stories, [{alerted: 1, duksua: 0}]);
  assert.strictEqual(closed.read("select count(*) n from alertd_state where k like 'deliv:%'")[0].n, 1);

  const opened = closed.runLedger('open', 'knowledge runtime active');
  assert.strictEqual(opened.state, 'open');
  closed.runAlert();
  assert.strictEqual(fs.readFileSync(closed.hookLog, 'utf8').trim().split('\n').length, 1, closed.alertOutput());
  assert.strictEqual(closed.read('select status from duksua_ledger').map(row => row.status)[0], 'sent');
  closed.runAlert();
  assert.strictEqual(fs.readFileSync(closed.hookLog, 'utf8').trim().split('\n').length, 1);

  // research intensity at intake (owner 2026-10-28): sourceless chat under 40 chars is never sent to Grok;
  // all accepted captures use full research
  const tiers = makeFixture();
  tiers.runLedger('init');
  tiers.insert('-1000000000101', 401, 'supergroup', '내일 점심 뭐 먹지 다들 어디 계세요', 0);
  tiers.insert('-1000000000101', 402, 'supergroup', 'A valid pending knowledge capture fixture 402', 0);
  tiers.insert('-1000000000101', 403, 'supergroup', '이거 #리서치 해줘', 0);
  tiers.runAlert();
  const tierRows = new Map(tiers.read('select msg_id,status,reason from duksua_ledger').map(r => [r.msg_id, r]));
  assert.strictEqual(tierRows.get(401).status, 'skipped');
  assert.strictEqual(tierRows.get(401).reason, 'chat, no source');
  assert.strictEqual(tierRows.get(403).reason, 'forced #리서치', 'a Hangul hashtag is detected');
  const tierItems = new Map(fs.readFileSync(tiers.hookBodies, 'utf8').trim().split('\n')
    .flatMap(line => JSON.parse(line).items || []).map(item => [item.msg_key.split(':')[1], item]));
  assert.strictEqual(tierItems.has('401'), false, 'skipped chat is not dispatched');
  assert.strictEqual(tierItems.get('402').depth, 'deep');
  assert.strictEqual(tierItems.get('403').depth, 'deep', '#리서치 forces deep research');

  // photos (owner 2026-11-14): a photo item asks the collector for its picture, and once it is on disk the item carries it
  const photos = makeFixture();
  photos.runLedger('init');
  photos.addDuksua(501);
  photos.addDuksua(502);
  { const w = new (require(BS))(photos.dbPath);
    w.exec("create table tg_requests(id integer primary key autoincrement,type text,params text,status text default 'pending',result text,created integer,done integer,not_before integer default 0)");
    w.prepare("update messages set media_type='MessageMediaPhoto' where msg_id=501").run(); w.close(); }
  const media = path.join(photos.data, 'media', '-1000000000101');
  fs.mkdirSync(media, {recursive: true});
  fs.writeFileSync(path.join(media, '501.jpg'), 'jpeg');
  photos.runAlert();
  const photoItems = new Map(fs.readFileSync(photos.hookBodies, 'utf8').trim().split('\n')
    .flatMap(line => JSON.parse(line).items || []).map(item => [item.msg_key.split(':')[1], item]));
  assert.strictEqual(photoItems.get('501').image, path.join(media, '501.jpg'));
  assert.strictEqual(photoItems.get('502').image, null, 'a text item has no image');
  assert.deepStrictEqual(photos.read("select type from tg_requests"), [], 'a photo already on disk is not requested');
  const ask = makeFixture();
  ask.runLedger('init');
  ask.addDuksua(601);
  { const w = new (require(BS))(ask.dbPath);
    w.exec("create table tg_requests(id integer primary key autoincrement,type text,params text,status text default 'pending',result text,created integer,done integer,not_before integer default 0)");
    w.prepare("update messages set media_type='MessageMediaPhoto' where msg_id=601").run();
    w.prepare("insert into alertd_state values('duksua_day', ?)").run(new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10)); w.close(); }
  ask.runAlert();
  assert.deepStrictEqual(ask.read("select type,params from tg_requests"), [], 'no request once today\'s batch has run');
  { const w = new (require(BS))(ask.dbPath); w.prepare("delete from alertd_state where k='duksua_day'").run();
    w.prepare("update alertd_state set v='24' where k='duksua_hour'").run(); w.close(); }
  ask.runAlert();
  assert.deepStrictEqual(ask.read("select type,params from tg_requests"), [{type: 'media', params: JSON.stringify({chat: '-1000000000101', ids: [601]})}],
    'the photo is requested before the batch hour');

  const missing = makeFixture();
  missing.addDuksua(201);
  assert.ok(!fs.existsSync(missing.gateFile));
  missing.runAlert();
  assert.match(missing.alertOutput(), /knowledge dispatch gate file is missing/);
  assert.strictEqual(fs.readFileSync(missing.hookLog, 'utf8'), '', 'a missing gate fails closed');
  assert.strictEqual(missing.read('select status from duksua_ledger').map(row => row.status)[0], 'pending');
  const initialized = missing.runLedger('init');
  assert.strictEqual(initialized.state, 'open');
  missing.runAlert();
  assert.strictEqual(missing.read('select status from duksua_ledger').map(row => row.status)[0], 'sent');
  missing.runLedger('close', 'held by a release');
  assert.strictEqual(missing.runLedger('init').state, 'closed', 'init never reopens an existing gate');

  const malformed = makeFixture();
  malformed.addDuksua(251);
  fs.writeFileSync(malformed.gateFile, JSON.stringify({state: 'invalid', reason: 'bad fixture', since: 'now'}));
  const status = spawnSync(process.execPath, [path.join(malformed.alert, 'ledger.js'), 'knowledge-gate', 'status'], {
    cwd: ROOT, encoding: 'utf8', env: {...process.env, PATH: `${path.join(malformed.base, 'bin')}:${process.env.PATH}`},
  });
  assert.notStrictEqual(status.status, 0);
  assert.match(status.stderr, /knowledge dispatch gate state is invalid/);
  malformed.runAlert();
  assert.match(malformed.alertOutput(), /knowledge dispatch gate state is invalid/);
  assert.strictEqual(fs.readFileSync(malformed.hookLog, 'utf8'), '');
  assert.strictEqual(malformed.read('select status from duksua_ledger').map(row => row.status)[0], 'pending');

  const race = makeFixture();
  race.runLedger('init');
  race.addDuksua(301);
  const started = path.join(race.base, 'webhook-started');
  const release = path.join(race.base, 'webhook-release');
  const dispatch = race.startAlert({WEBHOOK_STARTED: started, WEBHOOK_RELEASE: release});
  const dispatchDone = childResult(dispatch);
  await waitForFile(started, dispatch, 'alertd dispatch');
  const closing = race.startLedger('close', 'race close');
  const closingDone = childResult(closing);
  await delay(100);
  assert.strictEqual(closing.exitCode, null, 'close must wait while the webhook dispatch holds the shared lock');
  fs.writeFileSync(release, 'continue');
  const dispatchResult = await dispatchDone;
  assert.strictEqual(dispatchResult.status, 0, dispatchResult.output);
  const closeResult = await closingDone;
  assert.strictEqual(closeResult.status, 0, closeResult.output);
  assert.strictEqual(JSON.parse(closeResult.output).state, 'closed');
  assert.strictEqual(race.read('select status from duksua_ledger').map(row => row.status)[0], 'sent',
    'close must return after the admitted dispatch ledger completion');
  assert.strictEqual(fs.readFileSync(race.hookLog, 'utf8').trim().split('\n').length, 1);

  race.addDuksua(302);
  race.runAlert();
  assert.strictEqual(race.read('select status from duksua_ledger where msg_id=302').map(row => row.status)[0], 'pending');
  assert.strictEqual(fs.readFileSync(race.hookLog, 'utf8').trim().split('\n').length, 1,
    'no Duksua webhook may start after close returns');

  const deploy = fs.readFileSync(path.join(ROOT, 'ops/deploy.sh'), 'utf8');
  assert.ok(!deploy.includes('box/'));
  assert.ok(!deploy.includes('wait_box'));

  console.log('knowledge gate scenarios passed');
} finally {
  for (const base of fixtures) fs.rmSync(base, {recursive: true, force: true});
}
}

main().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
