'use strict';
// 확산 그룹 carries research only: unkeyed operational messages route to the gajae-way ops inbox (dry-run classification).
const test = require('node:test');
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {spawnSync} = require('child_process');
const ROOT = path.resolve(__dirname, '..');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const SCRATCH = path.join(ROOT, 'evidence/test-evidence/send-routing');
fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'run-'));
test.after(() => fs.rmSync(base, {recursive: true, force: true}));
const tg = path.join(base, 'tg'), alert = path.join(tg, 'alert');
fs.mkdirSync(alert, {recursive: true}); fs.mkdirSync(path.join(tg, 'data'), {recursive: true});
const localize = s => s.split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS).split('/workspace/tg').join(tg);
for (const f of ['send.js', 'ledger.js']) fs.writeFileSync(path.join(alert, f), localize(fs.readFileSync(path.join(ROOT, 'oci/tg/alert', f), 'utf8')));
const run = (mode, text) => spawnSync(process.execPath, [path.join(alert, 'send.js'), mode, '--dry'], {input: text, encoding: 'utf8'});
test.after(() => fs.rmSync(base, {recursive: true, force: true}));

test('research-room headlines stay in 확산 그룹', () => {
  for (const t of ['<b>[보안] 거래소 해킹</b>\n본문', '<b>[Security] Exchange hack</b>\nbody']) assert.ok(!run('msg', t).stdout.includes('routes to ops'), t);
  for (const t of ['# [다이제스트] 오늘', '# [AI 다이제스트] 오늘', '# [Digest] Today', '# [AI digest] Today']) assert.ok(!run('rich', t).stdout.includes('routes to ops'), t);
});

test('errors, reminders and reports route to ops', () => {
  for (const t of ['<b>[확산 그룹 리서치]</b>\n오너님, 기록이 막혀 있어요', '<b>[Vault]</b> sync conflict', '<b>[리마인더]</b> 갱신', '오류: exit 2'])
    assert.ok(run('msg', t).stdout.includes('routes to ops'), t);
  assert.ok(run('rich', '# 실행 보고').stdout.includes('routes to ops'));
});
