/* Regression tests for real workbench state transitions. No browser, GPU or packages needed.
 * Run: node --test tests/frontend-state.cjs
 * Source slices isolate transport/clock boundaries; the implementation remains in app/web.
 */
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const web = path.join(__dirname, '..', 'app', 'web');
const read = name => fs.readFileSync(path.join(web, name), 'utf8').replace(/\r\n/g, '\n');
const StudioCore = require(path.join(web, 'workbench-core.js'));

test('性能明细区分缓存、串联处理和硬件光流校验，不把缺失计时显示为零', () => {
  assert.deepEqual(StudioCore.performanceRows(), []);
  assert.deepEqual(StudioCore.performanceRows({cache_lookup_ms:104, nr_evaluated_frames:0}), [['查找与复用结果','0.10 秒']]);
  const metrics = {task_wall_ms:2400,timeline_source:'source_cache',timeline_scan_ms:7,layers:5,
    stack_processing_ms:1200,stack_processing_fps:9.25,engine_stage_ms:{input_wait:0,output_wait:135.4},
    nr_layers:[{motion_backend:'nvof'}],engine_gpu_stage_ms:{motion_compute:70}};
  const rows = Object.fromEntries(StudioCore.performanceRows(metrics));
  assert.equal(rows['总耗时'],'2.40 秒');
  assert.equal(rows['时间轴扫描'],'已复用');
  assert.equal(rows['5 层串联'],'1.20 秒 · 9.25 帧/秒（含预热）');
  assert.equal(rows['处理线程等待输入'],'0.00 秒');
  assert.equal(rows['处理线程等待输出'],'0.14 秒');
  assert.equal(rows['引擎初始化累计'],undefined);
  assert.match(rows['运动向量校验'],/不含光流硬件耗时/);
  assert.equal(Object.fromEntries(StudioCore.performanceRows({...metrics,nr_layers:[],motion_backend:'lk'}))['LK 光流计算'],'GPU 0.07 秒');
});

test('timecode accepts seconds or a clock and keeps jumps within the available interval', () => {
  for (const [input, seconds] of [['0',0],[' 307.25 ',307.25],['05:07.200',307.2],
    ['１：０２：０３．０５０',3723.05],['62:03,05',3723.05],['120:00',7200]])
    assert.equal(StudioCore.parseTimecode(input,7200),seconds);
  for (const invalid of ['', '  ', '-1', '0:60', '1:60:00', '01:02:03:04', '3.2:2', '12.9999',
    '10:00.601', '0x100', '1e2', 'Infinity', '25秒'])
    assert.equal(StudioCore.parseTimecode(invalid,600.6),null);
});

test('checkpoint options explain which video settings allow direct encoding', () => {
  const settings = {codec:'hevc_nvenc',container:'mp4',checkpoint_mode:'stream',timing_mode:'preserve'};
  const hdr = {transfer:'smpte2084'};
  assert.equal(StudioCore.checkpointHint(settings,hdr).enabled,true);
  assert.match(StudioCore.checkpointHint({...settings,checkpoint_mode:'append'},hdr).text,/同一文件/);
  assert.match(StudioCore.checkpointHint({...settings,checkpoint_mode:'auto'},hdr).text,/直接追加/);
  assert.match(StudioCore.checkpointHint({...settings,checkpoint_mode:'auto',container:'mov'},hdr).text,/合并/);
  assert.match(StudioCore.checkpointHint(settings,hdr).text,/重新增强/);
  for (const change of [{codec:'h264_nvenc'},{codec:'ffv1'},{frame_interpolation:true},{timing_mode:'cfr'},{container:'webm'}]) {
    assert.equal(StudioCore.checkpointHint({...settings,...change},hdr).enabled,false);
  }
  assert.equal(StudioCore.checkpointHint({...settings,codec:'h264_nvenc'},{transfer:'bt709'}).enabled,true);
  assert.match(StudioCore.checkpointHint({...settings,checkpoint_mode:'lossless'},hdr).text,/可复用/);
});
const history = read('history.js');
const studio = read('studio.js');
const enhancements = read('enhancements.js');
const playerSource = read('video-player.js');

