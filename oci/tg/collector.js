const fs=require('fs');
// Collector: getDialogs/getMessages + passive update listening, a getDialogs poll for missed chats. Only write: mark_read requests (07:01 tg-unread summary, owner 2026-11-17).
const {makeClient,utils,sleep,withFlood}=require('./lib');
const {NewMessage}=require('/workspace/tg/gram/node_modules/telegram/events');
const {EditedMessage}=require('/workspace/tg/gram/node_modules/telegram/events/EditedMessage');
const Database=require('/workspace/tg/gram/node_modules/better-sqlite3');
const research=require('/workspace/tg/alert/ledger');
const log=(...a)=>{console.log(new Date().toISOString(),...a); const t=a.join(' ');
 if(/AUTH_KEY_DUPLICATED|AUTH_KEY_UNREGISTERED|SESSION_REVOKED/.test(t)){ try{fs.writeFileSync('/workspace/tg/data/AUTH_FATAL',new Date().toISOString()+' '+t+'\n');}catch{} console.log(new Date().toISOString(),'FATAL AUTH -> exiting, watchdog blocked by data/AUTH_FATAL'); process.exit(2);} };
// single-instance guard: must be launched by watchdog.sh under `flock -n data/collector.lock`
if(process.env.TG_COLLECTOR!=='1'||process.env.TG_COLLECTOR_LOCKED!=='1'){console.error('refusing: start via /workspace/tg/watchdog.sh (flock-held)');process.exit(1);}
{ const ps=require('child_process').execSync("pgrep -f 'node .*(collector|backfill|ingest|probe|dialogs|read_channel|sign_in|send_code|select|core)\\.js' || true").toString().split('\n').filter(x=>x&&+x!==process.pid&&+x!==process.ppid);
  if(ps.length){console.error('refusing: other tg node procs',ps.join(','));process.exit(1);} }
