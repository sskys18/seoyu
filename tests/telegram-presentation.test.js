'use strict';

// Standalone, offline: node tests/telegram-presentation.test.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const L = require('../oci/tg/alert/ledger');

const ROOT = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(ROOT, 'oci/tg/alert/alertd.js'), 'utf8');
const boundary = source.indexOf('// ---------------------------------------------------------------- loop');
assert.ok(boundary > 0, 'the daemon startup boundary must exist');
const link = (c, id) => `https://t.me/c/${String(c.id).replace(/^-100/, '')}/${id}`;
const deny = operation => { throw new Error(`Unexpected external operation: ${operation}`); };
const context = vm.createContext({
  __dirname: path.join(ROOT, 'oci/tg/alert'),
  process: {argv: [], env: {SEOYU_PROFILE: 'profile'}},
  require(name) {
    if (name === 'path') return path;
    if (name === 'fs') return {readFileSync: () => JSON.stringify({spread_chat_id: '-1000000000101'})};
    if (name === 'child_process') return new Proxy({}, {get: (_, key) => () => deny(`${name}.${key}`)});
    if (name === '/workspace/tg/gram/node_modules/better-sqlite3') return class {
      pragma() {}
      exec() {}
      prepare() { return new Proxy({}, {get: (_, key) => () => deny(`database.${key}`)}); }
    };
    if (name === '/workspace/tg/story') return {link};
    if (name === '/workspace/tg/alert/ledger') return {...L, migrate() {}};
    return deny(`require ${name}`);
  },
});
// Load the actual daemon functions, without starting its loop or touching a database.
vm.runInContext(source.slice(0, boundary), context, {timeout: 1000});
const render = vm.runInContext('render', context);
const DUKSUA = '-1000000000101';
function fixture(count = 5) {
  const messages = Array.from({length: count}, (_, i) => ({
    chat_id: `-100${i + 1}`, msg_id: i + 10, title: `채널 ${i + 1}`,
    forwards: i + 1,
  }));
  return {
    messages,
    core: new Set(['-1001']),
    description: {
      snippet: '미리보기 예시: 프로젝트가 새 업데이트를 발표했습니다',
      chats: messages.map(m => ({id: m.chat_id, title: m.title})),
      links: messages.slice(0, 3).map(m => link({id: m.chat_id}, m.msg_id)),
      tickers: ['EXAMPLE'], first: '15:00 KST', last: '15:30 KST', first_chat: messages[0].title,
    },
  };
}
const draw = f => render(f.description, f.messages, f.core);

test('notification starts with the actual source excerpt, not a statistics banner', () => {
  const f = fixture(), html = draw(f), [first] = html.split('\n');
  assert.equal(first, `<b>[TG 트렌딩] ${f.description.snippet}</b>`);
  assert.ok(!first.includes('개 채널'));
  // spread stays visible under the headline; sources and per-chat counts fold into an expandable quote
  assert.ok(html.split('\n')[1].startsWith('5개 채널'));
  assert.ok(html.indexOf('<blockquote expandable>') < html.indexOf('<b>출처</b>'));
  for (const m of f.messages.slice(0, 3)) {
    assert.ok(html.includes(`<a href="${link({id: m.chat_id}, m.msg_id)}">${m.title} 원문</a>`));
  }
  assert.ok(html.includes('5개 채널 · 코어 1 · 전달 15회'));
  assert.ok(html.includes('$EXAMPLE'));
  assert.ok(html.endsWith('최근 3시간 기록 · 15:00 KST~15:30 KST\n최초 채널 1</i></blockquote>'));
  assert.equal(L.validText(html), null);
});

test('HTML and link attributes are escaped; long Unicode excerpts stay intact', () => {
  const f = fixture();
  f.description.snippet = '<b>&"위험"</b> ' + '😀'.repeat(120);
  f.messages[0].title = '<채널 & "원문">';
  f.description.chats[0].title = f.messages[0].title;
  f.description.first_chat = '<최초 & 채널>';
  f.messages[0].msg_id = '10?x="a"&y=<b>';
  f.description.links[0] = link({id: f.messages[0].chat_id}, f.messages[0].msg_id);
  const html = draw(f);
  assert.ok(html.includes('&lt;b&gt;&amp;"위험"&lt;/b&gt;'));
  assert.ok(html.includes('&lt;채널 &amp; "원문"&gt; 원문</a>'));
  assert.ok(html.includes('10?x=&quot;a&quot;&amp;y=&lt;b&gt;'));
  assert.ok(html.includes('최초 &lt;최초 &amp; 채널&gt;'));
  assert.ok(html.split('\n')[0].endsWith('…</b>'));
  assert.ok(!/[\ud800-\udbff](?![\udc00-\udfff])/.test(html));
  assert.equal(L.validText(html), null);
});