function between(source, start, end) {
  const first = source.indexOf(start);
  assert.notEqual(first, -1, `Missing source boundary: ${start}`);
  const last = source.indexOf(end, first + start.length);
  assert.notEqual(last, -1, `Missing source boundary: ${end}`);
  return source.slice(first + start.length, last);
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function plain(value) { return JSON.parse(JSON.stringify(value)); }

function installPoll(context) {
  Object.assign(context, { StudioCore, document: {hidden:false} });
  context.$??=()=>({});
  vm.runInContext('function detachJob(' + between(studio, 'function detachJob(', 'const paintRanges=')
    + 'function schedulePoll(' + between(studio, 'function schedulePoll(', 'async function submitJob('), context);
}

test('switching jobs during an old poll schedules and executes the new poll', async () => {
  const oldResponse = deferred();
  const calls = [], timers = [], nodes = new Map();
  const context = vm.createContext({
    state: { epoch: 0, asset: { id:'asset' }, job: 'old', busy: false }, polling: false, pollTimer: 0,
    apiRequest(url) {
      calls.push(url);
      return url.endsWith('/old?poll=1') ? oldResponse.promise : Promise.resolve({ id: 'new', asset_id: 'asset', status: 'queued' });
    },
    setTimeout(callback, delay) { timers.push({ callback, delay, cancelled: false }); return timers.length; },
    clearTimeout(id) { if (timers[id - 1]) timers[id - 1].cancelled = true; },
    $(selector) { if (!nodes.has(selector)) nodes.set(selector, {}); return nodes.get(selector); },
    refreshControls() {}, showProgress() {},
  });
  installPoll(context);

  const inFlight = context.poll('old');
  context.state.job = 'new';
  await context.poll('new');
  assert.equal(timers.length, 1, 'The new job needs a retry even while the old request is pending');
  assert.ok(timers[0].delay > 0 && timers[0].delay <= 500);
  oldResponse.resolve({ id: 'old', status: 'done', log: 'stale result' });
  await inFlight;
  assert.equal(context.polling, false);
  assert.equal(context.state.job, 'new');
  assert.equal(nodes.get('#job-log'), undefined, 'A stale response must not update the workbench');

  await timers[0].callback();
  assert.deepEqual(calls, ['/api/jobs/old?poll=1', '/api/jobs/new?poll=1']);
  assert.equal(context.state.jobRecord.id, 'new');
  assert.equal(context.state.busy, true);
  assert.ok(timers.some(timer => !timer.cancelled && timer.delay === 1200), 'The new active job continues polling');
});

test('a disk pause shows the actionable reason from the worker', async () => {
  const message = '当前磁盘空间不足；释放空间后可继续。';
  const notices = [];
  const context = vm.createContext({
    state: { epoch: 0, asset: { id:'video' }, job: 'export', busy: true }, polling: false, window: {},
    apiRequest: async () => ({ id: 'export', asset_id:'video', status: 'paused', phase: 'disk_space', message }),
    $: () => ({}), status() {}, refreshControls() {}, saveSession() {},
    showNotice: (...args) => notices.push(args),
  });
  installPoll(context);
  await context.poll('export');
  assert.deepEqual(notices, [[message, true]]);
  assert.equal(context.state.busy, false);
});

function makePlayer(environment = {}) {
  const context = vm.createContext({ window: {}, StudioCore, clearTimeout, ...environment });
  vm.runInContext(playerSource, context, { filename: 'app/web/video-player.js' });
  const player = Object.create(context.window.StudioVideoPlayer.prototype);
  Object.assign(player, {
    assetId: 'source', view: 'compare', frame: null, buffering: false,
    still: { hidden: true, removeAttribute() {} },
    picture: { dataset: {} },
    source: { paused: true, currentTime: 10, playbackRate: 1 },
    result: { readyState: 2, duration: 12, seeking: false, currentTime: 0, pause() {}, load() {} },
    resultUrl: 'clip-A', resultOffset: 8, resultFailed: false,
    exactMapping: { assetId: 'source', resultUrl: 'clip-A', sourceClock: 10, resultTime: 2 },
    paint() {},
  });
  return player;
}

test('a new result URL or offset clears an old exact-frame mapping', () => {
  const player = makePlayer();
  player.setResult('clip-B', 0, true);
  assert.equal(player.exactMapping, null);
  player.sync(true);
  assert.equal(player.result.currentTime, 10, 'The 0–12s result must show source 10s, not old clip result 2s');
  player.exactMapping = { assetId: 'source', resultUrl: 'clip-B', sourceClock: 10, resultTime: 2 };
  player.setResult('clip-B', 4, true);
  assert.equal(player.exactMapping, null, 'Changing only the result offset also invalidates mapping');
});

test('sync ignores a mapping owned by another result even for the same asset and source time', () => {
  const player = makePlayer();
  player.resultUrl = 'clip-B';
  player.resultOffset = 0;
  player.sync(true);
  assert.equal(player.result.currentTime, 10);
});

test('an asynchronously prepared HDR display source preserves selection, result and pending time', () => {
  const player=makePlayer();
  Object.assign(player,{displayUrl:null,sourceLength:12,pendingSourceTime:null,view:'original',locked:false,
    selection:{start:2,end:8},pause(){this.source.paused=true},paintTransport(){},clearFrame(){}});
  Object.assign(player.source,{readyState:0,duration:NaN,currentTime:0,load(){this.loaded=true},removeAttribute(){}});
  player.setSource({id:'source',url:'/original-hdr',duration:12,preview_status:'preparing'});
  assert.equal(player.sourcePreparing,true);
  player.seek(5);
  assert.equal(player.pendingSourceTime,5);
  assert.equal(player.source.currentTime,0);
  player.setSource({id:'source',url:'/original-hdr',preview_url:'/sdr-display-proxy',duration:12,preview_status:'ready'});
  assert.equal(player.source.src,'/sdr-display-proxy');
  assert.equal(player.pendingSourceTime,5);
  assert.deepEqual(player.selection,{start:2,end:8});
  assert.equal(player.resultUrl,'clip-A');
  assert.equal(player.sourcePreparing,false);
});

function frameStepper() {
  const requests = [], seeks = [], handlers = {}, title={};
  const context = vm.createContext({
    state: { mode: 'video', view: 'compare', asset: { id: 'source-A' }, output: { id: 'job-A', preview:'/result' } },
    stepRevision: 0,alignRevision:0,drawing:false,readResultTimeline:StudioCore.timelineWindow(),
    difference:true, setDifference(enabled){context.difference=enabled},
    document:{addEventListener(name,listener){handlers[name]=listener}},
    $:()=>title,StudioVideoPlayer:{formatTime:String},
    videoPlayer: {
      source: { currentTime: 10, paused:true, addEventListener(name,listener){handlers[name]=listener} },
      sourceTime(){return this.pendingSourceTime??this.source.currentTime},
      result: {addEventListener(){}},fps:30,pause(){this.source.paused=true},sync(){},
      usingResult(){return context.state.view!=='original'},
      sourceTimeline(time){return context.apiRequest(`/api/assets/${context.state.asset.id}/timeline?time=${time}`)},
      seek(time) { seeks.push(time); this.source.currentTime = time; },
    },
    apiRequest(url) { const response = deferred(); requests.push({ url, response }); return response.promise; },
  });
  vm.runInContext('function inspecting('+between(enhancements,'function inspecting(','  const coverage='),context);
  const event = () => ({ altKey: true, key: 'ArrowRight', target: { closest: () => null }, preventDefault() {} });
  return { context, requests, seeks, handlers, title, step: () => handlers.keydown(event()) };
}

test('a delayed frame step cannot interrupt playback or a newly chosen view',async()=>{
  for(const change of ['play','buffering','view','drawing']){
    const {context,requests,seeks,step}=frameStepper(),pending=step();
    if(change==='play')context.videoPlayer.source.paused=false;
    if(change==='buffering')context.videoPlayer.buffering=true;
    if(change==='view'){context.state.view='original';context.viewChanged();assert.equal(context.difference,false)}
    if(change==='drawing')context.drawing=true;
    requests[0].response.resolve({frames:[{source_time:10.04}]});
    await pending;
    assert.deepEqual(seeks,[],change);
  }
});

test('buffering and original-only pauses skip result mapping, and a late mapping cannot reset a resumed clock',async()=>{
  const {context,handlers,requests,title}=frameStepper(),player=context.videoPlayer;
  player.buffering=true;await handlers.pause();
  player.buffering=false;player.wantPlaying=true;await handlers.pause();
  player.wantPlaying=false;context.state.view='original';await handlers.seeked();
  assert.equal(requests.length,0);
  context.state.view='compare';context.viewChanged();
  assert.equal(requests.length,1);
  handlers.play();
  const map={frames:[{index:0,source_time:10,result_time:2}],total_frames:1};
  requests[0].response.resolve(map);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(player.exactMapping,undefined);
  assert.equal(title.title,undefined);
  await handlers.pause();
  assert.equal(player.exactMapping.resultTime,2);
  assert.equal(requests.length,1,'the paused frame reuses the loaded PTS window');
});

test('Alt + right leaves zoom position intact while plain right still pans',()=>{
  const area={},zoom={x:0,y:0,fit(){}},context=vm.createContext({area,zoom});
  const body=between(read('preview-zoom.js'),"area.addEventListener('keydown',event=>{",'\n      });');
  const key=vm.runInContext('(function(event){'+body+'}).bind(zoom)',context);
  const event={key:'ArrowRight',target:area,preventDefault(){}};
  key({...event,altKey:true});assert.equal(zoom.x,0);
  key(event);assert.equal(zoom.x,-40);
});

test('an old frame-step response cannot seek a replacement source or result', async () => {
  for (const changed of ['asset', 'result']) {
    const run = frameStepper();
    const pending = run.step();
    if (changed === 'asset') run.context.state.asset = { id: 'source-B' };
    else run.context.state.output = { id: 'job-B' };
    run.requests[0].response.resolve({ frames: [{ source_time: 10.0333333 }] });
    await pending;
    assert.deepEqual(run.seeks, [], `Stale ${changed} frame table must be ignored`);
  }
});

test('the latest Alt-frame request wins when responses arrive out of order', async () => {
  const run = frameStepper();
  const first = run.step(), second = run.step();
  assert.match(run.requests[1].url, /^\/api\/assets\/source-A\/timeline/);
  run.requests[1].response.resolve({ frames: [{ source_time: 10.04 }] });
  await second;
  run.requests[0].response.resolve({ frames: [{ source_time: 10.02 }] });
  await first;
  assert.equal(run.seeks.length, 1);
  assert.ok(Math.abs(run.seeks[0] - 10.04001) < 1e-8, 'Only the latest mapping may move the source');
});

const pendingSource = '  const pendingKey=' + between(enhancements, '  const pendingKey=', '  const clamp=');
function batchContext({ storage = new Map(), request, immediateTimers = true } = {}) {
  const writes = [], notices = [], timers = [], events = [];
  const foreground = { job: 'foreground-job', busy: true, pendingPayload: { request_id: 'foreground-request' } };
  const context = vm.createContext({
    state: foreground, sessionReady:true,options:{},
    localStorage: {
      getItem(key) { return storage.get(key) ?? null; },
      setItem(key, value) { storage.set(key, value); writes.push({ key, value }); },
    },
    apiRequest: request,
    showNotice(text) { notices.push(text); },
    setTimeout(callback, delay) {
      timers.push({ callback, delay });
      if (immediateTimers) queueMicrotask(callback);
      return timers.length;
    },
    batchBusy: false, refresh() {},
    window: { dispatchEvent(event) { events.push(event.type); } },
    Event: class Event { constructor(type) { this.type = type; } },
  });
  vm.runInContext(pendingSource, context, { filename: 'app/web/enhancements.js:pending-queue' });
  return { context, storage, writes, notices, timers, events, foreground,
    key: vm.runInContext('pendingKey', context),
    pending: () => plain(vm.runInContext('pendingBatch', context)),
    enqueue: payload => context.enqueueConfirmed(payload),
  };
}

test('accepted-but-lost batch responses retry the same UUID and clear durable confirmation state', async () => {
  const accepted = new Map(), requests = [];
  let run;
  run = batchContext({ request: async (url, options) => {
    assert.equal(url, '/api/jobs');
    const payload = JSON.parse(options.body);
    requests.push(payload);
    assert.deepEqual(JSON.parse(run.storage.get(run.key)), [payload], 'Unconfirmed submission is durable before HTTP starts');
    if (!accepted.has(payload.request_id)) accepted.set(payload.request_id, { id: 'accepted-job' });
    if (requests.length === 1) throw new TypeError('The server accepted the POST but its response was lost');
    return accepted.get(payload.request_id);
  } });
  const original = plain(run.foreground);
  const payload = { asset_id: 'batch-asset', request_id: 'stable-batch-uuid', job_kind: 'full', intensity: 1.5 };
  const result = await run.enqueue(payload);
  assert.equal(result.id, 'accepted-job');
  assert.equal(accepted.size, 1);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0], requests[1], 'Retry must retain the complete original payload and request UUID');
  assert.ok(run.timers[0].delay > 0);
  assert.deepEqual(run.pending(), []);
  assert.deepEqual(JSON.parse(run.storage.get(run.key)), []);
  assert.deepEqual(plain(run.foreground), original, 'Batch confirmation never takes over the foreground task');
  assert.equal(JSON.parse(run.writes[0].value)[0].request_id, payload.request_id);
});

