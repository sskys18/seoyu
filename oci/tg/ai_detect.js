// node detect.js --topic ai [--hours N]: AI stories and notable AI posts across all Telegram chats, for the AI digest.
// Read-only (writes no alert state). AI talk is spread thinner than crypto news, so a cluster in 2+ chats is a story and
// substantive single posts count too; the spread group's AI posts are always listed.
const {load,cluster,describe,link,coreIds}=require('./story');
const AI=/\b(AI|AGI|LLMs?|GPT[\w.-]*|ChatGPT|OpenAI|Anthropic|Claude|Opus|Sonnet|Gemini|DeepMind|Codex|Cursor|Copilot|DeepSeek|Qwen|Llama|Grok|xAI|Nvidia|MCP|agentic|vibe ?coding)\b|인공지능|클로드|코덱스|챗\s?GPT|챗지피티|제미나이|딥시크|에이전트|바이브\s?코딩|프롬프트|오픈AI|앤트로픽|엔비디아/i;
const PROFILE=JSON.parse(require('fs').readFileSync(process.env.SEOYU_PROFILE,'utf8'));
if(!Object.prototype.hasOwnProperty.call(PROFILE,'spread_chat_id')) throw new Error('SEOYU_PROFILE missing key: spread_chat_id');
const DUKSUA=String(PROFILE.spread_chat_id);
const clip=(s,n)=>s.length>n?s.slice(0,n)+'…':s, flat=t=>(t||'').replace(/\s+/g,' ').trim();
function main(){
 const H=+(process.argv[process.argv.indexOf('--hours')+1])||12;
 const now=Math.floor(Date.now()/1000), from=now-H*3600, core=coreIds();
 const rows=load(from,now+60).filter(r=>(r.text||'').length>=40&&AI.test(r.text));
 const inStory=new Set(), stories=[];
 for(const g of cluster(rows)){ const d=describe(g); if(d.n_chats<2) continue;
  d.msg_keys.forEach(k=>inStory.add(k));
  stories.push({title_ko:`[AI 확산] ${d.n_chats}개 채널: ${clip(d.snippet,50)}`,
   summary_ko:`${d.first}~${d.last} ${d.n_chats}개 채팅방 ${d.n_msgs}건. 최초: ${d.first_chat}. ${clip(d.snippet,220)}`,
   channels:d.chats.map(c=>(String(c.id)===DUKSUA?'⭐내 그룹 ':core.has(c.id)?'⭐':'')+c.title),links:d.links,
   _score:d.n_chats*3+Math.log10(1+d.total_views)}); }
 stories.sort((a,b)=>b._score-a._score);
 const perChat=new Map(), posts=[];
 const cand=rows.filter(r=>!inStory.has(r.chat_id+':'+r.msg_id)&&(String(r.chat_id)===DUKSUA||r.text.length>=80))
  .map(r=>({r,s:Math.log10(1+(r.views||0))+0.05*(r.forwards||0)+(core.has(r.chat_id)?1:0)+(String(r.chat_id)===DUKSUA?100:0)}))
  .sort((a,b)=>b.s-a.s);
 for(const {r} of cand){ const mine=String(r.chat_id)===DUKSUA, n=perChat.get(r.chat_id)||0;
  if(!mine&&(n>=2||posts.length>=12)) continue; perChat.set(r.chat_id,n+1);
  posts.push({chat:(mine?'⭐내 그룹 ':core.has(r.chat_id)?'⭐':'')+r.title,link:link({id:r.chat_id,username:r.username},r.msg_id),
   time_kst:new Date((r.date+9*3600)*1000).toISOString().slice(11,16),views:r.views,forwards:r.forwards,text:clip(flat(r.text),400)}); }
 console.log(JSON.stringify({window_kst:`${new Date((from+9*3600)*1000).toISOString().slice(0,16)} ~ ${new Date((now+9*3600)*1000).toISOString().slice(11,16)} KST`,
  ai_stories:stories.slice(0,8).map(({_score,...x})=>x),ai_posts:posts},null,1));
}
module.exports={main};
