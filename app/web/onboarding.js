/* The guide is opt-in. Never change a restored draft when the app starts. */
(() => {
  const names={h264_nvenc:'H.264',hevc_nvenc:'HEVC',av1_nvenc:'AV1'};
  function recommend(options,asset){
    const {hardware,encoder_available:enc={},layer_recipes:recipes=[]}=options;
    if(!hardware?.ready)return null;
    const memory=hardware.vram_mb,large=asset?.width*asset?.height>1920*1080;
    // Conservative starting points, not a guarantee of the memory a job needs.
    const dual=memory>=16*1024&&!large;
    const recipe=recipes.find(r=>r.id===(dual?'split':'half'));
    if(!recipe?.layers?.length)return null;
    const scale=memory>0&&memory<=8192&&large ? .75 : 1;
    const layers=recipe.layers.map(row=>({...row,render_scale:scale}));
    const hdr=['smpte2084','arib-std-b67'].includes(asset?.transfer);
    // Keep HDR on a 10-bit path even without an NVENC session.
    const preferred=hdr?['av1_nvenc','hevc_nvenc']:['h264_nvenc','hevc_nvenc','av1_nvenc'];
    if(!hdr&&options.video_defaults?.windows_build>=22000)preferred.unshift(preferred.pop());
    const codec=preferred.find(key=>enc[key])||(hdr?'av1_svt':'h264_cpu');
    return {layers,codec,description:recipe.name+(scale<1?' · 75% 推理精度':'')};
  }
  if(typeof module!=='undefined'&&module.exports){
    module.exports={recommend};
    return;
  }
  const guide=$('#device-guide'),sample=$('#try-sample'),apply=$('#guide-apply');
  const locked=()=>!sessionReady||state.restoring||state.busy||state.uploading||!!options.storage_warning;
  function refresh(){
    const hardware=state.hardware,video=state.mode==='video';
    sample.disabled=locked();
    sample.title=video?'载入 3 秒湖景短片':'载入湖景样图';
    $('#empty-guide').textContent=hardware?.ready?'查看设备与推荐设置':'查看设备检测结果';
    if(!guide.open)return;
    const memory=hardware?.vram_mb,plan=recommend({...options,hardware},state.asset);
    const encoders=Object.keys(names).filter(key=>options.encoder_available?.[key]).map(key=>names[key]);
    $('#guide-gpu').textContent=(hardware?.gpu_name||'未识别')+(memory?' · '+Number((memory/1024).toFixed(1))+' GB 显存':'');
    $('#guide-driver').textContent=hardware?.driver_version||'未读取到版本';
    const component={rtx30:'30 系组件',rtx40:'40 系组件',rtx50:'50 系组件'}[hardware?.profile];
    $('#guide-runtime').textContent=(component?component+' · ':'')+(hardware?.message||'正在检测本机环境…');
    $('#guide-encoders').textContent=encoders.length?encoders.join(' / ')+' · NVENC':hardware?.ready?'未检测到 NVENC，视频将使用 CPU 编码':'未检测到 NVENC。CPU 编码无法代替 RTX 增强。';
    const warning=options.storage_warning||(!sessionReady?'正在连接处理服务…':
      !plan?'请确认系统使用 RTX 30、40 或 50 系显卡，并检查 NVIDIA 驱动及完整安装包。':
      locked()?'请在当前任务完成后应用推荐设置。':'');
    $('#guide-warning').textContent=warning;
    $('#guide-warning').hidden=!warning;
    apply.disabled=!!warning;
    if(!plan){
      $('#guide-recommendation').textContent='';
      $('#guide-tip').textContent='';
      return;
    }
    const encoder=names[plan.codec]?names[plan.codec]+' 硬编':plan.codec==='av1_svt'?'AV1 软编':'H.264 软编';
    $('#guide-recommendation').textContent='推荐 '+StudioLayers.summary(plan.layers)+' · '+plan.description;
    $('#guide-tip').textContent=(video?'将使用 '+encoder+'、MP4 和自动码率。':'只切换画面配方。')+
      (state.asset?'':'可载入示例体验。')+(video?'先做单帧测试，再处理整段视频。':'点击「开始处理」后，拖动分隔线对比原图。');
  }
  function openGuide(){
    guide.showModal();
    refresh();
  }
  $('#empty-guide').onclick=openGuide;
  $('#preferences-guide').onclick=openGuide;
  $('#guide-close').onclick=()=>guide.close();
  apply.onclick=()=>{
    const plan=recommend({...options,hardware:state.hardware},state.asset);
    if(!plan||locked())return;
    if(state.mode==='video'){
      $('#codec').value=plan.codec;
      $('#quality').value='auto';
      if(!plan.codec.startsWith('h264_'))form.elements.bit_depth.value='10';
      updateCodec();
      $('#container').value='mp4';
      updateAudio();
    }
    state.layers=StudioLayers.normalize(plan.layers);
    form.elements.motion_vis.checked=false;
    applyLook(StudioLayers.first(state.layers));
    guide.close();
    $('#preferences-dialog').close();
    showNotice('已应用 '+plan.description+'，可在「'+state.layers.length+' 层」中逐层调整。');
  };
  sample.onclick=async()=>{
    if(locked()||state.asset)return;
    const mode=state.mode,ext=mode==='video'?'mp4':'png';
    sample.disabled=true;
    try{
      const response=await fetch('/assets/sample-lake.'+ext);
      if(!response.ok)throw new Error();
      const blob=await response.blob();
      if(state.asset||state.mode!==mode||locked())return;
      await upload(new File([blob],'湖景示例.'+ext,{type:blob.type}));
    }catch{
      showNotice('无法读取本地示例，请检查安装包或选择自己的素材。',true);
    }finally{refresh()}
  };
  window.StudioGuide={refresh};
})();