test('page reload runs real pending-batch recovery and confirms the previously accepted UUID', async () => {
  const payload = { asset_id: 'batch-asset', request_id: 'accepted-before-reload', job_kind: 'full' };
  const bootstrap = batchContext({ request: async () => ({ id: 'unused' }) });
  const storage = new Map([[bootstrap.key, JSON.stringify([payload])]]);
  const requests = [];
  const run = batchContext({ storage, immediateTimers: false, request: async (url, options) => {
    requests.push(JSON.parse(options.body));
    return { id: 'already-accepted-job' };
  } });
  assert.deepEqual(run.pending(), [payload]);
  const start = enhancements.indexOf('  if(pendingBatch.length)setTimeout(async()=>{');
  const endMarker = '\n  },0);';
  const end = enhancements.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, 'Real startup recovery block is present');
  vm.runInContext(enhancements.slice(start, end + endMarker.length), run.context);
  assert.equal(run.timers.length, 1);
  assert.equal(run.timers[0].delay, 0);
  await run.timers[0].callback();
  assert.deepEqual(requests, [payload]);
  assert.deepEqual(run.pending(), []);
  assert.deepEqual(JSON.parse(storage.get(run.key)), []);
  assert.equal(run.context.batchBusy, false);
  assert.deepEqual(run.events, ['studio-jobs-changed']);
  assert.equal(run.foreground.job, 'foreground-job');
});

