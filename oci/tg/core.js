// READ-ONLY: messages.GetDialogFilters + getDialogs
const {makeClient,Api,utils,withFlood}=require('./lib');const fs=require('fs');
(async()=>{const c=makeClient();await c.connect();
 const r=await withFlood(()=>c.invoke(new Api.messages.GetDialogFilters()));
 const fl=(r.filters||r).filter(f=>f.title);
 const tt=f=>typeof f.title==='string'?f.title:(f.title.text||'');
 console.error('folders:',fl.map(tt).join(' | '));
 const ds=await withFlood(()=>c.getDialogs({limit:1000}));const ent=new Map(ds.map(d=>[String(utils.getPeerId(d.entity)),d]));
 const out=[];
 for(const f of fl.filter(f=>/코어|core/i.test(tt(f)))){
  const ids=[...(f.pinnedPeers||[]),...(f.includePeers||[])].map(p=>{try{return String(utils.getPeerId(p))}catch{return null}}).filter(Boolean);
  const flags={contacts:!!f.contacts,nonContacts:!!f.nonContacts,groups:!!f.groups,broadcasts:!!f.broadcasts,bots:!!f.bots};
  out.push({folder:tt(f),flags,exclude:(f.excludePeers||[]).length,chats:ids.map(id=>{const d=ent.get(id);return {id,title:d?.title||null,username:d?.entity?.username||null,type:d?(d.isChannel&&!d.isGroup?'channel':'group'):null}})});
 }
 fs.writeFileSync('data/core.json',JSON.stringify(out,null,1));
 console.log(JSON.stringify(out.map(o=>({folder:o.folder,flags:o.flags,n:o.chats.length}))));
 await c.disconnect();process.exit(0);})().catch(e=>{console.error('FATAL',e.errorMessage||e.message);process.exit(1)});
