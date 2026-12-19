const {makeClient, Api} = require('./common');
(async()=>{ const c = makeClient(); await c.connect();
 const d = await c.invoke(new Api.help.GetNearestDc()); console.log('nearestDc', d.country, 'thisDc', d.thisDc, 'nearest', d.nearestDc);
 const cfg = await c.invoke(new Api.help.GetConfig()); console.log('getConfig ok: dcOptions', cfg.dcOptions.length, 'thisDc', cfg.thisDc);
 await c.disconnect(); process.exit(0);
})().catch(e=>{console.error('ERR', e.message); process.exit(1)});