test('a definite batch validation rejection removes its pending record without retrying forever', async () => {
  let requests = 0;
  const error = Object.assign(new Error('invalid settings'), { status: 400 });
  const run = batchContext({ request: async () => { requests++; throw error; } });
  await assert.rejects(run.enqueue({ asset_id: 'asset', request_id: 'rejected-uuid' }), value => value === error);
  assert.equal(requests, 1);
  assert.equal(run.timers.length, 0);
  assert.deepEqual(run.pending(), []);
  assert.deepEqual(JSON.parse(run.storage.get(run.key)), []);
});

test('source ownership uses the original video for a frame, and only the rendered asset for ordinary jobs', () => {
  const video = {id:'A',kind:'video'};
  assert.ok(StudioCore.belongs({job_kind:'frame',asset_id:'still',source_asset_id:'A'},video));
  assert.ok(!StudioCore.belongs({job_kind:'frame',asset_id:'still',source_asset_id:'A'},{id:'still',kind:'image'}));
  assert.ok(!StudioCore.belongs({job_kind:'full',asset_id:'B',source_asset_id:'A'},video));
  assert.ok(!StudioCore.belongs(null,null));
});

test('a stale task cannot replace or download a different video even when the job ID is unchanged', async () => {
  const response=deferred(),notices=[];
  const state={epoch:1,job:'job-A',asset:{id:'B',kind:'video'},mode:'video',output:null,busy:true};
  const ctx=vm.createContext({
    state,polling:false,pollTimer:0,clearTimeout,videoPlayer:{cancelTrim(){}},apiRequest:()=>response.promise,
    showNotice(message){notices.push(message)},status(){},saveSession(){},refreshControls(){}
  });
  installPoll(ctx);
  const pending=ctx.poll('job-A');
  response.resolve({id:'job-A',asset_id:'A',status:'done',download:'/A',preview:'/A'});
  await pending;
  assert.equal(state.output,null);
  assert.equal(state.busy,false);
  assert.equal(state.job,null);
  assert.match(notices[0],/不匹配/);
});

