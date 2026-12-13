/* Run with node --test tests/stack-budget.cjs. No renderer or browser needed. */
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../app/web/finishing.js'),'utf8');
const code=source.slice(source.indexOf('  const gib='),source.indexOf("  const panel=$('#sequence-panel')"));

function fixture(){
  const element=()=>({hidden:true,classList:{toggle(){},remove(){}}});
  const nodes={'#layer-estimate':element(),'#memory-estimate':element()};
  const values={asset_id:'test',layers:[{detail:1},{detail:1}],motion_vis:false};
  const requests=[],timers=new Map(),state={mode:'video',asset:{id:'test'}};
  const ctx={state,$:key=>nodes[key],dialog:{contains:()=>false},
    videoPlayer:{getSelection:()=>ctx.range},range:{full:true},
    settings:()=>values,setTimeout:fn=>{timers.set(fn,fn);return fn},clearTimeout:fn=>timers.delete(fn),
    apiRequest:(_,options)=>new Promise(resolve=>requests.push({body:JSON.parse(options.body),resolve}))};
  vm.runInNewContext(code+'\nthis.active=memory;',ctx);
  return {ctx,values,requests,main:nodes['#memory-estimate'],draft:nodes['#layer-estimate'],
    flush(){const pending=[...timers.keys()];timers.clear();return Promise.all(pending.map(fn=>fn()))}};
}

function budget(mode='resident',warning=false){
  return {estimated_mb:2048,total_mb:4096,warning,stages:[],message:'按阶段估算',
    stack:{mode,segment_frames:160,saved_raw_mb:3072,raw_mb:1024,cache_mb:60,serial_mb:1024,resident_mb:2048}};
}

test('trims and subtitle toggles refresh the budget without modifying the render payload',async()=>{
  const {ctx,requests,values,main,flush}=fixture();
  ctx.active(values);
  const stale=flush();
  ctx.range={full:false,start:2,duration:.75};
  ctx.active(values);
  const current=flush();
  assert.equal(requests[1].body.job_kind,'clip');
  assert.equal(requests[1].body.clip_start,2);
  assert.equal(requests[1].body.clip_duration,.75);
  assert.equal('job_kind' in values,false);
  requests[1].resolve(budget('serial'));await current;
  requests[0].resolve(budget());await stale;
  assert.match(main.textContent,/逐层处理.*1\.0 GiB/);
  assert.match(main.title,/额外模型缓存约 60 MiB/);
  ctx.active({...values,protect_subtitles:true});
  const changed=flush();
  assert.equal(requests[2].body.protect_subtitles,true);
  requests[2].resolve(budget());await changed;
  assert.match(main.textContent,/常驻.*3\.0 GiB/);
});

test('draft estimates stay isolated, warn about disk fallback and retire on close',async()=>{
  const {ctx,requests,values,main,draft,flush}=fixture();
  ctx.estimateDraft(values.layers);
  const first=flush();
  requests[0].resolve(budget('resident',true));await first;
  assert.equal(main.hidden,true);
  assert.match(draft.textContent,/可能改为逐层处理.*3\.0 GiB/);
  ctx.estimateDraft([{detail:1},{detail:0}]);
  const pending=flush();
  ctx.estimateDraft(null);
  requests[1].resolve(budget('serial'));await pending;
  assert.equal(draft.hidden,true);
  ctx.estimateDraft([{detail:1}]);await flush();
  ctx.state.mode='image';
  ctx.estimateDraft(values.layers);await flush();
  assert.equal(requests.length,2);
});
