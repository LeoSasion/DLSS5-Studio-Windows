// Frame callbacks indicate submission to the compositor. They can also be late
// when JS is busy. Use dropped-frame counters or sustained buffering to
// trigger a proxy, never missing callbacks alone.
class PlaybackMeter {
  constructor(player){
    this.player=player;
    this.reset();
  }
  reset(){
    this.stop();
    this.events={starts:0,waits:0,seeks:0,layoutChanges:0,hidden:0};
    this.tracks=[this.player.source,this.player.result].map(video=>({
      video,intervals:[],index:0,frames:0,dropped:0,skippedCallbacks:0,longest:0
    }));
    this.measuredMs=0;this.maxFrameDelta=0;this.maxClockDelta=0;this.pairs=0;
  }
  stop(){
    if(!this.active)return;
    this.active=false;this.overload=0;
    for(const t of this.tracks){
      if(t.id!=null)t.video.cancelVideoFrameCallback?.(t.id);
      t.id=null;t.last=null;t.quality=null;
    }
  }
  interrupt(reason){
    this.events[reason]++;
    this.stop();
  }
  sample(t,meta){
    const prev=t.last;
    if(prev){
      const gap=meta.expectedDisplayTime-prev.expectedDisplayTime;
      if(gap>0){
        t.intervals[t.index++%600]=gap;
        t.longest=Math.max(t.longest,gap);
      }
      t.skippedCallbacks+=Math.max(0,meta.presentedFrames-prev.presentedFrames-1);
    }
    t.last=meta;
    // Pair only frames submitted for the same display refresh. Comparing the
    // closest PTS without this check inflates skew at mixed frame rates.
    const [a,b]=this.tracks;
    if(a.last&&b.last&&Math.abs(a.last.expectedDisplayTime-b.last.expectedDisplayTime)<2){
      this.maxFrameDelta=Math.max(this.maxFrameDelta,Math.abs(a.last.mediaTime-b.last.mediaTime-this.player.resultOffset)*1000);
      this.pairs++;
    }
  }
  watch(t){
    if(!t.video.requestVideoFrameCallback)return;
    const id=t.video.requestVideoFrameCallback((now,meta)=>{
      if(!this.active||t.id!==id)return;
      if(!this.ready()){this.stop();return}
      this.sample(t,meta);this.watch(t);
    });
    t.id=id;
  }
  ready(){
    const p=this.player;
    return p.visible&&!document.hidden&&p.wantPlaying&&!p.buffering&&p.usingResult()&&
      this.tracks.every(t=>!t.video.paused&&!t.video.seeking&&t.video.readyState>=2);
  }
  tick(now){
    if(!this.ready()){this.stop();return}
    if(!this.active){
      this.active=true;this.started=now;this.checked=now;this.overload=0;
      for(const t of this.tracks){
        t.quality=t.video.getVideoPlaybackQuality?.();
        this.watch(t);
      }
      return;
    }
    if(now-this.started>250){
      const p=this.player;
      this.maxClockDelta=Math.max(this.maxClockDelta,1000*Math.abs(p.source.currentTime-p.result.currentTime-p.resultOffset));
    }
    if(now-this.checked<1000)return;
    this.measuredMs+=now-this.checked;this.checked=now;
    let struggling=false;
    // Chromium can count frames skipped by an occluded element as dropped.
    // Keep those counters in diagnostics, but do not downscale on their own.
    const p=this.player,paired=p.viewport?.classList.contains('paired');
    const split=Number(p.slider?.value??50);
    const showSource=p.view==='compare'&&(paired||split>0);
    const showResult=p.view==='result'||paired||split<100;
    for(const t of this.tracks){
      const q=t.video.getVideoPlaybackQuality?.();
      if(!q||!t.quality)continue;
      const n=q.totalVideoFrames-t.quality.totalVideoFrames,d=q.droppedVideoFrames-t.quality.droppedVideoFrames;
      t.quality=q;
      if(n<0||d<0||d>n)continue;
      t.frames+=n;t.dropped+=d;
      if((t.video===p.source?showSource:showResult)&&n>=10&&d>=2&&d/n>=.05)struggling=true;
    }
    this.overload=struggling?this.overload+1:0;
    if(this.overload===2){this.overload=0;this.player.preparePlaybackProxy()}
  }
  stats(){
    const round=n=>Math.round(n*100)/100;
    const summarize=t=>{
      const a=[...t.intervals].sort((x,y)=>x-y);
      const percentile=q=>a.length?round(a[Math.ceil(a.length*q)-1]):null;
      return {frames:t.video.getVideoPlaybackQuality?t.frames:null,
        dropped:t.video.getVideoPlaybackQuality?t.dropped:null,skippedCallbacks:t.skippedCallbacks,
        intervals:a.length,p95Ms:percentile(.95),p99Ms:percentile(.99),longestMs:t.longest?round(t.longest):null};
    };
    return {source:summarize(this.tracks[0]),result:summarize(this.tracks[1]),qualityWindowMs:round(this.measuredMs),
      alignedSamples:this.pairs,maxPresentedDeltaMs:this.pairs?round(this.maxFrameDelta):null,
      maxClockDeltaMs:round(this.maxClockDelta),interruptions:{...this.events}};
  }
}

