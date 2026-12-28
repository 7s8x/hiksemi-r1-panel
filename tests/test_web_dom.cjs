// Run actual incremental handlers with a minimal DOM; no npm/browser dependencies.
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(require('node:path').join(__dirname,'../r1_web.html'),'utf8');
const code=source.slice(source.indexOf('// Incremental public SVG:'),source.indexOf('syncTheme().finally'));
let writes=0,mounts=0,requests=[],timers=new Map(),failure=false,visibility,now=0,nextTimer=0,hold=false,releaseFetch=null;
function node(){return {firstChild:{set nodeValue(v){this.value=v;writes++}},setAttribute(k,v){writes++},style:{}}}
const elements={webHits:{style:{}}};
for(const id of ['publicPanel','publicFans','webPanel','webFans']){
  elements[id]={style:{},replaceChildren(svg){mounts++;this.svg=svg}};
  elements[id+'Status']={};
}
elements.public={classList:{contains:()=>false}};
elements.app={classList:{contains:()=>true}};
const spec={id:'one',pages:{}};
for(const page of ['panel','fans'])spec.pages[page]={svg:'<svg/>',bindings:[['a','text'],['b','width']]};
let values={id:'one',valid_for:30,pages:{panel:['10','20'],fans:['30','40']}};
const document={hidden:false,addEventListener(n,f){visibility=f},importNode(){
  const nodes={a:node(),b:node()};
  return {style:{},querySelector(q){return nodes[q.includes('"a"')?'a':'b']}};
}};
const context={document,$:id=>elements[id],performance:{now:()=>now},Map,Number,Error,
  DOMParser:class{parseFromString(){return {querySelector:()=>null,documentElement:{}}}},
  AbortController:class{signal={};abort(){}},
  setTimeout(f,ms){const id=++nextTimer;timers.set(id,{f,due:now+ms});return id},clearTimeout(id){timers.delete(id)},
  async fetch(url){requests.push(url);if(hold){return await new Promise(resolve=>releaseFetch=resolve)}
    return {ok:!failure,json:async()=>url.includes('layout')?spec:values}}};
vm.createContext(context);vm.runInContext(code,context);
const flush=()=>new Promise(resolve=>setImmediate(resolve));
async function advance(ms){const until=now+ms;while(true){const [id,t]=[...timers].sort((a,b)=>a[1].due-b[1].due)[0]||[];
 if(!t||t.due>until)break;now=t.due;timers.delete(id);t.f();await flush()}now=until;await flush()}

async function testMemory(){
  const controls={},calls=[];
  let saved=16,fail=false,detected=15.2;
  const ctx={$:id=>controls[id]??={},async api(path,body){
    assert.equal(path,'/api/memory');
    if(fail)throw Error('unavailable');
    if(body){saved=body.nominal_memory_gib;calls.push(saved)}
    return {detected_gib:detected,auto_gib:detected===null?null:15,nominal_memory_gib:saved};
  }};
  vm.runInNewContext(source.slice(source.indexOf('// Memory display preference'),source.indexOf('let vmDraftRows')),ctx);
  await ctx.loadMemory();
  const {memoryMode:mode,memoryGiB:input,memorySave:save,memoryReload:reload}=controls;
  assert.equal(mode.value,'manual');assert.equal(input.value,16);
  for(const value of ['','8','16.5','10001']){input.value=value;await save.onclick()}
  assert.equal(calls.length,0);
  input.value='32';await save.onclick();
  mode.value='auto';mode.onchange();assert.equal(input.disabled,true);
  await save.onclick();assert.equal(input.value,15);
  assert.deepEqual(calls,[32,null]);
  mode.value='manual';mode.onchange();assert.equal(input.value,16);
  fail=true;await save.onclick();assert.equal(save.disabled,true);
  fail=false;await reload.onclick();assert.equal(mode.value,'auto');
  assert.equal(save.disabled,false);
  detected=null;saved=32;await reload.onclick();
  assert.equal(input.disabled,true);assert.equal(save.disabled,true);
  mode.value='auto';mode.onchange();
  assert.equal(save.disabled,false);await save.onclick();
  assert.equal(input.value,'');assert.deepEqual(calls,[32,null,null]);
}

