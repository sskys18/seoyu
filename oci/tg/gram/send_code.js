// Step 1: node send_code.js  -> sends login code to TELEGRAM_PHONE, saves state
const {makeClient, save, Api} = require('./common'); const fs = require('fs');
(async()=>{ const c = makeClient(); await c.connect();
 const r = await c.sendCode({apiId: +process.env.TELEGRAM_API_ID, apiHash: process.env.TELEGRAM_API_HASH}, process.env.TELEGRAM_PHONE);
 save(c); fs.writeFileSync(__dirname + '/code_hash.txt', r.phoneCodeHash, {mode: 0o600});
 console.log('Code sent (via ' + (r.isCodeViaApp ? 'Telegram app' : 'SMS') + '). Now: TELEGRAM_CODE=xxxxx node sign_in.js');
 await c.disconnect(); process.exit(0);
})().catch(e=>{console.error('ERR', e.errorMessage || e.message); process.exit(1)});
