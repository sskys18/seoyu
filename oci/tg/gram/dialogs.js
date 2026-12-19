const {makeClient}=require("./common.js");const getClient=async()=>{const c=makeClient();await c.connect();return c};
(async()=>{const c=await getClient();const ds=await c.getDialogs({limit:500});
const out=ds.map(d=>({id:String(d.id),title:d.title,username:d.entity?.username||null,type:d.isChannel?(d.entity?.megagroup?'group':'channel'):d.isGroup?'group':'user'})).filter(x=>x.type!=='user');
require('fs').writeFileSync('../dialogs.json',JSON.stringify(out,null,1));
console.log(out.length,'chats');out.forEach(x=>console.log(x.type,'|',x.title,'|',x.username||''));process.exit(0)})();