test('a late response from an earlier visit to the same task cannot update a new session', async () => {
  const response=deferred();
  const state={epoch:2,job:'A',asset:{id:'source'},busy:true};
  const ctx=vm.createContext({state,polling:false,apiRequest:()=>response.promise});
  installPoll(ctx);
  const pending=ctx.poll('A');
  state.epoch++;
  response.resolve({id:'A',asset_id:'source',status:'done',download:'/A'});
  await pending;
  assert.equal(state.jobRecord,undefined);
  assert.equal(state.busy,true);
});

test('a rapid second history selection supersedes the first, even if the first reply arrives sooner',async()=>{
  const requests=[],loaded=[],errors=[],dialog={open:true,close(){this.open=false}};
  const ctx=vm.createContext({
    dialog,state:{epoch:1},showError:e=>errors.push(e),
    apiRequest(){const request=deferred();requests.push(request);return request.promise},
    async restoreJob(job){loaded.push(job.id);ctx.state.epoch++}
  });
  vm.runInContext('let openRevision='+between(history,'let openRevision=','async function label('),ctx);
  const first=ctx.openHistoryJob('A',{isConnected:true});
  const second=ctx.openHistoryJob('B',{isConnected:true});
  requests[0].resolve({id:'A'});await first;
  assert.deepEqual(loaded,[]);
  assert.equal(dialog.open,true);
  requests[1].resolve({id:'B'});await second;
  assert.deepEqual(loaded,['B']);assert.deepEqual(errors,[]);
  assert.equal(dialog.open,false);
});

test('metadata for a replacement video cannot seek to the previous frame history time',async()=>{
  const handlers={},seeks=[];
  const source={readyState:0,addEventListener(name,listener){handlers[name]=listener},removeEventListener(){}};
  const ctx=vm.createContext({
    state:{mode:'video',epoch:1,asset:{id:'A'}},videoPlayer:{source,seek(time){seeks.push(time)}},
    setTimeout,clearTimeout
  });
  vm.runInContext('async function seekRestoredVideo('+between(history,'async function seekRestoredVideo(','async function restoreJob('),ctx);
  const pending=ctx.seekRestoredVideo(4);
  ctx.state.epoch++;ctx.state.asset={id:'B'};source.readyState=2;source.duration=8;
  handlers.loadedmetadata();await pending;
  assert.deepEqual(seeks,[]);
  await ctx.seekRestoredVideo(2);assert.deepEqual(seeks,[2]);
});

test('two clients editing different fields never overwrite the other field', async () => {
  const writes=[],record={id:'A',name:'',favorite:false};
  const ctx=vm.createContext({apiRequest:async(url,options)=>{
    const data=JSON.parse(options.body);
    writes.push(data);return {...Object.assign(record,data)};
  }});
  vm.runInContext('async function label('+between(history,'async function label(','function row('),ctx);
  const first={...record},second={...record};
  await ctx.label(first,{favorite:true});
  await ctx.label(second,{name:'renamed'});
  assert.equal(second.favorite,true);
  await ctx.label(first,{favorite:false});
  assert.equal(first.name,'renamed');
  assert.deepEqual(writes,[{favorite:true},{name:'renamed'},{favorite:false}]);
});

