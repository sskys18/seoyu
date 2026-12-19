// Step 2: TELEGRAM_CODE=12345 [TELEGRAM_2FA_PASSWORD=...] node sign_in.js
const {makeClient, save, Api} = require('./common'); const fs = require('fs');
(async()=>{ const c = makeClient(); await c.connect();
 const hash = fs.readFileSync(__dirname + '/code_hash.txt', 'utf8').trim();
 try {
  await c.invoke(new Api.auth.SignIn({phoneNumber: process.env.TELEGRAM_PHONE, phoneCodeHash: hash, phoneCode: process.env.TELEGRAM_CODE}));
 } catch (e) {
  if (e.errorMessage !== 'SESSION_PASSWORD_NEEDED') throw e;
  if (!process.env.TELEGRAM_2FA_PASSWORD) throw new Error('2FA enabled: set TELEGRAM_2FA_PASSWORD and rerun (request a new code if expired)');
  await c.signInWithPassword({apiId: +process.env.TELEGRAM_API_ID, apiHash: process.env.TELEGRAM_API_HASH},
    {password: async () => process.env.TELEGRAM_2FA_PASSWORD, onError: e => { throw e; }});
 }
 save(c); fs.unlinkSync(__dirname + '/code_hash.txt');
 const me = await c.getMe(); console.log('Signed in as', me.username || me.firstName, '- session saved to session.txt');
 await c.disconnect(); process.exit(0);
})().catch(e=>{console.error('ERR', e.errorMessage || e.message); process.exit(1)});
