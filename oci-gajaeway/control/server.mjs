// Control room mini app for the owner: dashboard with two monitor actions (retry, settle).
// Serves on 127.0.0.1:8089; Tailscale Funnel publishes it at https://<host>:8443/control.
// Every /api call must carry Telegram initData signed for the ops bot and issued to the owner.
import { createServer } from 'node:http';
import { readFileSync, appendFileSync, mkdirSync } from 'node:fs';
import { execFile } from 'node:child_process';
import { DatabaseSync } from 'node:sqlite';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { verifyInitData, isOwner, monitorSummary, parseAction } from './lib.mjs';

const PROFILE = JSON.parse(readFileSync(process.env.SEOYU_PROFILE, 'utf8'));
function requiredString(key) {
  const value = PROFILE[key];
  if (typeof value !== 'string' || !value) throw new Error(`missing profile key: ${key}`);
  return value;
}
const PORT = 8089;
const GATEWAY_HOME = requiredString('gajaeway_home');
const TELEGRAM_DATA_ROOT = requiredString('telegram_data_root');
const TOKEN = readFileSync(join(GATEWAY_HOME, 'secrets/telegram-token'), 'utf8').trim();
const GATEWAY_DB = join(GATEWAY_HOME, 'gateway.db');
const GAJAEWAY = join(GATEWAY_HOME, '../gajaeway/bin/gajaeway');
const TG_DB = join(TELEGRAM_DATA_ROOT, 'data/tg.db');
const JOBS_CHAT = requiredString('jobs_chat_id');
const WS = join(GATEWAY_HOME, 'workspace');
const JOBS_STATE = requiredString('jobs_state_path');
const JOBS_MONITOR_NAME = requiredString('jobs_monitor_name');
const DIGEST_RUNS = join(WS, 'data/x/runs');
const ACTION_LOG = join(WS, 'data/control/actions.jsonl');
const PAGE = readFileSync(join(dirname(fileURLToPath(import.meta.url)), 'index.html'));

function query(path, sql, ...args) {
  const db = new DatabaseSync(path, { readOnly: true });
  try { return db.prepare(sql).all(...args); } finally { db.close(); }
}

function run(cmd, args, cwd) {
  return new Promise((resolve) => execFile(cmd, args, { cwd, timeout: 60_000, maxBuffer: 1 << 20 },
    (err, stdout, stderr) => resolve({ ok: !err, out: String(stdout).trim().slice(-600), err: String(stderr || err?.message || '').trim().slice(-600) })));
}

const kstDate = () => new Date(Date.now() + 9 * 3600e3).toISOString().slice(0, 10);

async function alertmanager() {
  const r = await fetch('http://127.0.0.1:9093/api/v2/alerts?active=true&silenced=false', { signal: AbortSignal.timeout(5000) });
  if (!r.ok) throw new Error(`alertmanager HTTP ${r.status}`);
  return (await r.json()).map((a) => ({ name: a.labels.alertname, host: a.labels.host ?? a.labels.instance ?? '', since: a.startsAt, summary: a.annotations?.summary ?? '' }));
}

async function status() {
  const since = new Date(Date.now() - 24 * 3600 * 1000).toISOString();
  const monitors = monitorSummary(query(GATEWAY_DB,
    `select m.name name, e.stage stage, count(*) n, max(e.fired_at) last
       from monitor_events e join monitors m using (monitor_id)
      where e.fired_at >= ? group by m.name, e.stage`, since));
  const failed = query(GATEWAY_DB,
    `select e.event_id id, m.name name, e.stage stage, e.fired_at at,
            (select substr(f.detail, 1, 160) from monitor_failures f where f.event_id = e.event_id order by f.failed_at desc limit 1) detail
       from monitor_events e join monitors m using (monitor_id)
      where e.stage = 'failed' order by e.fired_at desc limit 20`);
  const recentFailures = query(GATEWAY_DB,
    `select m.name name, f.code code, substr(f.detail, 1, 160) detail, f.failed_at at
       from monitor_failures f join monitor_events e using (event_id) join monitors m using (monitor_id)
      where f.failed_at >= ? and f.code <> 'operator_settled' order by f.failed_at desc limit 10`, since);
  const digest = await run('python3', ['x/run_digest.py', 'status', '--data-root', join(DIGEST_RUNS, kstDate())], WS);
  let alerts;
  try { alerts = { ok: true, items: await alertmanager() }; } catch (e) { alerts = { ok: false, error: String(e.message) }; }
  return { monitors, failed, recentFailures, digest: { date: kstDate(), ok: digest.ok, out: digest.out || digest.err }, alerts };
}

