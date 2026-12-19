// gramjs over WSS (wss://<dc>.web.telegram.org/apiws) - works through HTTPS-only egress
const {TelegramClient, Api} = require('telegram');
const {PromisedWebSockets} = require("telegram/extensions");
const {ConnectionTCPObfuscated} = require("telegram/network");
const {StringSession} = require('telegram/sessions');
const fs = require('fs');
const SESSION_FILE = __dirname + '/session.txt';
class WebClient extends TelegramClient {
  async getDC(dcId, downloadDC = false) { return super.getDC(dcId, downloadDC, true); }
}
function makeClient() {
  if (process.env.TG_COLLECTOR !== '1') throw new Error('makeClient refused: only collector.js (TG_COLLECTOR=1, via watchdog.sh) may connect. Use the tg_requests queue in data/tg.db.');
  const s = new StringSession(fs.existsSync(SESSION_FILE) ? fs.readFileSync(SESSION_FILE,'utf8').trim() : '');
  if (!s.serverAddress || /^\d/.test(s.serverAddress)) s.setDC(s.dcId || 2, ['','pluto','venus','aurora','vesta','flora'][s.dcId || 2] + '.web.telegram.org', 443);
  const c = new WebClient(s, +process.env.TELEGRAM_API_ID, process.env.TELEGRAM_API_HASH, {useWSS: true, connectionRetries: 5, networkSocket: PromisedWebSockets, connection: ConnectionTCPObfuscated});
  c.setLogLevel('error');
  return c;
}
function save(c) { fs.writeFileSync(SESSION_FILE, c.session.save(), {mode: 0o600}); }
module.exports = {makeClient, save, Api, SESSION_FILE};
