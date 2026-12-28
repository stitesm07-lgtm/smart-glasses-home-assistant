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
  focus(){document.activeElement=this;this.callbacks.focus?.()},blur(){document.activeElement=null},addEventListener(k,fn){this.callbacks[k]=fn;},click(){this.callbacks.click?.()}});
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
const ctx=vm.createContext({document,window,navigator,localStorage,token:"paired",sessionId:"test",homeRooms:()=>[{name:"Kitchen",key:"kitchen"}],roomState:()=>"on",states:new Map(),fmtState:s=>s.state,openDetail:()=>{},setTimeout,clearTimeout,setInterval,clearInterval,Date,console});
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
  el("input").value="Lights reconnect too slowly";el("note").click();
  assert.match(el("notes").textContent,/1 local note/);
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
  lastRecognition.say("Hey vector note test observation");
  assert.match(el("notes").textContent,/2 local notes/);
  await run("armVector()");
  document.hidden=true;listeners.visibilitychange();
  assert.equal(lastRecognition.aborted,true);
  assert.equal(el("state").textContent,"MIC OFF");
  document.hidden=false;
  await run("armVector()");
  run("closeVector()");
  assert.equal(lastRecognition.aborted,true);
  run("openVector()");
  assert.match(el("notes").textContent,/2 local notes/);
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
  run("closeVector()");
  assert.equal(el("panel").hidden,true);
  assert.ok(!/callService\(/.test(code),"VECTOR must never dispatch an HA service");
  console.log("PASS: read-only queries, blocked commands, local notes, wake gating (simulated), microphone cleanup, unsupported device fallback");
})().catch(e=>{console.error(e);process.exitCode=1;});