test('recorded counts distinguish zero, unknown and partial without counting Duksua', () => {
  const f = fixture();
  f.messages[0].forwards = 0;
  f.messages[1].forwards = null;
  f.messages.push({...f.messages[2], msg_id: 99, forwards: null});
  f.messages.push({chat_id: DUKSUA, msg_id: 1, title: '스프레드 그룹', forwards: 999});
  f.description.chats.push({id: DUKSUA, title: '스프레드 그룹'});
  const html = draw(f);
  assert.ok(html.includes('5개 채널 · 코어 1 · 전달 12회 (일부 미확인)'));
  assert.ok(html.includes('• 코어 · 채널 1 · 0회'));
  assert.ok(html.includes('• 채널 2 · 미확인'));
  assert.ok(html.includes('• 채널 3 · 3회 이상'));
  assert.ok(!html.includes('999'));
});

test('large spreads stay compact with exact omitted count and complete totals', () => {
  const f = fixture(150);
  for (const m of f.messages) m.title = '긴 채널 😀'.repeat(80);
  f.description.chats = f.messages.map(m => ({id: m.chat_id, title: m.title}));
  f.description.first_chat = f.messages[0].title;
  const html = draw(f);
  const channelRows = html.split('<b>채널별 전달</b>\n')[1].split('\n\n')[0];
  assert.equal(channelRows.split('\n').filter(line => line.startsWith('• ')).length, 3);
  assert.ok(channelRows.endsWith('외 147개 채널'));
  assert.ok(html.includes('150개 채널 · 코어 1 · 전달 11325회'));
  assert.equal(L.validText(html), null);
  assert.ok(!/[\ud800-\udbff](?![\udc00-\udfff])/.test(html));
});

test('core-first ordering is stable and changed counts produce a changed render', () => {
  const f = fixture();
  f.core = new Set(['-1005']);
  const first = draw(f);
  f.messages.reverse();
  f.description.chats.reverse();
  assert.equal(draw(f), first);
  const list = first.split('<b>채널별 전달</b>\n')[1];
  assert.ok(list.startsWith('• 코어 · 채널 5 · 5회\n• 채널 1 · 1회'));
  f.messages[0].forwards += 2;
  assert.notEqual(draw(f), first);
});

test('missing optional links, core labels and tickers leave no empty source section', () => {
  const f = fixture();
  f.description.links = [];
  f.description.tickers = [];
  f.core.clear();
  const html = draw(f);
  assert.ok(!html.includes('<b>출처</b>'));
  assert.ok(!html.includes('코어'));
  assert.ok(!html.includes('$'));
  assert.equal(L.validText(html), null);
});


