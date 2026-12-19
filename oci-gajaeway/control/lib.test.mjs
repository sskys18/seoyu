import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHmac } from 'node:crypto';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const profileDir = mkdtempSync(join(tmpdir(), 'seoyu-control-test-'));
process.env.SEOYU_PROFILE = join(profileDir, 'profile.json');
writeFileSync(process.env.SEOYU_PROFILE, JSON.stringify({ owner_chat_id: '1000000001' }));
const { verifyInitData, isOwner, monitorSummary, parseAction, escapeHtml, OWNER_ID } = await import('./lib.mjs');

const TOKEN = '123456:TEST-token-for-unit-tests-only-xxxxxx';
function sign(fields, token = TOKEN) {
  const check = Object.entries(fields).map(([k, v]) => `${k}=${v}`).sort().join('\n');
  const secret = createHmac('sha256', 'WebAppData').update(token).digest();
  const hash = createHmac('sha256', secret).update(check).digest('hex');
  return new URLSearchParams({ ...fields, hash }).toString();
}
const NOW = 1_800_000_000;
const user = (id) => JSON.stringify({ id, first_name: 'S' });

test('valid owner initData verifies to the owner id', () => {
  const d = sign({ auth_date: String(NOW - 10), user: user(OWNER_ID), query_id: 'q' });
  assert.equal(verifyInitData(d, TOKEN, NOW), OWNER_ID);
  assert.ok(isOwner(verifyInitData(d, TOKEN, NOW)));
});

test('another user verifies but is not the owner', () => {
  const d = sign({ auth_date: String(NOW), user: user(42) });
  assert.equal(verifyInitData(d, TOKEN, NOW), 42);
  assert.equal(isOwner(42), false);
});

test('tampered field, wrong token, stale date and garbage are rejected', () => {
  const d = sign({ auth_date: String(NOW), user: user(OWNER_ID) });
  assert.equal(verifyInitData(d.replace(String(OWNER_ID), '1'), TOKEN, NOW), null);
  assert.equal(verifyInitData(d, '999:other-token-xxxxxxxxxxxxxxxxxxxxxx', NOW), null);
  assert.equal(verifyInitData(sign({ auth_date: String(NOW - 3601), user: user(OWNER_ID) }), TOKEN, NOW), null);
  assert.equal(verifyInitData('', TOKEN, NOW), null);
  assert.equal(verifyInitData('hash=zz', TOKEN, NOW), null);
  assert.equal(verifyInitData(sign({ auth_date: String(NOW) }), TOKEN, NOW), null);
});

test('monitorSummary buckets stages and puts failures first', () => {
  const out = monitorSummary([
    { name: 'b', stage: 'delivered', n: 2, last: '2026-11-15T01:00:00Z' },
    { name: 'b', stage: 'skipped', n: 5, last: '2026-11-15T02:00:00Z' },
    { name: 'a', stage: 'delivered', n: 1, last: '2026-11-15T00:00:00Z' },
    { name: 'c', stage: 'failed_no_retry', n: 3, last: '2026-11-14T00:00:00Z' },
    { name: 'c', stage: 'dispatched', n: 1, last: '2026-11-15T03:00:00Z' },
  ]);
  assert.deepEqual(out.map((m) => m.name), ['c', 'a', 'b']);
  assert.deepEqual(out[0], { name: 'c', delivered: 0, silent: 0, failed: 3, other: 1, last: '2026-11-15T03:00:00Z' });
  assert.equal(out[2].silent, 5);
});

test('parseAction accepts only retry/settle with a uuid event id', () => {
  const id = '76741e08-700a-49f5-ba25-131e23b45442';
  assert.deepEqual(parseAction({ kind: 'retry', eventId: id }), { kind: 'retry', eventId: id });
  assert.deepEqual(parseAction({ kind: 'settle', eventId: id, extra: 1 }), { kind: 'settle', eventId: id });
  assert.throws(() => parseAction({ kind: 'remove', eventId: id }), /unknown action/);
  assert.throws(() => parseAction({ kind: 'retry', eventId: `${id}; rm -rf /` }), /bad event id/);
  assert.throws(() => parseAction({ kind: 'retry', eventId: '--help' }), /bad event id/);
  assert.throws(() => parseAction({ kind: 'retry' }), /bad event id/);
  assert.throws(() => parseAction(null), /bad request/);
});

test('escapeHtml neutralizes markup', () => {
  assert.equal(escapeHtml(`<a href="x">'&`), '&lt;a href=&quot;x&quot;&gt;&#39;&amp;');
});
