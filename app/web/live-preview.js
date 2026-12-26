// A single media clock carries both halves. Only the visible window is buffered.
(() => {
  const dialog = $('#live-dialog'), open = $('#live-open'), video = document.createElement('video');
  video.id = 'live-media';
  video.hidden = video.muted = video.playsInline = true;
  const canvas = $('#live-canvas'), ctx = canvas.getContext('2d', {alpha:false});
  const picture = $('#live-picture'), stage = $('#live-stage'), wipe = $('#live-wipe');
  const slider = $('#live-time'), message = $('#live-message'), play = $('#live-play');
  const sound = $('#live-sound'), clock = StudioVideoPlayer.playbackTime;
  const tools = $('#result-tools'), compare = $('#watch-result'), build = $('#build-preview'), modes = $('.view-switch');
  let shown = null, revision = 0, retry, sending = false;
  let jobId, meta, timer, watch, session, scrub, frame, playing = false, waiting = false;
  const position = () => (session?.base || 0) + (video.currentTime || 0);
  const timeLabel = $('#live-clock button');
  StudioVideoPlayer.bindTimecode(timeLabel, () => setPlaying(false), () => slider.valueAsNumber,
    () => meta?.available, time => seek(time));

  function draw() {
    if (!dialog.open || video.readyState < 2) return;
    const mode = stage.dataset.mode, w = video.videoWidth / 2, h = video.videoHeight;
    const width = mode === 'pair' ? 2 * w : w;
    if (canvas.width !== width || canvas.height !== h) {
      canvas.width = width; canvas.height = h;
      picture.style.setProperty('--aspect', width / h);
    }
    if (mode === 'wipe') {
      const x = Math.round(w * wipe.valueAsNumber / 1000);
      if (x) ctx.drawImage(video, 0, 0, x, h, 0, 0, x, h);
      if (x < w) ctx.drawImage(video, w + x, 0, w - x, h, x, 0, w - x, h);
    } else ctx.drawImage(video, mode === 'result' ? w : 0, 0, width, h, 0, 0, width, h);
  }
  function paintTime(t) {
    slider.value = t;
    slider.style.setProperty('--range', (100 * t / meta.available) + '%');
    const stamp = clock(t) + ' / ' + clock(meta.available);
    if (timeLabel.textContent !== stamp) timeLabel.textContent = stamp;
    slider.setAttribute('aria-valuetext', clock(t + meta.origin));
  }
  function paintFrame() {
    if (!dialog.open) return;
    if (!scrub) { draw(); paintTime(Math.min(meta.available, position())); }
    frame = video.requestVideoFrameCallback(paintFrame);
  }
  function stopStream() {
    session?.controller.abort();
    session = null;
    video.pause();
    video.removeAttribute('src'); video.load();
  }
  function setPlaying(value) {
    playing = value;
    play.textContent = value ? '暂停' : '播放';
    if (!value) video.pause();
    else if (session && !waiting && !scrub) {
      const current = session;
      video.play().catch(error => {
        if (current === session && error.name !== 'AbortError') {
          setPlaying(false); message.textContent = '请点击播放继续';
        }
      });
    }
  }
  function once(target, event, signal) {
    return new Promise((resolve, reject) => {
      const done = () => { clear(); resolve(); };
      const fail = () => { clear(); reject(Error('预览已中断')); };
      function clear() {
        signal.removeEventListener('abort', fail);
        target.removeEventListener(event, done);
        target.removeEventListener('error', fail);
      }
      target.addEventListener(event, done);
      target.addEventListener('error', fail);
      signal.addEventListener('abort', fail);
    });
  }
  async function pump(current) {
    const {media, base, controller:{signal}} = current;
    const url = URL.createObjectURL(media);
    try {
      video.src = url;
      await once(media, 'sourceopen', signal);
    } finally { URL.revokeObjectURL(url); }
    const codecs = meta.sound ? 'avc1.42E028, mp4a.40.2' : 'avc1.42E028';
    const buffer = media.addSourceBuffer('video/mp4; codecs="' + codecs + '"');
    let next = base;
    while (!signal.aborted) {
      // Never let a paused viewer encode the entire film. Keep one window
      // behind and request the next one a few seconds before it is needed.
      while (next > base && (!playing || next - position() > 5)) {
        await new Promise(resolve => setTimeout(resolve, 120));
        if (signal.aborted) return;
      }
      if (next >= meta.available - 0.000001) {
        media.endOfStream();
        return;
      }
      if (video.currentTime > 12) {
        buffer.remove(0, video.currentTime - 8);
        await once(buffer, 'updateend', signal);
      }
      const params = new URLSearchParams({start: next, version: meta.version});
      let response;
      for (let attempt = 0; attempt < 4; attempt++) {
        response = await fetch('/api/jobs/' + jobId + '/live/window?' + params, {signal, cache:'no-store'});
        if (![409, 429].includes(response.status)) break;
        await new Promise(resolve => setTimeout(resolve, 150 * (attempt + 1)));
      }
      if (!response.ok) throw Error('无法读取该位置');
      const end = Number(response.headers.get('X-Preview-End'));
      if (!(end > next)) throw Error('预览范围无效');
      const reader = response.body.getReader();
      buffer.timestampOffset = next - base;
      for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        buffer.appendBuffer(value);
        await once(buffer, 'updateend', signal);
      }
      if (!buffer.buffered.length || buffer.buffered.end(buffer.buffered.length - 1) < end - base - .15)
        throw Error('片段未读完');
      next = end;
      current.end = end;
    }
  }
  function seek(t, force = false) {
    clearTimeout(scrub); scrub = null;
    if (!dialog.open || !meta?.available) return;
    const target = Math.min(Math.max(0, t), Math.max(0, meta.available - .05));
    waiting = false;
    message.textContent = '';
    paintTime(target);
    if (!force && session) {
      const local = target - session.base;
      for (let i = 0; i < video.buffered.length; i++) {
        if (local >= video.buffered.start(i) && local < video.buffered.end(i) - .05) {
          video.currentTime = local;
          setPlaying(playing);
          return;
        }
      }
    }
    stopStream();
    message.textContent = '正在读取画面…';
    const base = Math.min(target, Math.max(0, meta.available - 1));
    const current = session = {base, media:new MediaSource(), controller:new AbortController(), target};
    pump(current).catch(() => {
      if (session !== current) return;
      stopStream(); setPlaying(false);
      message.textContent = '预览暂时中断，点击播放重试。增强任务不受影响。';
    });
    setPlaying(playing);
  }
  function reachedEnd() {
    if (!session || !dialog.open || !video.ended) return;
    const end = session.end || position();
    if (end < meta.available - .001) { seek(end, true); return; }
    waiting = end < meta.duration - .001;
    if (!waiting) setPlaying(false);
    message.textContent = waiting ? '已播至最新位置，正在等待下一段…' : '已播完';
    paintTime(meta.available);
  }
  function report(data) {
    const old = meta;
    meta = data;
    const done = data.status === 'done';
    open.hidden = done || !data.version;
    compare.hidden = !done || !data.available;
    open.disabled = !data.available;
    open.title = data.available ? '可播放至 ' + clock(data.available) : '首段保存后可播放';
    if (!dialog.open) return;
    if (!data.available || old.version !== data.version) { dialog.close(); return; }
    $('#live-title').textContent = done ? '对比成片' : '实时对比';
    $('#live-close').setAttribute('aria-label', done ? '关闭成片对比' : '关闭实时对比');
    $('#live-tail').textContent = done ? '看片尾' : '看最新';
    $('#live-tail').title = done ? '跳到成片最后 5 秒' : '跳到已完成部分的最后 5 秒';
    $('#live-range').textContent = '已完成 ' + clock(data.available) + ' / ' + clock(data.duration)
      + (data.origin ? ' · 原片起点 ' + clock(data.origin) : '');
    slider.max = data.available;
    sound.hidden = !data.sound;
    const active = ['running','queued','pausing'].includes(data.status);
    $('#live-state').textContent = data.available >= data.duration ? '全部画面可播放' :
      active ? '增强中 · 播到末尾将等待下一段' : '增强已停止 · 已保存的画面仍可播放';
    if (data.available < old.available) seek(Math.min(position(), data.available - 1), true);
    else if (waiting && playing && data.available > session.end) seek(session.end, true);
  }
  async function update(id) {
    const controller = watch = new AbortController();
    try {
      const response = await fetch('/api/jobs/' + id + '/live', {signal:controller.signal, cache:'no-store'});
      if (watch !== controller) return;
      if (response.status === 404) { refresh(null); return; }
      if (response.ok) {
        const data = await response.json();
        if (watch === controller && jobId === id && (data.version || !dialog.open)) report(data);
      }
    } catch (error) { if (error.name === 'AbortError') return; }
    if (id === jobId && watch === controller && meta?.status !== 'done' &&
        (dialog.open || !meta || ['running','queued','pausing'].includes(meta.status)))
      timer = setTimeout(() => update(id), dialog.open ? 1500 : 4000);
  }
  function refresh(job) {
    if (!job || job.status === 'done') job = shown || (dialog.open ? job : null);
    const id = job?.resume_supported && !job.diagnostic && (job.status !== 'done' || job.comparison ||
               job.output_profile?.checkpoint_mode === 'append' || dialog.open) ? job.id : null;
    if (jobId === id && (!id || !meta || job.status === meta.status)) return;
    clearTimeout(timer); watch?.abort();
    if (jobId === id) { update(id); return; }
    if (dialog.open) dialog.close();
    jobId = id; meta = null; open.hidden = compare.hidden = true;
    if (id) update(id);
  }
  compare.onclick = open.onclick = () => {
    if (!meta?.available) return;
    videoPlayer.pause();
    stage.prepend(video);
    dialog.showModal();
    report(meta);
    clearTimeout(timer); watch?.abort(); update(jobId);
    if (!window.MediaSource || !video.requestVideoFrameCallback) {
      message.textContent = '当前浏览器无法播放实时预览，请使用桌面版或更新浏览器。';
      play.disabled = slider.disabled = $('#live-tail').disabled = true;
      return;
    }
    frame = video.requestVideoFrameCallback(paintFrame);
    playing = true;
    const cursor = videoPlayer.source.currentTime - meta.origin;
    seek(meta.status === 'done' && cursor >= 0 && cursor < meta.available - .05 ? cursor : 0);
  };
  $('#live-close').onclick = () => dialog.close();
  dialog.onclose = () => {
    clearTimeout(scrub); scrub = null;
    video.cancelVideoFrameCallback?.(frame);
    if (meta?.status === 'done' && session && currentOutput()?.id === jobId && video.readyState >= 2) {
      videoPlayer.seek(meta.origin + Math.min(meta.available, position()));
    }
    stopStream(); setPlaying(false); waiting = false;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    video.muted = true; video.remove(); syncSound();
    if (meta?.status === 'done') refresh(shown);
  };
  video.onloadeddata = () => {
    if (!session) return;
    if (session.target > session.base) video.currentTime = session.target - session.base;
    message.textContent = ''; draw();
  };
  video.onseeked = draw;
  video.onended = reachedEnd;
  play.onclick = () => {
    if (playing) {
      setPlaying(false);
      if (waiting) message.textContent = '已暂停自动续播';
    } else if (waiting && session) {
      if (meta.available > session.end) { playing = true; seek(session.end, true); }
      else { setPlaying(true); message.textContent = '正在等待下一段…'; }
    } else if (!session || video.ended) { playing = true; seek(!session ? slider.valueAsNumber : 0, true); }
    else { message.textContent = ''; setPlaying(true); }
  };
  $('#live-tail').onclick = () => seek(meta.available - 5);
  slider.oninput = () => {
    video.pause(); clearTimeout(scrub);
    paintTime(slider.valueAsNumber);
    scrub = setTimeout(() => seek(slider.valueAsNumber), 140);
  };
  slider.onchange = () => { if (scrub) seek(slider.valueAsNumber); };
  wipe.oninput = () => { picture.style.setProperty('--cut', wipe.valueAsNumber / 10 + '%'); draw(); };
  for (const item of $$('[data-live-mode]')) item.onclick = () => {
    stage.dataset.mode = item.dataset.liveMode;
    for (const button of $$('[data-live-mode]')) button.setAttribute('aria-pressed', button === item);
    draw();
  };
  function syncSound() {
    sound.textContent = video.muted ? '开启声音' : '静音';
    sound.setAttribute('aria-pressed', String(!video.muted));
  }
  sound.onclick = () => { video.muted = !video.muted; syncSound(); };
  dialog.onkeydown = event => {
    event.stopPropagation();
    if (event.target.matches('input')) return;
    if (event.key === ' ' && !event.target.matches('button')) { event.preventDefault(); play.click(); }
    if (['ArrowLeft','ArrowRight'].includes(event.key)) {
      event.preventDefault(); seek(position() + (event.key === 'ArrowLeft' ? -5 : 5));
    }
  };
  // A failed, removed or deferred display copy never requires a new render.
  function display() {
    const job = state.mode === 'video' && !state.busy && !state.framePreview && currentOutput();
    const next = job?.status === 'done' && job.resume_supported && !hasPreview() ? job : null;
    const hideModes = !state.asset || !!next;
    if (modes.hidden !== hideModes) modes.hidden = hideModes;
    if (shown !== next) {
      shown = next;
      clearTimeout(retry); revision++; sending = false;
      tools.hidden = !shown;
      if (shown) {
        refresh(shown);
        if (shown.preview_build) retry = setTimeout(() => request(), 250);
      } else if (meta?.status === 'done' && !dialog.open) refresh(null);
    }
    if (!shown) return;
    const task = shown.preview_build;
    build.disabled = state.uploading || state.restoring || !!options.storage_warning;
    build.setAttribute('aria-disabled', String(build.disabled || sending || task?.status === 'cancelling'));
    const label = task?.status === 'cancelling' ? '正在取消…' : task ?
      (task.status === 'queued' ? '取消等待' : '取消生成 · ' + task.progress + '%') :
      (shown.preview_deferred ? '生成整片预览' : '重新生成预览');
    if (build.textContent !== label) build.textContent = label;
    build.title = task ? '仅取消预览，保留成片' : '生成本地 SDR 显示副本，用于主画面缩放和逐帧对比。成片保持原样。';
  }
  async function request(action = '') {
    if (!shown) return;
    clearTimeout(retry);
    const job = shown, token = ++revision;
    const url = '/api/jobs/' + job.id + '/display-preview';
    sending = !!action;
    display();
    try {
      const data = await apiRequest(url + (action === 'cancel' ? '/cancel' : ''), action ? {method:'POST'} : {});
      if (token !== revision || shown !== job) return;
      if (data.status !== 'idle') {
        job.preview_build = data;
        retry = setTimeout(() => request(), 1000);
        return;
      }
      delete job.preview_build;
      if (data.error) { showNotice(data.error, true); return; }
      if (!data.preview || data.preview === job.preview) {
        showNotice('已停止生成预览，成片仍可下载。');
        return;
      }
      const focused = document.activeElement === build;
      job.preview = data.preview;
      job.preview_deferred = false;
      videoPlayer.setResult(data.preview, job.preview_offset ?? job.actual_start ?? job.clip_start ?? 0, job.job_kind === 'clip');
      if (!dialog.open) view('result');
      refreshControls(); saveSession();
      if (focused) $('[data-view=result]').focus({preventScroll:true});
      showNotice('预览已就绪，下载的成片保持原样。');
    } catch (error) {
      if (token !== revision) return;
      showNotice(error.message, true);
      if (!error.status || error.status >= 500) retry = setTimeout(() => request(), 3000);
      else delete job.preview_build;
    } finally {
      if (token === revision) { sending = false; display(); }
    }
  }
  build.onclick = () => {
    if (!sending && shown && shown.preview_build?.status !== 'cancelling') request(shown.preview_build ? 'cancel' : 'start');
  };
  window.StudioLive = {refresh, display};
  display();
})();
