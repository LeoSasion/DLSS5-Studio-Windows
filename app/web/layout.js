/* Presentation preferences never reload the session or the media elements. */
(() => {
  const root=document.documentElement, preferences=$('#preferences-dialog');
  const docked=matchMedia('(min-width: 761px) and (min-height: 481px)');
  const more=$('#more-settings'), menuButton=$('#more-button');
  // The title bar has less room at high desktop scaling. Move the same
  // switch into Preferences so the current theme and focus bindings survive.
  const compactCaption=matchMedia('(max-width: 760px)');
  const themeSwitch=$('.theme-switch'),themeRow=$('.theme-preference');
  function positionTheme(){
    const compact=compactCaption.matches&&root.classList.contains('desktop-shell');
    themeRow.hidden=!compact;
    if(compact)themeRow.append(themeSwitch);
    else $('#preferences-button').before(themeSwitch);
  }
  compactCaption.addEventListener('change',positionTheme);
  positionTheme();
  function updateMenu(){
    if(docked.matches&&root.dataset.dock==='bottom'){
      more.setAttribute('popover','auto');
    }else more.removeAttribute('popover');
  }
  function setDock(position){
    root.dataset.dock=position==='bottom'?'bottom':'right';
    preferences.querySelector('[value="'+root.dataset.dock+'"]').checked=true;
    updateMenu();
    setComparisonLayout(root.dataset.dock==='bottom');
  }
  docked.addEventListener('change',updateMenu);
  setDock(root.dataset.dock);
  $('#preferences-button').onclick=()=>preferences.showModal();
  $('#preferences-close').onclick=()=>preferences.close();
  preferences.addEventListener('change',event=>{
    if(event.target.name!=='dock')return;
    setDock(event.target.value);
    try{
      localStorage.setItem('dlss-dock',root.dataset.dock);
      $('#preferences-warning').hidden=true;
    }catch{$('#preferences-warning').hidden=false}
  });
  window.addEventListener('storage',event=>{
    if(event.key==='dlss-dock')setDock(event.newValue);
  });
  function positionMenu(){
    const anchor=menuButton.getBoundingClientRect();
    more.style.left=Math.max(8,Math.min(anchor.right-more.offsetWidth,innerWidth-more.offsetWidth-8))+'px';
    more.style.bottom=(innerHeight-anchor.top+12)+'px';
  }
  more.addEventListener('toggle',event=>{
    if(event.newState==='open'){
      positionMenu();
      more.querySelector('summary').focus({preventScroll:true});
    }
  });
  window.addEventListener('resize',()=>{if(more.matches(':popover-open'))positionMenu()});

  const fullscreen=$('#fullscreen'), panel=$('.canvas-panel');
  fullscreen.onclick=async()=>{
    try{
      if(document.fullscreenElement)await document.exitFullscreen();
      else await panel.requestFullscreen();
    }catch{showNotice('当前窗口无法全屏，请尝试最大化窗口。',true)}
  };
  document.addEventListener('fullscreenchange',()=>{
    const active=document.fullscreenElement===panel;
    fullscreen.title=active?'退出全屏':'全屏预览';
    fullscreen.setAttribute('aria-label',fullscreen.title);
    fullscreen.querySelector('img').src=active?'/assets/icons/corners-in.svg':'/assets/icons/corners-out.svg';
  });

  // One lightweight, cancellable strip per source. Never seek a playback
  // element for a thumbnail or keep the sampler decoding during playback.
  const source=videoPlayer.source, strip=$('.filmstrip'), scale=$('.timeline-scale');
  const samples=12;
  let url='', sampler=null, pending=0, timeout=0, finished=false;
  function release(){
    clearTimeout(pending);clearTimeout(timeout);
    if(!sampler)return;
    sampler.onloadedmetadata=sampler.onseeked=sampler.onerror=null;
    sampler.removeAttribute('src');sampler.load();sampler=null;
  }
  function idle(){
    return source.paused&&!videoPlayer.wantPlaying&&videoPlayer.visible&&!document.hidden&&
      !state.busy&&!state.uploading&&source.readyState>=2&&source.currentSrc===url;
  }
  function sample(){
    if(!idle()||finished||sampler)return;
    sampler=document.createElement('video');
    sampler.muted=true;sampler.preload='metadata';
    const stop=()=>{finished=true;release()};
    function next(){
      if(!idle()){release();return}
      if(strip.childElementCount===samples||!Number.isFinite(sampler.duration)){stop();return}
      sampler.currentTime=(strip.childElementCount+.5)*sampler.duration/samples;
    }
    sampler.onloadedmetadata=next;
    sampler.onseeked=()=>{
      if(!idle()){release();return}
      const tile=document.createElement('canvas');
      tile.width=144;tile.height=81;
      const w=sampler.videoWidth,h=sampler.videoHeight,ratio=Math.max(tile.width/w,tile.height/h);
      const ctx=tile.getContext('2d',{alpha:false});
      if(!ctx||!w||!h){stop();return}
      ctx.drawImage(sampler,(tile.width-w*ratio)/2,(tile.height-h*ratio)/2,w*ratio,h*ratio);
      strip.append(tile);
      next();
    };
    sampler.onerror=stop;
    timeout=setTimeout(stop,6000);
    sampler.src=url;
  }
  function refreshStrip(){
    if(url!==source.currentSrc){
      release();url=source.currentSrc;finished=false;
      strip.replaceChildren();scale.replaceChildren();
    }
    if(!scale.childElementCount&&source.duration>0&&Number.isFinite(source.duration)){
      for(let i=0;i<=8;i++){
        const mark=document.createElement('span'),time=source.duration*i/8;
        mark.textContent=source.duration<60?StudioVideoPlayer.formatTime(time).slice(0,-2):StudioVideoPlayer.playbackTime(time);
        scale.append(mark);
      }
    }
    if(!idle())release();
    else if(!sampler&&!finished){clearTimeout(pending);pending=setTimeout(sample,550)}
  }
  for(const event of ['loadeddata','durationchange','seeked','pause','emptied'])source.addEventListener(event,refreshStrip);
  for(const event of ['play','seeking'])source.addEventListener(event,release);
  document.addEventListener('visibilitychange',refreshStrip);
  new MutationObserver(refreshStrip).observe($('#video-stage'),{attributeFilter:['hidden']});
  new MutationObserver(refreshStrip).observe($('#job-progress'),{attributeFilter:['hidden']});
  window.addEventListener('pagehide',release);
  refreshStrip();
})();
