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
    state.layers=[];
    const [,style,intensity,local_structure,local_tone,skin,global_tone,protect_skin,protect_highlights,stability]=recipes[scene.value];
    const values={intensity,local_structure,local_tone,skin,global_tone,protect_skin,protect_highlights,
      detail:1,color:scene.value==='animation'?0.65:1,edge_aware:scene.value==='animation'};
    if(state.mode==='video')values.stability=stability;
    applyLook({...values,style});
    $('#preset-status').textContent='配方已应用，重新处理后生效。';
    dialog.close();
    showNotice('已应用「'+scene.selectedOptions[0].textContent+'」，输出尺寸与格式保持不变。');
  };

  const gib=mb=>(mb/1024).toFixed(1)+' GiB';
  const amount=mb=>mb>=1024?gib(mb):mb+' MiB';
  function displayBudget(target,v){
    const stack=v.stack;
    let text='预计显存峰值 '+gib(v.estimated_mb)+(v.total_mb?' / '+gib(v.total_mb):'');
    const details=[v.adapter,...v.stages.map(s=>s.name+' '+amount(s.mb))];
    if(stack){
      const resident=stack.mode==='resident';
      if(resident&&v.warning)text+=' · GPU 常驻可能改为逐层处理，需预留层间临时空间约 '+amount(stack.saved_raw_mb);
      else if(resident)text+=' · GPU 常驻，层间临时文件可省约 '+amount(stack.saved_raw_mb);
      else text+=' · 逐层处理，层间临时文件约 '+amount(stack.raw_mb);
      details.push('按平均帧率估算，每段最多约 '+stack.segment_frames+' 帧（含预热和重叠）。',
        '逐层处理显存峰值约 '+amount(stack.serial_mb)+'，GPU 常驻时约 '+amount(stack.resident_mb)+'。',
        '额外模型缓存约 '+amount(stack.cache_mb)+'。临时文件估算不含分段检查点和成片。',
        stack.checkpoint_mode==='append'?'预计直接追加 MP4，请为成片、单段编码和接缝帧预留空间。':
        stack.checkpoint_mode==='stream'?'预计边增强边编码，请另外为编码片段、接缝帧和成片预留空间。':
          '预计保留无损分段，请另外为整片无损画面和成片预留空间。');
      if(resident)details.push('显存不足或运行库不支持时，会改为逐层处理，需要预留层间临时空间。');
    }
    target.textContent=text+(v.warning?'　'+v.message:'');
    target.title=details.concat(v.message).filter(Boolean).join('\n');
    target.classList.toggle('warning',v.warning);
    target.hidden=false;
  }
  // An uncommitted layer draft must not overwrite the active job estimate.
  function estimator(target,notify){
    let lastKey='',timer;
    return values=>{
      const range=state.mode==='video'&&values?.layers?.length>1?videoPlayer.getSelection():null;
      const clip=range&&!range.full?{job_kind:'clip',clip_start:range.start,clip_duration:range.duration}:null;
      const key=state.asset&&values?JSON.stringify([state.asset.id,values.size,values.layers,values.render_scale,
        values.stability>0,values.motion,values.frame_interpolation,values.codec,values.bit_depth,
        values.motion_vis,values.protect_subtitles,values.frames,values.checkpoint_mode,values.container,
        values.timing_mode,values.segment_seconds,values.warmup_frames,clip]):'';
      if(key===lastKey)return;
      lastKey=key;clearTimeout(timer);
      if(!key){target.hidden=true;return}
      if(!notify&&target.hidden){
        target.hidden=false;target.textContent='正在估算显存和临时空间…';
        target.title='';target.classList.remove('warning');
      }
      timer=setTimeout(async()=>{
        try{
          const v=await apiRequest('/api/vram',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({...values,...clip})});
          if(key!==lastKey)return;
          displayBudget(target,v);
          if(notify&&v.warning&&!state.busy)showNotice(v.message);
          if(dialog.contains(target))dialog.dispatchEvent(new Event('studio-resize'));
        }catch{if(key===lastKey){target.hidden=true;lastKey=''}}
      },350);
    };
  }
  const memory=estimator($('#memory-estimate'),true);
  const draftMemory=estimator($('#layer-estimate'),false);
  function estimateDraft(rows){
    draftMemory(state.mode==='video'&&rows?.length>1?{...settings(),layers:rows,motion_vis:false}:null);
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
    if(state.mode==='video'){
      const control=$('#checkpoint-mode'),hint=StudioCore.checkpointHint(values,state.asset);
      control.querySelector('[value="stream"]').disabled=!hint.enabled;
      const append=control.querySelector('[value="append"]');
      append.disabled=!hint.enabled||values.container!=='mp4';
      if(control.selectedOptions[0]?.disabled)control.value='auto';
      $('#checkpoint-note').textContent=hint.text;
    }
    memory(values);
    const output=currentOutput();
    desiredId=state.mode==='video'&&output?.download&&output.job_kind!=='frame'?output.id:null;
    edited=!!dirty;
    if(jobId!==desiredId&&!running)selectJob();
    else labelSequence();
    window.StudioQuick?.update(values,dirty);
  }
  window.StudioFinish={update,estimateDraft};
  update(settings());
})();
