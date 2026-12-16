// Execute the shipped quick-control handlers with mocked IPC/HTTP and delayed replies.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../r1_web.html'),'utf8');
const handlers=source.slice(source.indexOf('let webRgbPending='),source.indexOf("$('rgbColor').oninput="));
function fixture({csrf='token',verified=true,read=async()=>({rgb:[2,17,83,219]})}={}){
 const buttons=Object.fromEntries(['webRgbBreathe','webRgbSteady','webRgbOff'].map(id=>[id,{}]));
 const reads=[],writes=[],errors=[];
 const context={csrf,verified,$:id=>buttons[id],api:async url=>{reads.push(url);return read()},setRgb:async(mode,color)=>writes.push([mode,[...color]]),message:text=>errors.push(text)};
 vm.createContext(context);vm.runInContext(handlers,context);
 return {context,buttons,reads,writes,errors};
}
(async()=>{
 for(const [id,mode] of [['webRgbBreathe',3],['webRgbSteady',1],['webRgbOff',0]]){
  const f=fixture();await f.buttons[id].onclick();assert.deepEqual(f.writes,[[mode,[17,83,219]]]);assert.deepEqual(f.reads,['/api/rgb']);
 }
 let f=fixture({verified:false});await f.buttons.webRgbBreathe.onclick();await f.buttons.webRgbSteady.onclick();assert.equal(f.reads.length,0);
 await f.buttons.webRgbOff.onclick();assert.equal(f.writes[0][0],0);
 f=fixture({csrf:''});await f.buttons.webRgbOff.onclick();assert.equal(f.reads.length,0);
 let finish;f=fixture({read:()=>new Promise(resolve=>finish=resolve)});
 const task=f.buttons.webRgbBreathe.onclick();assert.ok(Object.values(f.buttons).every(b=>b.disabled));
 await f.buttons.webRgbSteady.onclick();assert.equal(f.reads.length,1);
 finish({rgb:[1,123,45,67]});await task;assert.deepEqual(f.writes,[[3,[123,45,67]]]);assert.ok(Object.values(f.buttons).every(b=>!b.disabled));
 f=fixture({read:async()=>({rgb:[3,'invalid',0,0]})});await f.buttons.webRgbBreathe.onclick();assert.equal(f.writes.length,0);assert.ok(f.errors.length);assert.equal(f.buttons.webRgbBreathe.disabled,false);
 f=fixture({read:async()=>{throw Error('offline')}});await f.buttons.webRgbOff.onclick();assert.equal(f.writes.length,0);assert.equal(f.buttons.webRgbOff.disabled,false);
 const buttons=['webFanFull','webFanHigh','webFanLow','webRgbBreathe','webRgbSteady','webRgbOff'].map(id=>({id,style:{}}));
 const boxes=Object.fromEntries(buttons.map(({id},i)=>[id,[32+106*(i%3),i<3?588:733,100,52]]));
 const layout={$:()=>({querySelectorAll:()=>buttons})};
 vm.runInNewContext(source.slice(source.indexOf('function positionControls'),source.indexOf('function clearWebViews')),layout);
 layout.positionControls(boxes);
 for(const width of [256,320,375,376]){
  for(const {id,style} of buttons){
   ['left','top','width','height'].forEach((key,i)=>{
    const px=parseFloat(style[key])/100*(i%2?960:376)*width/376;
    assert.ok(Math.abs(px-boxes[id][i]*width/376)<.001);
   });
  }
 }
 assert.throws(()=>layout.positionControls({}));
 console.log('rgb_quick_controls=passed');
})().catch(error=>{console.error(error);process.exitCode=1});
