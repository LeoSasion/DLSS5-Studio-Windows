/* Pure layer protocol and the workbench's real draft/frame boundaries. */
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const web = path.join(__dirname, '..', 'app', 'web');
const read = name => fs.readFileSync(path.join(web, name), 'utf8');
const StudioLayers = require(path.join(web,'layers.js'));
const {normalize,first,equal,summary,fromControls} = StudioLayers;

test('the still-image taper has one decreasing control value per layer',()=>{
  for(let n=2;n<=5;n++){
    const amounts=StudioLayers.tapers[n];
    assert.equal(amounts.length,n);
    assert.equal(amounts.reduce((sum,x)=>sum+Math.round(x*100),0),100);
    assert.ok(amounts.every((x,i)=>x>0&&(!i||x<amounts[i-1])));
  }
});

test('stills distinguish the model controls from the blend and protection controls',()=>{
  const tip=StudioLayers.tip;
  const [layer]=normalize([{}]);
  assert.match(tip(layer,'skin',false),/自动遮罩已关闭/);
  assert.doesNotMatch(tip(layer,'skin',true),/已关闭/);
  assert.match(tip(layer,'protect_skin'),/按颜色/);
  assert.match(tip(layer,'detail'),/下一层/);
  assert.match(tip({...layer,detail:0}),/相同/);
  assert.match(tip(layer,'intensity'),/模型/);
});

test('each recipe is a complete independent sequence of up to five layers', () => {
  const input = [{preset: 1,style: 0}, {preset: 3,render_scale:.5,edge_aware:true}];
  const rows = normalize(input);
  assert.deepEqual(rows[0], {
    preset:1, style:0, intensity:1, local_structure:1, local_tone:1, global_tone:1,
    detail:1, skin:1, color:1, render_scale:1, edge_aware:false, protect_skin:0,
    protect_highlights:0, stability:0
  });
  assert.equal(summary(rows), '2 层 · A → C');
  rows[0].style = 2;
  assert.equal(input[0].style,0);
  assert.equal(normalize(Array(5).fill({})).length,5);
  assert.deepEqual(normalize(Array(6).fill({})),[]);
  assert.deepEqual(normalize([null]),[]);
});

test('home controls only replace first-layer parameters, preserving the model and hidden video stability', () => {
  const [row] = normalize([{preset:3,style:1,render_scale:.75,stability:.55}]);
  const edited = fromControls({style:'电影',preset:'默认',intensity:1.2,hdr:true,size:'720p'},row);
  assert.deepEqual(edited,{...row,style:2,intensity:1.2});
  assert.equal(first([edited]).style,'电影');
  assert.equal('preset' in first([edited]),false);
  assert.equal(fromControls(first([edited]),edited).render_scale,.75);
});

test('draft comparisons ignore only inactive controls and respect ordering and model requests', () => {
  const a = normalize([{preset:1},{preset:2,render_scale:.5}]);
  const b = normalize(a);
  b[0].edge_aware=true;
  b[1].stability=.55;
  assert.ok(equal(a,b));
  assert.ok(!equal(a,b,true));
  b[1].edge_aware=true;
  assert.ok(!equal(a,b));
  assert.ok(!equal(a,[...a].reverse()));
  assert.ok(!equal(a,normalize([{preset:1},{preset:3,render_scale:.5}])));
  assert.ok(!equal(a,undefined));
  assert.ok(equal(undefined,[]));
});

test('history dirtiness compares later layers and distinguishes single-layer requests from legacy mode', () => {
  const product=read('product.js');
  const rows=normalize([{preset:1},{preset:3,render_scale:.75}]);
  const output={settings:{layers:rows,style:'自然'}};
  const context={StudioLayers, state:{asset:{id:'a'},mode:'image'}, currentOutput:()=>output};
  vm.runInNewContext(product.slice(0,product.indexOf('function paintDraft')),context);
  assert.equal(context.resultDirty({layers:normalize(rows)}),false);
  assert.equal(context.resultDirty({layers:[rows[0],{...rows[1],detail:.5}]}),true);
  assert.match(context.settingSummary(output.settings),/2 层 · A → C/);
  output.settings={};
  assert.equal(context.resultDirty({layers:[rows[0]]}),true);
  assert.equal(context.resultDirty({}),false);
});

test('frame capture submits every layer but drops video options', async () => {
  const source=read('studio.js');
  const layers=normalize([{preset:1},{preset:3,render_scale:.75,stability:.45}]);
  let sent;
  const context={
    $:()=>({addEventListener(){},reportValidity:()=>true}), form:{elements:{namedItem:()=>null}},
    state:{mode:'video',asset:{id:'video'}}, settings:()=>({layers,codec:'hevc_nvenc',motion_vis:false}),
    videoPlayer:{canCapture:()=>true,pause(){},captureFrame:async()=>({time:1.25,blob:{}})},
    detachJob(){},refreshControls(){},status(){},showProgress(){},
    FormData:class {append(){}},fetch:async()=>({}),readResponse:async()=>({id:'frame'}),
    submitJob:async payload=>{sent=payload}
  };
  vm.runInNewContext(source.slice(source.indexOf('const frameFields='),source.indexOf("$('#close-notice')")),context);
  await context.renderFrame();
  assert.deepEqual(sent.layers,layers);
  assert.equal(sent.source_asset_id,'video');
  assert.equal(sent.job_kind,'frame');
  assert.equal('codec' in sent,false);
  assert.equal('motion_vis' in sent,false);
});
