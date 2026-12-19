'use strict';
// Tagged forwards become research requests (trending alerts never do, owner 2026-11-09); worthless ones can be skipped.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {spawnSync} = require('child_process');
const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/auto-research-test');
fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'ledger-'));
try {
  const tg = path.join(base, 'tg'), alert = path.join(tg, 'alert');
  fs.mkdirSync(alert, {recursive: true}); fs.mkdirSync(path.join(tg, 'data'), {recursive: true});
  const localize = s => s.split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS).split('/workspace/tg').join(tg);
  const ledgerPath = path.join(alert, 'ledger.js');
  fs.writeFileSync(ledgerPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/ledger.js'), 'utf8')));
  const L = require(ledgerPath), db = L.openDb();
  L.migrate(db);
  const start = Number(db.prepare("select v from alertd_state where k='link_research_start'").get().v);
  const owner = '123456', member = '987654321';
  const row = k => db.prepare('select * from link_research where key=?').get(k);
  const fwd = {peer: '-1000000000205', post: 44905};
  const base1 = {chat_id: L.DUKSUA, sender_id: owner, date: start, links: [], reply_to: null};

  // owner 2026-11-06: a forward alone asks nothing; tagging the bot is the request, answered with a button question
  const mention = `@${L.BOT_USERNAME}`;
  const news = '바이낸스가 다음 주 화요일 새 옵션 상품을 출시하며 증거금 규정을 바꾼다고 발표했다';
  const fwdKey = 'research:' + L.sha256(`${L.DUKSUA}\nfwd:${fwd.peer}/${fwd.post}`);
  db.exec('create table if not exists messages(chat_id text,msg_id integer,date integer,text text,links text,fwd_from text,sender_id text,grouped_id text,reply_to integer,media_type text)');
  const store = m => db.prepare(`insert into messages(chat_id,msg_id,date,text,links,fwd_from,sender_id)
    values(?,?,?,?,?,?,?)`).run(L.DUKSUA, m.msg_id, m.date ?? start, m.text, JSON.stringify(m.links || []), m.fwd ? JSON.stringify(m.fwd) : null, m.sender_id ?? owner);
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 10, fwd, text: news}, owner), 0, 'untagged owner forward');
  assert.strictEqual(row(fwdKey), undefined);
  // tag on the forward itself
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 11, fwd, text: `${mention} ${news}`}, owner), 1);
  assert.deepStrictEqual({o: row(fwdKey).origin, d: row(fwdKey).depth}, {o: 'forward', d: 'deep'}, 'a tag on a forward goes straight to Deep, no question');
  assert.strictEqual(row(fwdKey).reply_to, 11, 'the question replies to the tag');
  assert.deepStrictEqual(JSON.parse(row(fwdKey).links), ['https://t.me/c/0000000205/44905'], 'a text-only forward links its source post');
  // a reply-tag to an earlier forward asks about that forward, replying to the tag
  const fwd2 = {peer: '-1001', post: 2};
  store({msg_id: 20, fwd: fwd2, text: '아서헤이즈 매도가 대비 현재 가격 근황 $aero'});
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 21, reply_to: 20, text: `${mention} 이거 봐줘`}, owner), 1);
  const k2 = 'research:' + L.sha256(`${L.DUKSUA}\nfwd:${fwd2.peer}/${fwd2.post}`);
  assert.deepStrictEqual({src: row(k2).msg_id, to: row(k2).reply_to, o: row(k2).origin, d: row(k2).depth}, {src: 20, to: 21, o: 'forward', d: 'deep'});
  // a second tag on the same forward moves the question to the new tag; an exact replay or an older tag does nothing
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 22, reply_to: 20, text: `${mention} 다시`}, owner), 1);
  assert.deepStrictEqual({to: row(k2).reply_to, rev: row(k2).revision}, {to: 22, rev: 2});
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 22, reply_to: 20, text: `${mention} 다시`}, owner), 0, 'exact replay');
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 21, reply_to: 20, text: `${mention} 이거 봐줘`}, owner), 0, 'older tag');
  assert.deepStrictEqual({to: row(k2).reply_to, rev: row(k2).revision}, {to: 22, rev: 2});
  // a bare tag right after the sender's own forward asks about it; one after 5 minutes, or with other text, does not
  const fwd3 = {peer: '-1001', post: 3};
  store({msg_id: 30, fwd: fwd3, text: ''});
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 31, date: start + 60, text: mention}, owner), 1);
  // the same bare tag is not also answered as a question (live 2026-11-07: [Answer] plus [Research] for one tag)
  db.prepare("insert or replace into alertd_state(k,v) values('owner_replies_start',?)").run(String(start));
  const ownerReplies = () => db.prepare('select count(*) c from owner_replies').get().c;
  const repliesBefore = ownerReplies();
  assert.strictEqual(L.queueOwnerReply(db, {...base1, msg_id: 31, date: start + 60, text: mention}, owner), 0, 'bare tag after a forward');
  assert.strictEqual(L.queueOwnerReply(db, {...base1, msg_id: 23, reply_to: 20, text: `${mention} 이거 봐줘`}, owner), 0, 'reply-tag to a forward');
  assert.strictEqual(L.queueOwnerReply(db, {...base1, msg_id: 32, date: start + 900, text: `${mention} vix 몇이상에서 사?`}, owner), 1, 'a plain question is still answered');
  assert.strictEqual(ownerReplies(), repliesBefore + 1);
  const fwd4 = {peer: '-1001', post: 4};
  store({msg_id: 40, fwd: fwd4, text: '', date: start});
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 41, date: start + 301, text: mention}, owner), 0, 'too late');
  // someone else's forward with a tag asks too (anyone in the room may tag the bot)
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 50, sender_id: member, fwd: {peer: '-1001', post: 5}, text: mention}, owner), 1);
  // a plain link without a tag still asks nothing
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 60, links: ['https://example.org/a'], text: 'see'}, owner), 0);
  // a tagged plain link is full research
  assert.strictEqual(L.queueLinkResearch(db, {...base1, msg_id: 61, links: ['https://example.org/b'], text: `${mention} b`}, owner), 1);
  assert.strictEqual(row('research:' + L.sha256(`${L.DUKSUA}\nhttps://example.org/b`)).depth, 'deep');

  // trending alerts are never researched (owner 2026-11-09): only a tag asks
  const t = start + 60;
  assert.strictEqual(L.queueTrendingResearch, undefined);

  // same event, different wording (live pairs of 2026-10-27), and different listings sharing a template
  const putTitled = (key, title) => db.prepare(`insert into stories(key,kind,title,first_ts,last_ts,alerted)
    values(?,'spread',?,?,?,1)`).run(key, title, t, t);
  putTitled('story:nil1', '[신규] 닐리온(NIL) KRW 마켓 디지털 자산 추가 카테고리: 거래 게시시각: 2026-10-27T16:30:00+09:00');
  putTitled('story:tax1', "[민주당 의총서 '가상자산 과세 유예' 의견 나와] 더불어민주당 의원총회에서 내년 1월 시행 예정인 가상자산 과세를");
  putTitled('story:media', '(미디어) Wu Blockchain 게시물');
  assert.strictEqual(L.sameEventStory(db, 'story:nil2', '업비트(Upbit) 공지 [거래] 닐리온(NIL) KRW 마켓 디지털 자산 추가 2026-10-27 16:30:00', t), 'story:nil1');
  assert.strictEqual(L.sameEventStory(db, 'story:tax2', '민주당 내일 당정협에서 가상자산 과세 유예로 가닥 원문', t), 'story:tax1');
  assert.strictEqual(L.sameEventStory(db, 'story:init', '[신규] 이니시아(INIT) KRW 마켓 디지털 자산 추가 카테고리: 거래 게시시각: 2026-10-27T18:00:00+09:00', t), null,
    'a different listing on the same template is a different event');
  assert.strictEqual(L.sameEventStory(db, 'story:m2', '(미디어) Wu Blockchain 게시물', t), null, 'media-only headlines are not compared');
  assert.strictEqual(L.sameEventStory(db, 'story:x', 'Ritual 재단 에어드랍 체커 오픈, 코인베이스 단독 상장', t), null);

  // skip: forward requests only, current revision, no capture
  db.close();
  const mark = (...args) => spawnSync(process.execPath, [ledgerPath, 'research-mark', ...args], {encoding: 'utf8'});
  const linkKey = 'research:' + L.sha256(`${L.DUKSUA}\nhttps://example.org/b`);
  assert.strictEqual(mark(fwdKey, 'skipped', '새 정보 없음', '--revision', '2').status, 2, 'stale revision refused');
  assert.strictEqual(mark(linkKey, 'skipped', 'x', '--revision', '1').status, 2, 'mention requests cannot be skipped');
  const ok = mark(fwdKey, 'skipped', '새 정보 없음', '--revision', '1');
  assert.strictEqual(ok.status, 0, ok.stderr);
  const db2 = L.openDb();
  assert.strictEqual(db2.prepare('select status from link_research where key=?').get(fwdKey).status, 'skipped');
  db2.close();
  console.log('auto research scenarios passed');
} finally {
  fs.rmSync(base, {recursive: true, force: true});
}

