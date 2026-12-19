'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const {spawnSync} = require('node:child_process');
const source = fs.readFileSync(path.join(__dirname, '../oci/tg/alert/send.js'), 'utf8');
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'digest-send-'));
const alert = path.join(root, 'alert');
fs.mkdirSync(alert); fs.mkdirSync(path.join(root, 'data'));
fs.writeFileSync(path.join(alert, 'send.js'), source.replaceAll('/workspace/tg', root));
fs.writeFileSync(path.join(alert, 'ledger.js'), "exports.OWNER='1000000001'; exports.OPS_BOT='1000000002'; exports.RETIRED_ALERT_CHAT='-1000000000201'; exports.DUKSUA='-1000000000101'; exports.TRENDING={chat:'1000000001',thread:null}; exports.releaseAdmission=()=>({ok:true,epoch:1});");
fs.writeFileSync(path.join(alert, '.bot_token'), 'test');
process.env.SEND_TOKEN_FILE = path.join(alert, '.bot_token');
fs.writeFileSync(path.join(root, 'fetch.js'), "global.fetch=async()=>({status:200,json:async()=>JSON.parse(process.env.FAKE_RESPONSE)});");
test.after(() => fs.rmSync(root, {recursive:true, force:true}));
function run(text, response, hash) {
  const digest = hash || crypto.createHash('sha256').update(text.trim()).digest('hex');
  return spawnSync(process.execPath, ['--require', path.join(root, 'fetch.js'), path.join(alert, 'send.js'), 'rich', '--result-json', '--slot', '2026-11-06', '--draft-sha256', digest], {input:text, encoding:'utf8', env:{...process.env, FAKE_RESPONSE:JSON.stringify(response)}});
}
test('delivery includes verified destination, identity and draft correlation', () => {
  const r = run('  # [Digest] hello\n', {ok:true,result:{message_id:123,chat:{id:1000000001},from:{id:1000000002}}});
  assert.equal(r.status, 0); const result = JSON.parse(r.stdout);
  assert.equal(result.outcome, 'delivered'); assert.equal(result.message_id, 123); assert.equal(result.slot, '2026-11-06');
  assert.equal(result.thread_id, null); assert.equal(result.sender_id, 1000000002);
  assert.equal(result.draft_sha256, crypto.createHash('sha256').update('# [Digest] hello').digest('hex'));
});
test('ops route is never delivery despite exit zero', () => {
  const r = run('# report', {}); assert.equal(r.status, 0); assert.equal(JSON.parse(r.stdout).outcome, 'routed_ops');
});
test('missing ID and wrong destination are uncertain', () => {
  for (const result of [{chat:{id:1000000001}}, {message_id:5,chat:{id:-1000000000101}}, {},
    {message_id:5,chat:{id:-1000000000201},message_thread_id:3,from:{id:1000000002}},
    {message_id:5,chat:{id:1000000001},from:{id:123}}]) {
    const r = run('# [Digest] hello', {ok:true,result}); assert.equal(r.status, 4); assert.equal(JSON.parse(r.stdout).outcome, 'uncertain');
  }
});
test('mismatched hash cannot send', () => {
  const r = run('# [Digest] hello', {ok:true}, '0'.repeat(64)); assert.equal(r.status, 2); assert.equal(r.stdout, '');
});
test('malformed Telegram response is uncertain with no delivery result', () => {
  const r = run('# [Digest] hello', null);
  assert.equal(r.status, 4);
  assert.equal(r.stdout, '');
});
