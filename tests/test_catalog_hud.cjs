/* Isolated wearable overlay test; real Meta keyboard still needs on-device test. */
const fs=require("fs"),path=require("path"),vm=require("vm"),assert=require("assert/strict");
const html=fs.readFileSync(path.join(__dirname,"../custom_components/smart_glasses/frontend/glasses.html"),"utf8");
const code=html.split("// ----- Foreground music catalog")[1].split("// ----- VECTOR:")[0].split("\n").slice(1).join("\n");
const els=new Map(),requests=[];
const doc={activeElement:null,getElementById(id){if(!els.has(id))els.set(id,new El(id));return els.get(id)},createElement(tag){return new El(tag)},addEventListener(){}};
class El{
 constructor(id){this.id=id;this.hidden=id==="music-catalog-panel";this.dataset={};this.children=[];this.callbacks={};this.value="";this.disabled=false;this.textContent="";}
 addEventListener(k,f){this.callbacks[k]=f} click(){return this.callbacks.click?.()}
 focus(){doc.activeElement=this} blur(){} replaceChildren(){this.children=[]} append(...items){this.children.push(...items)} querySelector(){return this.children[0]||null} querySelectorAll(){return this.children}
}
let current={key:"kitchen",name:"Kitchen",id:"ma-kitchen"};
const rooms=[{key:"kitchen",name:"Kitchen",id:"ma-kitchen"},{key:"living",name:"Living",id:"ma-living"},{key:"spotify",name:"Spotify",id:"spotify"}];
let available=true,playerState="playing";
const links=[],linkItems=()=>[{name:"Living",sub:"Link",data:{room:"kitchen",action:"link",other:"living"},disabled:false}];
const ctx=vm.createContext({document:doc,window:{addEventListener(){}},token:"paired",musicCurrent:()=>current,MUSIC_ROOMS:rooms,MUSIC_AGGREGATES:new Set(["spotify"]),musicMembers:r=>[r.id],musicAvailable:()=>available,musicTVLaunchItem:()=>null,musicRoom:key=>rooms.find(x=>x.key===key),musicLeader:r=>r,musicState:()=>({state:playerState}),musicLabel:()=>"Ready",musicLinkSource:r=>r?.key==="spotify"?null:r,musicLinkItems:linkItems,musicSelected:null,sendMusicAction:async(item,report)=>{links.push(item.data);report("Room linked");return true;},renderGrid(){},tokenInvalid(){},fetchStates:async()=>new Map(),states:new Map(),AbortController,setTimeout,clearTimeout,fetch:async(url,opts)=>{
 assert.equal(url,"/api/smart_glasses/glance/music_catalog");
 const b=JSON.parse(opts.body);requests.push(b);
 return {ok:true,json:async()=>b.op==="select"?{ok:true}:b.op==="refresh"?{playable:true,queue:playerState==="playing",ticket:"ticket-refreshed"}:{items:[{ticket:"ticket-1",kind:b.kind,name:"Synthetic result",artist:"Synthetic artist"}],playable:available,more:false}};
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
 // Explicit room selection in catalog refreshes room-bound tickets, no playback.
 await el("room").click();
 assert.equal(el("picker").hidden,false);
 await el("picker-grid").children[1].click();
 assert.equal(el("picker").hidden,true);
 assert.equal(requests.length,3);
 assert.equal(requests[2].op,"search");assert.equal(requests[2].room,"living");
 assert.equal(run("musicSelected"),"living");
 el("results").children[0].click();
 assert.equal(requests.length,3);
 await el("play").click();
 assert.deepEqual(requests[3],{op:"select",room:"living",ticket:"ticket-1",enqueue:"play"});
 await el("room").click();await el("picker-grid").children[0].click();
 assert.equal(requests[4].room,"kitchen");
 await el("link").click();
 assert.equal(el("picker").hidden,false);
 await el("picker-grid").children[0].click();
 assert.equal(links.length,0,"link requires second explicit action");
 await el("picker-grid").children[0].click();
 assert.deepEqual(links,[{room:"kitchen",action:"link",other:"living"}]);
 assert.equal(requests.length,5,"link selection cannot play");
 await el("close").click();
 assert.equal(requests[5].op,"search");assert.equal(requests[5].room,"kitchen");
 await el("library").click();assert.deepEqual(requests[6],{op:"library",room:"kitchen",kind:"playlist",offset:0});
 // A result obtained while unavailable can be rebound, never auto-played.
 available=false;playerState="idle";await el("search").click();
 await el("results").children[0].click();
 assert.equal(el("play").disabled,true);assert.equal(el("refresh").hidden,false);
 available=true;await el("refresh").click();
 assert.deepEqual(requests.at(-1),{op:"refresh",room:"kitchen",ticket:"ticket-1"});
 assert.equal(el("play").disabled,false);assert.equal(el("queue").disabled,true);
 playerState="playing";run('catalogOutputStateChanged("ma-kitchen")');
 assert.equal(el("queue").disabled,false);
 await el("play").click();assert.deepEqual(requests.at(-1),{op:"select",room:"kitchen",ticket:"ticket-refreshed",enqueue:"play"});
 el("close").click();assert.equal(doc.getElementById("music-catalog-panel").hidden,true);
 console.log("PASS: search, saved playlists, explicit playback confirmation, output switching, safe re-ticketing and confirmed linking");
})().catch(e=>{console.error(e);process.exitCode=1});
