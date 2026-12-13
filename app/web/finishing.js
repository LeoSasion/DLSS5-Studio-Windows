/* Display-only tools always operate on a specific, completed job. */
(() => {
  const dialog=$('#settings-dialog');
  function preference(id,key,onChange){
    const input=$(id);
    try{input.checked=localStorage.getItem(key)!=='off'}catch{}
    input.onchange=()=>{
      try{localStorage.setItem(key,input.checked?'on':'off')}
      catch{$('#preferences-warning').hidden=false}
      onChange(input.checked);
    };
    onChange(input.checked);
  }
  async function proxy(){
    const job=state.output;
    if(state.mode!=='video'||!job?.preview||state.framePreview)return null;
    const data=await apiRequest('/api/jobs/'+job.id+'/playback',{method:'POST'},900000);
    return state.output?.id===job.id&&$('#smooth-playback').checked?data.url:null;
  }
  videoPlayer.proxyChanged=enabled=>{$('#proxy-label').hidden=!enabled};
  preference('#smooth-playback','dlss-playback',enabled=>{
    videoPlayer.requestPlaybackProxy=enabled?proxy:null;
    if(!enabled&&videoPlayer.proxyActive)videoPlayer.usePlaybackProxy(false);
    if(videoPlayer.proxy&&!enabled)Object.assign(videoPlayer.proxy,{url:null,status:'idle'});
    if(enabled&&videoPlayer.proxy?.status==='unavailable')videoPlayer.proxy.status='idle';
  });
  preference('#quick-enabled','dlss-quick',()=>window.StudioQuick?.update());

  const copy=$('#copy-preview');
  copy.onclick=async()=>{
    const epoch=state.epoch;
    copy.disabled=true;
    try{
      const message=await videoPlayer.copyPreview(state.view);
      if(epoch===state.epoch)showNotice(message);
    }catch(error){if(epoch===state.epoch)showNotice(error.message,true)}
    finally{copy.disabled=false}
  };
  document.addEventListener('keydown',event=>{
    if(!event.ctrlKey||!event.shiftKey||event.altKey||event.code!=='KeyC'||copy.hidden||
       document.querySelector('dialog[open]')||event.target.closest('input,textarea,[contenteditable]'))return;
    event.preventDefault();if(!event.repeat)copy.click();
  });

  // The recipes change only enhancement controls. Geometry, codec, range and
  // saved personal presets stay independent of this selection.
  const recipes={
    portrait:['自然风格，保留肤色和高光。视频使用 55% 时序稳定。','自然',1,1,1,1,1,.45,.95,.55],
    film:['电影风格，减轻局部对比和高光变化。视频使用 40% 时序稳定。','电影',.85,.9,.85,1,.85,.25,.8,.4],
    animation:['默认风格，强调线条，降低色彩偏移。低比例 SDR 推理启用边缘重建。','默认',.9,1.15,.8,.7,.9,0,.3,.2]
  };
  const scene=$('#scene-recipe'),apply=$('#scene-apply');
  scene.onchange=()=>{
    const hint=$('#scene-description');
    apply.hidden=hint.hidden=!recipes[scene.value];
    hint.textContent=recipes[scene.value]?.[0]||'';
  };
  apply.onclick=()=>{
    if(!recipes[scene.value]||state.busy)return;
    const [,style,intensity,local_structure,local_tone,skin,global_tone,protect_skin,protect_highlights,stability]=recipes[scene.value];
    const values={intensity,local_structure,local_tone,skin,global_tone,protect_skin,protect_highlights,
      detail:1,color:scene.value==='animation'?0.65:1,edge_aware:scene.value==='animation'};
    if(state.mode==='video')values.stability=stability;
    for(const [key,value] of Object.entries(values)){
      const control=form.elements[key];
      if(control.type==='checkbox')control.checked=value;
      else control.value=value;
      const output=control.closest('.advanced-range')?.querySelector('output');
      if(output)output.textContent=Math.round(value*100)+'%';
    }
    $('#intensity-number').value=Math.round(intensity*100);
    state.style=style;
    for(const button of $$('[data-style]')){
      const active=button.dataset.style===style;
      button.classList.toggle('active',active);
      button.setAttribute('aria-pressed',String(active));
    }
    paintRanges();
    settingsChanged();
    $('#preset-status').textContent='配方已应用，重新处理后生效。';
    dialog.close();
    showNotice('已应用「'+scene.selectedOptions[0].textContent+'」，输出尺寸与格式保持不变。');
  };

  let estimateKey='',estimateTimer;
  const estimate=$('#memory-estimate');
  function memory(values){
    const key=JSON.stringify([state.asset?.id,values.size,values.render_scale,values.stability>0,
      values.motion,values.frame_interpolation,values.codec,values.bit_depth,values.motion_vis]);
    if(key===estimateKey)return;
    estimateKey=key;clearTimeout(estimateTimer);
    if(!state.asset){estimate.hidden=true;return}
    estimateTimer=setTimeout(async()=>{
      try{
        const v=await apiRequest('/api/vram',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(values)});
        if(key!==estimateKey)return;
        const gb=n=>(n/1024).toFixed(1)+' GB';
        estimate.textContent='预计显存峰值 '+gb(v.estimated_mb)+(v.total_mb?' / '+gb(v.total_mb):'')+(v.warning?'　'+v.message:'');
        estimate.title=[v.adapter,...v.stages.map(s=>s.name+' '+gb(s.mb)),v.message].filter(Boolean).join('\n');
        estimate.classList.toggle('warning',v.warning);
        estimate.hidden=false;
        if(v.warning&&!state.busy)showNotice(v.message);
        if(dialog.contains(estimate))dialog.dispatchEvent(new Event('studio-resize'));
      }catch{if(key===estimateKey){estimate.hidden=true;estimateKey=''}}
    },350);
  }

  const panel=$('#sequence-panel'),sequenceStart=$('#sequence-export'),sequenceStop=$('#sequence-stop');
  const depth=$('#sequence-depth'),save=$('#sequence-save'),progress=$('#sequence-state');
  let jobId,version=0,poll,running=false,desiredId,edited=false;
  function labelSequence(){
    const scope=$('#sequence-scope');
    scope.textContent=running&&desiredId!==jobId?'正在导出上一条视频，可在此取消。':
      edited?'使用已完成的成片，不含未应用的设置。':'从成片提取，包含逐帧时间戳。';
  }
  function progressFor(data){
    running=['running','cancelling'].includes(data.status);
    labelSequence();
    sequenceStart.disabled=depth.disabled=running;
    sequenceStop.hidden=!running;
    sequenceStop.disabled=data.status==='cancelling';
    save.hidden=!data.download;
    if(data.download){
      save.href=data.download;
      save.textContent='下载 '+data.bit_depth+' 位 ZIP';
    }else save.removeAttribute('href');
    progress.textContent=[data.message||'',data.total?data.frames+' / '+data.total+' 帧':'',
      data.bit_depth?data.bit_depth+' 位':'',data.reused?'已复用 '+data.reused+' 帧':''].filter(Boolean).join(' · ');
    return running;
  }
  async function sequence(action){
    if(!jobId)return;
    const ticket=++version;
    clearTimeout(poll);
    const write=action&&action!=='restore';
    if(write){
      running=true;
      sequenceStart.disabled=sequenceStop.disabled=depth.disabled=true;
      save.hidden=true;save.removeAttribute('href');
    }
    try{
      const url='/api/jobs/'+jobId+'/sequence'+(action==='start'?'?depth='+depth.value:action==='stop'?'/cancel':'');
      const data=await apiRequest(url,write?{method:'POST'}:{});
      if(version!==ticket)return;
      if(progressFor(data))poll=setTimeout(()=>sequence(),700);
      else{
        if(data.status==='done'&&action!=='restore'&&(!dialog.open||!dialog.contains(panel)))showNotice('PNG 序列已就绪，可在该成片的视频导出设置中下载。');
        if(jobId!==desiredId)selectJob();
      }
    }catch(error){
      if(version===ticket){
        progressFor({status:'error',message:error.message});
        if(jobId!==desiredId)selectJob();
      }
    }
  }
  function selectJob(){
    ++version;clearTimeout(poll);jobId=desiredId;panel.hidden=!jobId;
    progressFor({status:'idle'});
    if(jobId)sequence('restore');
  }
  sequenceStart.onclick=()=>sequence('start');
  sequenceStop.onclick=()=>sequence('stop');
  function update(values,dirty){
    copy.hidden=!state.asset;
    for(const control of [$('#scene-apply'),$('#scene-recipe')])control.disabled=state.busy||state.uploading||state.restoring;
    memory(values);
    const output=currentOutput();
    desiredId=state.mode==='video'&&output?.download&&output.job_kind!=='frame'?output.id:null;
    edited=!!dirty;
    if(jobId!==desiredId&&!running)selectJob();
    else labelSequence();
    window.StudioQuick?.update(values,dirty);
  }
  window.StudioFinish={update};
  update(settings());
})();