test('write an offline layout preview with the actual TG renderer and illustrative X/digests', () => {
  const tg = draw(fixture());
  const examples = [
    ['TG trending: actual renderer', tg],
    ['X trending: illustrative copy', '<b>[X 트렌딩] 예시 프로젝트, 새 기능 공개</b>\n직접 확인한 변화와 의미를 한 문장으로 설명합니다.\n\n<b>핵심</b>\n• 확인된 변화 한 가지\n• 원문에서 확인한 적용 대상\n\n<b>출처</b>\n<a href="https://example.org">공식 발표</a> · <a href="https://example.org/source">원문</a>\n\n<i>관측 시각 · 확산 수치는 이곳에</i>'],
    ['Crypto digest: illustrative rich layout', '<h1>[다이제스트] 예시 시장의 핵심 변화</h1><p class="meta">2026-10-26 저녁 · 관측 창 KST</p><h2>프로젝트</h2><h3>짧고 구체적인 이야기 제목</h3><p>원문으로 확인한 사실을 먼저 설명합니다.</p><p><b>의미</b> 근거 있는 해석만 짧게 덧붙입니다.</p><p class="meta">텔레그램 · X 출처 범위</p><p><a href="https://example.org">공식 발표</a> · <a href="https://example.org/source">원문</a></p><h2>티커</h2><p><b>$EXAMPLE</b><br>채널 · 계정 · 변화 · 비고</p><p class="meta">X 읽기: 실제 실행에서 측정</p>'],
    ['AI digest: illustrative rich layout', '<h1>[AI 다이제스트] 예시 도구의 핵심 변화</h1><p class="meta">2026-10-26 저녁 · 관측 창 KST</p><h2>에이전트·도구</h2><h3>무엇이 달라졌는지 구체적으로</h3><p>확인한 사실과 적용 대상을 짧게 설명합니다.</p><p><a href="https://example.org">공식 발표</a></p><h2>AI 팁</h2><h3>어떻게 하면 무엇이 좋아지는지</h3><p>원문에 있는 실행 방법만 안내합니다. 짧은 명령은 <code>example</code>처럼 표시합니다.</p><p><a href="https://example.org/tip">팁 원문</a></p><p class="meta">X 읽기: 실제 실행에서 측정</p>'],
  ];
  const escape = text => text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const cards = examples.map(([label, html]) => {
    const title = html.startsWith('<h1>') ? html.match(/<h1>(.*?)<\/h1>/)[1] : html.split('\n')[0].replace(/<[^>]*>/g, '');
    const body = html.startsWith('<h1>') ? html : html.replace(/\n/g, '<br>');
    return `<section><h2 class="label">${escape(label)}</h2><div class="notification"><small>NOTIFICATION COPY STUDY</small><p>${escape(title)}</p></div><div class="phone"><div class="bar">Trading_Alerts · 트렌딩</div><article>${body}</article></div></section>`;
  }).join('');
  const html = `<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Telegram mobile presentation study</title><style>
*{box-sizing:border-box}body{margin:0;background:#eef2f6;color:#172636;font:15px/1.65 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo",sans-serif}header{max-width:1200px;margin:36px auto 24px;padding:0 20px}header h1{font-size:26px;letter-spacing:-.8px;margin:0}header p{color:#52667a;max-width:800px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,360px),1fr));gap:28px;max-width:1600px;margin:auto;padding:0 20px 40px}section{min-width:0;max-width:390px;margin:0 auto;width:100%}.label{font-size:13px;color:#52667a;margin:0 0 10px}.notification{background:#ffffffd9;border:1px solid #d9e2eb;border-radius:18px;padding:14px 18px;margin-bottom:16px;box-shadow:0 8px 28px #203d5a0a}.notification small{font-size:10px;letter-spacing:1.2px;color:#62778b}.notification p{font-weight:650;line-height:1.45;margin:5px 0 0;overflow-wrap:anywhere}.phone{background:#dce8ed;border:7px solid #223345;border-radius:30px;overflow:hidden;box-shadow:0 12px 35px #203d5a14}.bar{background:#fff;padding:16px;font-size:14px;font-weight:650;border-bottom:1px solid #d4e0e8}article{margin:16px 10px;padding:18px 16px;background:#fff;border-radius:8px 18px 18px;overflow-wrap:anywhere}article h1{font-size:23px;line-height:1.35;letter-spacing:-.6px;margin:0 0 10px}article h2{font-size:18px;line-height:1.4;margin:24px 0 10px}article h3{font-size:16px;line-height:1.5;margin:16px 0 8px}article p{margin:10px 0}article a{color:#1676b8;text-decoration:none}article i,.meta{font-size:12px;color:#62778b}code{font-size:13px;background:#edf3f6;padding:2px 4px;border-radius:4px}
</style><header><h1>Telegram mobile presentation</h1><p>Offline layout study, not a Telegram client or lock-screen screenshot. All news and counts are test fixtures, not real reports. TG content uses the actual renderer; X and rich digest cards illustrate the instruction changes. Nothing was sent. Actual notification display needs an owner-phone check.</p></header><main class="grid">${cards}</main></html>`;
  const directory = path.join(ROOT, '.gjc/evidence/telegram-presentation');
  fs.mkdirSync(directory, {recursive: true});
  fs.writeFileSync(path.join(directory, 'preview.html'), html);
  assert.ok(html.includes(tg.replace(/\n/g, '<br>')), 'TG preview comes from the production renderer');
});