test('offline reload preserves the last good snapshot and retries the same foreground request before any global task',async()=>{
  for(const alreadyAccepted of [true,false]){
    const payload={asset_id:'A',request_id:'stable-uuid',job_kind:'full'};
    const pending=JSON.stringify({payload});
    let tab=pending,offline=true;
    const old=JSON.stringify({mode:'video',sessions:{video:{asset:{id:'B'}}}});
    let snapshot=old;
    const requests=[],accepted=new Set(alreadyAccepted?[payload.request_id]:[]);
    const ctx=vm.createContext({
      state:{mode:'image',epoch:0,restoring:true},StudioCore,options:{},sessions:{},clearTimeout,pollTimer:0,document:{addEventListener(){}},
      videoPlayer:{cancelTrim(){},source:{currentTime:0}},switchMode(mode){ctx.state.mode=mode},
      localStorage:{getItem(){return snapshot},setItem(k,v){snapshot=v}},
      sessionStorage:{getItem(){return tab},setItem(k,v){tab=v},removeItem(){tab=null}},
      applySettings(){},showAsset(){},refreshControls(){},showProgress(){},settings(){return {}},
      poll(id){ctx.polled=id},apiRequest:async(url,options)=>{
        requests.push(url);
        if(offline)throw Error('offline');
        if(url==='/api/jobs'){
          const body=JSON.parse(options.body);
          accepted.add(body.request_id);
          return {id:'job-A'};
        }
        if(url==='/api/assets/A/info')return {id:'A',kind:'video'};
        return {active:[{id:'job-B',asset_id:'B'}]};
      }
    });
    vm.runInContext('let sessionReady='+between(history,'let sessionReady=','window.addEventListener')
      +'async function restoreSession('+between(history,'async function restoreSession(','\n(() => {')
      +'function detachJob('+between(studio,'function detachJob(','const paintRanges=')
      +'async function submitJob('+between(studio,'async function submitJob(',"$('#cancel-job').addEventListener"),ctx);
    await assert.rejects(ctx.restoreSession(),/offline/);
    assert.equal(snapshot,old);
    assert.equal(tab,pending);
    offline=false;
    await ctx.restoreSession();
    assert.equal(ctx.polled,'job-A');
    assert.equal(tab,null);
    assert.equal(JSON.parse(snapshot).job,'job-A');
    assert.deepEqual(requests,['/api/assets/A/info','/api/assets/A/info','/api/jobs']);
    assert.deepEqual([...accepted],['stable-uuid']);
  }
});

test('audio options use container support and only the tracks selected for export',()=>{
  const caps={audio_by_container:{webm:['auto','copy','opus','none']},copyable_audio:{webm:['opus','vorbis'],mkv:null}};
  const source={audio_codecs:['vorbis','aac']};
  assert.equal(StudioCore.audioAllowed('aac','webm',caps,source,true),false);
  assert.equal(StudioCore.audioAllowed('copy','webm',caps,source,true),false);
  assert.equal(StudioCore.audioAllowed('copy','webm',caps,source,false),true);
  assert.equal(StudioCore.audioAllowed('copy','mkv',caps,source,true),true);
  assert.equal(StudioCore.audioAllowed('copy','webm',caps,{audio_codecs:[]},true),true);
  assert.equal(StudioCore.audioAllowed('auto','webm',caps,source,true),true);
});

test('result summaries describe actual output, encoder fallback and skipped interpolation without inferring missing data',()=>{
  assert.equal(StudioCore.outputSummary({settings:{codec:'av1_nvenc'}}),'');
  const profile={codec:'av1_svt',frame_rate:'30000/1001',hdr_mode:'static_hdr'};
  assert.equal(StudioCore.outputSummary({output_profile:profile}),'AV1 / CPU · 29.97 fps · 静态 HDR');
  profile.requested_codec='hevc_nvenc';
  profile.interpolation_note='已保留原始帧率。';
  assert.match(StudioCore.outputSummary({output_profile:profile}),/AV1.*HEVC.*编码失败.*已保留原始帧率/);
});

test('准备播放时只保留最新的定位请求，换素材或预览就绪后丢弃迟到的静帧',()=>{
  const requests=[],timers=new Map(),document={hidden:false};
  let next=0;
  const player=makePlayer({document,setTimeout(fn){timers.set(++next,fn);return next},clearTimeout:id=>timers.delete(id)});
  const fire=()=>{assert.equal(timers.size,1);const run=timers.values().next().value;timers.clear();run()};
  const image={hidden:true,set src(url){requests.push(url)},removeAttribute(){this.cleared=true}};
  Object.assign(player,{visible:true,sourcePreparing:true,still:image,paintView(){},fit(){}});
  for(const time of [0,2,7.25]){player.pendingSourceTime=time;player.queueStill()}
  fire();
  assert.deepEqual(requests,['/api/assets/source/still?at=7.250000']);
  player.pendingSourceTime=12;player.queueStill();fire();
  assert.equal(requests.length,1);
  image.onload({type:'load'});
  assert.equal(image.hidden,true);
  assert.equal(requests[1],'/api/assets/source/still?at=12.000000');
  image.onload({type:'load'});
  assert.equal(image.hidden,false);
  assert.equal(player.picture.dataset.locating,undefined);
  player.assetId='next';player.pendingSourceTime=0;player.queueStill();
  assert.match(player.picture.dataset.locating,/00:00\.000/);
  assert.equal(image.hidden,true);fire();
  assert.equal(requests[2],'/api/assets/next/still?at=0.000000');
  player.sourcePreparing=false;player.queueStill();
  image.onload({type:'load'});
  assert.equal(image.hidden,true);
  assert.equal(image.cleared,true);
  assert.equal(timers.size,0);
  player.sourcePreparing=true;player.queueStill();fire();
  image.onerror({type:'error'});
  assert.equal(image.hidden,true);
  assert.match(player.picture.dataset.locating,/换个时间点/);
  player.sourcePreparing=false;player.queueStill();
  assert.equal(player.picture.dataset.locating,undefined);
});

