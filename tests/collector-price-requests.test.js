'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/fix-261127');
const FORUM = '-1000000000201', DUKSUA = '-1000000000101', OWNER = '1000000001';
const Database = require(BS);
const plain = value => JSON.parse(JSON.stringify(value));
const ApiClass = name => class {
  constructor(args = {}) { this.kind = name; Object.assign(this, args); }
};

async function runRequest(type, params) {
  fs.mkdirSync(SCRATCH, {recursive: true});
  const base = fs.mkdtempSync(path.join(SCRATCH, 'collector-requests-'));
  const data = path.join(base, 'tg', 'data'), alert = path.join(base, 'tg', 'alert');
  fs.mkdirSync(data, {recursive: true});
  fs.mkdirSync(path.join(alert, 'outbox'), {recursive: true});
  fs.writeFileSync(path.join(data, 'chats.json'), JSON.stringify([
    {id: DUKSUA, title: 'Duksua', type: 'supergroup'}, {id: FORUM, title: 'Seoyu forum', type: 'supergroup'},
  ]));
  const dbPath = path.join(data, 'tg.db');
  const seed = new Database(dbPath);
  seed.exec("create table tg_requests(id integer primary key autoincrement,type text,params text,status text default 'pending',result text,created integer,done integer,not_before integer default 0)");
  seed.prepare('insert into tg_requests(type,params) values(?,?)').run(type, JSON.stringify(params));
  seed.close();

  const handles = [], sends = [], updates = [];
  const forumEntity = {id: FORUM};
  const api = {
    InputPeerNotifySettings: ApiClass('InputPeerNotifySettings'),
    InputNotifyPeer: ApiClass('InputNotifyPeer'),
    InputNotifyForumTopic: ApiClass('InputNotifyForumTopic'),
    account: {UpdateNotifySettings: ApiClass('UpdateNotifySettings')},
    messages: {GetDialogFilters: ApiClass('GetDialogFilters')},
    channels: {GetForumTopics: ApiClass('GetForumTopics')},
  };
  const client = {
    async connect() {},
    async getMe() { return {self: true, bot: false, id: OWNER}; },
    async getDialogs() { return [
      {entity: {id: DUKSUA}, dialog: {}}, {entity: forumEntity, dialog: {}},
    ]; },
    async getInputEntity(entity) { return {kind: 'InputPeerChannel', id: entity.id}; },
    async getMessages() { return []; },
    addEventHandler() {},
    async sendMessage(entity, options) { sends.push({entity, options}); return {id: 501, date: 1792728000}; },
    async invoke(request) {
      if (request.kind === 'GetDialogFilters') return {filters: []};
      if (request.kind === 'GetForumTopics') assert.deepEqual(request.channel, {kind: 'InputPeerChannel', id: forumEntity.id});
      if (request.kind === 'GetForumTopics') return {
        count: 2,
        topics: [{id: 1, title: 'General', topMessage: 101}, {id: 6, title: 'Price', topMessage: 606}],
        messages: [],
      };
      if (request.kind === 'UpdateNotifySettings') { updates.push(plain(request)); return true; }
      throw new Error(`unexpected Telegram request ${request.kind}`);
    },
  };
  function localDb(...args) {
    const db = new Database(...args);
    handles.push(db);
    return db;
  }
  const ledger = {
    DUKSUA, RETIRED_ALERT_CHAT: FORUM, migrate() {}, queueOwnerReply() {}, isBotReplyTarget() { return false; }, queueLinkResearch() {},
  };
  const replacePaths = text => text.replaceAll('/workspace/tg/gram/node_modules/better-sqlite3', BS)
    .replaceAll('/workspace/tg', path.join(base, 'tg'));
  const module = {exports: {}};
  const filename = path.join(base, 'tg', 'collector.js');
  const mocks = {
    './lib': {makeClient: () => client, Api: api, utils: {getPeerId: peer => peer.id},
      sleep: () => new Promise(() => {}), withFlood: fn => fn()},
    [path.join(base, 'tg', 'alert/ledger')]: ledger,
    [path.join(base, 'tg', 'gram/node_modules/telegram/events')]: {NewMessage: class {}},
    [path.join(base, 'tg', 'gram/node_modules/telegram/events/EditedMessage')]: {EditedMessage: class {}},
    child_process: {execSync: () => Buffer.from('')},
  };
  const proc = {env: {TG_COLLECTOR: '1', TG_COLLECTOR_LOCKED: '1'}, pid: 10, ppid: 9, exit() {}, on() {}};
  const requireLocal = name => {
    if (name === BS || name === '/workspace/tg/gram/node_modules/better-sqlite3') return localDb;
    if (Object.prototype.hasOwnProperty.call(mocks, name)) return mocks[name];
    if (['fs', 'path', 'crypto'].includes(name)) return require(name);
    throw new Error(`unexpected require ${name}`);
  };
  vm.runInNewContext(replacePaths(fs.readFileSync(path.join(ROOT, 'oci/tg/collector.js'), 'utf8')), {
    require: requireLocal, module, exports: module.exports, __dirname: path.dirname(filename), __filename: filename,
    process: proc, Date, URL, Buffer, console: {log() {}, error() {}}, setInterval: () => 0, setTimeout: () => 0,
  }, {filename, timeout: 5000});
  for (let i = 0; i < 100; i++) await Promise.resolve();
  const db = new Database(dbPath);
  const row = db.prepare('select status,result from tg_requests where id=1').get();
  db.close();
  for (const handle of handles) if (handle.open) handle.close();
  return {row: plain(row), sends: plain(sends), updates};
}

test('retired send_owner_topic is rejected without sending', async () => {
  const result = await runRequest('send_owner_topic', {text: '.'});
  assert.equal(result.row.status, 'error');
  assert.match(result.row.result, /unknown type send_owner_topic/);
  assert.deepEqual(result.sends, []);
});

test('retired forum mute request is rejected without changing notification settings', async () => {
  const result = await runRequest('mute_forum', {});
  assert.equal(result.row.status, 'error');
  assert.match(result.row.result, /unknown type mute_forum/);
  assert.deepEqual(result.updates, []);
});

test('retired forum is no longer a history source', async () => {
  const result = await runRequest('history', {chat: FORUM});
  assert.equal(result.row.status, 'error');
  assert.match(result.row.result, /chat not tracked\/entity missing/);
  assert.deepEqual(result.sends, []);
  assert.deepEqual(result.updates, []);
});
