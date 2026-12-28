/* Isolated wearable overlay test; real Meta keyboard still needs on-device test. */
const fs=require("fs"),path=require("path"),vm=require("vm"),assert=require("assert/strict");
const html=fs.readFileSync(path.join(__dirname,"../custom_components/smart_glasses/frontend/glasses.html"),"utf8");
const code=html.split("// ----- Foreground music catalog")[1].split("// ----- VECTOR:")[0].split("\n").slice(1).join("\n");
const els=new Map(),requests=[];
const doc={activeElement:null,getElementById(id){if(!els.has(id))els.set(id,new El(id));return els.get(id)},createElement(tag){return new El(tag)},addEventListener(){}};
class El{
 constructor(id){this.id=id;this.hidden=id==="music-catalog-panel";this.dataset={};this.children=[];this.callbacks={};this.value="";this.disabled=false;this.textContent="";}
 addEventListener(k,f){this.callbacks[k]=f} click(){return this.callbacks.click?.()}
 focus(){doc.activeElement=this} blur(){} replaceChildren(){this.children=[]} append(...items){this.children.push(...items)} querySelector(){return this.children[0]||null} querySelectorAll(){return []}
}
let current={key:"kitchen",name:"Kitchen",id:"ma-kitchen"};
const ctx=vm.createContext({document:doc,window:{addEventListener(){}},token:"paired",musicCurrent:()=>current,musicRoom:key=>({key,name:key,id:key}),musicLeader:r=>r,musicState:()=>({state:"playing"}),renderGrid(){},tokenInvalid(){},fetchStates:async()=>new Map(),states:new Map(),AbortController,setTimeout,clearTimeout,fetch:async(url,opts)=>{
 assert.equal(url,"/api/smart_glasses/glance/music_catalog");
 const b=JSON.parse(opts.body);requests.push(b);
 return {ok:true,json:async()=>b.op==="select"?{ok:true}:{items:[{ticket:"ticket-1",kind:b.kind,name:"Synthetic result",artist:"Synthetic artist"}],playable:true,more:false}};
}});
vm.runInContext(code,ctx);const run=x=>vm.runInContext(x,ctx);const el=id=>doc.getElementById("catalog-"+id);
(async()=>{
 run("openMusicCatalog()");
 assert.equal(doc.getElementById("music-catalog-panel").hidden,false);
 assert.equal(requests.length,0);
 el("query").value="test";await el("search").click();
 assert.equal(requests.length,1);assert.equal(requests[0].op,"search");assert.equal(requests[0].room,"kitchen");
 el("results").children[0].click();assert.equal(requests.length,1,"selecting a result must not play");
 current={key:"living",name:"Living",id:"ma-living"};
 await el("play").click();assert.equal(requests.length,2);assert.deepEqual(requests[1],{op:"select",room:"kitchen",ticket:"ticket-1",enqueue:"play"});
 await el("library").click();assert.deepEqual(requests[2],{op:"library",room:"kitchen",kind:"playlist",offset:0});
 el("close").click();assert.equal(doc.getElementById("music-catalog-panel").hidden,true);
 console.log("PASS: search, saved playlists, explicit playback confirmation and frozen output");
})().catch(e=>{console.error(e);process.exitCode=1});
