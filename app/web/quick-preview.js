/* A paused display estimate. Never used for export, clipboard or model cache. */
(() => {
  const layer=document.createElement('canvas'),label=$('#quick-label');
  layer.id='quick-layer';layer.hidden=true;layer.setAttribute('aria-hidden','true');
  $('#image-stage .enhanced').append(layer);
  let gl,program,textures=[],current='',pending='',revision=0,draw=0,retire;
  const uniforms={};
  const shaderSource=`#version 300 es
precision highp float;
in vec2 uv;
out vec4 pixel;
uniform sampler2D original,enhanced;
uniform vec4 before,after,oldBox,newBox;
float luma(vec3 v){return dot(v,vec3(.2126,.7152,.0722));}
vec3 linearRGB(vec3 s){return mix(s/12.92,pow((s+.055)/1.055,vec3(2.4)),step(.04045,s));}
vec3 encode(vec3 v){
  v=clamp(v,0.,1.);
  return mix(v*12.92,1.055*pow(v,vec3(1./2.4))-.055,step(.0031308,v));
}
float protection(vec4 box,vec2 masks,vec4 params){
  vec2 edge=max(box.xy-uv,uv-box.xy-box.zw);
  float locked=box.z>0.?1.-smoothstep(0.,.0125,max(edge.x,edge.y)):0.;
  return max(locked,max(masks.x*params.z,masks.y*params.w));
}
void main(){
  vec4 a=texture(original,uv),b=texture(enhanced,uv);
  vec3 base=linearRGB(a.rgb),delta=linearRGB(b.rgb)-base;
  float cb=.5+dot(a.rgb,vec3(-.168736,-.331264,.5));
  float cr=.5+dot(a.rgb,vec3(.5,-.418688,-.081312));
  float skin=smoothstep(.30,.34,cb)*(1.-smoothstep(.48,.52,cb))*smoothstep(.51,.55,cr)
    *(1.-smoothstep(.68,.73,cr))*smoothstep(.03,.10,dot(a.rgb,vec3(.299,.587,.114)));
  vec2 masks=vec2(skin,smoothstep(.65,.95,luma(base)));
  float oldMix=before.x*(1.-protection(oldBox,masks,before));
  float newMix=after.x*(1.-protection(newBox,masks,after));
  vec3 tone=base*luma(delta)/max(luma(base),.00001);
  vec3 edit=tone+(delta-tone)*min(4.,after.y/max(before.y,.0001));
  // An already protected pixel has no recoverable edit. Limit amplification
  // of compression noise near a feathered edge.
  pixel=vec4(encode(base+(oldMix<.01?vec3(0.):edit*min(4.,newMix/oldMix))),b.a);
}`;
  function init(){
    if(program)return;
    gl=layer.getContext('webgl2',{alpha:true,premultipliedAlpha:false,antialias:false,depth:false,preserveDrawingBuffer:true});
    if(!gl||gl.isContextLost())throw Error('WebGL2');
    const p=gl.createProgram();
    function add(type,code){
      const shader=gl.createShader(type);
      gl.shaderSource(shader,code);gl.compileShader(shader);
      gl.attachShader(p,shader);gl.deleteShader(shader);
    }
    add(gl.VERTEX_SHADER,`#version 300 es
out vec2 uv;
void main(){
  vec2 point=vec2((gl_VertexID<<1)&2,gl_VertexID&2);
  uv=vec2(point.x,1.-point.y);gl_Position=vec4(point*2.-1.,0.,1.);
}`);
    add(gl.FRAGMENT_SHADER,shaderSource);
    gl.linkProgram(p);
    if(!gl.getProgramParameter(p,gl.LINK_STATUS)){gl.deleteProgram(p);throw Error('shader')}
    program=p;gl.useProgram(p);
    for(const key of ['before','after','oldBox','newBox'])uniforms[key]=gl.getUniformLocation(p,key);
    for(const [i,key] of ['original','enhanced'].entries()){
      gl.uniform1i(gl.getUniformLocation(p,key),i);
      const tex=gl.createTexture();textures.push(tex);
      gl.activeTexture(gl.TEXTURE0+i);gl.bindTexture(gl.TEXTURE_2D,tex);
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
    }
  }
  function cachePair(source,result){
    init();
    const w=result.videoWidth||result.naturalWidth,h=result.videoHeight||result.naturalHeight;
    const scale=Math.min(1,1920/Math.max(w,h),1080/Math.min(w,h));
    layer.width=Math.max(1,Math.round(w*scale));layer.height=Math.max(1,Math.round(h*scale));
    gl.viewport(0,0,layer.width,layer.height);
    let staging;
    for(const [i,node] of [source,result].entries()){
      // Upload small sources directly so that native resolution and paused
      // videos do not need a second intermediate full-frame canvas.
      let image=node;
      const width=node.videoWidth||node.naturalWidth,height=node.videoHeight||node.naturalHeight;
      if(width>1920||height>1920||width*height>1920*1080){
        staging??=document.createElement('canvas');
        staging.width=layer.width;staging.height=layer.height;
        staging.getContext('2d').drawImage(node,0,0,layer.width,layer.height);
        image=staging;
      }
      gl.activeTexture(gl.TEXTURE0+i);
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,image);
    }
    if(staging)staging.width=staging.height=1;
    if(gl.getError()!==gl.NO_ERROR)throw Error('texture upload');
    result.parentNode.append(layer);
  }
  function release(){
    if(program){
      textures.forEach(texture=>gl.deleteTexture(texture));
      gl.deleteProgram(program);program=null;textures=[];
    }
    layer.width=layer.height=1;current='';
  }
  function hide(){
    revision++;pending='';current='';
    layer.hidden=label.hidden=true;
    if(program&&!retire)retire=setTimeout(()=>{retire=null;release()},15000);
  }
  function params(v){return [v.detail??1,v.color??1,v.protect_skin||0,v.protect_highlights||0]}
  function box(v){return v.protect_region?.length===4?v.protect_region:[0,0,0,0]}
  const fixed=['size','style','intensity','local_structure','local_tone','skin','global_tone','ui_correction','auto_mask','hdr','render_scale','edge_aware'];
  function usable(job,values){
    if(values.layers?.length||job?.settings?.layers?.length)return false;
    if(!job?.settings||!hasPreview()||state.view==='original'||state.busy||state.restoring||state.uploading||
      document.hidden||!$('#quick-enabled').checked||$('.canvas-panel').classList.contains('difference-on'))return false;
    const prev=job.settings;
    if(prev.hdr||prev.motion_vis||values.motion_vis||
       ['smpte2084','arib-std-b67'].includes(state.asset.transfer))return false;
    const live=state.mode==='video'&&!state.framePreview;
    if(live&&(!videoPlayer.source.paused||videoPlayer.wantPlaying||videoPlayer.source.seeking||
      videoPlayer.proxyActive||!videoPlayer.usingResult()))return false;
    const keys=live?[...fixed,'motion','motion_engine','stability','protect_subtitles','frame_interpolation']:fixed;
    if(keys.some(k=>values[k]!==undefined&&values[k]!== (prev[k]??(k==='render_scale'?1:k==='stability'?0:false))))return false;
    if(!prev.detail||values.detail>prev.detail*4||values.color>prev.color*4)return false;
    if(prev.protect_region?.length&&JSON.stringify(box(prev))!==JSON.stringify(box(values)))return false;
    if(['protect_skin','protect_highlights'].some(k=>prev[k]>.95&&values[k]<prev[k]))return false;
    return JSON.stringify([params(prev),box(prev)])!==JSON.stringify([params(values),box(values)]);
  }
  async function paint(){
    draw=0;
    const job=currentOutput(),values=settings();
    if(!usable(job,values)){hide();return}
    const key=[job.id,state.epoch,videoPlayer.source.currentTime].join('/');
    if(key!==current){
      if(key===pending)return;
      hide();pending=key;
      const ticket=revision;
      try{
        const {source,result}=await videoPlayer.previewPair();
        if(ticket!==revision)return;
        if(job.id!==currentOutput()?.id){hide();return}
        if(!usable(job,settings())){hide();return}
        cachePair(source,result);
        current=key;pending='';
      }catch{
        if(ticket===revision){
          hide();
          if(gl===null||gl?.isContextLost())showNotice('即时预览不可用，重新处理可查看完整效果。');
        }
        return;
      }
    }
    clearTimeout(retire);retire=null;
    const latest=settings();
    gl.uniform4fv(uniforms.before,params(job.settings));gl.uniform4fv(uniforms.after,params(latest));
    gl.uniform4fv(uniforms.oldBox,box(job.settings));gl.uniform4fv(uniforms.newBox,box(latest));
    const slider=$(state.mode==='video'?'#video-compare-slider':'#compare-slider');
    layer.style.clipPath=state.view==='compare'?'inset(0 0 0 '+slider.value+'%)':'none';
    gl.drawArrays(gl.TRIANGLES,0,3);
    layer.hidden=label.hidden=false;
  }
  function update(){
    if(!current&&!pending&&(!currentOutput()||state.busy||state.view==='original'))return;
    if(!draw)draw=requestAnimationFrame(paint);
  }
  for(const event of ['play','seeking','emptied'])videoPlayer.source.addEventListener(event,hide);
  videoPlayer.result.addEventListener('emptied',hide);
  for(const event of ['seeked','pause','loadeddata'])videoPlayer.source.addEventListener(event,update);
  for(const el of [$('#result-image'),$('#source-image'),$('#video-frame-result'),$('#video-frame-original')])el.addEventListener('load',update);
  for(const slider of [$('#compare-slider'),$('#video-compare-slider')])slider.addEventListener('input',()=>{
    if(!layer.hidden)layer.style.clipPath='inset(0 0 0 '+slider.value+'%)';
  });
  $('#difference-view').addEventListener('click',update);
  document.addEventListener('visibilitychange',()=>{if(document.hidden){hide();release()}else update()});
  layer.addEventListener('webglcontextlost',event=>{event.preventDefault();hide();release()});
  layer.addEventListener('webglcontextrestored',update);
  window.StudioQuick={update};
})();
