#!/usr/bin/env node
// Launchd job io.seoyu.youtube-collab (at load and every 30 min): reads the owner's logged-in YouTube subscription feed
// in an Aside tab and sends every video id on it to OCI youtube-sync (forced command
// ops/youtube-collab-recv.sh). Collaboration uploads by channels the owner does not follow appear only in this feed.
// OCI drops ids it already knows, so sending the whole feed costs nothing extra.
'use strict';
const {spawnSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const ASIDE = `${process.env.HOME}/.local/bin/aside`;
const KEY = `${process.env.HOME}/.ssh/gajaeway_youtube_collab`;
const PROFILE = JSON.parse(fs.readFileSync(process.env.SEOYU_PROFILE, 'utf8'));
const SSH_HOST = PROFILE['oci_ssh_target'];
const ROOT = path.resolve(__dirname, '../..');
const MARK = 'YTCOLLAB-IDS ';

const PROGRAM = `
// Never close the tab here: closing the run's last agent tab brings Aside to the front; aside repl closes it on exit.
const page = await openTab('https://www.youtube.com/feed/subscriptions');
try { await page.waitForSelector('ytd-rich-item-renderer', {timeout: 20000}); } catch (e) {
  // Structure-only diagnosis (no feed content): signed out, consent/interstitial redirect, or a DOM change.
  const u = new URL(page.url());
  const diag = await page.evaluate(() => ({signedIn: !!document.querySelector('#avatar-btn'),
    signInLink: !!document.querySelector('a[href*="ServiceLogin"]'), richGrid: !!document.querySelector('ytd-rich-grid-renderer'),
    lockups: document.querySelectorAll('yt-lockup-view-model').length, videoLinks: document.querySelectorAll('a[href*="/watch?v="]').length}));
  throw new Error('feed not rendered ' + JSON.stringify({host: u.host, path: u.pathname, ...diag}));
}
// Lazy feed: scroll until about a week of uploads (~700 items) is loaded, so a Mac asleep for days catches up.
for (let i = 0; i < 20; i++) { await page.evaluate(() => window.scrollBy(0, 6000)); await sleep(1200); }
const ids = await page.evaluate(() => [...new Set([...document.querySelectorAll('ytd-rich-item-renderer a[href]')]
  .map((a) => (a.getAttribute('href') || '').match(/(?:[?&]v=|\\/shorts\\/)([\\w-]{11})/)?.[1]).filter(Boolean))]);
const signedIn = await page.evaluate(() => !!document.querySelector('#avatar-btn'));
console.log('${MARK}' + JSON.stringify({signedIn, ids}));
`;

function main() {
  const dir = fs.mkdtempSync(path.join(ROOT, 'evidence/ops/youtube-collab/.run-'));
  let data;
  try {
    const prog = path.join(dir, 'feed.js');
    fs.writeFileSync(prog, PROGRAM, {mode: 0o600});
    // one retry: right after wake the Aside profile is not yet connected, or the tab is dropped mid-run (12-02 logs)
    let r;
    for (let attempt = 0; attempt < 2; attempt++) {
      if (attempt) spawnSync('sleep', ['20']);
      r = spawnSync(ASIDE, ['repl', '--file', prog], {encoding: 'utf8', timeout: 120000, maxBuffer: 16 * 1024 * 1024});
      if (!r.error && r.status === 0) break;
    }
    if (r.error || r.status !== 0) throw new Error(`aside failed: ${r.error?.code || 'exit ' + r.status} ${String(r.stderr || '').slice(-300)}`);
    const line = r.stdout.split('\n').find((l) => l.startsWith(MARK));
    if (!line) throw new Error('aside: no result line');
    data = JSON.parse(line.slice(MARK.length));
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }
  if (!data.signedIn) throw new Error('YouTube not signed in in Aside');
  const ids = data.ids.filter((id) => /^[\w-]{11}$/.test(id)).slice(0, 500);
  const input = ids.length ? `${ids.join('\n')}\n` : 'YTCOLLAB-HEARTBEAT\n';
  const s = spawnSync('ssh', ['-i', KEY, '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-T', SSH_HOST],
    {input, encoding: 'utf8', timeout: 120000});
  if (s.error || s.status !== 0) throw new Error(`OCI push failed: ${s.error?.code || 'exit ' + s.status} ${String(s.stderr || '').trim().slice(-300)}`);
  console.log(`${new Date().toISOString()} sent=${ids.length} ${s.stdout.trim().split('\n').pop()}`);
}

try { main(); } catch (e) { console.error(`${new Date().toISOString()} youtube-collab: ${e.message}`); process.exitCode = 1; }
