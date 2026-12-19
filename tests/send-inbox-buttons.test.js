'use strict';
// Inbox cards (owner 2026-12-03): send.js buttons hands an owner's Investigate / Ignore / Read press to
// ops/inbox-triage.py press and shows its answer; anyone else's press is only acknowledged.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {spawnSync} = require('node:child_process');
const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/send-inbox-buttons-test');
fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'run-'));
const tg = path.join(base, 'tg'), alert = path.join(tg, 'alert');
fs.mkdirSync(path.join(tg, 'data'), {recursive: true}); fs.mkdirSync(path.join(alert, 'outbox'), {recursive: true});
const triage = path.join(base, 'triage.py'), pressed = path.join(base, 'pressed');
// stand-in for ops/inbox-triage.py: records its arguments and prints the button answer
fs.writeFileSync(triage, `import sys\nopen(${JSON.stringify(pressed)}, "a").write(" ".join(sys.argv[1:]) + "\\n")\nprint("Marked read")\n`);
const localize = s => s.split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS).split('/workspace/tg').join(tg)
  .split('/home/ubuntu/.gajaeway/workspace/ops/inbox-triage.py').join(triage);
const ledgerPath = path.join(alert, 'ledger.js'), sendPath = path.join(alert, 'send.js');
fs.writeFileSync(ledgerPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/ledger.js'), 'utf8')));
fs.writeFileSync(sendPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/send.js'), 'utf8')));
fs.writeFileSync(path.join(alert, '.bot_token'), 'OPS');
process.env.SEND_TOKEN_FILE = path.join(alert, '.bot_token');
const L = require(ledgerPath), db = L.openDb(); L.migrate(db);
const calls = path.join(base, 'calls.jsonl'), preload = path.join(base, 'preload.js');
const press = (id, from, data) => ({update_id: id, callback_query: {id: `q${id}`, from: {id: from}, data}});
fs.writeFileSync(preload, `const fs = require('fs');
const L = require(${JSON.stringify(ledgerPath)});
L.releaseAdmission = () => ({ok: true, epoch: '9'});
global.fetch = async (url, options) => {
  const method = url.split('/').pop(), body = JSON.parse(options.body);
  fs.appendFileSync(${JSON.stringify(calls)}, JSON.stringify({method, body}) + '\\n');
  if (method === 'getUpdates') return {status: 200, json: async () => ({ok: true, result: ${JSON.stringify([
    press(1, Number(L.OWNER), 't:42:read'), press(2, 555, 't:42:ign'), press(3, Number(L.OWNER), 't:x:read'),
  ])}})};
  return {status: 200, json: async () => ({ok: true, result: true})};
};
`);
test.after(() => fs.rmSync(base, {recursive: true, force: true}));

test('press mode takes one press on stdin (gajae-way adapter) and prints the toast', () => {
  fs.writeFileSync(pressed, '');
  const run = data => spawnSync(process.execPath, ['-r', preload, sendPath, 'press'],
    {cwd: tg, encoding: 'utf8', env: {...process.env, TRENDING_LEASE: '0'}, input: JSON.stringify(data)});
  const owner = run({data: 't:42:read', fromId: '1000000001', chatId: '1000000001', messageId: 9, threadId: null});
  assert.equal(owner.status, 0, owner.stderr);
  assert.equal(owner.stdout.trim(), 'Marked read');
  assert.equal(fs.readFileSync(pressed, 'utf8'), 'press 42 read\n');
  const stranger = run({data: 't:42:read', fromId: '1', chatId: '1', messageId: 9, threadId: null});
  assert.equal(stranger.status, 0, stranger.stderr);
  assert.equal(stranger.stdout.trim(), '');
  assert.equal(fs.readFileSync(pressed, 'utf8'), 'press 42 read\n');
});

test('retired research presses are inert; both active routes use the ops bot', () => {
  fs.writeFileSync(calls, '');
  const urls = path.join(base, 'urls.txt'), probe = path.join(base, 'probe.js');
  fs.writeFileSync(probe, `const fs = require('fs');
global.fetch = async (url) => { fs.appendFileSync(${JSON.stringify(urls)}, url.split('/')[3] + '\\n'); return {status: 200, json: async () => ({ok: true, result: true})}; };`);
  const run = (mode, data) => spawnSync(process.execPath, ['-r', preload, '-r', probe, sendPath, mode],
    {cwd: tg, encoding: 'utf8', input: JSON.stringify(data), env: {...process.env, TRENDING_LEASE: '0'}});
  fs.writeFileSync(urls, '');
  const hex = 'a'.repeat(24);
  for (const [chatId, messageId] of [[L.DUKSUA, 5], ['-1000000000201', 292580], [L.OWNER, 9]])
    assert.equal(run('press', {data: `r:${hex}:pass`, fromId: L.OWNER, chatId, messageId}).status, 0);
  assert.equal(fs.readFileSync(urls, 'utf8'), '');
  for (const mode of ['typing', 'test']) {
    const result = run(mode, {});
    assert.equal(result.status, 0, result.stderr);
  }
  assert.deepEqual(fs.readFileSync(urls, 'utf8').trim().split('\n'), ['botOPS', 'botOPS']);
});
