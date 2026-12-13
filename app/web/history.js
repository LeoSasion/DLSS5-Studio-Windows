/* Durable server records plus a small per-browser workbench snapshot. */
let sessionReady=false;
const sessionKey='dlss-session-v2';
// Keep the unacknowledged request independent of the shared workspace snapshot.
// The tab record survives reloads; the snapshot covers closing and reopening Studio.
const pendingKey='dlss-foreground-pending-v1';
function readPending(){
  try{return JSON.parse(sessionStorage.getItem(pendingKey)||'null')}catch{return null}
}
function rememberPending(payload){
  try{sessionStorage.setItem(pendingKey,JSON.stringify({payload,jobContext:state.jobContext}))}catch{}
}
function forgetPending(payload){
  if(readPending()?.payload?.request_id===payload.request_id)try{sessionStorage.removeItem(pendingKey)}catch{}
}
// Keep live objects in memory; restoreSession re-reads the current server records
// by ID. Never serialize logs, frame coverage or runtime metadata during a drag.
function snapshot(record){
  if(!record?.asset)return null;
  const {asset,output,framePreview,selection}=record;
  return {asset:{id:asset.id,name:asset.name},selection,
    output:output?{id:output.id}:null,
    framePreview:framePreview?{job:{id:framePreview.job.id}}:null};
}
let saveTimer;
function scheduleSave(){
  clearTimeout(saveTimer);
  saveTimer=setTimeout(saveSession,160);
}
function saveSession(){
  clearTimeout(saveTimer);
  if(!sessionReady||state.restoring||options.storage_warning)return;
  sessions[state.mode]={asset:state.asset,output:state.output,framePreview:state.framePreview,selection:state.selection};
  try{
    const serialized=JSON.stringify({mode:state.mode,sessions:{video:snapshot(sessions.video),image:snapshot(sessions.image)},
      job:state.job,busy:state.busy,jobKind:state.jobKind,jobContext:state.jobContext,pendingPayload:state.pendingPayload,
      view:state.view,time:videoPlayer.pendingSourceTime??videoPlayer.source.currentTime,exportDefaultsVersion:1,settings:state.asset||state.layers?.length?settings():null});
    if(localStorage.getItem(sessionKey)!==serialized)localStorage.setItem(sessionKey,serialized);
  }catch{}
}
window.addEventListener('pagehide',saveSession);
document.addEventListener('visibilitychange',()=>{if(document.hidden)saveSession()});
document.querySelector('.brand').addEventListener('click',event=>event.preventDefault());

function applySettings(values){
  if(!values)return;
  values={edge_aware:false,protect_subtitles:false,protect_region:[],protect_skin:0,protect_highlights:0,stability:0,render_scale:1,timing_mode:'preserve',checkpoint_mode:'auto',preserve_media:true,frame_interpolation:false,...values};
  state.layers=values.layers?.length?StudioLayers.normalize(values.layers):[];
  if(state.layers.length)values={...values,...StudioLayers.first(state.layers)};
  // Change the codec first, then restore its dependent container/quality fields.
  if(values.codec&&[...$('#codec').options].some(o=>o.value===values.codec&&!o.disabled))$('#codec').value=values.codec;
  updateCodec();
  if(values.container&&[...$('#container').options].some(o=>o.value===values.container))$('#container').value=values.container;
  form.elements.preserve_media.checked=!!values.preserve_media;
  updateAudio();
  for(const control of form.elements){
    if(!control.name||!(control.name in values)||control.name==='codec')continue;
    if(control.name==='audio')control.value=[...control.options].some(o=>o.value===values.audio&&!o.disabled)?values.audio:'auto';
    else if(control.name==='protect_region')control.value=JSON.stringify(values.protect_region||[]);
    else if(control.type==='checkbox')control.checked=!!values[control.name];
    else if(control.tagName!=='SELECT'||[...control.options].some(o=>o.value===String(values[control.name])&&!o.disabled))control.value=values[control.name];
  }
  state.style=values.style||'默认';
  $$('[data-style]').forEach(button=>{const active=button.dataset.style===state.style;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active))});
  $('#intensity-number').value=Math.round(Number($('#intensity').value)*100);
  if(values.codec||'cq' in values||'bitrate_mode' in values){
    const cq=String(values.cq??19);$('#quality').value=values.bitrate_mode==='auto'?'auto':values.bitrate||!['15','19','23','28'].includes(cq)?'custom':cq;
  }
  $$('.advanced-range').forEach(row=>row.querySelector('output').textContent=`${Math.round(Number(row.querySelector('input').value)*100)}%`);
  updateCodec();paintRanges();refreshProduct();
  window.StudioEnhancements?.refresh();
}

