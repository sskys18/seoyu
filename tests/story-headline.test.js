// describe() picks a readable headline: real text over bare scores, forward names over raw peer ids.
const test = require('node:test'), assert = require('node:assert');
const fs = require('fs'), path = require('path'), vm = require('vm');
const profile = {own_bot_ids: ['1000000002'], muted_forward_chat_ids: ['-1000000000204'], listing_chat_id: '-1000000000203'};
const src = fs.readFileSync(path.join(__dirname, '../oci/tg/story.js'), 'utf8');
const sandbox = {module: {exports: {}}, JSON, Math, Date, Set, Map, String, Number, process: {env: {SEOYU_PROFILE: 'profile'}},
  require: m => m === 'fs' ? {readFileSync: () => JSON.stringify(profile)} : m.endsWith('better-sqlite3') ? function () { return {pragma() {}, prepare() { return {all: () => []}; }}; }
    : m === './lib' ? {link: (c, id) => `https://t.me/c/${String(c.id).replace(/^-100/, '')}/${id}`} : require(m)};
vm.runInNewContext(src, sandbox);
const {describe} = sandbox.module.exports;
const msg = (id, text, extra = {}) => ({chat_id: '-100' + id, msg_id: id, date: 1000 + id, title: 'chat' + id, text, links: '[]', ...extra});

test('a bare score loses to the message that says what happened', () => {
  const d = describe([msg(1, '7.2/10'), msg(2, '바이낸스가 XYZ 무기한 선물을 상장합니다 https://x.com/a'), msg(3, '7.2/10')]);
  assert.equal(d.snippet, '바이낸스가 XYZ 무기한 선물을 상장합니다');
});

test('a media-only forward is named by its origin, never by a numeric peer id', () => {
  const fwd = JSON.stringify({peer: '-1000000000205', name: 'Example Channel', post: 9});
  const d = describe([msg(1, '', {fwd_from: fwd, media_type: 'MessageMediaPhoto'}), msg(2, '', {fwd_from: fwd})]);
  assert.equal(d.snippet, '(미디어) Example Channel 게시물');
  assert.ok(!/-100\d/.test(d.snippet));
});

test('without a forward name the first chat titles the post and short text is kept as context', () => {
  const d = describe([msg(5, '7.2/10', {media_type: 'MessageMediaPhoto'})]);
  assert.equal(d.snippet, '(미디어) chat5 게시물: 7.2/10');
});

test('dated daily roundups are muted as bulletins, real news is not', () => {
  const {isMuted, isBulletin} = sandbox.module.exports;
  for (const t of ['고매봇 데일리  2026.11.07 (토)\n🌐 세계 1. 미 재무부', 'Canton Daily | 2026.11.01 Sun', '🐈 크립토 마켓 브리핑 · 2026.10.27'])
    assert.ok(isBulletin({text: t}) && isMuted({text: t, sender_id: 1}), t);
  for (const t of ['📢 [속보] 트럼프 미디어, 비트코인 보유량 99.99% 전량 매도!', '고팍스 상태가 이상하네요', '데일리 리포트 곧 나옵니다', 'https://biz.newdaily.co.kr/site/data/html/2026/11/07/x.html', '[Memory] Split oversized daily/2026-10-28.md'])
    assert.ok(!isBulletin({text: t}), t);
  assert.ok(isMuted({text: 'x', sender_id: 1, fwd_from: JSON.stringify({peer: '-1000000000204', post: 7476})}));
});

test('a cluster with no text that says what it is is marked contentless, so alertd holds it', () => {
  assert.strictEqual(describe([msg(1, '', {media_type: 'photo'}), msg(2, 'ㅋㅋ', {media_type: 'photo'})]).contentless, true);
  assert.strictEqual(describe([msg(1, '', {media_type: 'photo'}), msg(2, '바이낸스가 XYZ 선물을 상장합니다')]).contentless, false);
});