test('VFR trimming works on the original PTS grid, including intervals shorter than the average frame',async()=>{
  const map={exact:true,total_frames:4,duration:.2,frames:[0,.1,.125,.175].map((source_time,index)=>({index,source_time}))};
  assert.equal(StudioCore.containsFrame(map,{start:.05,end:.1}),false);
  const player=makePlayer();
  Object.assign(player,{vfr:true,visible:true,sourceLength:.2,fps:20,trimRevision:0,selection:{start:0,end:null},
    sourceTimeline:async()=>map,paintSelection(){},onChange(){},seek(time){this.preview=time}});
  await player.editSelection('start',.05,1);
  assert.equal(player.getSelection().start,.1);
  await player.editSelection('end',.1);
  assert.equal(player.getSelection().end,.125);
  assert.equal(player.preview,.1);
  assert.equal(StudioCore.containsFrame(map,player.getSelection()),true);
  await player.editSelection('start',.125,1);
  assert.equal(player.getSelection().start,.1,'The start cannot cross the exclusive end');
  assert.equal(player.trimPending,false);
});

test('keyboard protection moves and resizes within the image bounds',()=>{
  let value=[.25,.25,.5,.5];
  value=StudioCore.adjustRegion(value,[1,0],false);
  assert.deepEqual(value,[.26,.25,.5,.5]);
  for(let i=0;i<100;i++)value=StudioCore.adjustRegion(value,[1,0],true);
  assert.deepEqual(value,[.26,.25,.74,.5]);
  for(let i=0;i<100;i++)value=StudioCore.adjustRegion(value,[0,-1],true);
  assert.equal(value[3],.01);
});

test('sharing a PTS window still fetches beyond its inner edges and never shares across sources',async()=>{
  const windowFor=StudioCore.timelineWindow(),calls=[];
  const data={frames:[1,2,3].map(index=>({index,source_time:index/10})),total_frames:10};
  const request=(id,time)=>windowFor(id,time,async()=>{calls.push([id,time]);return data});
  await Promise.all([request('a',.2),request('a',.2)]);
  await request('a',.21);
  await request('a',.3);
  await request('b',.2);
  assert.deepEqual(calls,[['a',.2],['a',.3],['b',.2]]);
});

test('an expired frame window cannot replace the current one, and failures can retry',async()=>{
  const windowFor=StudioCore.timelineWindow(),old=deferred();
  const a=windowFor('a',0,()=>old.promise);
  const data={frames:[{index:0,source_time:0}],total_frames:1};
  const b=await windowFor('b',0,async()=>data);
  old.resolve({frames:[]});await a;
  assert.equal(await windowFor('b',.1,()=>assert.fail('refetched')),b);
  await assert.rejects(windowFor('c',0,async()=>{throw Error('offline')}),/offline/);
  assert.equal(await windowFor('c',0,async()=>data),data);
});

test('hidden workbench stops polling, an open log requests full detail',async()=>{
  const calls=[];
  const ctx=vm.createContext({
    state:{job:'A',epoch:3,asset:{id:'source'},busy:true},polling:false,pollTimer:0,
    $(selector){return {open:selector==='#log-dialog'}},apiRequest:async url=>{
      calls.push(url);return {id:'A',asset_id:'source',status:'running',log:'active'};
    },clearTimeout(){},setTimeout(){},refreshControls(){},showProgress(){}
  });
  installPoll(ctx);
  ctx.document.hidden=true;await ctx.poll('A');
  assert.deepEqual(calls,[]);
  ctx.document.hidden=false;await ctx.poll('A');
  assert.deepEqual(calls,['/api/jobs/A']);
});

test('compact cache lookups ignore an old response and skip hidden tabs',async()=>{
  const old=deferred(),calls=[],painted=[],button={};
  const ranges=[{source_start:1,source_end:3}];
  const ctx=vm.createContext({
    state:{mode:'video',epoch:4,asset:{id:'asset'}},document:{hidden:false},clearTimeout,
    videoPlayer:{getSelection:()=>({full:false,start:1,duration:2})},
    settings:()=>({asset_id:'asset'}),paintCoverage:r=>painted.push(r),$:()=>button,
    apiRequest(url,options){
      calls.push([url,JSON.parse(options.body)]);
      return calls.length===1?old.promise:Promise.resolve({ranges,exact:true});
    }
  });
  vm.runInContext('let lookupRevision=0,lookupTimer,lookupAsset,lookupRanges;async function lookup('
    +between(enhancements,'async function lookup(','function settingsChangedHook('),ctx);
  const stale=ctx.lookup();
  await ctx.lookup();
  old.resolve({ranges:[]});await stale;
  ctx.document.hidden=true;await ctx.lookup();
  assert.equal(calls.length,2);
  assert.deepEqual(calls[0],['/api/cache/lookup?compact=1',{asset_id:'asset',job_kind:'clip',clip_start:1,clip_duration:2}]);
  assert.deepEqual(painted,[ranges]);
  assert.match(button.title,/直接复用/);
});