(async()=>{
  await testMemory();
  await context.refreshWebViews();assert.equal(mounts,2);assert.equal(writes,4);
  assert.equal(requests.filter(u=>u.includes('layout')).length,1);
  await context.refreshWebViews();assert.equal(mounts,2);assert.equal(writes,4,'unchanged values produce no DOM writes');
  values.pages.panel[0]='11';await context.refreshWebViews();assert.equal(writes,5,'only changed text written');
  assert.equal(mounts,2,'numbers never remount layout');
  values.pages.panel[0]='<script>bad</script>';await context.refreshWebViews();assert.equal(writes,6,'data remains plain text');
  failure=true;await context.refreshWebViews();assert.equal(elements.publicPanel.style.visibility,'hidden');
  failure=false;await context.refreshWebViews();assert.equal(mounts,2,'recovery reuses fixed nodes');
  await advance(30000);assert.equal(elements.publicFans.style.visibility,'hidden','expiry hides stale image');
  values.valid_for=12;await context.refreshWebViews();const beforeRenew=requests.length;
  await advance(6999);assert.equal(requests.length,beforeRenew);
  values.valid_for=30;await advance(1);assert.equal(requests.length,beforeRenew+1,'renew before near expiry');
  assert.equal(elements.publicPanel.style.visibility,'visible');assert.equal(mounts,2);
  await advance(5000);assert.equal(elements.publicPanel.style.visibility,'visible','old expiry canceled only after valid new reply');
  values.valid_for=8;await context.refreshWebViews();hold=true;await advance(3000);
  assert.ok(releaseFetch,'early renewal is pending');await advance(5000);
  assert.equal(elements.publicPanel.style.visibility,'hidden','blocked renewal cannot extend original expiry');
  hold=false;releaseFetch({ok:true,json:async()=>({...values,valid_for:5})});await flush();
  assert.equal(elements.publicPanel.style.visibility,'hidden','late expired response cannot resurrect old values');
  values.valid_for=30;await context.refreshWebViews();assert.equal(elements.publicPanel.style.visibility,'visible');
  document.hidden=true;const count=requests.length;visibility();await context.refreshWebViews();assert.equal(requests.length,count);
  document.hidden=false;values.id='different';await context.refreshWebViews();assert.equal(elements.publicPanel.style.visibility,'hidden','layout/data race fails closed');
  values.id=spec.id='two';await context.refreshWebViews();assert.equal(mounts,4,'new theme/version remounts once');
  console.log('web_incremental_dom=passed');
})().catch(e=>{console.error(e);process.exitCode=1});

// Run the actual history timer around the collector's 0–8 second write window.
{
 const scheduleCode=source.slice(source.indexOf('function schedule(){'),source.indexOf('async function sync(){'));
 for(const [at,delay] of [[5000,7000],[8000,4000],[12000,60000],[59999,12001]]){
  const context={active:()=>true,Date:{now:()=>at},timer:null,clearTimeout(){},sync(){},setTimeout:(_,ms)=>ms};
  vm.runInNewContext(scheduleCode+'\nschedule()',context);
  assert.equal(context.timer,delay);
 }
}

// Execute the history view with synthetic rows, including a missing minute.
{
 const historyCode=source.slice(source.indexOf('function elapsed(ms)'),source.indexOf('function draw(){',source.indexOf('function elapsed(ms)')));
 function element(){
  return {children:[],dataset:{},append(child){this.children.push(child)},
   replaceChildren(){this.children=[]},setAttribute(name,value){this[name]=value}};
 }
 const view=Object.fromEntries(['events','tc','td','coverage','eventDetail'].map(k=>[k,element()]));
 const ctx=vm.createContext({
  $:id=>view[id],document:{createElement:element},stamp:String,date:String,
  start:1,locked:false,select:i=>ctx.selected=i,
  rows:[{thermal:{count:99,ms:99}}, {}, {thermal:{count:0,ms:0}}, {thermal:{count:3,ms:750}}]
 });
 vm.runInContext(historyCode,ctx);
 ctx.summarize();
 assert.equal(view.coverage.textContent,'覆盖 2 / 3 分钟');
 assert.equal(view.tc.textContent,3);
 assert.equal(view.td.textContent,750);
 assert.equal(view.events.children.length,1);
 const event=view.events.children[0];
 event.onclick();
 assert.equal(ctx.selected,3);
 assert.equal(ctx.locked,true);
 ctx.highlight(3);
 assert.equal(event['aria-pressed'],true);
 ctx.highlight(2);
 assert.equal(view.eventDetail.textContent,'本分钟无降频');
 ctx.highlight(1);
 assert.equal(view.eventDetail.textContent,'降频未采集');
 ctx.rows.pop();
 ctx.summarize();
 assert.equal(view.tc.textContent,0);
 ctx.rows.pop();
 ctx.summarize();
 assert.equal(view.tc.textContent,'—');
 assert.equal(view.td.textContent,'—');
 console.log('thermal_history_dom=passed');
}