async function seekRestoredVideo(time){
  if(state.mode!=='video'||!Number.isFinite(time))return;
  const source=videoPlayer.source,epoch=state.epoch,assetId=state.asset?.id;
  if(source.readyState<1&&videoPlayer.sourcePreparing){videoPlayer.seek(time);return}
  const waitEvent=(name)=>new Promise(resolve=>{
    const done=()=>{clearTimeout(timer);source.removeEventListener(name,done);source.removeEventListener('error',done);resolve()};
    const timer=setTimeout(done,8000);source.addEventListener(name,done,{once:true});source.addEventListener('error',done,{once:true});
  });
  if(source.readyState<1)await waitEvent('loadedmetadata');
  if(epoch!==state.epoch||state.mode!=='video'||assetId!==state.asset?.id||!source.duration||source.error)return;
  videoPlayer.seek(time);
  if(source.seeking)await waitEvent('seeked');
}

async function restoreJob(job){
  const frame=job.job_kind==='frame',asset=frame?job.source_asset:job.asset;
  if(!asset||!StudioCore.belongs(job,asset))throw Error('找不到与任务匹配的原素材，请在最近结果中下载成片。');
  const saved=sessions[asset.kind];
  const prior=state.mode===asset.kind&&state.asset?.id===asset.id?state.output:saved?.asset?.id===asset.id?saved.output:null;
  detachJob();switchMode(asset.kind);const epoch=state.epoch;
  state.asset=asset;state.framePreview=null;state.output=frame?(StudioCore.belongs(prior,asset)?prior:null):job.status==='done'?job:null;
  $('#notice').hidden=true;
  $('#job-log').textContent=[job.message,StudioCore.outputSummary(job),job.log].filter(Boolean).join('\n');
  state.job=job.id;state.jobRecord=job;state.jobKind=job.job_kind||'full';state.jobContext=frame?{source:job.asset.url,time:job.frame_time}:null;
  state.pendingPayload=null;state.selection=job.job_kind==='clip'?{start:job.settings.clip_start,end:job.settings.clip_start+job.settings.clip_duration}:null;applySettings(job.settings);showAsset();
  if(frame){await seekRestoredVideo(job.frame_time);if(!isForeground(job,epoch))return;state.framePreview=job.status==='done'?{job,time:job.frame_time,source:job.asset.url}:null;videoPlayer.setFrame(state.framePreview)}
  if(['queued','running','pausing','cancelling'].includes(job.status)){
    state.busy=true;refreshControls();showProgress(job);schedulePoll(job.id,100);
  }else{
    view(job.status==='done'&&job.preview?(frame?'compare':'result'):'original');
    status(job.status==='done'?'处理完成':job.status==='paused'?'已暂停':job.status==='cancelled'?'已取消':'处理失败',job.status==='error'?'error':'');
    if(job.storage_warning||job.status==='error')showNotice(job.storage_warning||job.message,true);
    else if(job.status==='done'&&!frame)showNotice(completionMessage(job));
    else if(job.status==='paused')showNotice(job.message||'已保存处理进度。',job.phase==='disk_space');
    refreshControls();
  }
  saveSession();
}

