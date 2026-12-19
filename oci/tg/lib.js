const path='/workspace/tg/gram/';
const {makeClient, Api}=require(path+'common');
const {utils}=require(path+'node_modules/telegram');
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const CRYPTO_RE=/(bitcoin|btc|ethereum|\beth\b|solana|\bsol\b|crypto|크립토|코인|비트|이더|알트|솔라나|airdrop|에어드[랍롭]|업비트|upbit|빗썸|bithumb|바이낸스|binance|bybit|okx|defi|디파이|\bnft\b|토큰|token|김프|메인넷|mainnet|\btge\b|listing|상장|stablecoin|스테이블|usdt|usdc|onchain|온체인|perp|선물|롱|숏|레버리지|\$[A-Z][A-Z0-9]{1,9}\b|web3|dex|cex|whale|고래|청산|liquidat|degen|디젠|밈코|memecoin|pump|트레이딩|trading)/i;
async function withFlood(fn,log=console.error){
  for(let i=0;i<5;i++){ try{return await fn();}catch(e){
    const s=e.seconds||(/FLOOD_WAIT_(\d+)/.exec(e.errorMessage||e.message||'')||[])[1];
    if(s){log(`FLOOD_WAIT ${s}s`); await sleep((+s+1)*1000); continue;} throw e; } }
}
function link(c,id){ return c.username?`https://t.me/${c.username}/${id}`:`https://t.me/c/${String(c.id).replace(/^-100/,'')}/${id}`; }
module.exports={makeClient,Api,utils,sleep,CRYPTO_RE,withFlood,link};
