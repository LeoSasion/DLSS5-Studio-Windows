const test=require('node:test');
const assert=require('node:assert/strict');
const {recommend}=require('../app/web/onboarding.js');

const options={
  hardware:{ready:true,vram_mb:16384},
  encoder_available:{h264_nvenc:true,av1_nvenc:true,hevc_nvenc:true},
  video_defaults:{windows_build:22000},
  layer_recipes:[
    {id:'half',layers:[{preset:2,render_scale:1}]},
    {id:'split',layers:[{preset:2},{preset:2}]}
  ]
};
const uhd={width:3840,height:2160};

test('the guide waits for a supported GPU and a valid layer recipe',()=>{
  assert.equal(recommend({...options,hardware:{ready:false}}),null);
  assert.equal(recommend({...options,layer_recipes:[]}),null);
});

test('suggest two layers for smaller sources on a 16 GiB card, prefer single for UHD',()=>{
  const plan=recommend(options,{width:1920,height:1080});
  assert.equal(plan.layers.length,2);
  assert.equal(plan.codec,'av1_nvenc');
  assert.equal(recommend(options,uhd).layers.length,1);
  const small=recommend({...options,hardware:{ready:true,vram_mb:8192}},uhd);
  assert.deepEqual(small.layers,[{preset:2,render_scale:.75}]);
  assert.equal(options.layer_recipes[0].layers[0].render_scale,1);
});

test('choose available encoders and avoid 8-bit H.264 for HDR',()=>{
  const old={...options,video_defaults:{windows_build:19045},encoder_available:{h264_nvenc:true,hevc_nvenc:true}};
  assert.equal(recommend(old).codec,'h264_nvenc');
  assert.equal(recommend(old,{transfer:'smpte2084'}).codec,'hevc_nvenc');
  assert.equal(recommend({...old,encoder_available:{}},{transfer:'arib-std-b67'}).codec,'av1_svt');
  assert.equal(recommend({...old,encoder_available:{}}).codec,'h264_cpu');
});
