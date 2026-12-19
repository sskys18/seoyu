const Database=require('/workspace/tg/gram/node_modules/better-sqlite3');
const {link}=require('./lib');
const db=new Database('/workspace/tg/data/tg.db'); db.pragma('busy_timeout=5000');
const SPAM_RE=/(ref=|referral|레퍼럴|추천인|초대코드|invite code|가입\s*코드|register\?|\/register|\/join\/|sign ?up bonus|가입\s*보너스|에어드[랍롭]\s*(받|참여|신청)|claim (your|now|free)|free airdrop|무료\s*(지급|에어드)|pump (signal|call|group)|펌핑\s*(방|신호|예정)|\b\d{2,4}x (gem|potential)|100배|1000배|vip\s*(방|signal|채널)|리딩방|선착순|giveaway|이벤트\s*참여|launchpad.*(지금|now)|t\.me\/\+)/i;
const REF_URL=/([?&](ref|r|invite|code|referral|aff|inviteCode|ref_code)=|\/(ref|invite|referral|join)\/|t\.me\/\+|t\.me\/joinchat)/i;
const MAJORS=new Set(['BTC','ETH','USDT','USDC','SOL','XRP','BNB','USD','KRW','THE','AND','CEO','ETF','AI','API','NFT','DEFI','TVL','ATH','KST','UTC','FOMC','CPI','SEC','US','OK']);
const TICKERS=new Set('BTC ETH SOL XRP BNB DOGE ADA TRX AVAX LINK DOT TON SUI APT ARB OP NEAR ATOM SEI TIA INJ PEPE WIF BONK SHIB HYPE ENA ONDO JUP PYTH WLD TAO FET RNDR RENDER STX ORDI MOVE BERA IP VIRTUAL AI16Z TRUMP PENGU KAITO LTC BCH ETC XLM HBAR FIL ICP AAVE UNI MKR CRV LDO PENDLE EIGEN ETHFI ZRO STRK ZK BLAST MNT POL MATIC IMX SAND MANA AXS GALA APE BLUR JTO W DYM ALT XAI MEME PUMP LINEA PLUME SOPH WLFI ASTER XPL LIT ZORA BIO S USDE SUSDE OM KAIA'.split(' '));
function normUrl(u){ try{ if(!/^https?:/i.test(u)) u='https://'+u; const x=new URL(u); x.hash='';
  for(const k of [...x.searchParams.keys()]) if(/^(utm_|ref|s$|t$|si$|fbclid|igshid)/i.test(k)) x.searchParams.delete(k);
  let h=x.hostname.replace(/^(www|m|mobile)\./,''); if(h==='twitter.com') h='x.com';
  let p=x.pathname.replace(/\/+$/,''); if(h==='x.com') p=p.replace(/^\/[^/]+\/status\//,'/i/status/');
  return (h+p+(x.search||'')).toLowerCase(); }catch{return null;} }
function tickersOf(t){ const s=new Set(); for(const m of t.matchAll(/[$#]([A-Za-z][A-Za-z0-9]{1,9})\b/g)) s.add(m[1].toUpperCase());
  for(const m of t.matchAll(/\b([A-Z][A-Z0-9]{1,6})\b/g)) if(TICKERS.has(m[1])) s.add(m[1]);
  return [...s].filter(x=>!/^\d/.test(x)&&!['USD','KRW','KST','UTC','CEO','AND','THE'].includes(x)); }
// Listing-feed forwards and our own bot posts do not count as stories spreading across chats.
// Dated daily roundups are schedules, not stories spreading; they are matched on the first line.
const PROFILE=JSON.parse(require('fs').readFileSync(process.env.SEOYU_PROFILE,'utf8'));
const setting=key=>{if(!Object.prototype.hasOwnProperty.call(PROFILE,key))throw new Error(`SEOYU_PROFILE missing key: ${key}`);return PROFILE[key];};
const OWN_BOTS=new Set(setting('own_bot_ids').map(String)), MUTED_FWD=new Set([...setting('muted_forward_chat_ids').map(String),...OWN_BOTS,String(setting('listing_chat_id'))]);
const BULLETIN_RE=/(데일리|\bdaily\b(?![\/.])|브리핑|\bbriefing\b|모닝|\bmorning\b|뉴스\s*요약|news\s*(recap|roundup)|시황)[^\n]{0,25}\d{4}\s*[.\-\/년]\s*\d{1,2}\s*[.\-\/월]\s*\d{1,2}/i;
function isBulletin(r){ return BULLETIN_RE.test(((r.text||'').trim().split('\n')[0]||'').replace(/\S*[\/:]\S*/g,' ').slice(0,80)); }
function isMuted(r){ if(OWN_BOTS.has(String(r.sender_id))||isBulletin(r)) return true; if(!r.fwd_from) return false; try{ return MUTED_FWD.has(String(JSON.parse(r.fwd_from).peer)); }catch{ return false; } }
function isSpam(r){ if(SPAM_RE.test(r.text||'')) return true; const L=JSON.parse(r.links||'[]'); return L.some(u=>REF_URL.test(u)); }
function shingles(t){ t=(t||'').toLowerCase().replace(/https?:\/\/\S+/g,'').replace(/[^\p{L}\p{N}]+/gu,''); const s=new Set(); for(let i=0;i+5<=t.length;i++) s.add(t.slice(i,i+5)); return s; }
function load(from,to){ return db.prepare('select * from messages where date>=? and date<? ').all(from,to).filter(r=>!isSpam(r)&&!isMuted(r)); }
// cluster messages by link / fwd source / text similarity (union-find)
function cluster(rows){
 const P=rows.map((_,i)=>i), f=i=>P[i]===i?i:(P[i]=f(P[i])), U=(a,b)=>{a=f(a);b=f(b);if(a!==b)P[b]=a;};
 const byKey=new Map(), add=(k,i)=>{if(!byKey.has(k))byKey.set(k,[]);byKey.get(k).push(i);};
 const sh=[]; rows.forEach((r,i)=>{ r._sel=f;
  for(const u of JSON.parse(r.links||'[]')){const n=normUrl(u); if(!n) continue; if(/^t\.me\//.test(n)&&n.split('/').length<3) continue; add('L:'+n,i);}
  if(r.fwd_from){const fw=JSON.parse(r.fwd_from); if(fw.peer&&fw.post) add('F:'+fw.peer+'/'+fw.post,i);}
  sh[i]=(r.text||'').length>=60?shingles(r.text):new Set(); });
 for(const [k,ix] of byKey) if(ix.length<200) for(let j=1;j<ix.length;j++) U(ix[0],ix[j]);
 const inv=new Map(); sh.forEach((s,i)=>{for(const g of s){if(!inv.has(g))inv.set(g,[]);inv.get(g).push(i);}});
 const cand=new Map(); for(const [,ix] of inv){ if(ix.length>40) continue; for(let a=0;a<ix.length;a++)for(let b=a+1;b<ix.length;b++){const k=ix[a]*1e6+ix[b];cand.set(k,(cand.get(k)||0)+1);} }
 for(const [k,c] of cand){ if(c<8) continue; const a=Math.floor(k/1e6),b=k%1e6; let inter=0; for(const g of sh[a]) if(sh[b].has(g)) inter++;
  if(inter/(sh[a].size+sh[b].size-inter)>=0.45) U(a,b); }
 const G=new Map(); rows.forEach((r,i)=>{const g=f(i); if(!G.has(g))G.set(g,[]); G.get(g).push(r);});
 return [...G.values()];
}
function describe(ms){
 ms.sort((a,b)=>a.date-b.date); const chats=new Map(); for(const m of ms) if(!chats.has(m.chat_id)) chats.set(m.chat_id,m);
 // Headline: the most descriptive text in the cluster (a bare score like "7.2/10" or a lone link says nothing),
 // else name the media post by its forward origin or first chat title; raw peer ids are never shown.
 const clean=t=>(t||'').replace(/https?:\/\/\S+/g,' ').replace(/\s+/g,' ').trim();
 const words=t=>(clean(t).match(/[\p{L}]{2,}/gu)||[]).length;
 const lead=[...ms].sort((a,b)=>Math.min(words(b.text),12)-Math.min(words(a.text),12)||clean(b.text).length-clean(a.text).length)[0];
 const fwdName=(()=>{ for(const m of ms){ try{ const f=JSON.parse(m.fwd_from||'null'); if(f&&f.name) return f.name; }catch{} } return null; })();
 const snippet=words(lead.text)>=3?clean(lead.text):(ms.some(m=>m.media_type)?'(미디어) ':'')+(fwdName||ms[0].title)+' 게시물'+(clean(lead.text)?': '+clean(lead.text):'');
 const links=[...chats.values()].sort((a,b)=>(b.views||0)-(a.views||0)).slice(0,3).map(m=>link({id:m.chat_id,username:m.username},m.msg_id));
 const kst=d=>new Date((d+9*3600)*1000).toISOString().slice(11,16)+' KST';
 // contentless: no caption or text says what the story is (owner 2026-12-03: such alerts are held, not sent)
 return {snippet, contentless:words(lead.text)<3, chats:[...chats.values()].map(m=>({id:m.chat_id,title:m.title,username:m.username})), n_chats:chats.size, n_msgs:ms.length,
  first:kst(ms[0].date), last:kst(ms[ms.length-1].date), first_chat:ms[0].title, links, tickers:[...new Set(ms.flatMap(m=>tickersOf(m.text||'')))].slice(0,6),
  total_views:ms.reduce((s,m)=>s+(m.views||0),0), msg_keys:ms.map(m=>m.chat_id+':'+m.msg_id)};
}
module.exports={db,load,cluster,describe,tickersOf,isSpam,isMuted,isBulletin,MAJORS,link,normUrl};
const coreIds=()=>new Set(JSON.parse(require('fs').readFileSync('/workspace/tg/data/chats.json')).filter(c=>c.is_core).map(c=>String(c.id)));
// notable core-chat posts with context
function corePosts(from,to,{limit=8,skip=()=>false}={}){
 const core=coreIds(); const rows=load(from,to).filter(r=>core.has(r.chat_id)&&(r.text||'').length>=30&&!skip(r));
 const other=load(to-24*3600,to).filter(r=>!core.has(r.chat_id));
 return rows.map(r=>{const tk=tickersOf(r.text).filter(t=>!MAJORS.has(t));
  const dom=(JSON.parse(r.links||'[]').map(u=>{try{return new URL(/^http/.test(u)?u:'https://'+u).hostname.replace(/^www\./,'')}catch{return null}}).filter(d=>d&&!/t\.me|x\.com|twitter/.test(d))[0])||null;
  const rel=tk.length?other.filter(o=>tickersOf(o.text||'').some(t=>tk.includes(t))):[];
  const relChats=new Map(rel.map(o=>[o.chat_id,o]));
  const why=[relChats.size?`다른 ${relChats.size}개 채팅방에서도 ${tk.slice(0,3).map(t=>'$'+t).join(',')} 언급(24h)`:null, r.forwards>=10?`전달 ${r.forwards}회`:null].filter(Boolean);
  return {tag:'⭐코어',chat:r.title,link:link({id:r.chat_id,username:r.username},r.msg_id),time_kst:new Date((r.date+9*3600)*1000).toISOString().slice(11,16),views:r.views,forwards:r.forwards,
   project_or_ticker:tk.slice(0,3).map(t=>'$'+t).join(', ')||dom, why_it_matters:why.join('; ')||'코어 채널 주요 게시물',
   snippet:(r.text||'').replace(/\s+/g,' ').slice(0,220), related:[...relChats.values()].slice(0,3).map(o=>({chat:o.title,link:link({id:o.chat_id,username:o.username},o.msg_id)})),
   _score:Math.log10(1+(r.views||0))+relChats.size*0.7, _key:r.chat_id+':'+r.msg_id};
 }).sort((a,b)=>b._score-a._score).slice(0,limit);
}
module.exports.corePosts=corePosts; module.exports.coreIds=coreIds;