async function restoreSession(){
  // Never save a partly restored session when a request fails. init() retries it.
  if(!options.storage_warning)await loadSession();
  state.restoring=false;sessionReady=true;saveSession();
}
async function loadSession(){
  let saved=null;
  try{saved=JSON.parse(localStorage.getItem(sessionKey)||'null')}catch{}
  const pending=readPending();
  const payload=pending?.payload||saved?.pendingPayload;
  if(payload?.asset_id&&payload.request_id){
    const assetId=StudioCore.owner(payload);
    let asset;
    try{asset=await apiRequest(`/api/assets/${assetId}/info`)}
    catch(error){if(error.status!==404)throw error;forgetPending(payload);showNotice('待确认任务的素材已失效，请重新上传。',true)}
    if(asset&&StudioCore.belongs(payload,asset)){
      detachJob();switchMode(asset.kind);state.asset=asset;state.output=null;state.framePreview=null;
      state.selection=payload.job_kind==='clip'?{start:payload.clip_start,end:payload.clip_start+payload.clip_duration}:null;
      state.jobKind=payload.job_kind||'full';state.jobContext=pending?.jobContext||saved?.jobContext;
      applySettings(payload);showAsset();state.busy=true;refreshControls();
      showProgress({message:'正在确认上次提交…'});
      submitJob(payload).catch(error=>{state.busy=false;showNotice(error.message,true);refreshControls();saveSession()});
      return;
    }
  }
  if(saved?.sessions){
      for(const mode of ['image','video']){
        const record=saved.sessions[mode];if(!record?.asset)continue;
        try{
          const asset=await apiRequest(`/api/assets/${record.asset.id}/info`);
          let result=null;
          if(record.output)try{result=await apiRequest(`/api/jobs/${record.output.id}`)}catch(error){if(error.status!==404)throw error}
          const selection=record.selection??(mode==='video'&&saved.scope==='clip'?{start:Number(saved.clipStart)||0,end:(Number(saved.clipStart)||0)+(Number(saved.clipDuration)||3)}:null);
          sessions[mode]={asset,output:result?.status==='done'&&result.job_kind!=='frame'&&StudioCore.belongs(result,asset)?result:null,framePreview:null,selection};
        }catch(error){if(error.status!==404)throw error}
      }
      state.mode=saved.mode==='video'?'video':'image';
      const record=sessions[state.mode];state.asset=record?.asset||null;state.output=record?.output||null;state.selection=record?.selection||null;
      $$('[data-mode]').forEach(button=>{const active=button.dataset.mode===state.mode;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active))});
      $('#video-settings').hidden=state.mode!=='video';$('#file-input').accept=state.mode==='image'?'image/png,image/jpeg,image/webp,image/bmp,image/tiff':'.mp4,.mov,.mkv,.webm,.avi,.m4v';
      // Migrate the old automatic ProRes fallback once; saved presets and versions stay intact.
      let restored=saved.settings;
      if(!saved.exportDefaultsVersion&&!saved.busy&&!saved.pendingPayload&&restored?.codec==='prores'&&(!restored.prores_profile||restored.prores_profile==='hq')&&!restored.bitrate){
        restored={...restored,codec:options.video_defaults.codec,container:'mp4',bitrate_mode:'auto'};
      }
      applySettings(restored);showAsset();
    }
    // Another window's queue belongs in history, never in this foreground.
    if(saved?.job&&state.asset&&saved.job!==state.output?.id){
      try{
        const previous=await apiRequest(`/api/jobs/${saved.job}`);
        if(StudioCore.belongs(previous,state.asset)&&(saved.busy||previous.status==='paused')){
          await restoreJob(previous);return;
        }
      }catch(error){if(error.status!==404)throw error}
    }
    const frame=saved?.sessions?.[state.mode]?.framePreview;
    if(frame?.job&&state.mode==='video'){
      try{
        const previous=await apiRequest(`/api/jobs/${frame.job.id}`);
        if(previous.job_kind==='frame'&&StudioCore.belongs(previous,state.asset)){await restoreJob(previous);return}
      }catch(error){if(error.status!==404)throw error}
    }
    await seekRestoredVideo(saved?.time);
    view(state.output?.preview?(saved?.view||'result'):'original');
    status(state.output?'处理完成':state.asset?'就绪':'等待素材');refreshProduct();
    if(state.output)showNotice(completionMessage(state.output));
}

