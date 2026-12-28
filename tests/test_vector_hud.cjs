/* Dependency-free frontend logic test. Run node tests/test_vector_hud.cjs.
 * Simulates SpeechRecognition; real hardware microphone/Neural Band must be tested separately. */
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const path = require("node:path");
const html=fs.readFileSync(path.join(__dirname,"../custom_components/smart_glasses/frontend/glasses.html"),"utf8");
const snippet=html.split("// ----- VECTOR:")[1].split("// ----- Bootstrap")[0];
const code=snippet.substring(snippet.indexOf("\n"));
const elements=new Map(), storage=new Map(), listeners={};
const makeElement=id=>({id,hidden:id==="vector-panel",dataset:{},value:"",textContent:"",disabled:false,tagName:id==="vector-input"?"INPUT":"BUTTON",callbacks:{},
  focus(){document.activeElement=this;this.callbacks.focus?.()},blur(){document.activeElement=null},addEventListener(k,fn){this.callbacks[k]=fn;},click(){return this.callbacks.click?.()}});
const document={hidden:false,activeElement:null,getElementById(id){if(!elements.has(id))elements.set(id,makeElement(id));return elements.get(id);},addEventListener(k,fn){listeners[k]=fn;}};
let lastRecognition;
class Recognition {
  static async available(){return "available"}
  start(){lastRecognition=this;this.onstart?.()}
  abort(){this.aborted=true;this.onend?.()}
  say(transcript){this.onresult({resultIndex:0,results:[Object.assign([{transcript}],{isFinal:true})]})}
}
Object.defineProperty(Recognition.prototype,"processLocally",{value:false,writable:true});
const window={SpeechRecognition:Recognition,addEventListener(k,fn){listeners[k]=fn;}};
let tracksStopped=0;
const navigator={mediaDevices:{async getUserMedia(){return {getTracks:()=>[{stop(){tracksStopped++}}]}}}};
const localStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
let offline=false, posts=[];
const fetch=async(url,opts)=>{assert.equal(url,"/api/smart_glasses/glance/vector_note");assert.equal(opts.headers.Authorization,"Bearer paired");const body=JSON.parse(opts.body);assert.deepEqual(Object.keys(body).sort(),["id","note"]);assert.match(body.id,/^[a-f0-9]{32}$/);posts.push(body);if(offline)throw Error("offline");return {ok:true,json:async()=>({saved:true})};};
const ctx=vm.createContext({fetch,crypto:require("node:crypto").webcrypto,document,window,navigator,localStorage,token:"paired",sessionId:"test",homeRooms:()=>[{name:"Kitchen",key:"kitchen"}],roomState:()=>"on",states:new Map(),fmtState:s=>s.state,openDetail:()=>{},setTimeout,clearTimeout,setInterval,clearInterval,Date,AbortController,console});
vm.runInContext(code,ctx);
const el=id=>document.getElementById("vector-"+id);
const run=expr=>vm.runInContext(expr,ctx);
(async()=>{
  run("openVector()");
  assert.equal(el("state").textContent,"MIC OFF");
  assert.equal(lastRecognition,undefined);
  el("input").value="Kitchen status";el("send").click();
  assert.equal(el("answer").textContent,"Kitchen: lights on.");
  el("input").value="Turn on the kitchen lights";el("send").click();
  assert.match(el("answer").textContent,/No action sent/);
  el("input").value="Lights reconnect too slowly";await el("note").click();
  assert.match(el("notes").textContent,/0 pending · 1 sent/);
  assert.equal(posts.length,1);
  assert.match(el("answer").textContent,/Queued for/);
  await run("armVector()");
  assert.equal(lastRecognition.processLocally,true);
  assert.match(el("state").textContent,/ARMED/);
  lastRecognition.say("Did you say hey vector");
  assert.match(el("state").textContent,/ARMED/);
  lastRecognition.say("Hey Vector");
  assert.match(el("state").textContent,/WAKE DETECTED/);
  lastRecognition.say("Kitchen status");
  assert.match(el("state").textContent,/MIC OFF/);
  assert.match(el("answer").textContent,/Kitchen: lights on/);
  assert.equal(lastRecognition.aborted,true);
  await run("armVector()");
  offline=true;
  lastRecognition.say("Hey vector note test observation");
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(el("notes").textContent,/1 pending · 1 sent/);
  const retryId=posts.at(-1).id;
  offline=false;await el("sync").click();
  assert.equal(posts.at(-1).id,retryId);
  assert.match(el("notes").textContent,/0 pending · 2 sent/);
  await run("armVector()");
  document.hidden=true;listeners.visibilitychange();
  assert.equal(lastRecognition.aborted,true);
  assert.equal(el("state").textContent,"MIC OFF");
  document.hidden=false;
  await run("armVector()");
  run("closeVector()");
  assert.equal(lastRecognition.aborted,true);
  run("openVector()");
  assert.match(el("notes").textContent,/0 pending · 2 sent/);
  // Unsupported speech is safe: no attempt to switch to remote speech.
  delete window.SpeechRecognition;
  await run("armVector()");
  assert.match(el("answer").textContent,/unavailable/);
  // mic check with no AudioContext stops promptly; no recording is made.
  await run("checkVectorMic()");
  assert.equal(tracksStopped,1);
  assert.match(el("answer").textContent,/permission granted/);
  for(const name of ["NotFoundError","NotAllowedError","NotReadableError","OverconstrainedError","SecurityError","AbortError","TypeError"]){
    navigator.mediaDevices.getUserMedia=async constraints=>{
      assert.equal(constraints.audio,true);
      throw Object.assign(new Error("test failure"),{name});
    };
    await run("checkVectorMic()");
    assert.match(el("answer").textContent,new RegExp(name));
    assert.equal(el("state").textContent,"MIC OFF");
  }
  window.isSecureContext=false;
  await run("checkVectorMic()");
  assert.match(el("answer").textContent,/InsecureContext/);
  window.isSecureContext=true;
  document.permissionsPolicy={allowsFeature:()=>false};
  await run("checkVectorMic()");
  assert.match(el("answer").textContent,/PermissionsPolicy/);
  delete document.permissionsPolicy;
  await run("enableVectorBridge()");
  assert.match(el("answer").textContent,/WebMCP unavailable/);
  const registered=[];
  document.modelContext={async registerTool(tool,{signal}){registered.push({tool,signal});}};
  await run("enableVectorBridge()");
  assert.equal(registered.length,0,"Explicit second confirmation required");
  assert.match(el("answer").textContent,/Meta AI receives/);
  await run("enableVectorBridge()");
  assert.equal(registered.length,3);
  const status=registered.find(x=>x.tool.name==="vector_room_lighting_status").tool;
  const note=registered.find(x=>x.tool.name==="vector_save_improvement_note").tool;
  const attention=registered.find(x=>x.tool.name==="vector_lighting_attention").tool;
  assert.equal(JSON.parse(await status.execute({room:"kitchen"})).lighting,"on");
  assert.equal(JSON.parse(await status.execute({room:"master bedroom"})).error,true);
  assert.equal(JSON.parse(await status.execute({room:"all"})).rooms.length,1);
  assert.equal(JSON.parse(await attention.execute({})).unavailableRooms.length,0);
  assert.equal(JSON.parse(await note.execute({note:"Test Meta bridge observation"})).saved,true);
  assert.match(el("notes").textContent,/0 pending · 3 sent/);
  // Older browser notes are not transferred without an explicit sync.
  const saved=JSON.parse(storage.get("smartGlasses.vector.notes.test"));
  saved.push({text:"Legacy observation",at:"2026-01-01"});
  storage.set("smartGlasses.vector.notes.test",JSON.stringify(saved));
  const count=posts.length;
  run("closeVector()");run("openVector()");
  assert.equal(posts.length,count);
  await el("sync").click();
  assert.equal(posts.length,count+1);
  assert.match(el("notes").textContent,/0 pending · 4 sent/);
  assert.equal(JSON.parse(await note.execute({note:""})).error,true);
  run("closeVector()");
  assert.equal(el("panel").hidden,true);
  assert.ok(registered.every(x=>x.signal.aborted),"Tools must be aborted on close");
  assert.equal(JSON.parse(await status.execute({room:"kitchen"})).error,true);
  assert.ok(!/callService\(/.test(code),"VECTOR must never dispatch an HA service");
  console.log("PASS: read-only queries, blocked commands, local notes, wake gating (simulated), microphone cleanup, unsupported device fallback");
})().catch(e=>{console.error(e);process.exitCode=1;});
