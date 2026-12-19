// Loaded by `node --require ./tests/fake-profile.cjs --test ...` (ops/test.sh).
// Writes one fake private settings file (config/settings.schema.json) for the whole test process and its children.
const fs = require('fs');
const os = require('os');
const path = require('path');

const FAKE = {
  owner_chat_id: '1000000001',
  ops_bot_id: '1000000002',
  ops_bot_username: 'service_bot',
  mention_bot_usernames: ['service_bot', 'another_bot'],
  own_bot_ids: ['1000000004', '1000000003', '1000000002'],
  spread_chat_id: '-1000000000101',
  retired_alert_chat_id: '-1000000000201',
  listing_chat_id: '-1000000000203',
  muted_forward_chat_ids: ['-1000000000204'],
  oci_ssh_target: 'ubuntu@oci.example',
  oci_ssh_key: '/keys/oci.example',
};

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'seoyu-fake-profile-'));
process.env.SEOYU_PROFILE = path.join(dir, 'profile.json');
fs.writeFileSync(process.env.SEOYU_PROFILE, JSON.stringify(FAKE));
process.on('exit', () => fs.rmSync(dir, {recursive: true, force: true}));

module.exports = FAKE;