(() => {
  const dialog=document.createElement('dialog');dialog.className='history-dialog';dialog.id='history-dialog';dialog.setAttribute('aria-labelledby','history-title');
  dialog.innerHTML=`<div class="history-heading"><h2 id="history-title">最近结果</h2><button type="button" class="icon-button history-close" aria-label="关闭最近结果"><img class="icon" src="/assets/icons/x.svg" alt=""></button></div><div class="history-tabs"><button type="button" class="glass-button" data-history-tab="recent" aria-pressed="true">处理记录</button><button type="button" class="glass-button" data-history-tab="cache" aria-pressed="false">缓存管理</button></div><label class="history-filter"><span>按素材查看</span><select id="history-source"><option value="">全部素材</option></select></label><p class="history-message" id="queue-summary" role="status" hidden></p><p class="history-message" id="history-message" role="status"></p><ul class="history-list"></ul><div class="cache-options" hidden><p class="history-message">保留当前结果、满意版本、正在使用的素材和最近一小时上传的素材；默认也保留所有已完成结果。</p><label class="check-row"><input type="checkbox" id="clear-results">同时清理未标记满意的历史结果及其素材</label><p class="history-message" id="cleanup-warning" hidden>清理后无法恢复这些历史结果，请先下载需要保留的文件。</p><p class="history-message" id="cleanup-summary" role="status"></p><ul class="cache-preview" aria-label="待清理项目"></ul><button type="button" class="glass-button" id="cleanup-cache" disabled>清理预览中的文件</button></div><div class="history-footer"><button type="button" class="glass-button" id="history-prev">上一页</button><span id="history-page"></span><button type="button" class="glass-button" id="history-next">下一页</button><button type="button" class="glass-button" id="history-refresh">刷新</button></div>`;
  document.body.append(dialog);
  let tab='recent',page=0,total=0,revision=0,plan=null,cleanupBusy=false;
  const perPage=()=>innerHeight<600?2:3;
  const q=selector=>dialog.querySelector(selector),message=q('#history-message'),list=q('.history-list');
  const size=bytes=>bytes>=1024**3?`${(bytes/1024**3).toFixed(2)} GiB`:bytes>=1024**2?`${(bytes/1024**2).toFixed(1)} MiB`:`${(bytes/1024).toFixed(1)} KiB`;
  const showError=error=>{message.textContent=error.message||'暂时无法读取，请点击刷新重试。';message.classList.add('error')};
  const button=(label,action)=>{const el=document.createElement('button');el.type='button';el.className='glass-button';el.textContent=label;el.onclick=action;return el};
  function cleanupPayload(){
    const records=[...Object.values(sessions),{asset:state.asset,output:state.output,framePreview:state.framePreview,selection:state.selection}].filter(Boolean);
    return {include_results:q('#clear-results').checked,
      keep_asset_ids:records.flatMap(r=>[r.asset?.id,r.framePreview?.job.asset_id]).filter(Boolean),
      keep_job_ids:records.flatMap(r=>[r.output?.id,r.framePreview?.job.id]).filter(Boolean)};
  }
  // Multiple rows can be clicked while details are loading. Honor the most
  // recent choice regardless of the order in which the requests finish.
  let openRevision=0;
  async function openHistoryJob(id,open){
    const request=++openRevision,epoch=state.epoch;
    const current=()=>request===openRevision&&dialog.open&&open.isConnected;
    open.disabled=true;
    try{
      const full=await apiRequest(`/api/jobs/${id}`);
      if(!current()||epoch!==state.epoch||state.uploading||state.restoring||state.busy&&state.job!==id)return;
      await restoreJob(full);
      if(current())dialog.close();
    }catch(error){if(current())showError(error)}
    finally{open.disabled=false}
  }
  async function label(job,values){
    const saved=await apiRequest(`/api/jobs/${job.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(values)});
    Object.assign(job,saved);
  }
  function row(job){
    const item=document.createElement('li');item.className='history-item';
    const image=document.createElement('img');image.className='history-thumb';image.loading='lazy';image.alt='';
    image.src=job.thumbnail||(job.asset?.kind==='image'?(job.preview||job.asset.url):'/assets/icons/image.svg');
    image.onerror=()=>{image.onerror=null;image.src='/assets/icons/image.svg'};
    const content=document.createElement('div'),name=document.createElement('strong'),meta=document.createElement('p'),summary=document.createElement('p');
    const source=(job.source_asset||job.asset)?.name||'素材已清理';
    name.textContent=job.name||source;name.title=name.textContent;
    const labels={done:'已完成',error:'失败',cancelled:'已取消',running:'处理中',queued:'等待处理',pausing:'保存暂停点',paused:'已暂停',cancelling:'取消中'};
    const kind=job.job_kind==='frame'?`单帧 ${StudioVideoPlayer.formatTime(job.frame_time)}`:job.job_kind==='clip'?`片段 ${StudioVideoPlayer.formatTime(job.clip_start)} · ${job.settings.clip_duration} 秒`:job.asset?.kind==='video'?'视频':'图片';
    meta.textContent=`${job.name?source+' · ':''}${labels[job.status]||job.status}${job.cache_hit?' · 已复用结果':''}${job.queue_position?` · 第 ${job.queue_position} 个`:''} · ${kind} · ${new Date(job.created_at*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})}${job.width?` · ${job.width} × ${job.height}`:''}`;
    summary.textContent=[settingSummary(job.settings),StudioCore.outputSummary(job),job.storage_warning].filter(Boolean).join(' · ');content.append(name,meta,summary);item.append(image,content);
    const actions=document.createElement('div');actions.className='history-actions';
    const open=button('打开素材',()=>openHistoryJob(job.id,open));
    open.disabled=state.busy&&state.job!==job.id||state.uploading||state.restoring;actions.append(open);
    if(!options.storage_warning&&['queued','running','pausing','paused'].includes(job.status)){
      const paused=job.status==='paused';
      if(paused||job.status==='queued'||job.asset?.kind==='video'){
        const toggle=button(paused?'后台继续':'暂停',async()=>{
          toggle.disabled=true;
          const epoch=state.epoch;
          try{
            const saved=await apiRequest(`/api/jobs/${job.id}/${paused?'resume':'pause'}`,{method:'POST'});
            if(isForeground(saved,epoch)){
              if(paused){detachJob();status('已转入后台');refreshControls();saveSession()}
              else{showProgress(saved);schedulePoll(job.id,100)}
            }
            if(paused)showNotice(`${source} 已在后台继续，可在最近结果中查看。`);
            await render();
          }catch(error){showError(error)}finally{toggle.disabled=false}
        });
        toggle.disabled=job.status==='pausing'||paused&&job.resumable===false;
        if(paused&&job.resumable===false)toggle.title='运行环境已变化，请创建新的处理任务';actions.append(toggle);
      }
      actions.append(button('取消',async()=>{try{await apiRequest(`/api/jobs/${job.id}/cancel`,{method:'POST'});if(isForeground(job,state.epoch))schedulePoll(job.id,100);await render()}catch(error){showError(error)}}));
    }
    if(job.download){const download=document.createElement('a');download.className='glass-button';download.textContent='下载';download.href=job.download;download.setAttribute('download','');actions.append(download)}
    const reuse=button('复用设置',()=>{applySettings(job.settings);settingsChanged();dialog.close();showNotice('已载入此版本的设置，重新处理后生效。')});reuse.disabled=state.busy||state.uploading;actions.append(reuse);
    const favorite=button(job.favorite?'已标满意':'标为满意',async()=>{favorite.disabled=true;try{await label(job,{favorite:!job.favorite});refreshLabel()}catch(error){showError(error)}finally{favorite.disabled=false}});
    favorite.setAttribute('aria-pressed',String(!!job.favorite));favorite.title='满意版本及其素材不会被缓存清理删除';actions.append(favorite);
    const edit=document.createElement('div');edit.className='history-name';edit.hidden=true;
    const input=document.createElement('input');input.type='text';input.maxLength=80;input.value=job.name||'';input.placeholder='填写版本名称';input.setAttribute('aria-label','版本名称');
    function refreshLabel(){
      name.textContent=job.name||source;name.title=name.textContent;
      favorite.textContent=job.favorite?'已标满意':'标为满意';favorite.setAttribute('aria-pressed',String(job.favorite));
      if(edit.hidden)input.value=job.name||'';
    }
    const save=button('保存名称',async()=>{save.disabled=true;try{await label(job,{name:input.value});edit.hidden=true;refreshLabel()}catch(error){showError(error)}finally{save.disabled=false}});
    const cancel=button('取消',()=>{edit.hidden=true});edit.append(input,save,cancel);
    const rename=button('命名',()=>{edit.hidden=!edit.hidden;if(!edit.hidden)input.focus()});
    favorite.disabled=rename.disabled=!!options.storage_warning;
    actions.append(rename);item.append(actions,edit);return item;
  }
  async function render(){
    const current=++revision;plan=null;message.classList.remove('error');message.textContent='正在读取…';
    list.replaceChildren();q('.cache-preview').replaceChildren();q('#cleanup-cache').disabled=true;
    q('#queue-summary').hidden=true;q('.cache-options').hidden=tab!=='cache';q('.history-filter').hidden=tab!=='recent';
    q('#cleanup-summary').textContent='正在计算清理范围…';
    for(const id of ['history-prev','history-next','history-page'])q('#'+id).hidden=tab==='cache';
    try{
      if(tab==='cache'){
        if(options.storage_warning){message.textContent=options.storage_warning;q('#cleanup-summary').textContent='已暂停清理。';return}
        const payload=cleanupPayload();
        const [stats,preview]=await Promise.all([apiRequest('/api/cache'),apiRequest('/api/cache/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})]);
        if(current!==revision)return;
        plan={...payload,preview_token:preview.preview_token};message.textContent=`素材与结果共占用 ${size(stats.bytes)}。`;
        const c=preview.counts;q('#cleanup-summary').textContent=`预计释放 ${size(preview.bytes)} · 临时目录 ${c.temporary} 个 · 源素材 ${c.asset} 份 · 已完成结果 ${c.result} 份`;
        if(preview.protected_orphans)q('#cleanup-summary').textContent+=` 已保护 ${preview.protected_orphans} 个归属不明的目录，未列入清理范围。`;
        for(const entry of preview.items){const li=document.createElement('li'),text=document.createElement('span'),bytes=document.createElement('span');text.textContent=`${{temporary:'临时文件',asset:'源素材',result:'处理结果'}[entry.kind]} · ${entry.name}`;text.title=entry.id;bytes.textContent=size(entry.bytes);li.append(text,bytes);q('.cache-preview').append(li)}
        q('#cleanup-cache').disabled=cleanupBusy||state.busy||state.uploading||!preview.items.length;
      }else{
        const source=q('#history-source').value;
        const [value,groups]=await Promise.all([apiRequest(`/api/jobs?offset=${page*perPage()}&limit=${perPage()}&source=${encodeURIComponent(source)}`),apiRequest('/api/history/sources')]);
        if(current!==revision)return;total=value.total;
        const active=value.active||[],waiting=active.filter(job=>job.status==='queued').length;
        q('#queue-summary').hidden=!active.length;
        q('#queue-summary').textContent=`${source?'此素材':'当前队列'} · 处理中 ${active.length-waiting} · 等待 ${waiting}`;
        populateSelect(q('#history-source'),[['全部素材',''],...groups.sources.map(s=>[`${s.name} · ${s.count} 个版本`,s.id])],source);
        message.textContent=total?`共 ${total} 个版本。设置可复用，满意版本会保留。`:'还没有处理记录。上传素材并开始处理后，结果会出现在这里。';
        for(const job of value.jobs)list.append(row(job));
        const pages=Math.max(1,Math.ceil(total/perPage()));
        q('#history-page').textContent=`${page+1} / ${pages}`;q('#history-prev').disabled=page===0;q('#history-next').disabled=page+1>=pages;
      }
    }catch(error){if(current===revision)showError(error)}
  }
  // Cheap status-only polling keeps background work visible without replacing the draft.
  const historyButton=$('#history-button');
  const historyLabel=historyButton.querySelector('span');
  const queueLabel=document.createElement('span');
  queueLabel.className='queue-label';
  historyButton.append(queueLabel);
  let healthTimer,checking=false;
  async function queueStatus(){
    if(checking||document.hidden)return;
    checking=true;clearTimeout(healthTimer);
    let delay=10000;
    try{
      const health=await apiRequest('/api/health',{},4000);
      const text=health.busy?(health.queued?`等待 ${health.queued}`:'处理中'):health.paused?`暂停 ${health.paused}`:'';
      const label=text?' · '+text:'';
      const title=`最近结果 · 排队 ${health.queued||0} · 暂停 ${health.paused||0}`;
      if(queueLabel.textContent!==label){
        queueLabel.textContent=label;
        historyButton.setAttribute('aria-label',historyLabel.textContent+label);
      }
      if(historyButton.title!==title)historyButton.title=title;
      if(health.busy)delay=2500;
    }catch{queueLabel.textContent='';historyButton.removeAttribute('aria-label');historyButton.title='队列状态暂时不可用'}
    finally{checking=false;healthTimer=setTimeout(queueStatus,delay)}
  }
  document.addEventListener('visibilitychange',queueStatus);
  window.addEventListener('studio-jobs-changed',queueStatus);
  dialog.addEventListener('close',queueStatus);queueStatus();
  historyButton.onclick=()=>{page=0;dialog.showModal();render()};
  q('.history-close').onclick=()=>dialog.close();q('#history-refresh').onclick=render;
  q('#history-source').onchange=()=>{page=0;render()};
  for(const control of dialog.querySelectorAll('[data-history-tab]'))control.onclick=()=>{tab=control.dataset.historyTab;page=0;dialog.querySelectorAll('[data-history-tab]').forEach(b=>b.setAttribute('aria-pressed',String(b===control)));render()};
  q('#history-prev').onclick=()=>{page--;render()};q('#history-next').onclick=()=>{page++;render()};
  q('#clear-results').onchange=event=>{q('#cleanup-warning').hidden=!event.target.checked;render()};
  q('#cleanup-cache').onclick=async()=>{
    if(!plan||cleanupBusy||state.busy||state.uploading)return;
    cleanupBusy=true;q('#cleanup-cache').disabled=true;q('#clear-results').disabled=true;
    try{const result=await apiRequest('/api/cache/cleanup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(plan)},60000);await render();message.textContent+=` 已释放 ${size(result.freed_bytes)}${result.skipped?`，${result.skipped} 个占用中的目录未清理`:''}。`}
    catch(error){await render();showError(error)}finally{cleanupBusy=false;q('#clear-results').disabled=false}
  };
  let timer;window.addEventListener('resize',()=>{clearTimeout(timer);timer=setTimeout(()=>{if(dialog.open){page=0;render()}},150)});
})();
