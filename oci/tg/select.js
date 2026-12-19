// read-only: getDialogs + getMessages only
const {makeClient,utils,sleep,CRYPTO_RE,withFlood}=require('./lib');
const fs=require('fs');
const dialogs=require('./dialogs.json');
const NEG=/(주식|증권|stocks?\b|geeknews|나무위키|바이브코딩|vibe|jobs|ai masters|일본인|유머|tcg)/i;
(async()=>{
 const c=makeClient(); await c.connect();
 const ds=await withFlood(()=>c.getDialogs({limit:1000}));
 const ent=new Map(ds.map(d=>[String(utils.getPeerId(d.entity)),d.entity]));
 const out=[];
 for(const d of dialogs){
  const e=ent.get(String(d.id)); if(!e){console.error('nodialog',d.id);continue;}
  const title=d.title+' '+(d.username||'');
  let score=0,n=0;
  try{ const ms=await withFlood(()=>c.getMessages(e,{limit:30})); n=ms.length;
       score=ms.filter(m=>CRYPTO_RE.test(m.message||'')).length; }catch(err){console.error('ERR',d.id,err.errorMessage||err.message);}
  const ratio=n?score/n:0;
  const kw=CRYPTO_RE.test(title);
  const sel=(kw&&!NEG.test(title))||ratio>=0.15;
  if(sel) out.push({id:d.id,title:d.title,username:d.username,type:d.type,ratio:+ratio.toFixed(2),kw});
  await sleep(700);
 }
 // owner-pinned chats are not crypto-scored; keep them across reselection
 const pinned=JSON.parse(fs.readFileSync('data/chats.json','utf8')).filter(c=>c.pinned&&!out.some(o=>String(o.id)===String(c.id)));
 out.push(...pinned);
 fs.writeFileSync('data/chats.json',JSON.stringify(out,null,1));
 console.log('selected',out.length,'of',dialogs.length);
 await c.disconnect(); process.exit(0);
})().catch(e=>{console.error('FATAL',e.errorMessage||e.message);process.exit(1)});
