// node read_channel.js <channel_username> [limit]  (requires signed-in session)
const {makeClient} = require('./common');
(async()=>{ const c = makeClient(); await c.connect();
 for (const m of await c.getMessages(process.argv[2], {limit: +(process.argv[3] || 10)}))
   console.log(JSON.stringify({id: m.id, date: m.date, views: m.views, text: (m.message || '').slice(0, 200)}));
 await c.disconnect(); process.exit(0);
})().catch(e=>{console.error('ERR', e.errorMessage || e.message); process.exit(1)});