if(require('fs').existsSync('/workspace/tg/data/AUTH_FATAL')){console.error('refusing: data/AUTH_FATAL present');process.exit(1);}
const db=new Database('/workspace/tg/data/tg.db'); db.pragma('journal_mode=WAL'); db.pragma('busy_timeout=5000');
db.exec(`create table if not exists messages(chat_id text,msg_id integer,username text,title text,chat_type text,date integer,edit_date integer,text text,views integer,forwards integer,reactions text,fwd_from text,links text,first_seen integer,updated integer,primary key(chat_id,msg_id));
create index if not exists idx_date on messages(date);`);
try{db.exec('alter table messages add column is_core integer default 0');}catch{}
for(const c of ['sender_id text','reply_to integer','top_id integer','media_type text','grouped_id text']) try{db.exec('alter table messages add column '+c);}catch{}
db.exec(`create table if not exists tg_requests(id integer primary key autoincrement,type text,params text,status text default 'pending',result text,created integer default (strftime('%s','now')),done integer,not_before integer default 0);`);
research.migrate(db);
// Inbox triage (owner 2026-11-20): candidate messages from every chat (not only the tracked crypto chats), each dialog's
// read/draft/reply state and the Company folder, for oci-gajaeway/ops/inbox-triage.py.
db.exec(`create table if not exists tg_incoming(chat_id text,msg_id integer,date integer,mentioned integer,private integer,bot integer,company integer,chat_title text,sender text,sender_id text,text text,reply_to integer,link text,created integer,primary key(chat_id,msg_id));
create table if not exists tg_dialogs(peer text primary key,title text,is_user integer,muted integer,read_in integer,unread integer,draft_date integer,top_id integer,last_out integer,seen_id integer,updated integer);
create table if not exists tg_folders(peer text,folder text,primary key(peer,folder));`);
try{ db.exec('alter table tg_dialogs add column seen_id integer'); }catch{}
const COMPANY_FOLDER='Company';   // the owner's Telegram folder of work chats
const chats=JSON.parse(fs.readFileSync('/workspace/tg/data/chats.json'));
const meta=new Map(chats.filter(c=>String(c.id)!==research.RETIRED_ALERT_CHAT).map(c=>[String(c.id),c]));
if(!meta.has(research.DUKSUA)) throw new Error('link research requires 확산 그룹 in data/chats.json');
let ownerId;
const URL_RE=/https?:\/\/[^\s<>"'）)\]]+|\bt\.me\/[^\s<>"')\]]+/gi;
function linksOf(m){const s=new Set((m.message||'').match(URL_RE)||[]);
 for(const e of m.entities||[]) if(e.url) s.add(e.url); return [...s];}
function fwdOf(m){const f=m.fwdFrom; if(!f) return null;
 let peer=null; try{ if(f.fromId) peer=String(utils.getPeerId(f.fromId)); }catch{}
 return JSON.stringify({peer,name:f.fromName||null,post:f.channelPost||null,date:f.date||null});}
function researchFwd(json){ try{ const f=JSON.parse(json||'null');
 if(f&&f.peer!==null&&f.peer!==undefined&&f.post!==null&&f.post!==undefined) return {peer:f.peer,post:f.post};
 }catch{} return null; }
function reactOf(m){const r=m.reactions&&m.reactions.results; if(!r) return null; const o={};
 for(const x of r){const k=x.reaction.emoticon||('custom:'+(x.reaction.documentId||'?')); o[k]=x.count;} return JSON.stringify(o);}
const up=db.prepare(`insert into messages(chat_id,msg_id,username,title,chat_type,date,edit_date,text,views,forwards,reactions,fwd_from,links,first_seen,updated) values(@chat_id,@msg_id,@username,@title,@chat_type,@date,@edit_date,@text,@views,@forwards,@reactions,@fwd_from,@links,@now,@now)
 on conflict(chat_id,msg_id) do update set edit_date=excluded.edit_date,text=coalesce(excluded.text,text),links=excluded.links,views=coalesce(excluded.views,views),forwards=coalesce(excluded.forwards,forwards),reactions=coalesce(excluded.reactions,reactions),updated=excluded.updated`);
const upx=db.prepare('update messages set sender_id=coalesce(?,sender_id),reply_to=coalesce(?,reply_to),top_id=coalesce(?,top_id),media_type=coalesce(?,media_type),grouped_id=coalesce(?,grouped_id) where chat_id=? and msg_id=?');
const setCore=db.prepare('update messages set is_core=1 where chat_id=? and is_core=0');
function store(cid,m){ if(cid===research.RETIRED_ALERT_CHAT||!m||m.className!=='Message') return; const c=meta.get(cid); const now=Math.floor(Date.now()/1000), fwd_from=fwdOf(m);
 up.run({chat_id:cid,msg_id:m.id,username:c.username||null,title:c.title,chat_type:c.type,date:m.date,edit_date:m.editDate||null,text:m.message||'',views:m.views??null,forwards:m.forwards??null,reactions:reactOf(m),fwd_from,links:JSON.stringify(linksOf(m)),now});
 const reply_to=m.replyTo?m.replyTo.replyToMsgId:null;
 const top_id=m.replyTo?(m.replyTo.replyToTopId||null):null;
 upx.run(m.fromId?String(utils.getPeerId(m.fromId)):null,reply_to,top_id,m.media?m.media.className:null,m.groupedId?String(m.groupedId):null,cid,m.id);
 const sender_id=m.fromId?String(utils.getPeerId(m.fromId)):null;
 const message={chat_id:cid,msg_id:m.id,date:m.date,text:m.message||'',links:linksOf(m),sender_id,grouped_id:m.groupedId?String(m.groupedId):null};
 research.queueOwnerReply(db,{...message,reply_to},ownerId);
 if(reply_to===null||!research.isBotReplyTarget(db,cid,reply_to)) research.queueLinkResearch(db,{...message,reply_to,fwd:researchFwd(fwd_from)},ownerId);
 if(c.is_core) setCore.run(cid); }
const storeMany=db.transaction((cid,ms)=>ms.forEach(m=>store(cid,m)));
let client, ent=new Map(), allEnt=new Map(), company=new Set(db.prepare("select peer from tg_folders where folder=?").all(COMPANY_FOLDER).map(r=>r.peer));
// Inbox triage capture: raw facts only; oci-gajaeway/ops/inbox-triage.py decides lanes. Captured: messages that mention
// or reply to the owner, any message in a DM, and any message in a Company folder chat. seen_id makes capture idempotent
// across the live handler and the poll catch-up below.
const insIncoming=db.prepare(`insert or ignore into tg_incoming(chat_id,msg_id,date,mentioned,private,bot,company,chat_title,sender,sender_id,text,reply_to,link,created) values(@chat_id,@msg_id,@date,@mentioned,@private,@bot,@company,@chat_title,@sender,@sender_id,@text,@reply_to,@link,@now)`);
const setOut=db.prepare(`insert into tg_dialogs(peer,last_out,updated) values(?,?,strftime('%s','now')) on conflict(peer) do update set last_out=max(coalesce(last_out,0),excluded.last_out)`);
const setSeen=db.prepare(`insert into tg_dialogs(peer,seen_id,updated) values(?,?,strftime('%s','now')) on conflict(peer) do update set seen_id=max(coalesce(seen_id,0),excluded.seen_id)`);
const getSeen=db.prepare('select seen_id from tg_dialogs where peer=?');
const upDialog=db.prepare(`insert into tg_dialogs(peer,title,is_user,muted,read_in,unread,draft_date,top_id,last_out,seen_id,updated) values(@peer,@title,@is_user,@muted,@read_in,@unread,@draft_date,@top_id,@last_out,@top_id,@now)
 on conflict(peer) do update set title=excluded.title,is_user=excluded.is_user,muted=excluded.muted,read_in=excluded.read_in,unread=excluded.unread,draft_date=excluded.draft_date,top_id=excluded.top_id,last_out=max(coalesce(last_out,0),coalesce(excluded.last_out,0)),seen_id=coalesce(seen_id,excluded.seen_id),updated=excluded.updated`);
const nameOf=e=>e?(e.title||[e.firstName,e.lastName].filter(Boolean).join(' ')||e.username||''):'';
const linkOf=(cid,id,username)=>username?`https://t.me/${username}/${id}`:(String(cid).startsWith('-100')?`https://t.me/c/${String(cid).slice(4)}/${id}`:null);
async function triage(cid,m){ if(cid===research.RETIRED_ALERT_CHAT||!m||m.className!=='Message') return;
 setSeen.run(cid,m.id);
 if(m.out){ setOut.run(cid,m.date); return; }
 const isPrivate=!!(m.peerId&&m.peerId.className==='PeerUser');
 if(!m.mentioned&&!isPrivate&&!company.has(cid)) return;
 let sender=null, chat=null; try{ sender=await m.getSender(); }catch{} try{ chat=await m.getChat(); }catch{}
 insIncoming.run({chat_id:cid,msg_id:m.id,date:m.date,mentioned:m.mentioned?1:0,private:isPrivate?1:0,bot:sender&&sender.bot?1:0,company:company.has(cid)?1:0,
  chat_title:nameOf(chat)||cid,sender:nameOf(sender),sender_id:m.fromId?String(utils.getPeerId(m.fromId)):null,
  text:m.message||(m.media?'['+m.media.className.replace(/^MessageMedia/,'')+']':''),reply_to:m.replyTo&&m.replyTo.replyToMsgId||null,
  link:linkOf(cid,m.id,chat&&chat.username),now:Math.floor(Date.now()/1000)}); }
// Telegram does not push every update (see POLL_MS); a DM, Company chat, or chat with unread mentions whose top message is
// past seen_id is read here and captured like a live message.
async function triageCatchUp(ds){ let n=0;
 for(const d of ds){ const peer=String(utils.getPeerId(d.entity)); if(peer===research.RETIRED_ALERT_CHAT) continue;
  const top=d.message&&d.message.id, seen=(getSeen.get(peer)||{}).seen_id||0;
  if(!top||top<=seen) continue;
  if(!(d.isUser||company.has(peer)||(d.dialog.unreadMentionsCount||0)>0)){ setSeen.run(peer,top); continue; }
  try{ const ms=await withFlood(()=>client.getMessages(d.entity,{minId:seen,limit:50}),log);
   for(const m of ms.reverse()){ await triage(peer,m); n++; } setSeen.run(peer,top); }
  catch(err){ log('triage catch-up err',peer,err.errorMessage||err.message); }
  await sleep(400); }
 if(n) log('triage caught up',n); }
function recordDialogs(ds){ const now=Math.floor(Date.now()/1000);
 db.transaction(()=>{ for(const d of ds){ const peer=String(utils.getPeerId(d.entity)); if(peer===research.RETIRED_ALERT_CHAT) continue; allEnt.set(peer,d.entity);
  const dr=d.dialog.draft, mu=d.dialog.notifySettings&&d.dialog.notifySettings.muteUntil;
  upDialog.run({peer,title:d.title||'',is_user:d.isUser?1:0,muted:mu&&mu>now?1:0,read_in:d.dialog.readInboxMaxId||0,unread:d.dialog.unreadCount||0,
   draft_date:dr&&dr.className==='DraftMessage'&&dr.message?dr.date:null,top_id:d.message?d.message.id:0,last_out:d.message&&d.message.out?d.message.date:null,now}); } })(); }
async function refreshFolders(){ const r=await withFlood(()=>client.invoke(new Api.messages.GetDialogFilters()),log);
 const f=(r.filters||r||[]).find(x=>x.className==='DialogFilter'&&(typeof x.title==='string'?x.title:(x.title&&x.title.text))===COMPANY_FOLDER);
 if(!f){ log('folder missing',COMPANY_FOLDER); return; }   // a renamed folder keeps the last list rather than emptying lane company
 const peers=new Set(); for(const p of [...(f.pinnedPeers||[]),...(f.includePeers||[])]) try{ peers.add(String(utils.getPeerId(p))); }catch{}
 db.transaction(()=>{ db.prepare('delete from tg_folders where folder=?').run(COMPANY_FOLDER);
  const ins=db.prepare('insert or ignore into tg_folders(peer,folder) values(?,?)'); for(const p of peers) ins.run(p,COMPANY_FOLDER); })();
 company=peers; }

const maxQ=db.prepare('select max(msg_id) m from messages where chat_id=?');
// Store every message of one chat newer than its stored maximum (at most ~1,500; a chat never stored: the last 7 days).
async function catchUp(cid,e){
 const since=Math.floor(Date.now()/1000)-7*86400, last=maxQ.get(cid).m||0; let buf=[], offsetId=0;
 while(buf.length<1500){ const ms=await withFlood(()=>client.getMessages(e,{limit:100,minId:last,offsetId}),log);
  if(!ms.length) break; buf.push(...ms); offsetId=ms[ms.length-1].id;
  if(!last && ms[ms.length-1].date<since) break; if(ms.length<100) break; await sleep(800);}
 if(!last) buf=buf.filter(m=>m.date>=since);
 storeMany(cid,buf); return buf.length;
}
async function backfill(){
 let tot=0;
 for(const [cid] of meta){ const e=ent.get(cid); if(!e) continue;
  try{ tot+=await catchUp(cid,e); }catch(err){log('backfill err',cid,err.errorMessage||err.message);}
  await sleep(600);}
 log('backfill done, stored',tot);
}
// Telegram pushes live updates to this session for only part of the tracked channels (2026-10-20..22: about 100 of 315
// channels). Every POLL_MS one getDialogs call compares each
// tracked chat's top message ID with the stored maximum, and only the chats that are behind are caught up.
const POLL_MS=3*60*1000;
async function poll(){
 const ds=await withFlood(()=>client.getDialogs({limit:2000}),log); let chats=0, n=0;
 recordDialogs(ds);
 try{ await refreshFolders(); }catch(e){ log('folders err',e.errorMessage||e.message); }
 await triageCatchUp(ds);
 for(const d of ds){ const cid=String(utils.getPeerId(d.entity)); if(!meta.has(cid)) continue; ent.set(cid,d.entity);
  const top=d.message&&d.message.id; if(!top||top<=(maxQ.get(cid).m||0)) continue;
  try{ n+=await catchUp(cid,d.entity); chats++; }catch(err){log('poll err',cid,err.errorMessage||err.message);}
  await sleep(600);}
 if(chats) log('poll caught up',chats,'chats',n,'messages');
}
async function refresh(){
 const cut=Math.floor(Date.now()/1000)-48*3600, cut2=Math.floor(Date.now()/1000)-6*3600; let n=0;
 const rows=db.prepare("select chat_id,group_concat(msg_id) ids from messages where date>? and date<? and chat_type='channel' group by chat_id").all(cut,cut2);
 for(const r of rows){ const e=ent.get(r.chat_id); if(!e) continue; const ids=r.ids.split(',').map(Number);
  for(let i=0;i<ids.length;i+=100){ try{ const ms=await withFlood(()=>client.getMessages(e,{ids:ids.slice(i,i+100)}),log);
    storeMany(r.chat_id,ms.filter(Boolean)); n+=ms.length;}catch(err){log('refresh err',r.chat_id,err.errorMessage||err.message);}
   await sleep(1200);} }
 log('refresh done',n);
}
// ---- local request queue (tg_requests) serviced only here ----
const {Api}=require('./lib');
const MEDIA_DIR='/workspace/tg/data/media', MEDIA_MAX=10*1024*1024;
async function serveOne(){
 const now=Math.floor(Date.now()/1000);
 const r=db.prepare("select * from tg_requests where status='pending' and coalesce(not_before,0)<=? order by id limit 1").get(now); if(!r) return false;
 const P=JSON.parse(r.params||'{}'); db.prepare("update tg_requests set status='running' where id=?").run(r.id);
 try{ let res, drop=false;
  if(r.type==='counts'){ // alertd: refresh view/forward counters of messages in currently trending stories
   const cid=String(P.chat); const e=ent.get(cid); if(!e) throw new Error('chat not tracked/entity missing: '+cid);
   const ids=(Array.isArray(P.ids)?P.ids:[]).map(Number).filter(n=>Number.isInteger(n)&&n>0).slice(0,100);
   const ms=ids.length?(await withFlood(()=>client.getMessages(e,{ids}),log)).filter(m=>m&&m.className==='Message'):[];
   storeMany(cid,ms); res={count:ms.length}; drop=true;
  } else if(r.type==='history'){ const cid=String(P.chat); const e=ent.get(cid); if(!e) throw new Error('chat not tracked/entity missing: '+cid);
   const lim=Math.min(+P.limit||100,100); const ms=(await withFlood(()=>client.getMessages(e,{offsetId:+P.offset_id||0,limit:lim}),log)).filter(m=>m&&m.className==='Message');
   storeMany(cid,ms); const ids=ms.map(m=>m.id); res={count:ms.length,min_id:ids.length?Math.min(...ids):null,max_id:ids.length?Math.max(...ids):null};
   if(P.chain&&ms.length>0&&res.min_id>1) db.prepare("insert into tg_requests(type,params,not_before) values('history',?,?)").run(JSON.stringify({...P,offset_id:res.min_id}),now+(+P.gap_s||20));
   if(P.chain&&ms.length===0) res.chain_done=true;
  } else if(r.type==='media'){ // alertd: download 확산 그룹 photos so the capture agent can read them (owner 2026-11-14)
   const cid=String(P.chat); const e=ent.get(cid); if(!e) throw new Error('chat not tracked/entity missing: '+cid);
   const ids=(Array.isArray(P.ids)?P.ids:[]).map(Number).filter(n=>Number.isInteger(n)&&n>0).slice(0,20);
   const dir=MEDIA_DIR+'/'+cid; fs.mkdirSync(dir,{recursive:true}); let saved=0;
   for(const m of ids.length?(await withFlood(()=>client.getMessages(e,{ids}),log)):[]){
    if(!m||!m.media||m.media.className!=='MessageMediaPhoto') continue;
    const buf=await withFlood(()=>client.downloadMedia(m,{}),log);
    if(!buf||!buf.length||buf.length>MEDIA_MAX) continue;
    fs.writeFileSync(dir+'/.'+m.id+'.jpg',buf); fs.renameSync(dir+'/.'+m.id+'.jpg',dir+'/'+m.id+'.jpg'); saved++; await sleep(800);}
   res={saved}; drop=true;
  } else if(r.type==='around'){ // inbox-triage: up to `before` messages up to and including `id`, and `after` newer ones, in any dialog
   const cid=String(P.chat); const e=ent.get(cid)||allEnt.get(cid); if(!e) throw new Error('dialog not loaded: '+cid);
   const id=+P.id; if(!Number.isInteger(id)||id<=0) throw new Error('around: id required');
   const older=await withFlood(()=>client.getMessages(e,{offsetId:id+1,limit:Math.min(+P.before||15,30)}),log);
   const newer=await withFlood(()=>client.getMessages(e,{minId:id,limit:Math.min(+P.after||5,10)}),log);
   const seen=new Set(), rows=[];
   for(const x of [...older,...newer]){ if(!x||x.className!=='Message'||seen.has(x.id)) continue; seen.add(x.id); let s=null; try{ s=await x.getSender(); }catch{}
    rows.push({id:x.id,date:x.date,from:x.out?'owner':nameOf(s),out:!!x.out,text:x.message||(x.media?'['+x.media.className.replace(/^MessageMedia/,'')+']':''),reply_to:x.replyTo&&x.replyTo.replyToMsgId||null,reactions:reactOf(x),mine:((x.reactions&&x.reactions.results)||[]).filter(y=>y.chosenOrder!=null).map(y=>y.reaction.emoticon||'custom')}); }
   res={messages:rows.sort((a,b)=>a.id-b.id)};
  } else if(r.type==='dialog_filters'){ res=await withFlood(()=>client.invoke(new Api.messages.GetDialogFilters()),log); res=JSON.parse(JSON.stringify(res,(k,v)=>typeof v==='bigint'?String(v):v));
  } else if(r.type==='unread'){ // owner 2026-11-17: unmuted dialogs with unread messages, and those messages (marks nothing read)
   const g={}; for(const [k,p] of [['user',new Api.InputNotifyUsers()],['group',new Api.InputNotifyChats()],['channel',new Api.InputNotifyBroadcasts()]])
    g[k]=((await withFlood(()=>client.invoke(new Api.account.GetNotifySettings({peer:p})),log)).muteUntil||0)>now;
   const rows=[]; for(const d of await withFlood(()=>client.getDialogs({limit:2000}),log)){
    if(String(utils.getPeerId(d.entity))===research.RETIRED_ALERT_CHAT) continue;
    const n=d.dialog.unreadCount||0, m=d.dialog.unreadMentionsCount||0; if(!n&&!m) continue;
    const t=d.isUser?'user':(d.isChannel&&!d.entity.megagroup)?'channel':'group'; const mu=d.dialog.notifySettings&&d.dialog.notifySettings.muteUntil;
    if(mu==null?g[t]:mu>now) continue;
    const row={peer:String(utils.getPeerId(d.entity)),title:d.title||'',type:t,unread:n,mentions:m,max_id:d.message?d.message.id:0,messages:[]};
    if(P.messages){ const ms=(await withFlood(()=>client.getMessages(d.entity,{minId:d.dialog.readInboxMaxId||0,limit:Math.min(Math.max(n,1),500)}),log)).filter(x=>x&&x.className==='Message').reverse();
     for(const x of ms){ const s=x.sender; row.messages.push({id:x.id,date:x.date,from:s?([s.firstName,s.lastName].filter(Boolean).join(' ')||s.title||s.username||''):'',out:!!x.out,mentioned:!!x.mentioned,
      text:x.message||'',media:x.media?x.media.className.replace(/^MessageMedia/,''):null,reply_to:x.replyTo&&x.replyTo.replyToMsgId||null}); } await sleep(500); }
    rows.push(row); }
   rows.sort((a,b)=>b.unread-a.unread); res={global_muted:g,chats:rows.length,unread:rows.reduce((s,r)=>s+r.unread,0),rows};
  } else if(r.type==='mark_read'){ // owner 2026-11-17: after the 07:01 unread summary, mark each summarized chat read up to the summarized message
   const want=new Map((Array.isArray(P.chats)?P.chats:[]).map(c=>[String(c.peer),+c.max_id]).filter(([p,m])=>p!==research.RETIRED_ALERT_CHAT&&/^-?\d+$/.test(p)&&Number.isInteger(m)&&m>0));
   const done=[]; for(const d of await withFlood(()=>client.getDialogs({limit:2000}),log)){ const p=String(utils.getPeerId(d.entity)); if(!want.has(p)) continue;
    // GramJS markAsRead clears mentions only when clearMentions is false, so ReadMentions is called directly
    await withFlood(()=>client.markAsRead(d.entity,want.get(p)),log);
    await withFlood(()=>client.invoke(new Api.messages.ReadMentions({peer:d.entity})),log); done.push(p); await sleep(500); }
   res={marked:done.length,requested:want.size,missing:[...want.keys()].filter(p=>!done.includes(p))};
  } else throw new Error('unknown type '+r.type);
  if(drop) db.prepare('delete from tg_requests where id=?').run(r.id);
  else db.prepare("update tg_requests set status='done',result=?,done=? where id=?").run(JSON.stringify(res),Math.floor(Date.now()/1000),r.id);
  log('req done',r.id,r.type,JSON.stringify(res).slice(0,120));
 }catch(err){ const m=err.errorMessage||err.message||''; const s=err.seconds||(/FLOOD_WAIT_(\d+)/.exec(m)||[])[1];
  if(s){ db.prepare("update tg_requests set status='pending',not_before=? where id=?").run(now+ +s+5,r.id); log('req flood defer',r.id,s); }
  else { db.prepare("update tg_requests set status='error',result=?,done=? where id=?").run(m,Math.floor(Date.now()/1000),r.id); log('req err',r.id,m); } }
 return true; }
async function reqLoop(){ db.prepare("update tg_requests set status='pending' where status='running'").run();
 for(;;){ let did=false; try{did=await serveOne();}catch(e){log('req fatal',e.message);} await sleep(did?3000:15000);} }
(async()=>{
 log('start pid',process.pid,'chats',meta.size);
 client=makeClient(); await client.connect();
 const self=await withFlood(()=>client.getMe(),log);
 ownerId=String(self.id);
 if(self.bot||!self.self||!/^\d+$/.test(ownerId)||BigInt(ownerId)<=0n) throw new Error('link research owner must be the authenticated personal Telegram account');
 const ds=await withFlood(()=>client.getDialogs({limit:2000}),log);
 for(const d of ds){const id=String(utils.getPeerId(d.entity)); if(meta.has(id)) ent.set(id,d.entity);}
 recordDialogs(ds);
 try{ await refreshFolders(); }catch(e){ log('folders err',e.errorMessage||e.message); }
 log('entities',ent.size,'company',company.size);
 const h=async ev=>{ try{ const m=ev.message; const cid=String(utils.getPeerId(m.peerId)); if(meta.has(cid)) store(cid,m);}catch(e){log('handler err',e.message);} };
 client.addEventHandler(h,new NewMessage({}));
 client.addEventHandler(h,new EditedMessage({}));
 client.addEventHandler(async ev=>{ try{ const m=ev.message; await triage(String(utils.getPeerId(m.peerId)),m); }catch(e){ log('triage err',e.message); } },new NewMessage({}));
 reqLoop();
 await backfill();
 let polling=false;
 setInterval(async()=>{ if(polling) return; polling=true;
  try{ await poll(); }catch(e){ log('poll fatal',e.errorMessage||e.message); } finally{ polling=false; } },POLL_MS);
 setInterval(()=>refresh().catch(e=>log('refresh fatal',e.message)),60*60*1000);
 setInterval(()=>log('heartbeat rows',db.prepare('select count(*) n from messages').get().n),10*60*1000);
 refresh().catch(e=>log('refresh fatal',e.message));
})().catch(e=>{log('FATAL',e.errorMessage||e.message);process.exit(1)});
process.on('unhandledRejection',e=>log('unhandled',e&&(e.errorMessage||e.message)));
