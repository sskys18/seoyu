// Pure helpers for the control room mini app: Telegram initData verification, action validation, view shaping.
import { createHmac, timingSafeEqual } from 'node:crypto';
import { readFileSync } from 'node:fs';

const PROFILE = JSON.parse(readFileSync(process.env.SEOYU_PROFILE, 'utf8'));
if (typeof PROFILE.owner_chat_id !== 'string' || !/^[1-9][0-9]*$/.test(PROFILE.owner_chat_id)) throw new Error('missing profile key: owner_chat_id');
export const OWNER_ID = Number(PROFILE.owner_chat_id);
const MAX_AGE_S = 3600;

// https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
// Returns the verified user id, or null.
export function verifyInitData(initData, botToken, nowS = Math.floor(Date.now() / 1000)) {
  if (typeof initData !== 'string' || !initData) return null;
  const params = new URLSearchParams(initData);
  const hash = params.get('hash');
  if (!hash || !/^[0-9a-f]{64}$/.test(hash)) return null;
  params.delete('hash');
  const check = [...params.entries()].map(([k, v]) => `${k}=${v}`).sort().join('\n');
  const secret = createHmac('sha256', 'WebAppData').update(botToken).digest();
  const want = createHmac('sha256', secret).update(check).digest();
  const got = Buffer.from(hash, 'hex');
  if (got.length !== want.length || !timingSafeEqual(got, want)) return null;
  const authDate = Number(params.get('auth_date'));
  if (!Number.isFinite(authDate) || nowS - authDate > MAX_AGE_S) return null;
  let user;
  try { user = JSON.parse(params.get('user') || 'null'); } catch { return null; }
  return Number.isInteger(user?.id) ? user.id : null;
}

export function isOwner(userId) {
  return userId === OWNER_ID;
}

const FAIL = new Set(['failed', 'failed_no_retry', 'contract_unmet']);

// rows: [{name, stage, n, last}] from monitor_events joined to monitors over the window.
export function monitorSummary(rows) {
  const by = new Map();
  for (const r of rows) {
    const m = by.get(r.name) ?? { name: r.name, delivered: 0, silent: 0, failed: 0, other: 0, last: null };
    if (r.stage === 'delivered') m.delivered += r.n;
    else if (r.stage === 'authored_no_delivery' || r.stage === 'skipped') m.silent += r.n;
    else if (FAIL.has(r.stage)) m.failed += r.n;
    else m.other += r.n;
    if (!m.last || r.last > m.last) m.last = r.last;
    by.set(r.name, m);
  }
  return [...by.values()].sort((a, b) => b.failed - a.failed || a.name.localeCompare(b.name));
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

// Validates a POST /api/action body: {kind: 'retry'|'settle', eventId}. Throws with a user-facing message.
// The server additionally requires the event to be failed before running `gajaeway monitors <kind>`.
export function parseAction(body) {
  if (!body || typeof body !== 'object') throw new Error('bad request');
  const { kind, eventId } = body;
  if (kind !== 'retry' && kind !== 'settle') throw new Error('unknown action');
  if (typeof eventId !== 'string' || !UUID.test(eventId)) throw new Error('bad event id');
  return { kind, eventId };
}

export function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