/* One source clock drives both videos. Frame previews never replace the source media. */
window.StudioVideoPlayer = class StudioVideoPlayer {
  constructor({onChange,onFrameCleared,onError,onSelectionChange,onViewChange}) {
    this.source=document.querySelector('#video-preview');
    this.still=document.querySelector('#video-source-still');
    this.result=document.querySelector('#video-result');
    this.stage=document.querySelector('#video-stage');
    this.picture=document.querySelector('#video-picture');
    this.viewport=document.querySelector('#video-viewport');
    this.frameOriginal=document.querySelector('#video-frame-original');
    this.frameResult=document.querySelector('#video-frame-result');
    this.slider=document.querySelector('#video-compare-slider');
    this.line=document.querySelector('#video-compare-line');
    this.timeline=document.querySelector('#video-timeline');
    this.track=document.querySelector('.video-track');
    this.trimStart=document.querySelector('#trim-start');
    this.trimEnd=document.querySelector('#trim-end');
    this.selection={start:0,end:null};this.sourceLength=0;this.fps=30;
    this.trimRevision=0;this.trimPending=false;this.vfr=false;
    this.readTimeline=StudioCore.timelineWindow();
    this.playButton=document.querySelector('#video-play');
    this.muteButton=document.querySelector('#video-mute');
    this.loading=document.querySelector('#video-loading');
    this.timeLabel=document.querySelector('#video-time button');
    StudioVideoPlayer.bindTimecode(this.timeLabel,()=>this.pause(),()=>this.sourceTime(),
      ()=>this.sourceDuration(),time=>this.seek(time));
    this.steps=[document.querySelector('#previous-frame'),document.querySelector('#next-frame')];
    this.clearTrim=document.querySelector('#clear-trim');
    this.clearTrim.onclick=()=>{
      this.cancelTrim();this.setSelection(null);this.onSelectionChange(null);this.onChange();
    };
    this.playIcon=this.playButton.querySelector('img');
    this.transportCache={};
    this.onChange=onChange;this.onFrameCleared=onFrameCleared;this.onError=onError;
    this.onSelectionChange=onSelectionChange;this.onViewChange=onViewChange;
    this.view='original';this.frame=null;this.locked=false;this.assetId=null;this.resultUrl=null;
    this.resultOffset=0;this.resultFailed=false;this.sourceFailed=false;this.sourcePreparing=false;this.displayUrl=null;this.pendingSourceTime=null;this.wantPlaying=false;this.buffering=false;this.raf=0;
    this.playRevision=0;this.lastCorrection=null;this.stillTarget=null;
    this.meter=new PlaybackMeter(this);
    document.addEventListener('visibilitychange',()=>{if(document.hidden)this.meter.interrupt('hidden');this.queueStill()});
    this.result.muted=true;
    this.playButton.addEventListener('click',()=>this.wantPlaying||!this.source.paused?this.pause():this.play());
    this.timeline.addEventListener('input',()=>this.seek(Number(this.timeline.value)));
    this.bindSelection(this.trimStart,'start');this.bindSelection(this.trimEnd,'end');
    this.muteButton.addEventListener('click',()=>{this.source.muted=!this.source.muted;this.paintTransport()});
    this.slider.addEventListener('input',()=>this.paintView());
    for(const event of ['loadedmetadata','loadeddata','canplay','durationchange']){
      this.source.addEventListener(event,()=>{if(event==='loadedmetadata'&&this.pendingSourceTime!==null){const target=this.pendingSourceTime;this.pendingSourceTime=null;this.source.currentTime=Math.max(0,Math.min(target,Math.max(0,this.source.duration-.0001)))}this.paint();this.resumeBuffered();this.onChange()});
      this.result.addEventListener(event,()=>{if(this.usingResult()&&this.source.currentTime<this.startTime())this.seek(this.startTime());this.sync(this.source.paused);this.paint();this.resumeBuffered();this.onChange()});
    }
    this.source.addEventListener('play',()=>{
      if(this.source.paused)return;
      if(this.locked){this.pause();return}
      this.clearFrame();this.wantPlaying=true;this.meter.interrupt('starts');this.sync(true);this.tick();this.paintTransport();
    });
    this.source.addEventListener('playing',()=>{if(!this.source.paused){this.sync();this.paint()}});
    this.source.addEventListener('pause',()=>{
      if(!this.source.paused)return;
      this.meter.stop();this.result.pause();cancelAnimationFrame(this.raf);this.raf=0;
      if(!this.buffering){this.wantPlaying=false;this.usePlaybackProxy(false);this.sync(true)}
      this.paintTransport();
    });
    this.source.addEventListener('timeupdate',()=>{this.checkEnd();this.sync();this.paintTransport()});
    this.source.addEventListener('seeking',()=>{this.meter.interrupt('seeks');this.lastStall=null;this.clearFrame();this.sync(true);this.paintTransport();this.onChange()});
    this.result.addEventListener('seeking',()=>{clearTimeout(this.waitTimer);this.waitTimer=0;this.meter.interrupt('seeks')});
    this.source.addEventListener('seeked',()=>{this.sync(true);this.resumeBuffered();this.paintView();this.paintTransport();this.onChange()});
    this.result.addEventListener('seeked',()=>{this.sync(this.source.paused);this.resumeBuffered();this.paintView()});
    this.source.addEventListener('ratechange',()=>{this.lastRateCheck=null;this.sync(true)});
    this.source.addEventListener('volumechange',()=>this.paintTransport());
    this.source.addEventListener('ended',()=>this.pause());
    for(const video of [this.source,this.result])video.addEventListener('waiting',()=>{
      // A queued waiting event may arrive after canplay. A deliberate result
      // seek also emits waiting, but must never freeze the source clock.
      if(!this.wantPlaying||!this.usingResult()||this.buffering||video.readyState>=3||
         video===this.result&&video.seeking)return;
      this.meter.interrupt('waits');
      // A transient result decode gap should not interrupt the original
      // audio or force two decoder restarts. Bound the grace to ~2 frames.
      const stall=()=>{
        if(!this.wantPlaying||this.buffering||!this.usingResult()||video.readyState>=3||video.seeking||this.source.seeking)return;
        if(video===this.result&&!video.paused&&!document.hidden){
          const now=performance.now();
          if(this.lastStall!=null&&now-this.lastStall<6000)this.preparePlaybackProxy();
          this.lastStall=now;
        }
        this.buffering=true;this.source.pause();this.result.pause();this.paint();
      };
      if(video===this.source)stall();
      else if(!this.waitTimer)this.waitTimer=setTimeout(()=>{this.waitTimer=0;stall()},Math.min(100,Math.max(40,2000/this.fps)));
    });
    this.result.addEventListener('canplay',()=>{clearTimeout(this.waitTimer);this.waitTimer=0});
    this.source.addEventListener('error',()=>{
      if(!this.assetId)return;
      if(this.sourcePreparing)return;
      this.sourceFailed=true;this.pause();this.paint();this.onChange();
      this.onError(this.sourcePreviewFailed?'原片显示预览暂不可用，仍可处理并下载结果。':'这个视频暂时无法在浏览器中播放，请使用 H.264 MP4 或 WebM 视频。');
    });
    this.result.addEventListener('error',()=>{
      if(!this.resultUrl)return;
      if(this.proxyActive){
        this.proxy.status='failed';this.proxy.url=null;
        this.usePlaybackProxy(false);
        return;
      }
      this.resultFailed=true;
      if(!this.visible||this.frame)return;
      this.pause();
      if(this.view!=='original')this.onViewChange?.('original');
      this.paint();this.onChange();
      this.onError('增强预览加载失败。可以重新生成预览，或直接下载成片。');
    });
    for(const image of [this.frameOriginal,this.frameResult]){
      image.addEventListener('load',()=>{this.paint();this.onChange()});
      image.addEventListener('error',()=>{
        if(!this.frame)return;
        this.clearFrame();
        this.onError('单帧预览加载失败，请重试或在最近结果中下载此帧。');
      });
    }
    new ResizeObserver(()=>this.fit()).observe(this.picture);
  }
  static bindTimecode(button, pause, position, duration, seek){
    const input=button.nextElementSibling;
    const close=()=>{
      input.hidden=true;
      button.style.visibility='';
      input.setCustomValidity('');
    };
    button.title='点击输入时间跳转';
    button.onclick=()=>{
      if(!duration())return;
      pause();
      input.value=StudioVideoPlayer.formatTime(position());
      button.style.visibility='hidden';
      input.hidden=false;
      input.focus();input.select();
    };
    input.onblur=close;
    input.oninput=()=>input.setCustomValidity('');
    input.onkeydown=event=>{
      event.stopPropagation();
      if(event.isComposing||!['Enter','Escape'].includes(event.key))return;
      event.preventDefault();
      if(event.key==='Enter'){
        const time=StudioCore.parseTimecode(input.value,duration());
        if(time===null){
          input.setCustomValidity('请输入范围内的时间，例如 02:15.500 或 135.5 秒。');
          input.reportValidity();return;
        }
        seek(time);
      }
      close();button.focus({preventScroll:true});
    };
  }
  static formatTime(value){
    value=Number.isFinite(value)?Math.max(0,value):0;
    const ms=Math.floor(value*1000),seconds=Math.floor(ms/1000),minutes=Math.floor(seconds/60);
    return `${String(minutes).padStart(2,'0')}:${String(seconds%60).padStart(2,'0')}.${String(ms%1000).padStart(3,'0')}`;
  }
  static playbackTime(value){
    const total=Math.floor(Number.isFinite(value)?Math.max(0,value):0),hours=Math.floor(total/3600);
    return `${hours?String(hours).padStart(2,'0')+':':''}${String(Math.floor(total/60)%60).padStart(2,'0')}:${String(total%60).padStart(2,'0')}`;
  }
  sourceTime(){return this.pendingSourceTime??this.source.currentTime}
  setSourceProgress(progress){
    const value=Math.max(0,Math.min(99,Math.floor(Number(progress)||0)));
    if(value!==this.previewPercent){this.previewPercent=value;this.paintView()}
  }
  // One in-flight image, one latest intent. Dragging the timeline must not
  // spawn a decoder for every input event or show the previous video's frame.
  queueStill(){
    const url=this.visible&&!document.hidden&&this.sourcePreparing&&this.assetId?
      `/api/assets/${this.assetId}/still?at=${this.sourceTime().toFixed(6)}`:null;
    if(this.stillUrl===url)return;
    this.stillUrl=url;
    clearTimeout(this.stillTimer);
    if(!url||this.stillOwner!==this.assetId)this.still.hidden=true;
    if(!url){
      delete this.picture.dataset.locating;
      if(!this.stillBusy)this.still.removeAttribute('src');
      return;
    }
    this.picture.dataset.locating='正在定位 '+StudioVideoPlayer.formatTime(this.sourceTime());
    this.stillTimer=setTimeout(()=>{this.stillTimer=0;this.loadStill()},160);
  }
  loadStill(){
    if(this.stillBusy||!this.stillUrl)return;
    const url=this.stillUrl;
    this.stillBusy=true;
    this.still.onload=this.still.onerror=event=>{
      this.stillBusy=false;
      this.still.onload=this.still.onerror=null;
      if(!this.stillUrl){this.still.removeAttribute('src');return}
      if(this.stillUrl!==url){if(!this.stillTimer)this.loadStill();return}
      this.still.hidden=event.type!=='load';
      if(this.still.hidden){
        this.picture.dataset.locating='暂时无法显示静帧，可换个时间点';
        return;
      }
      delete this.picture.dataset.locating;
      this.stillOwner=this.assetId;
      this.paintView();this.fit();
    };
    this.still.src=url;
  }
  setSource(asset){
    const url=asset?.preview_url||(asset?.preview_status==='preparing'?null:asset?.url)||null;
    this.sourcePreparing=asset?.preview_status==='preparing';this.sourcePreviewFailed=asset?.preview_status==='failed';
    this.previewPercent=asset?.preview_progress||0;
    if(this.assetId===asset?.id){
      if(this.displayUrl===url)return;
      this.pendingSourceTime=this.pendingSourceTime??this.source.currentTime??0;
      this.pause();this.displayUrl=url;this.sourceFailed=false;
      if(url)this.source.src=url;else this.source.removeAttribute('src');
      this.source.load();this.queueStill();this.paint();return;
    }
    this.cancelTrim();
    this.vfr=!!asset?.variable_frame_rate;
    this.pause();this.assetId=asset?.id||null;this.sourceFailed=false;
    this.sourceLength=Number(asset?.duration)||0;this.fps=Number(asset?.fps)>0?Number(asset.fps):30;
    this.displayUrl=url;this.pendingSourceTime=null;
    this.selection={start:0,end:null};
    this.clearFrame(false);this.setResult(null);
    if(url)this.source.src=url;else this.source.removeAttribute('src');
    this.source.load();this.queueStill();this.paint();
  }
  setVisible(visible){this.visible=visible;this.stage.hidden=!visible;this.queueStill();if(!visible){this.pause();this.viewKey=null;this.loading.hidden=true;}else{this.fit();this.paintView()}}
  setResult(url,offset=0,isClip=false){
    this.resultClip=isClip;
    if(this.resultUrl===url&&this.resultOffset===offset&&!this.resultFailed)return;
    this.meter?.reset();
    clearTimeout(this.waitTimer);this.waitTimer=0;
    if(this.proxyActive)this.proxyChanged?.(false);
    this.proxyActive=false;this.proxy={status:'idle',url:null};this.lastStall=null;
    this.exactMapping=null;
    this.lastCorrection=null;this.stillTarget=null;
    this.resultOffset=offset;
    this.result.pause();this.resultUrl=url||null;this.resultFailed=false;
    if(url)this.result.src=url;else this.result.removeAttribute('src');
    this.result.load();this.resumeBuffered();this.paint();
  }
  playbackStats(){
    return {...this.meter.stats(),proxy:this.proxy?.status||'idle',proxyActive:!!this.proxyActive,
      proxySwitches:this.proxy?.switches||0,variableFrameRate:this.vfr,sourceFps:this.fps};
  }
  resultDisplayWidth(){return this.proxy?.width||this.result.videoWidth}
  async preparePlaybackProxy(){
    const proxy=this.proxy;
    if(!this.requestPlaybackProxy||!this.usingResult()||proxy?.status!=='idle'||
       this.result.videoWidth*this.result.videoHeight<=1280*720)return;
    proxy.status='preparing';
    const current=()=>this.proxy===proxy&&proxy.status==='preparing'&&this.requestPlaybackProxy;
    try{
      // The previous job may finish after a new asset or clip has loaded.
      const url=await this.requestPlaybackProxy();
      if(!current())return;
      if(!url||url===this.resultUrl){proxy.status='unavailable';return}
      proxy.url=url;proxy.status='ready';
      if(this.visible&&this.wantPlaying&&!this.source.paused&&!this.source.seeking&&this.usingResult())this.usePlaybackProxy(true);
    }catch{if(current())proxy.status='failed'}
  }
  usePlaybackProxy(enable){
    if(enable===!!this.proxyActive||enable&&!this.proxy?.url)return;
    this.meter.stop();clearTimeout(this.waitTimer);this.waitTimer=0;
    this.proxyActive=enable;
    if(enable){
      this.proxy.switches=(this.proxy.switches||0)+1;
      if(Number.isFinite(this.result.duration))this.proxy.duration=this.result.duration;
      if(this.result.videoWidth&&!this.proxy.width){
        this.proxy.width=this.result.videoWidth;this.proxy.height=this.result.videoHeight;
      }
    }
    this.lastCorrection=null;this.lastRateCheck=null;this.stillTarget=null;
    this.result.pause();
    this.result.src=enable?this.proxy.url:this.resultUrl;
    this.result.load();
    this.proxyChanged?.(enable);
    this.paintView();
  }
  setFrame(frame){
    if(this.frame?.job.id===frame?.job.id)return;
    this.pause();this.frame=frame;
    if(frame){this.frameOriginal.src=frame.source;this.frameResult.src=frame.job.preview}
    else{this.frameOriginal.removeAttribute('src');this.frameResult.removeAttribute('src')}
    this.paint();
  }
  clearFrame(notify=true){
    if(!this.frame)return;
    this.frame=null;this.frameOriginal.removeAttribute('src');this.frameResult.removeAttribute('src');
    if(notify)this.onFrameCleared();
    this.paint();
  }
  canCapture(){return !!this.assetId&&!this.sourceFailed&&this.source.readyState>=2&&!this.source.seeking&&this.source.videoWidth>0}
  sourceDuration(){return this.assetId?(this.sourceLength||(Number.isFinite(this.source.duration)?this.source.duration:0)):0}
  sourceTimeline(time){
    return this.readTimeline(this.assetId,time,()=>apiRequest(`/api/assets/${this.assetId}/timeline?time=${encodeURIComponent(time)}&count=21`,{},120000));
  }
  cancelTrim(){
    this.trimRevision++;this.trimPending=false;clearTimeout(this.trimTimer);
  }
  async trimByTimestamp(edge,target,step,revision){
    const range=this.getSelection(),duration=this.sourceDuration();
    const time=step?range[edge]:Math.max(edge==='end'?range.start:0,Math.min(target,edge==='start'?range.end:duration));
    try{
      const map=await this.sourceTimeline(time);
      if(revision!==this.trimRevision||this.selectionLocked||!this.visible)return;
      const bound=StudioCore.trimBoundary(map,range,duration,edge,time,step);
      if(!bound)return;
      range[edge]=bound.time;
      this.setSelection({start:range.start,end:range.end>=duration?null:range.end});
      if(this.view!=='original')this.onViewChange?.('original');
      this.seek(bound.preview);
      this.onSelectionChange?.({...this.selection});
    }catch(error){
      if(revision===this.trimRevision)this.onError(error.message||'无法读取原片帧时间，请稍后重试。');
    }finally{
      if(revision===this.trimRevision){this.trimPending=false;this.onChange()}
    }
  }
  minimumGap(duration){return Math.min(this.vfr ? .000001 : 1/this.fps,duration)}
  getSelection(){
    const duration=this.sourceDuration(),gap=this.minimumGap(duration);
    const start=Math.max(0,Math.min(Number(this.selection.start)||0,Math.max(0,duration-gap)));
    const requestedEnd=this.selection.end===null?duration:Number(this.selection.end);
    const end=Math.max(start+gap,Math.min(Number.isFinite(requestedEnd)?requestedEnd:duration,duration));
    return {start,end,duration:Math.max(0,end-start),full:start===0&&Math.abs(end-duration)<.000001};
  }
  setSelection(selection){
    this.selection={start:Number(selection?.start)||0,end:selection?.end==null?null:Number(selection.end)};
    this.paintSelection();
  }
  editSelection(edge,value,step=0,dragging=false){
    if(this.selectionLocked||!this.sourceDuration())return;
    if(this.vfr){
      this.cancelTrim();this.trimPending=true;this.onChange();
      const revision=this.trimRevision;
      if(dragging)this.trimTimer=setTimeout(()=>this.trimByTimestamp(edge,value,step,revision),75);
      else return this.trimByTimestamp(edge,value,step,revision);
      return;
    }
    const range=this.getSelection(),duration=this.sourceDuration(),gap=this.minimumGap(duration);
    // The source frame grid determines both endpoints; the end is exclusive.
    const snapped=value>=duration?duration:Math.round(value*this.fps)/this.fps;
    const previous=range[edge];
    if(edge==='start')range.start=Math.max(0,Math.min(snapped,range.end-gap));
    else range.end=Math.min(duration,Math.max(snapped,range.start+gap));
    if(dragging&&previous===range[edge])return;
    this.setSelection({start:range.start,end:range.end>=duration?null:range.end});
    if(this.view!=='original')this.onViewChange?.('original');
    this.seek(edge==='start'?range.start:Math.max(range.start,range.end-gap));
    this.onSelectionChange?.({...this.selection});
  }
  bindSelection(handle,edge){
    let drag=null;
    handle.addEventListener('pointerdown',event=>{
      if(event.button!==0||handle.disabled)return;
      event.preventDefault();event.stopPropagation();handle.focus();
      drag={id:event.pointerId,x:event.clientX,value:this.getSelection()[edge],width:this.track.getBoundingClientRect().width};
      handle.setPointerCapture(event.pointerId);handle.classList.add('dragging');this.pause();
    });
    handle.addEventListener('pointermove',event=>{
      if(drag?.id===event.pointerId&&drag.width>0)this.editSelection(edge,drag.value+(event.clientX-drag.x)/drag.width*this.sourceDuration(),0,true);
    });
    const release=event=>{
      if(drag?.id!==event.pointerId)return;
      drag=null;handle.classList.remove('dragging');
      if(handle.hasPointerCapture(event.pointerId))handle.releasePointerCapture(event.pointerId);
    };
    handle.addEventListener('pointerup',release);handle.addEventListener('pointercancel',release);handle.addEventListener('lostpointercapture',release);
    handle.addEventListener('keydown',event=>{
      if(handle.disabled)return;
      const range=this.getSelection(),step=event.shiftKey?1:1/this.fps;
      const values={ArrowLeft:range[edge]-step,ArrowDown:range[edge]-step,ArrowRight:range[edge]+step,ArrowUp:range[edge]+step,Home:0,End:this.sourceDuration()};
      if(!(event.key in values))return;
      event.preventDefault();event.stopPropagation();
      const frameStep=!event.shiftKey&&event.key.startsWith('Arrow')?Math.sign(values[event.key]-range[edge]):0;
      this.editSelection(edge,values[event.key],frameStep);
    });
  }
  paintSelection(){
    const range=this.getSelection(),duration=this.sourceDuration(),gap=this.minimumGap(duration),disabled=this.selectionLocked||!duration;
    const key=[range.start,range.end,duration,disabled].join(':');if(this.selectionPaintKey===key)return;this.selectionPaintKey=key;
    this.clearTrim.disabled=disabled||range.full;
    document.querySelector('#selection-time').textContent=`选区  ${StudioVideoPlayer.formatTime(range.start)} – ${StudioVideoPlayer.formatTime(range.end)}`;
    this.track.style.setProperty('--trim-start',`${duration?range.start/duration*100:0}%`);
    this.track.style.setProperty('--trim-end',`${duration?range.end/duration*100:100}%`);
    for(const [handle,edge,label,min,max] of [[this.trimStart,'start','片段起点',0,Math.max(0,range.end-gap)],[this.trimEnd,'end','片段终点',Math.min(duration,range.start+gap),duration]]){
      const stamp=StudioVideoPlayer.formatTime(range[edge]);
      handle.disabled=disabled;handle.setAttribute('aria-valuemin',String(min));handle.setAttribute('aria-valuemax',String(max));
      handle.setAttribute('aria-valuenow',String(range[edge]));handle.setAttribute('aria-valuetext',stamp);
      handle.title=`${label} ${stamp}；拖动调整，方向键逐帧微调，Shift + 方向键调整一秒`;
      handle.querySelector('.trim-time').textContent=stamp;
    }
  }
  canCompare(){return this.frame?this.frameOriginal.complete&&this.frameOriginal.naturalWidth>0&&this.frameResult.complete&&this.frameResult.naturalWidth>0:!!this.resultUrl&&!this.resultFailed&&this.result.readyState>=2&&this.source.readyState>=2}
  usingResult(){return !this.frame&&this.view!=='original'&&!!this.resultUrl&&!this.resultFailed}
  duration(){
    let duration=this.sourceDuration();
    const resultDuration=this.proxyActive&&this.proxy.duration||this.result.duration;
    if(this.usingResult()&&Number.isFinite(resultDuration))duration=Math.min(duration,this.resultOffset+resultDuration);
    return duration;
  }
  startTime(){return this.usingResult()?this.resultOffset:0}
  setLocked(locked,selectionLocked=locked){this.locked=locked;this.selectionLocked=selectionLocked;this.paintTransport()}
  setView(value){
    if(value!==this.view){this.lastCorrection=null;this.stillTarget=null;this.meter?.interrupt('layoutChanges')}
    this.view=value;
    if(this.proxyActive)this.proxyChanged?.(this.usingResult());
    else if(this.wantPlaying&&this.usingResult())this.usePlaybackProxy(true);
    const end=this.duration();
    if(end>0&&(this.source.currentTime>end||this.source.currentTime<this.startTime()))this.seek(Math.max(this.startTime(),Math.min(this.source.currentTime,end-.001)));
    this.sync(true);this.resumeBuffered();this.paint();
  }
  async play(){
    if(this.locked||!this.canCapture())return;
    this.clearFrame();this.wantPlaying=true;this.buffering=false;
    if(this.source.ended||this.source.currentTime>=this.duration()-.01||this.source.currentTime<this.startTime())this.source.currentTime=this.startTime();
    await this.startClock();
  }
  async startClock(){
    const revision=++this.playRevision;
    try{
      if(this.usingResult())this.usePlaybackProxy(true);
      const pending=this.source.play();
      this.sync();
      await pending;
    }catch(error){
      if(revision!==this.playRevision||this.buffering||!this.wantPlaying)return;
      this.pause();
      if(error.name!=='AbortError')this.onError('视频暂时无法播放，请稍后重试。');
    }
    this.paintTransport();
  }
  pause(){
    this.playRevision++;this.wantPlaying=false;this.buffering=false;
    clearTimeout(this.waitTimer);this.waitTimer=0;this.lastStall=null;this.meter.stop();
    this.source.pause();this.result.pause();this.usePlaybackProxy(false);this.sync(true);this.paintTransport();this.paintView();
  }
  seek(time){
    if(this.locked||!Number.isFinite(time)||!this.assetId)return;
    this.pause();this.clearFrame();this.lastCorrection=null;this.stillTarget=null;
    if(this.usingResult()&&(time<this.startTime()||time>this.duration()))this.onViewChange?.('original');
    const duration=this.duration();
    const target=Math.max(this.startTime(),Math.min(time,Math.max(this.startTime(),duration-.0001)));
    if(this.source.readyState<1)this.pendingSourceTime=target;else this.source.currentTime=target;
    this.queueStill();
    this.sync(true);this.paintTransport();
  }
  resultTime(still){
    const exact=still&&this.exactMapping?.assetId===this.assetId&&this.exactMapping.resultUrl===this.resultUrl&&Math.abs(this.exactMapping.sourceClock-this.source.currentTime)<.002?this.exactMapping.resultTime:null;
    return Math.max(0,Math.min(exact??this.source.currentTime-this.resultOffset,Math.max(0,this.result.duration-.0001)));
  }
  sync(force=false){
    if(!this.usingResult()||this.result.readyState<1){if(!this.result.paused)this.result.pause();return}
    // Only an intentional pause needs sub-frame seeking. A buffer pause or
    // the play/playing events can be several milliseconds apart on Windows.
    const still=this.source.paused&&!this.wantPlaying;
    const target=this.resultTime(still);
    const drift=target-this.result.currentTime,delta=Math.abs(drift);
    if(!this.result.muted)this.result.muted=true;
    if(this.source.paused||this.buffering){
      if(!this.result.paused)this.result.pause();
      if(this.buffering)return;
    }
    if(this.result.seeking||this.source.seeking)return;
    if(still){
      this.lastRateCheck=null;
      if(this.result.playbackRate!==this.source.playbackRate)this.result.playbackRate=this.source.playbackRate;
      // Some decoders report the previous presentation timestamp on seeked.
      // Never keep seeking the same paused frame in response to that event.
      if(delta>(force ? .002 : .12)&&target!==this.stillTarget){
        this.stillTarget=target;
        this.result.currentTime=target;
      }
      return;
    }
    if(this.source.paused)return;
    this.stillTarget=null;
    // A slow seek must get a chance to present frames before another one.
    // On a live switch, allow up to two frames for seek + decoder startup.
    const recentlySought=this.lastCorrection!==null&&Math.abs(target-this.lastCorrection)<.5;
    if(delta>.12&&!recentlySought){
      const lead=this.result.paused?Math.min(.075,(this.proxyActive?1:2)/this.fps)*this.source.playbackRate:0;
      this.lastCorrection=target;
      this.result.currentTime=Math.min(target+lead,Math.max(0,this.result.duration-.0001));
      return;
    }
    // Changing playbackRate makes Chromium retime the decoded audio clock
    // even when muted. Leave normal clock jitter alone. Enter and leave a
    // correction at different thresholds, and never chase successive ticks.
    const rate=this.source.playbackRate;
    if(this.result.paused || this.lastRateCheck==null || Math.abs(target-this.lastRateCheck)>=.20){
      this.lastRateCheck=target;
      const correcting=(this.result.playbackRate-rate)*drift>0;
      const adjust=delta>(correcting ? .014 : .028) ? Math.sign(drift)*.05 : 0;
      const next=rate*(1+adjust);
      if(this.result.playbackRate!==next)this.result.playbackRate=next;
    }
    if(this.result.paused&&!this.result.ended){
      const revision=this.playRevision,url=this.resultUrl,media=this.result.src;
      this.result.play().catch(error=>{
        if(error.name==='AbortError'||revision!==this.playRevision||url!==this.resultUrl||media!==this.result.src||!this.usingResult())return;
        if(this.proxyActive){this.proxy.status='failed';this.proxy.url=null;this.usePlaybackProxy(false);return}
        this.pause();this.onError('视频对比播放暂时不可用，请暂停后拖动时间轴查看。');
      });
    }
  }
  resumeBuffered(){
    if(!this.buffering||!this.wantPlaying||this.source.readyState<3||this.source.seeking)return;
    if(this.usingResult()&&(this.result.readyState<3||this.result.seeking))return;
    this.buffering=false;this.startClock();this.paintView();
  }
  checkEnd(){if(this.usingResult()&&!this.source.paused&&this.source.currentTime>=this.duration()-.005)this.pause()}
  tick(now=performance.now()){
    if(this.raf||this.source.paused)return;
    this.checkEnd();
    if(this.source.paused)return;
    // Limit polling on high-refresh monitors. Audio and the two video
    // elements continue to run at native speed between these checks.
    if(this.nextSync==null||now>=this.nextSync){
      this.nextSync=now+15;
      this.sync();this.meter.tick(now);
      if(this.nextPaint==null||now>=this.nextPaint){
        this.nextPaint=now+45;this.paintTransport();
      }
    }
    this.raf=requestAnimationFrame(time=>{this.raf=0;this.tick(time)});
  }
  fit(){
    if(!this.visible)return;
    const media=this.view==='result'?(this.frame?this.frameResult:this.result):this.still.hidden?this.source:this.still;
    const ratio=media===this.result&&this.proxy?.width?this.proxy.width/this.proxy.height:
      (media.videoWidth||media.naturalWidth)/(media.videoHeight||media.naturalHeight)||this.source.videoWidth/this.source.videoHeight;
    if(!Number.isFinite(ratio)||ratio<=0)return;
    const key=[this.viewport.classList.contains('paired'),ratio,this.picture.clientWidth,this.picture.clientHeight,media.videoWidth,media.naturalWidth,this.view].join(':');
    if(this.geometryKey===key)return;
    if(this.geometryKey&&this.wantPlaying)this.meter.interrupt('layoutChanges');
    this.geometryKey=key;
    StudioZoom.sizeStage(this.viewport,this.picture,ratio);
    this.onGeometry?.();
  }
  paintView(){
    const frame=!!this.frame,compare=this.view==='compare'&&this.canCompare(),enhanced=this.view!=='original';
    const key=[this.visible,frame,this.frame?.time,compare,enhanced,this.slider.value,!!this.resultUrl,this.resultFailed,
      this.resultClip,this.buffering,!!this.assetId,this.sourcePreparing,this.previewPercent,this.sourceFailed,this.source.readyState>=2,this.canCompare()].join(':');
    if(this.viewKey===key)return;
    this.viewKey=key;
    this.result.hidden=frame||!enhanced||!this.resultUrl||this.resultFailed;
    this.frameOriginal.hidden=!frame;
    this.frameResult.hidden=!frame||!enhanced;
    const clip=compare?`inset(0 0 0 ${this.slider.value}%)`:'none';
    this.result.style.clipPath=clip;this.frameResult.style.clipPath=clip;
    this.slider.hidden=!compare;this.line.hidden=!compare;this.line.style.left=`${this.slider.value}%`;
    const sourceLabel=document.querySelector('#video-source-label'),resultLabel=document.querySelector('#video-result-label');
    sourceLabel.hidden=enhanced&&!compare;sourceLabel.textContent=frame?`当前帧 · ${StudioVideoPlayer.formatTime(this.frame.time)}`:this.sourcePreparing?'原片静帧':'原视频';
    resultLabel.hidden=!enhanced;resultLabel.textContent=frame?'单帧增强':this.resultClip?'片段增强':'增强后';
    let loading='';
    if(this.assetId&&!this.sourceFailed&&this.source.readyState<2&&(!enhanced||!this.resultUrl))
      loading=this.sourcePreparing?`原片播放预览 ${this.previewPercent}% · 可先拖动定位或开始增强`:'正在加载视频…';
    else if(this.buffering)loading='正在同步视频…';
    else if(enhanced&&(frame||this.resultUrl)&&!this.canCompare()&&!this.resultFailed)loading='正在加载增强预览…';
    this.loading.textContent=loading;this.loading.hidden=!this.visible||!loading;
  }
  paintTransport(){
    const duration=this.sourceDuration(),time=Math.min(this.sourceTime()??0,duration),paused=this.source.paused&&!this.wantPlaying;
    const cache=this.transportCache;
    if(cache.duration!==duration||cache.lock!==this.selectionLocked){
      this.timeline.max=String(duration);cache.duration=duration;cache.lock=this.selectionLocked;
      this.paintSelection();
    }
    const noSeek=this.locked||!duration,noPlay=this.locked||(!this.wantPlaying&&!this.canCapture());
    if(this.timeLabel.disabled!==noSeek)this.timeLabel.disabled=noSeek;
    if(this.timeline.disabled!==noSeek){
      this.timeline.disabled=noSeek;
      for(const button of this.steps)button.disabled=noSeek;
    }
    if(this.playButton.disabled!==noPlay)this.playButton.disabled=noPlay;
    // Synchronization remains per frame; text and timeline paint at most 20 times/s.
    const bucket=Math.floor(time*20);
    if(cache.timeDuration!==duration||cache.bucket!==bucket||paused&&cache.time!==time){
      cache.bucket=bucket;cache.time=time;this.timeline.value=String(time);
      const stamp=StudioVideoPlayer.formatTime(time),label=`${stamp} / ${StudioVideoPlayer.formatTime(duration)}`;
      if(this.timeLabel.textContent!==label)this.timeLabel.textContent=label;
      if(cache.stamp!==stamp||cache.timeDuration!==duration){this.timeline.setAttribute('aria-valuetext',stamp);this.timeLabel.title='点击输入时间跳转 · '+label;cache.stamp=stamp;cache.timeDuration=duration}
    }
    if(cache.paused!==paused){
      cache.paused=paused;this.playButton.title=paused?'播放视频':'暂停视频';
      this.playButton.setAttribute('aria-label',this.playButton.title);this.playIcon.src=`/assets/icons/${paused?'play':'pause'}.svg`;
    }
    if(cache.muted!==this.source.muted){
      cache.muted=this.source.muted;this.muteButton.title=this.source.muted?'取消静音':'静音';this.muteButton.setAttribute('aria-label',this.muteButton.title);
      this.muteButton.setAttribute('aria-pressed',String(this.source.muted));
    }
  }
  paint(){this.paintView();this.paintTransport();this.fit()}
  // Always read the completed preview, never a transient slider canvas. A
  // resumed clock, asset switch or a new seek invalidates outstanding reads.
  async previewPair(requireResult=true){
    const video=this.visible,frame=this.frame,live=video&&!frame;
    const source=live?this.source:video?this.frameOriginal:document.querySelector('#source-image');
    const result=live?this.result:video?this.frameResult:document.querySelector('#result-image');
    const time=live?source.currentTime:video?frame.time:null;
    const revision=this.playRevision,asset=this.assetId,uri=source.src,output=result.src;
    const stale=()=>video!==this.visible||frame!==this.frame||asset!==this.assetId||source.src!==uri||
      requireResult&&result.src!==output||live&&(this.wantPlaying||!source.paused||this.proxyActive||
        revision!==this.playRevision||Math.abs(source.currentTime-time)>.002);
    const unavailable=()=>new Error('画面已改变或尚未就绪，请暂停后重试。');
    if(stale()||!uri||requireResult&&!output)throw unavailable();
    if(live){
      if(requireResult&&!this.usingResult())throw unavailable();
      const start=performance.now();
      const wait=async ready=>{
        while(!ready()){
          if(stale()||source.error||requireResult&&result.error||performance.now()-start>8000)throw unavailable();
          await new Promise(resolve=>setTimeout(resolve,16));
        }
      };
      await wait(()=>this.canCapture()&&(!requireResult||result.readyState>=1));
      if(stale())throw unavailable();
      if(requireResult){
        // alignPaused reads the exact PTS map for clips, VFR and interpolated
        // results. Metadata may have just reloaded after proxy playback.
        await this.alignPaused?.();
        if(stale())throw unavailable();
        this.sync(true);
        await wait(()=>result.readyState>=2&&!result.seeking&&result.videoWidth>0);
        const target=this.resultTime(true);
        if(Math.abs(target-result.currentTime)>.002)throw unavailable();
      }
    }else{
      const ready=img=>img.complete&&img.naturalWidth&&img.naturalHeight;
      if(!ready(source)||requireResult&&!ready(result))throw unavailable();
    }
    if(stale())throw unavailable();
    return {source,result,time};
  }
  async copyPreview(mode=this.view){
    if(!navigator.clipboard?.write||!window.ClipboardItem)throw Error('当前窗口不支持复制图片，请使用下载功能。');
    const video=this.visible;
    const stage=video?this.viewport:document.querySelector('#image-stage');
    const paired=mode==='compare'&&stage.classList.contains('paired');
    const difference=mode==='result'&&document.querySelector('.canvas-panel').classList.contains('difference-on');
    const split=Number((video?this.slider:document.querySelector('#compare-slider')).value)/100;
    const draft=document.querySelector('#quick-layer')?.hidden===false;
    if(video&&(this.wantPlaying||!this.source.paused||this.proxyActive))this.pause();
    let note;
    const png=this.previewPair(mode!=='original').then(({source,result,time})=>{
      const base=mode==='original'?source:result;
      const w=base.videoWidth||base.naturalWidth,h=base.videoHeight||base.naturalHeight;
      const width=paired?w*2:w;
      // Bound the clipboard bitmap even for a pair of 8K previews.
      const scale=Math.min(1,16384/width,16384/h,Math.sqrt(33554432/(width*h)));
      const canvas=document.createElement('canvas');
      const pane=Math.max(1,Math.round(w*scale));
      canvas.width=paired?pane*2:pane;canvas.height=Math.max(1,Math.round(h*scale));
      const ctx=canvas.getContext('2d');
      if(!ctx)throw Error('当前画面过大，无法生成剪贴板预览。');
      if(mode!=='result'||difference)ctx.drawImage(source,0,0,pane,canvas.height);
      if(mode!=='original'){
        if(mode==='compare'&&!paired){
          const edge=Math.round(pane*split);
          ctx.rect(edge,0,pane-edge,canvas.height);ctx.clip();
        }
        if(difference)ctx.globalCompositeOperation='difference';
        ctx.drawImage(result,paired?pane:0,0,pane,canvas.height);
      }
      const label=mode==='original'?'原画':mode==='result'?(difference?'差分图':'增强结果'):paired?'并排对比':'分割对比';
      note=[`已复制${label}`,time!==null&&StudioVideoPlayer.formatTime(time),
        `SDR 预览 ${canvas.width} × ${canvas.height}`,draft&&mode!=='original'&&'采用已生成结果，未包含调参草稿'].filter(Boolean).join(' · ');
      return new Promise((resolve,reject)=>canvas.toBlob(blob=>blob?resolve(blob):reject(Error('无法生成预览图片。')),'image/png'));
    });
    // Request the clipboard during the user gesture, even when exact frame
    // mapping and PNG encoding are asynchronous.
    try{
      await navigator.clipboard.write([new ClipboardItem({'image/png':png})]);
    }catch(error){
      await png;
      throw Error('无法访问剪贴板，请确认当前窗口允许复制图片。');
    }
    return note;
  }
  async captureFrame(){
    this.pause();
    if(this.source.seeking)await new Promise((resolve,reject)=>{
      const timeout=setTimeout(()=>finish(new Error('跳转尚未完成，请稍后重试。')),10000);
      const done=()=>finish(),fail=()=>finish(new Error('无法读取当前视频帧。'));
      const finish=error=>{clearTimeout(timeout);this.source.removeEventListener('seeked',done);this.source.removeEventListener('error',fail);error?reject(error):resolve()};
      this.source.addEventListener('seeked',done,{once:true});this.source.addEventListener('error',fail,{once:true});
    });
    if(!this.canCapture())throw new Error('当前视频帧还未准备好，请稍后重试。');
    await new Promise(requestAnimationFrame);
    const canvas=document.createElement('canvas');canvas.width=this.source.videoWidth;canvas.height=this.source.videoHeight;
    canvas.getContext('2d').drawImage(this.source,0,0);
    const time=this.source.currentTime;
    const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));
    if(!blob)throw new Error('无法读取当前视频帧，请换一个时间点重试。');
    return {blob,time,width:canvas.width,height:canvas.height};
  }
};
