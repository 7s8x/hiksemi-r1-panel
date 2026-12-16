// Actual mirror handlers with a fake clock: fixed 5s cadence, immediate controls.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(path.join(__dirname,'../r1_web.html'),'utf8');
// Keep the underline inside the scrollable tab strip on Windows.
assert.match(source, /#workspace button\[aria-pressed=true\]:after\{[^}]*bottom:0(?:px)?[;}]/);
assert.match(source, /#workspace\{[^}]*overflow-x:auto/);
const handlers=source.slice(source.indexOf('let mirrorTimer='),source.indexOf('async function refresh(){'));
let stall=false,writes=0,refreshes=0,src=null,hiddenApp=false,visibility,now=0,next=0;
const timers=new Map();
const screen={removeAttribute(name){assert.equal(name,'src');src=null},set src(value){src=value;writes++;if(!stall)this.onload?.()}};
const mirror={hidden:true};
const elements={screen,mirror,linkState:{dataset:{}},app:{classList:{contains:()=>hiddenApp}}};
const document={hidden:false,addEventListener(name,fn){assert.equal(name,'visibilitychange');visibility=fn}};
const context={$:id=>elements[id],document,refresh(){refreshes++},Date:{now:()=>now},JSON,
 setTimeout(fn,delay){const id=++next;timers.set(id,{fn,due:now+delay});return id},
 clearTimeout(id){timers.delete(id)}};
function advance(ms){const until=now+ms;while(true){const [id,t]=[...timers].sort((a,b)=>a[1].due-b[1].due)[0]||[];if(!t||t.due>until)break;now=t.due;timers.delete(id);t.fn()}now=until}
vm.createContext(context);vm.runInContext(handlers,context);
const fans={state:'fans',brightness:80};
const nav=source.split('<nav id="workspace"')[1].split('</nav>')[0];
assert.deepEqual([...nav.matchAll(/data-pane="(.*?)"/g)].map(m=>m[1]),['live','history','curves','mirror']);
assert.ok(!source.includes('mirrorDetails'));
for(let i=0;i<10;i++)context.updateMirror(fans);
assert.equal(writes,0,'collapsed never fetches');
mirror.hidden=false;context.syncMirror();assert.equal(refreshes,1);
context.updateMirror(fans);assert.equal(writes,1);assert.match(src,/^\/api\/frame\.png\?t=/);
for(let i=0;i<3;i++){advance(1500);context.updateMirror(fans)}
assert.equal(writes,1,'1.5s status polls do not trigger image encoding');
advance(499);assert.equal(writes,1);advance(1);assert.equal(writes,2,'5s timer fetches changing live contents');
context.updateMirror({...fans,brightness:60});assert.equal(writes,3,'brightness change immediate');
context.updateMirror({state:'panel',brightness:60});assert.equal(writes,4,'page change immediate');
context.updateMirror({state:'panel',brightness:60,updated:now+1});assert.equal(writes,4,'heartbeat timestamp is not a visible change');
screen.onerror();assert.equal(src,null);advance(4999);assert.equal(writes,4);advance(1);assert.equal(writes,5,'image failure waits for bounded cadence');
mirror.hidden=true;context.syncMirror();assert.equal(src,null);advance(15000);assert.equal(writes,5);assert.equal(timers.size,0);
context.updateMirror(fans);assert.equal(writes,5,'late reply after collapse cannot fetch');
mirror.hidden=false;document.hidden=true;visibility();context.updateMirror(fans);advance(15000);assert.equal(writes,5);
document.hidden=false;visibility();assert.equal(refreshes,2);context.updateMirror(fans);assert.equal(writes,6,'reopen fetches immediately');
context.updateMirror(null);advance(10000);assert.equal(src,null);assert.equal(writes,6,'offline cancels timer');
hiddenApp=true;context.syncMirror();context.updateMirror(fans);assert.equal(writes,6);
assert.ok(source.indexOf('id="mirror" hidden')<source.indexOf('id="pageButtons"'));
assert.match(source,/catch\(e\)\{clearMirror\(\);if\(e.message==='login required'/);
new vm.Script(source.match(/<script>([\s\S]*?)<\/script>/)[1]);
console.log('mirror_5s_and_immediate_controls=passed');

hiddenApp=false;
const stamped={...fans,frame_id:'a'.repeat(32)+'-1',valid_ms:4800};
const startWrites=writes;
context.updateMirror(stamped);
assert.match(src,/instance=a{32}&page=fans$/);
function visibleFor(panel,seconds){
 for(let i=0;i<seconds*2;i++){advance(500);if(i%3===2)context.updateMirror(panel)}
}
visibleFor(stamped,60);
assert.equal(writes-startWrites,1,'static frame requested once in 60s');
const changed={...stamped,frame_id:'a'.repeat(32)+'-2'};
context.updateMirror(changed);
visibleFor(changed,5);
assert.equal(writes-startWrites,2,'one new write, one new PNG');
const restarted={...stamped,frame_id:'b'.repeat(32)+'-1'};
context.updateMirror(restarted);
assert.equal(writes-startWrites,3,'new process refreshes immediately');
screen.onerror();assert.equal(src,null);
visibleFor(restarted,5);assert.equal(writes-startWrites,4,'failure retries');
const consolePage={...restarted,state:'console'};
context.updateMirror(consolePage);
visibleFor(consolePage,10);
assert.equal(writes-startWrites,7,'console changes outside panel');
context.updateMirror({...stamped,valid_ms:200},100);
advance(100);assert.equal(src,null,'no stale image if status stalls');
assert.equal(timers.size,0);
context.updateMirror({...stamped,valid_ms:50},100);
assert.equal(src,null,'do not revive expired replies');
context.updateMirror(stamped);assert.ok(src);
mirror.hidden=true;context.syncMirror();assert.equal(src,null);
mirror.hidden=false;context.updateMirror(stamped);assert.ok(src);
document.hidden=true;visibility();assert.equal(src,null);
console.log('mirror_frame_sequence_and_expiry=passed');

document.hidden=false;context.updateMirror(stamped);
const n=writes;
for(let i=1;i<=30;i++){
 advance(1000);
 context.updateMirror({...stamped,frame_id:'a'.repeat(32)+'-'+(i+1)});
}
assert.equal(writes-n,6,'countdown changes do not accelerate polling');
context.updateMirror({...stamped,mirror_instance:'new'});
assert.equal(writes-n,7,'Web restart renews the image');

stall=true;
context.updateMirror({...stamped,mirror_instance:'stalled'});
const pending=writes;
visibleFor({...stamped,mirror_instance:'stalled'},5);
assert.equal(writes,pending+1,'timeout retries stalled image');
context.updateMirror(null);