function jobs() {
  const cursor = JSON.parse(readFileSync(JOBS_STATE, 'utf8')).last_msg_id;
  const posts = query(TG_DB,
    `select msg_id id, date ts, substr(text, 1, 200) text from messages
      where chat_id = ? and text like '#job%' and text not like '#job-%' order by msg_id desc limit 20`, JOBS_CHAT);
  const last = query(GATEWAY_DB,
    `select e.stage stage, e.fired_at at from monitor_events e join monitors m using (monitor_id)
      where m.name = ? order by e.fired_at desc limit 1`, JOBS_MONITOR_NAME)[0] ?? null;
  return { cursor, pending: posts.filter((p) => p.id > cursor).length, posts, last };
}

async function action(body) {
  const a = parseAction(body);
  const row = query(GATEWAY_DB, `select stage from monitor_events where event_id = ?`, a.eventId)[0];
  if (!row) throw Object.assign(new Error('event not found'), { status: 404 });
  if (row.stage !== 'failed') throw Object.assign(new Error(`event is ${row.stage}, not failed`), { status: 409 });
  const r = await run(GAJAEWAY, ['monitors', a.kind, a.eventId]);
  mkdirSync(dirname(ACTION_LOG), { recursive: true });
  appendFileSync(ACTION_LOG, JSON.stringify({ at: new Date().toISOString(), ...a, ok: r.ok, out: r.out, err: r.err }) + '\n');
  if (!r.ok) throw Object.assign(new Error(r.err || 'command failed'), { status: 502 });
  return { ok: true, out: r.out };
}

const VIEWS = { status, jobs };

function send(res, code, type, body) {
  res.writeHead(code, { 'content-type': type, 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = '';
    req.on('data', (c) => { data += c; if (data.length > 4096) { reject(new Error('body too large')); req.destroy(); } });
    req.on('end', () => { try { resolve(JSON.parse(data || '{}')); } catch { reject(new Error('bad json')); } });
  });
}

createServer(async (req, res) => {
  const path = new URL(req.url, 'http://x').pathname.replace(/^\/control/, '') || '/';
  try {
    if (req.method === 'GET' && path === '/') return send(res, 200, 'text/html; charset=utf-8', PAGE);
    if (!path.startsWith('/api/')) return send(res, 404, 'application/json', '{"error":"not found"}');
    if (!isOwner(verifyInitData(req.headers['x-telegram-init-data'], TOKEN))) return send(res, 403, 'application/json', '{"error":"forbidden"}');
    const view = VIEWS[path.slice('/api/'.length)];
    if (req.method === 'GET' && view) return send(res, 200, 'application/json', JSON.stringify(await view()));
    if (req.method === 'POST' && path === '/api/action') return send(res, 200, 'application/json', JSON.stringify(await action(await readBody(req))));
    send(res, 404, 'application/json', '{"error":"not found"}');
  } catch (e) {
    const code = e.status ?? (/^(bad |unknown |body )/.test(e.message) ? 400 : 500);
    if (code === 500) console.error(new Date().toISOString(), path, e);
    send(res, code, 'application/json', JSON.stringify({ error: String(e.message) }));
  }
}).listen(PORT, '127.0.0.1', () => console.log(`control listening on 127.0.0.1:${PORT}`));
