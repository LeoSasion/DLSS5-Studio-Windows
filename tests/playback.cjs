// Run with node --test tests/playback.cjs. No browser or system clipboard.
const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const script=fs.readFileSync(path.join(__dirname,'../app/web/video-player.js'),'utf8');

function setup(){
  const document={hidden:false};
  const context=vm.createContext({window:{},document,setTimeout,clearTimeout,performance});
  vm.runInContext(script,context);
  const player=Object.create(context.window.StudioVideoPlayer.prototype);
  const track=time=>({
    readyState:4,paused:false,currentTime:time,seeking:false,videoWidth:1920,videoHeight:1080,
    duration:20,playbackRate:1,total:100,dropped:30,loads:0,
    pause(){this.paused=true},load(){this.loads++},
    getVideoPlaybackQuality(){return {totalVideoFrames:this.total,droppedVideoFrames:this.dropped}},
    requestVideoFrameCallback(f){this.callback=f;this.id=(this.id||0)+1;return this.id},
    cancelVideoFrameCallback(){this.callback=null}
  });
  Object.assign(player,{
    assetId:'source',source:track(8),result:track(2),resultOffset:6,view:'compare',visible:true,
    playRevision:0,wantPlaying:true,proxy:{status:'idle'},resultUrl:'/movie',paintView(){},paint(){},paintTransport(){}
  });
  player.result.src='/movie';player.source.src='/source';
  player.meter=new (vm.runInContext('PlaybackMeter',context))(player);
  return {player,meter:player.meter,document,context};
}
test('callbacks report bounded display cadence, clip-relative PTS and skipped callbacks independently',()=>{
  const {player:p,meter,document}=setup();
  meter.tick(0);
  for(let i=0;i<610;i++){
    const meta={expectedDisplayTime:i*40,presentedFrames:i+(i>=50?2:0)};
    p.source.callback(i*40,{...meta,mediaTime:8+i*.04});
    p.result.callback(i*40,{...meta,mediaTime:2+i*.04+.004});
  }
  const stats=p.playbackStats();
  assert.equal(stats.source.intervals,600);
  assert.equal(stats.result.skippedCallbacks,2);
  assert.equal(stats.source.p99Ms,40);
  assert.equal(stats.maxPresentedDeltaMs,4);
  assert.equal(stats.maxClockDeltaMs,0);
  document.hidden=true;meter.tick(10);
  assert.equal(p.source.callback,null);
  document.hidden=false;meter.tick(2000);
  p.source.callback(2000,{expectedDisplayTime:50000,presentedFrames:800,mediaTime:8.4});
  assert.equal(p.playbackStats().source.longestMs,40,'never count a hidden interval as a stall');
  p.source.seeking=true;meter.tick(2100);
  assert.equal(p.result.callback,null);
});
test('proxy requires sustained drops and ignores old counters, transient spikes and resets',async()=>{
  const {player:p,meter}=setup();
  let requests=0;
  p.requestPlaybackProxy=async()=>{requests++;return '/small'};
  meter.tick(0);
  for(const [i,d] of [4,0,2,3].entries()){
    p.source.total+=25;p.result.total+=25;p.result.dropped+=d;
    meter.tick((i+1)*1000);
    assert.equal(requests,i===3?1:0);
  }
  await new Promise(setImmediate);
  assert.equal(p.playbackStats().result.dropped,9);
  assert.equal(p.playbackStats().result.frames,100);
  assert.equal(p.result.src,'/small');
  assert.equal(p.resultUrl,'/movie');
  p.result.videoWidth=1280;p.result.duration=1;
  assert.equal(p.resultDisplayWidth(),1920);
  assert.equal(p.duration(),20,'proxy duration cannot shorten the original result');
  p.pause();
  assert.equal(p.result.src,'/movie');
  assert.equal(p.proxyActive,false);
  p.usePlaybackProxy(true);
  await p.preparePlaybackProxy();
  assert.equal(requests,1);
  assert.equal(p.result.src,'/small');
  p.result.paused=p.source.paused=false;p.wantPlaying=true;meter.tick(5000);
  p.result.total=8;p.result.dropped=1;meter.tick(6000);
  assert.equal(p.playbackStats().result.frames,100);
});
test('skipped frames on a fully covered source must not lower result quality',()=>{
  const {player:p,meter}=setup();
  p.view='result';
  let attempts=0;
  p.preparePlaybackProxy=()=>attempts++;
  meter.tick(0);
  for(let second=1;second<=3;second++){
    p.source.total+=25;p.source.dropped+=24;p.result.total+=25;
    meter.tick(second*1000);
  }
  assert.equal(p.playbackStats().source.dropped,72);
  assert.equal(attempts,0);
});
test('late proxy never takes over after pause, replacement or a preference change',async()=>{
  for(const action of ['pause','job','offset','original','disabled']){
    const {player:p}=setup();
    let finish;
    p.requestPlaybackProxy=()=>new Promise(resolve=>finish=resolve);
    const pending=p.preparePlaybackProxy();
    if(action==='pause')p.pause();
    if(action==='job')p.setResult('/next',6);
    if(action==='offset')p.setResult('/movie',9);
    if(action==='original')p.view='original';
    if(action==='disabled'){p.requestPlaybackProxy=null;p.proxy.status='idle'}
    finish('/small');await pending;
    assert.equal(p.result.src,action==='job'?'/next':'/movie');
    assert.ok(!p.proxyActive);
    if(['offset','job','disabled'].includes(action))assert.equal(p.proxy.status,'idle');
  }
});
test('unsupported video APIs stay optional, 720p stays native and a failed proxy is not retried',async()=>{
  const {player:p,meter}=setup();
  for(const t of [p.source,p.result]){
    delete t.requestVideoFrameCallback;delete t.getVideoPlaybackQuality;
  }
  meter.tick(0);meter.tick(1200);meter.stop();
  assert.equal(p.playbackStats().result.dropped,null);
  assert.equal(p.playbackStats().source.p95Ms,null);
  let requests=0;
  p.requestPlaybackProxy=async()=>{requests++;throw Error('encoder unavailable')};
  p.result.videoWidth=1280;p.result.videoHeight=720;
  await p.preparePlaybackProxy();
  assert.equal(requests,0);
  p.result.videoWidth=1920;
  await p.preparePlaybackProxy();await p.preparePlaybackProxy();
  assert.equal(requests,1);
  assert.equal(p.result.src,'/movie');
});
test('copy waits for an exact clip PTS and refuses a changed playback clock or asset',async()=>{
  for(const action of ['unchanged','play','seek','job']){
    const {player:p}=setup();
    p.pause();
    let finish;
    p.alignPaused=()=>new Promise(resolve=>finish=resolve);
    const pending=p.previewPair();
    await new Promise(setImmediate);
    if(action==='play')p.wantPlaying=true;
    if(action==='seek')p.source.currentTime=9;
    if(action==='job')p.result.src='/changed';
    p.exactMapping={assetId:p.assetId,resultUrl:p.resultUrl,sourceClock:8,resultTime:2.125};
    finish();
    if(action!=='unchanged')await assert.rejects(pending,/画面已改变/);
    else{
      const pair=await pending;
      assert.equal(pair.time,8);
      assert.equal(pair.result.currentTime,2.125);
    }
  }
});
test('image clipboard draws completed images in split, paired and single-view modes only',async()=>{
  const {context,player:p,document}=setup();
  p.visible=false;
  let paired=true;
  const source={src:'/original',naturalWidth:400,naturalHeight:300,complete:true};
  const result={...source,src:'/result'};
  const nodes={'#source-image':source,'#result-image':result,'#image-stage':{classList:{contains:()=>paired}},
    '#compare-slider':{value:'25'},'#quick-layer':{hidden:false},'.canvas-panel':{classList:{contains:()=>false}}};
  document.querySelector=selector=>nodes[selector];
  const canvas={getContext(){return this},drawImage(img,x){this.images.push([img.src,x])},
    rect(x){this.divider=x},clip(){},toBlob(done,type){done({type})}};
  document.createElement=()=>{canvas.images=[];return canvas};
  context.ClipboardItem=context.window.ClipboardItem=class{constructor(data){this.data=data}};
  context.navigator={clipboard:{async write([item]){assert.equal((await item.data['image/png']).type,'image/png')}}};
  const pairedNote=await p.copyPreview('compare');
  assert.match(pairedNote,/未包含调参草稿/);
  assert.equal(canvas.width,800);
  assert.deepEqual(canvas.images,[['/original',0],['/result',400]]);
  paired=false;await p.copyPreview('compare');
  assert.equal(canvas.width,400);assert.equal(canvas.divider,100);
  await p.copyPreview('result');assert.deepEqual(canvas.images,[['/result',0]]);
  result.complete=false;
  await p.copyPreview('original');assert.deepEqual(canvas.images,[['/original',0]]);
  await assert.rejects(p.copyPreview('compare'),/画面已改变/);
});
