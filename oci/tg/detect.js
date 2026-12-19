// node detect.js [--dry] [--hours N]  -> 3h roundup JSON of NEW items; records them in state tables
// node detect.js --topic ai [--hours N] -> AI stories/posts for the AI digest (ai_detect.js, read-only)
if(process.argv[process.argv.indexOf('--topic')+1]==='ai'){ require('./ai_detect').main(); process.exit(0); }
const {db,load,cluster,describe,tickersOf,MAJORS,link,corePosts,coreIds}=require('./story');
const dry=process.argv.includes('--dry'); const H=+(process.argv[process.argv.indexOf('--hours')+1])||3;
db.exec(`create table if not exists alerts(key text primary key,type text,created integer,payload text);
create table if not exists alert_msgs(msg_key text primary key,alert_key text);`);
const now=Math.floor(Date.now()/1000), from=now-H*3600, core=coreIds();
const seenMsg=db.prepare('select 1 from alert_msgs where msg_key=?'), seenKey=db.prepare('select 1 from alerts where key=?');
const clip=(s,n)=>s.length>n?s.slice(0,n)+'…':s, rec=[];
const rows=load(from,now+60);
// 1) cross-chat stories
const stories=[];
for(const g of cluster(rows)){ const d=describe(g); const nc=d.chats.filter(c=>core.has(c.id)).length;
 if(d.n_chats<3&&!(d.n_chats>=2&&nc)) continue;
 if(d.msg_keys.filter(k=>seenMsg.get(k)).length/d.msg_keys.length>=0.5) continue;
 const tag=nc?'⭐코어 ':''; stories.push({key:'story:'+d.msg_keys[0],score:d.n_chats*3+nc*3+Math.log10(1+d.total_views),
  title_ko:`${tag}[확산] ${d.n_chats}개 채널: ${clip(d.snippet,50)}`,
  summary_ko:`${d.first}~${d.last} ${d.n_chats}개 채팅방(코어 ${nc}) ${d.n_msgs}건. 최초: ${d.first_chat}.${d.tickers.length?' 티커: '+d.tickers.join(', ')+'.':''} ${clip(d.snippet,200)}`,
  channels:d.chats.map(c=>(core.has(c.id)?'⭐':'')+c.title),links:d.links,msg_keys:d.msg_keys}); }
stories.sort((a,b)=>b.score-a.score); const top=stories.slice(0,10);
// 2) ticker spikes vs 7d baseline
const wk=load(now-7*86400,from).filter(r=>!/liquidation|whale.?alert|listings?feed/i.test((r.title||'')+(r.username||''))); const base=new Map(); for(const r of wk) for(const t of tickersOf(r.text||'')) base.set(t,(base.get(t)||0)+1);
const BOT=/liquidation|whale.?alert|listings?feed/i; const cap=new Map(); const cur=new Map(); for(const r of rows){ if(BOT.test((r.title||'')+(r.username||''))) continue; for(const t of tickersOf(r.text||'')){const k=t+'|'+r.chat_id; if((cap.get(k)||0)>=2) continue; cap.set(k,(cap.get(k)||0)+1); if(!cur.has(t))cur.set(t,[]);cur.get(t).push(r);}}
const win=(7*86400-H*3600)/(H*3600); const ticks=[];
for(const [t,ms] of cur){ const ch=new Set(ms.map(m=>m.chat_id)); const b=(base.get(t)||0)/win, isNew=!base.get(t);
 if(ch.size<3||ms.length<5||ms.length<4*(b+0.5)) continue; const key=`tick:${t}:${Math.floor(now/(H*3600))}`; if(seenKey.get(key)) continue;
 const tp=[...new Map(ms.map(m=>[m.chat_id,m])).values()].sort((a,c)=>(core.has(c.chat_id)-core.has(a.chat_id))||(c.views||0)-(a.views||0));
 ticks.push({key,ticker:t,is_new:isNew,title_ko:`${isNew?'🆕 ':''}[티커 급증] $${t} ${H}시간 ${ms.length}회 (평소 ${b.toFixed(1)}회)`,
  summary_ko:`${ch.size}개 채팅방에서 $${t} ${ms.length}회 언급, 7일 평균 대비 ${(ms.length/Math.max(b,0.5)).toFixed(1)}배.${isNew?' 지난 7일 언급 없던 신규 티커.':''} 예: ${clip((tp[0].text||'').replace(/\s+/g,' '),150)}`,
  channels:tp.map(m=>(core.has(m.chat_id)?'⭐':'')+m.title).slice(0,10),links:tp.slice(0,3).map(m=>link({id:m.chat_id,username:m.username},m.msg_id)),msg_keys:[]}); }
// 3) notable core posts
const cp=corePosts(from,now+60,{limit:8,skip:r=>!!seenMsg.get(r.chat_id+':'+r.msg_id)}).map(p=>({...p,key:'core:'+p._key,msg_keys:[p._key]}));
const all=[...top.map(x=>({...x,type:'story'})),...ticks.map(x=>({...x,type:'ticker'})),...cp.map(x=>({...x,type:'core'}))];
if(!dry){const ia=db.prepare('insert or ignore into alerts values(?,?,?,?)'),im=db.prepare('insert or ignore into alert_msgs values(?,?)');
 db.transaction(()=>{for(const a of all){ia.run(a.key,a.type,now,JSON.stringify(a));for(const k of a.msg_keys)im.run(k,a.key);}})();}
const strip=a=>a.map(({msg_keys,score,_score,_key,...x})=>x);
console.log(JSON.stringify({window_kst:`${new Date((from+9*3600)*1000).toISOString().slice(0,16)} ~ ${new Date((now+9*3600)*1000).toISOString().slice(11,16)} KST`,
 top_stories:strip(top),ticker_spikes:strip(ticks),core_posts:strip(cp)},null,1));