// Skipped renders are cleaned once; active research stays untouched.
{
  const dir = fs.mkdtempSync(path.join(SCRATCH, 'depth-'));
  try {
    const tg = path.join(dir, 'tg'), alert = path.join(tg, 'alert');
    fs.mkdirSync(alert, {recursive: true}); fs.mkdirSync(path.join(tg, 'data'), {recursive: true});
    const localize = s => s.split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS).split('/workspace/tg').join(tg);
    const ledgerPath = path.join(alert, 'ledger.js');
    fs.writeFileSync(ledgerPath, localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert/ledger.js'), 'utf8')));
    const L = require(ledgerPath), db = L.openDb();
    L.migrate(db);
    const k3 = 'research:' + 'd'.repeat(64), k4 = 'research:' + 'e'.repeat(64);
    const add = db.prepare(`insert into link_research(key,url,msg_key,msg_id,date,text,source_sha,revision,status,updated,links,origin,depth)
      values(?,'https://e.org/a',?,601,1,'t','s',1,?,1,'[]','forward','deep')`);
    add.run(k3, `${L.DUKSUA}:601`, 'skipped');
    add.run(k4, `${L.DUKSUA}:602`, 'pending');
    db.prepare(`insert into stories(key,kind,first_ts,last_ts,tg_message_id,tg_chat_id,placeholder_message)
      values(?,'research',1,1,701,?,701),(?,'research',1,1,702,?,702)`).run(k3, L.DUKSUA, k4, L.DUKSUA);
    assert.deepStrictEqual(L.leftoverPlaceholders(db), [{chat: L.DUKSUA, message_id: 701}], 'expired question deleted');
    assert.deepStrictEqual(L.leftoverPlaceholders(db), [], 'deleted once');
    db.close();
  } finally { fs.rmSync(dir, {recursive: true, force: true}); }
}
