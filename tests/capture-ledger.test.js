'use strict';

const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const {spawnSync} = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const RUN = '01a14d38-3828-738a-b68f-68b33aebb93f';
const SCRATCH = path.join(ROOT, '.gjc/evidence/trending', RUN, 'scratch-capture');
const BS = path.join(ROOT, 'oci/tg/gram/node_modules/better-sqlite3');
const D = require(BS);
const SOURCE = path.join(ROOT, 'oci/tg/alert/ledger.js');
const VAULT_SOURCE = '/home/ubuntu/quartz-site/vault';

fs.mkdirSync(SCRATCH, {recursive: true});
const base = fs.mkdtempSync(path.join(SCRATCH, 'ledger-'));
try {
  const tg = path.join(base, 'tg');
  const data = path.join(tg, 'data');
  const alert = path.join(tg, 'alert');
  fs.mkdirSync(data, {recursive: true});
  fs.mkdirSync(alert, {recursive: true});

  const bare = path.join(base, 'vault-remote.git');
  const seed = path.join(base, 'vault-seed');
  const vault = path.join(base, 'vault-clone');
  const git = (...args) => {
    const result = spawnSync('git', args, {cwd: ROOT, encoding: 'utf8'});
    assert.strictEqual(result.status, 0, `${args.join(' ')}\n${result.stdout}\n${result.stderr}`);
    return result.stdout.trim();
  };
  const gitAt = (cwd, ...args) => git('-C', cwd, ...args);
  git('init', '--quiet', '--bare', '--initial-branch=main', bare);
  fs.mkdirSync(seed);
  git('init', '--quiet', '--initial-branch=main', seed);
  gitAt(seed, 'config', 'user.name', 'Capture ledger test');
  gitAt(seed, 'config', 'user.email', 'capture-ledger@example.invalid');
  fs.writeFileSync(path.join(seed, 'README.md'), 'test vault\n');
  gitAt(seed, 'add', 'README.md');
  gitAt(seed, 'commit', '--quiet', '-m', 'initialize test vault');
  gitAt(seed, 'remote', 'add', 'origin', bare);
  gitAt(seed, 'push', '--quiet', '-u', 'origin', 'main');
  git('clone', '--quiet', bare, vault);
  gitAt(vault, 'config', 'user.name', 'Capture ledger test');
  gitAt(vault, 'config', 'user.email', 'capture-ledger@example.invalid');
  gitAt(vault, 'remote', 'set-head', 'origin', 'main');

  const fix = source => source
    .split('/workspace/tg/gram/node_modules/better-sqlite3').join(BS)
    .split('/workspace/tg').join(tg)
    .split(VAULT_SOURCE).join(vault);
  const ledger = path.join(alert, 'ledger.js');
  fs.writeFileSync(ledger, fix(fs.readFileSync(SOURCE, 'utf8')));

  const dbPath = path.join(data, 'tg.db');
  const db = new D(dbPath);
  db.exec(`create table duksua_ledger(
    msg_key text primary key, msg_id integer, date integer, text text, links text,
    status text, reason text, capture text, sent_ts integer, updated integer
  )`);
  const date = Math.floor(Date.now() / 1000);
  const insert = db.prepare(`insert into duksua_ledger
    (msg_key,msg_id,date,text,links,status,reason,capture,sent_ts,updated)
    values(?,?,?,?,?,?,?,?,?,?)`);
  for (const key of ['captured', 'appended', 'pending', 'skipped', 'invalid']) {
    insert.run(key, 100 + key.length, date, `fixture ${key}`, '[]', 'sent', null, null, date, date);
  }
  db.close();

  const run = (...args) => spawnSync(process.execPath, [ledger, ...args], {cwd: ROOT, encoding: 'utf8'});
  const runWithReceipt = (receipt, ...args) => spawnSync(process.execPath, [ledger, ...args], {
    cwd: ROOT, encoding: 'utf8', input: JSON.stringify(receipt),
  });
  const success = (...args) => {
    const result = run(...args);
    assert.strictEqual(result.status, 0, `${result.stdout}\n${result.stderr}`);
    assert.match(result.stdout, /ok/);
  };
  const successWithReceipt = (receipt, ...args) => {
    const result = runWithReceipt(receipt, ...args);
    assert.strictEqual(result.status, 0, `${result.stdout}\n${result.stderr}`);
    assert.match(result.stdout, /ok/);
  };
  const row = key => {
    const reader = new D(dbPath, {readonly: true});
    try { return reader.prepare('select * from duksua_ledger where msg_key=?').get(key); }
    finally { reader.close(); }
  };
  const COMMIT = 'a'.repeat(40);
  const FILE_SHA = 'b'.repeat(64);
  const telegramId = key => `telegram/-1000000000101/${100 + key.length}`;
  const sourceRef = documentId => ({
    document_id: documentId,
    path: null,
    locator: {kind: 'native'},
    file_sha256: null,
    section_sha256: 'c'.repeat(64),
    parser: null,
    urls: [],
    published_at: null,
    observed_at: '2026-10-20T06:00:00Z',
  });
  const note = (key, refs = [sourceRef(telegramId(key))]) => `---\ntype: capture\norigin: telegram/spread-group\nsource_refs: ${JSON.stringify(refs)}\n---\n\n# Capture for ${key}\n`;
  const digest = content => crypto.createHash('sha256').update(content).digest('hex');
  const commitNote = (relative, key, push = true, refs) => {
    const content = note(key, refs), absolute = path.join(vault, relative);
    fs.mkdirSync(path.dirname(absolute), {recursive: true});
    fs.writeFileSync(absolute, content);
    gitAt(vault, 'add', '--', relative);
    gitAt(vault, 'commit', '--quiet', '-m', `capture ${key}`);
    const reference = gitAt(vault, 'rev-parse', 'HEAD');
    if (push) gitAt(vault, 'push', '--quiet', 'origin', 'main');
    return {reference, after_sha256: digest(content)};
  };
  const receipt = (file, evidence, overrides = {}) => ({
    write_state: overrides.write_state || 'applied',
    sync: {state: overrides.state || 'succeeded', reference: overrides.reference || evidence.reference},
    files: overrides.files || [{path: file, after_sha256: overrides.after_sha256 || evidence.after_sha256}],
  });

  const capturedPath = 'Atlas/Sources/crypto/26-10/261020_capture.md';
  const capturedEvidence = commitNote(capturedPath, 'captured');
  const capturedReceipt = receipt(capturedPath, capturedEvidence);
  successWithReceipt(capturedReceipt, 'mark', 'captured', 'captured', 'captured with durable receipt', capturedPath, '--sync-receipt', '-');
  assert.strictEqual(row('captured').status, 'captured');
  assert.strictEqual(row('captured').capture, capturedPath);
  assert.strictEqual(row('captured').capture_commit, capturedEvidence.reference);
  assert.strictEqual(row('captured').capture_sha256, capturedEvidence.after_sha256);
  successWithReceipt(capturedReceipt, 'mark', 'captured', 'captured', 'idempotent re-mark', capturedPath, '--sync-receipt', '-');
  assert.deepStrictEqual(
    [row('captured').status, row('captured').capture, row('captured').capture_commit, row('captured').capture_sha256],
    ['captured', capturedPath, capturedEvidence.reference, capturedEvidence.after_sha256],
  );

  const appendedPath = 'Atlas/Sources/ai/26-10/261020_appended.md';
  const appendedEvidence = commitNote(appendedPath, 'appended');
  successWithReceipt(receipt(appendedPath, appendedEvidence),
    'mark', 'appended', 'appended', 'appended with durable receipt', appendedPath, '--sync-receipt', '-');
  assert.strictEqual(row('appended').status, 'appended');
  assert.strictEqual(row('appended').capture_commit, appendedEvidence.reference);
  assert.strictEqual(row('appended').capture_sha256, appendedEvidence.after_sha256);

  const legacyPath = 'Resource/AI/26-10/261020_legacy.md';
  const legacyEvidence = commitNote(legacyPath, 'invalid');
  assert.strictEqual(runWithReceipt(receipt(legacyPath, legacyEvidence), 'mark', 'invalid', 'captured',
    'reject legacy path', legacyPath, '--sync-receipt', '-').status, 2);
  assert.strictEqual(row('invalid').status, 'sent');

  success('mark', 'pending', 'captured', 'awaiting pushed commit', 'Atlas/Sources/ai/26-10/261020_capture.md');
  assert.strictEqual(row('pending').status, 'capture-pending');
  assert.strictEqual(row('pending').capture, 'Atlas/Sources/ai/26-10/261020_capture.md');
  assert.strictEqual(row('pending').reason, 'awaiting pushed commit');
  assert.strictEqual(row('pending').capture_commit, null);
  assert.strictEqual(row('pending').capture_sha256, null);

  let result = run('mark', 'pending', 'captured', 'receipt was not piped', row('pending').capture, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');
  for (const invalidReceipt of [
    receipt(row('pending').capture, capturedEvidence, {state: 'failed'}),
    receipt(row('pending').capture, capturedEvidence, {files: [{path: 'Resource/Other.md', after_sha256: FILE_SHA}]}),
    receipt(row('pending').capture, capturedEvidence, {files: [
      {path: row('pending').capture, after_sha256: FILE_SHA},
      {path: row('pending').capture, after_sha256: 'c'.repeat(64)},
    ]}),
    receipt(row('pending').capture, capturedEvidence, {reference: '0'.repeat(40)}),
    receipt(row('pending').capture, capturedEvidence, {after_sha256: '0'.repeat(64)}),
    receipt(row('pending').capture, capturedEvidence, {write_state: 'blocked'}),
    null,
  ]) {
    result = runWithReceipt(invalidReceipt, 'mark', 'pending', 'captured', 'reject unproven receipt', row('pending').capture, '--sync-receipt', '-');
    assert.strictEqual(result.status, 2);
    assert.strictEqual(row('pending').status, 'capture-pending');
    assert.strictEqual(row('pending').capture_commit, null);
    assert.strictEqual(row('pending').capture_sha256, null);
  }

  result = runWithReceipt(receipt(capturedPath, capturedEvidence, {reference: 'f'.repeat(40)}),
    'mark', 'pending', 'captured', 'reject unknown commit', capturedPath, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');

  result = runWithReceipt(receipt(capturedPath, capturedEvidence, {after_sha256: 'e'.repeat(64)}),
    'mark', 'pending', 'captured', 'reject incorrect committed file hash', capturedPath, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');

  const pendingPath = row('pending').capture;
  const minimalRefEvidence = commitNote(pendingPath, 'pending', true, [{document_id: telegramId('pending')}]);
  result = runWithReceipt(receipt(pendingPath, minimalRefEvidence),
    'mark', 'pending', 'captured', 'reject malformed matching SourceRef', pendingPath, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');

  const unrelatedEvidence = commitNote(pendingPath, 'captured');
  result = runWithReceipt(receipt(pendingPath, unrelatedEvidence),
    'mark', 'pending', 'captured', 'reject a committed note for another Telegram item', pendingPath, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');

  const unpushedEvidence = commitNote(pendingPath, 'pending', false);
  result = runWithReceipt(receipt(pendingPath, unpushedEvidence),
    'mark', 'pending', 'captured', 'reject a commit not pushed to origin', pendingPath, '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('pending').status, 'capture-pending');

  success('mark', 'skipped', 'skipped', 'not a capture candidate');
  assert.strictEqual(row('skipped').status, 'skipped');
  assert.strictEqual(row('skipped').capture, 'none');
  assert.strictEqual(row('skipped').capture_commit, null);
  assert.strictEqual(row('skipped').capture_sha256, null);

  result = run('mark', 'invalid', 'captured', 'legacy commit argument is removed', 'Resource/Bad.md', '--commit', COMMIT);
  assert.strictEqual(result.status, 2);
  assert.strictEqual(row('invalid').status, 'sent');
  assert.strictEqual(row('invalid').capture, null);
  result = run('mark', 'invalid', 'captured', 'missing path');
  assert.strictEqual(result.status, 2);
  result = run('mark', 'skipped', 'skipped', 'skipped with sync receipt', 'Resource/Bad.md', '--sync-receipt', '-');
  assert.strictEqual(result.status, 2);

  const check = new D(dbPath, {readonly: true});
  try {
    const columns = check.prepare('pragma table_info(duksua_ledger)').all().map(c => c.name);
    assert.strictEqual(columns.filter(name => name === 'capture_commit').length, 1);
    assert.strictEqual(columns.filter(name => name === 'capture_sha256').length, 1);
  } finally { check.close(); }

  result = run('list');
  assert.strictEqual(result.status, 0, `${result.stdout}\n${result.stderr}`);
  const listed = JSON.parse(result.stdout).items;
  assert.ok(listed.every(item => Object.prototype.hasOwnProperty.call(item, 'capture_commit')));
  assert.ok(listed.every(item => Object.prototype.hasOwnProperty.call(item, 'capture_sha256')));
  assert.strictEqual(listed.find(item => item.msg_key === 'captured').capture_commit, capturedEvidence.reference);
  assert.strictEqual(listed.find(item => item.msg_key === 'captured').capture_sha256, capturedEvidence.after_sha256);
  assert.strictEqual(listed.find(item => item.msg_key === 'pending').status, 'capture-pending');

  const L = require(ledger);
  const researchDb = L.openDb(); L.migrate(researchDb);
  const researchDate = Number(researchDb.prepare("select v from alertd_state where k='link_research_start'").get().v);
  const researchMessage = {chat_id: L.DUKSUA, sender_id: 42,
    msg_id: 901, date: researchDate, text: `@${L.BOT_USERNAME} owner article`, links: ['https://example.org/Article']};
  assert.strictEqual(L.queueLinkResearch(researchDb, researchMessage, 42), 1);
  const researchKey = 'research:' + digest(`${L.DUKSUA}\n${researchMessage.links[0]}`);
  const researchRow = () => researchDb.prepare('select * from link_research where key=?').get(researchKey);
  const researchPath = 'Atlas/Sources/ai/26-10/261020_owner.md';
  const markResearch = (proof, revision = researchRow().revision, status = 'captured') => runWithReceipt(proof,
    'research-mark', researchKey, status, 'owner research capture', researchPath, '--revision', String(revision), '--sync-receipt', '-');
  const researchRef = sourceRef(`telegram/${L.DUKSUA}/901`);
  const researchEvidence = commitNote(researchPath, 'owner research', true, [researchRef]);
  const researchReceipt = receipt(researchPath, researchEvidence);
  assert.strictEqual(markResearch(researchReceipt).status, 2, 'capture requires the delivered current reply');
  const researchOut = path.join(alert, 'research-out'); fs.mkdirSync(researchOut);
  L.enqueueRender(researchDb, researchOut, {story_key: researchKey, text: 'research result', research_revision: 1});
  const researchClaim = L.claimNext(researchDb, researchOut, researchKey, {epoch: '9'});
  L.complete(researchDb, researchOut, researchKey, researchClaim.claim, {kind: 'sent', message_id: 1901});
  assert.strictEqual(markResearch(researchReceipt, 1, 'skipped').status, 2);
  assert.strictEqual(run('research-mark', researchKey, 'captured', 'awaiting sync', researchPath, '--revision', '1').status, 0);
  assert.strictEqual(researchRow().status, 'capture-pending');
  const wrongResearchEvidence = commitNote(researchPath, 'wrong research source', true, [sourceRef('telegram/-1000000000001/901')]);
  assert.strictEqual(markResearch(receipt(researchPath, wrongResearchEvidence)).status, 2, 'another chat cannot prove Duksua research');
  const wrongMessageEvidence = commitNote(researchPath, 'wrong research message', true, [sourceRef(`telegram/${L.DUKSUA}/902`)]);
  assert.strictEqual(markResearch(receipt(researchPath, wrongMessageEvidence)).status, 2);
  assert.strictEqual(markResearch(researchReceipt).status, 0);
  assert.strictEqual(researchRow().status, 'captured');
  assert.strictEqual(researchRow().capture_commit, researchEvidence.reference);
  assert.strictEqual(researchRow().capture_sha256, researchEvidence.after_sha256);
  L.queueLinkResearch(researchDb, {...researchMessage, msg_id: 902}, 42);
  assert.strictEqual(researchRow().capture_commit, null);
  assert.strictEqual(markResearch(researchReceipt, 1).status, 2, 'stale revisions cannot mark');
  assert.strictEqual(markResearch(researchReceipt, 2).status, 2, 'new revision requires current delivered reply');
  assert.strictEqual(L.enqueueRender(researchDb, researchOut, {story_key: researchKey, text: 'research result', research_revision: 2}).status, 'unchanged');
  assert.strictEqual(markResearch(researchReceipt, 2).status, 2, 'current capture must refer to current submission');
  // a Core append keeps the capture's own frontmatter SourceRef; the new request is proven by its body citation
  // (live 2026-10-27: 67378/67500 appended to one note were refused for the missing frontmatter ref)
  const appendOnly = (refs, body) => {
    const content = note('owner repost', refs) + body, absolute = path.join(vault, researchPath);
    fs.writeFileSync(absolute, content);
    gitAt(vault, 'add', '--', researchPath); gitAt(vault, 'commit', '--quiet', '-m', 'append');
    const reference = gitAt(vault, 'rev-parse', 'HEAD'); gitAt(vault, 'push', '--quiet', 'origin', 'main');
    return {reference, after_sha256: digest(content)};
  };
  const uncited = appendOnly([sourceRef(`telegram/${L.DUKSUA}/901`)], '\nappended without citing the request\n');
  assert.strictEqual(markResearch(receipt(researchPath, uncited), 2, 'appended').status, 2, 'an append must cite its request');
  const cited = appendOnly([sourceRef(`telegram/${L.DUKSUA}/901`)], `\nappended, SourceRef \`telegram/${L.DUKSUA}/902\`\n`);
  assert.strictEqual(markResearch(receipt(researchPath, cited), 2, 'appended').status, 0, 'a cited append is verified');
  assert.strictEqual(researchRow().status, 'appended');
  assert.strictEqual(researchRow().reply_to, 901);
  assert.strictEqual(JSON.parse(run('list').stdout).items.some(item => item.msg_key === researchRow().msg_key), false);
  assert.strictEqual(JSON.parse(run('stories').stdout).some(item => item.key === researchKey), false);
  researchDb.close();

  console.log('capture ledger scenarios passed');
} finally {
  fs.rmSync(base, {recursive: true, force: true});
}