test('a burst of settings saves retains only durable identifiers and the latest draft',()=>{
  const writes=[],timers=new Map();
  const ctx=vm.createContext({
    state:{mode:'video',asset:{id:'source',name:'video'},output:{id:'job',log:'x'.repeat(60000)},selection:{start:1,end:3}},
    sessions:{},options:{},videoPlayer:{source:{currentTime:1}},
    settings:()=>({intensity:ctx.value}),localStorage:{setItem(k,v){writes.push(v)},getItem(){return writes.at(-1)}},
    setTimeout(fn){timers.set(fn,fn);return fn},clearTimeout(fn){timers.delete(fn)}
  });
  vm.runInContext('let sessionReady='+between(history,'let sessionReady=','window.addEventListener')+'sessionReady=true;',ctx);
  for(let i=0;i<100;i++){ctx.value=i;ctx.scheduleSave()}
  assert.equal(writes.length,0);assert.equal(timers.size,1);
  ctx.saveSession();
  assert.equal(timers.size,0);assert.equal(writes.length,1);
  const saved=JSON.parse(writes[0]);
  assert.equal(saved.settings.intensity,99);
  assert.deepEqual(saved.sessions.video.output,{id:'job'});
  assert.equal(ctx.sessions.video.output.log.length,60000);
  ctx.saveSession();assert.equal(writes.length,1);
});

test('live comparison seeks once, then corrects clock drift without pausing the source', () => {
  const p=makePlayer();
  Object.assign(p,{fps:24,playRevision:1,wantPlaying:true,lastCorrection:null});
  Object.assign(p.source,{paused:false,seeking:false});
  let starts=0;
  Object.assign(p.result,{paused:true,play(){starts++;this.paused=false;return Promise.resolve()}});
  p.sync(true);
  assert.ok(p.result.currentTime>=2&&p.result.currentTime<=2.08);
  assert.equal(starts,0);
  const sought=p.result.currentTime;
  p.result.seeking=true;
  p.source.currentTime+=.18;
  p.sync(true);
  assert.equal(starts,0);
  p.result.seeking=false;
  p.source.currentTime+=.08;
  p.sync(true);
  assert.equal(p.result.currentTime,sought,'a slow seek must not trigger a seek loop');
  assert.equal(starts,1);
  assert.ok(p.result.playbackRate>1);
  p.result.currentTime=2.26;
  p.sync();
  assert.ok(p.result.playbackRate>1,'do not retime twice within the same tick');
  p.source.currentTime=10.50;
  p.result.currentTime=2.50;
  p.sync();
  assert.equal(p.result.playbackRate,1);
  p.source.currentTime=10.75;
  p.result.currentTime=2.73;
  p.sync();
  assert.equal(p.result.playbackRate,1,'normal clock jitter needs no rate change');
  assert.equal(starts,1);
  assert.equal(p.source.paused,false);
});

test('a paused sync uses the exact frame only once, even if the decoder rounds to a prior PTS', () => {
  const p=makePlayer();
  let seeks=0;
  Object.defineProperty(p.result,'currentTime',{get:()=>1.96,set:t=>{seeks++;assert.equal(t,2)}});
  p.sync(true);
  p.sync(true);
  assert.equal(seeks,1);
  p.wantPlaying=true;
  p.buffering=true;
  p.sync(true);
  assert.equal(seeks,1);
});

test('late play failure cannot stop a newer playback or invalidate a buffering retry', async () => {
  const p=makePlayer();
  const first=deferred();
  let tries=0;
  Object.assign(p,{fps:24,playRevision:0,wantPlaying:true,paintTransport(){},paintView(){}});
  Object.assign(p.source,{readyState:4,play(){this.paused=false;return ++tries===1?first.promise:Promise.resolve()}});
  Object.assign(p.result,{currentTime:2,paused:false,readyState:2});
  const pending=p.startClock();
  p.buffering=true;p.source.paused=true;
  p.resumeBuffered();
  assert.equal(tries,1);
  p.result.readyState=4;p.resumeBuffered();p.resumeBuffered();
  first.reject(Object.assign(Error('old play interrupted'),{name:'AbortError'}));
  await pending;
  assert.equal(tries,2);
  assert.equal(p.wantPlaying,true);
  assert.equal(p.source.paused,false);
  assert.equal(p.buffering,false);
});

test('leaving comparison while a result buffers immediately releases the source clock', () => {
  const p=makePlayer();
  Object.assign(p,{wantPlaying:true,buffering:true,paintView(){},startClock(){this.source.paused=false}});
  Object.assign(p.source,{readyState:4,duration:21});
  p.result.readyState=1;
  p.setView('original');
  assert.equal(p.source.paused,false);
  assert.equal(p.buffering,false);
});
