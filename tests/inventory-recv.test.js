// inventory-recv.sh: forced command that stores the Mac's software inventory on OCI (oci-gajaeway/ops/inventory-recv.sh)
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawnSync} = require('node:child_process');

const script = path.join(__dirname, '..', 'oci-gajaeway', 'ops', 'inventory-recv.sh');
const base = fs.mkdtempSync(path.join(os.tmpdir(), 'inventory-recv-'));
test.after(() => fs.rmSync(base, {recursive: true, force: true}));

const run = (input, dir) => spawnSync('bash', [script], {input, encoding: 'utf8', env: {...process.env, INVENTORY_DIR: dir}});
const valid = {host: 'mac', collected: 1, os: {name: 'macOS', version: '27.2', arch: 'arm64'},
  apps: [{name: 'Aside', path: '/Applications/Aside.app', id: 'x', version: '1.0', chromium: '154.0.8037.100'}],
  brew: {formula: {git: ['2.50.0']}, cask: {ghostty: ['1.2.0']}}};

test('stores a valid inventory with owner-only permissions', () => {
  const dir = path.join(base, 'ok');
  const r = run(JSON.stringify(valid), dir);
  assert.strictEqual(r.status, 0, r.stderr);
  const file = path.join(dir, 'mac.json');
  assert.deepStrictEqual(JSON.parse(fs.readFileSync(file, 'utf8')), valid);
  assert.strictEqual(fs.statSync(file).mode & 0o777, 0o600);
  assert.strictEqual(fs.statSync(dir).mode & 0o777, 0o700);
});

test('rejects anything that is not a Mac inventory and keeps the previous file', () => {
  const dir = path.join(base, 'keep');
  assert.strictEqual(run(JSON.stringify(valid), dir).status, 0);
  const bad = [
    'not json',
    JSON.stringify({...valid, host: 'osaka'}),
    JSON.stringify({...valid, apps: [{name: 'x', version: 1}]}),
    JSON.stringify({...valid, brew: {formula: []}}),
    'x'.repeat(1000001),
  ];
  for (const input of bad) {
    const r = run(input, dir);
    assert.strictEqual(r.status, 2, input.slice(0, 40));
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(path.join(dir, 'mac.json'), 'utf8')), valid);
  }
  assert.deepStrictEqual(fs.readdirSync(dir), ['mac.json']);
});
