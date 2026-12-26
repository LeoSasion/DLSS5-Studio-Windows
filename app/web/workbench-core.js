/* Rules shared by the workbench, history, and the Node regression tests. */
const StudioCore = (() => {
  function parseTimecode(input, duration) {
    const text = input.normalize('NFKC').trim().replace(',', '.');
    if (!/^(?:\d+:){0,2}\d+(?:\.\d{1,3})?$/.test(text)) return null;
    const fields = text.split(':').map(Number);
    if (fields.slice(1).some(value => value >= 60)) return null;
    const time = fields.reduce((total, value) => total * 60 + value, 0);
    return Number.isFinite(time) && time <= duration ? time : null;
  }

  function owner(job) {
    if (!job) return null;
    return job.job_kind === 'frame' ? job.source_asset_id || job.source_asset?.id : job.asset_id || job.asset?.id;
  }
  function belongs(job, asset) {
    return !!asset?.id && owner(job) === asset.id && (job.job_kind !== 'frame' || asset.kind === 'video');
  }
  function audioAllowed(mode, container, options, asset, preserve) {
    const allowed = options.audio_by_container?.[container];
    if (allowed && !allowed.includes(mode)) return false;
    const copyable = options.copyable_audio?.[container], tracks = asset?.audio_codecs;
    if (mode !== 'copy' || !copyable || !Array.isArray(tracks)) return true;
    return (preserve ? tracks : tracks.slice(0, 1)).every(codec => copyable.includes(codec));
  }
  function checkpointHint(values, asset) {
    const hdr = ['smpte2084', 'arib-std-b67'].includes(asset?.transfer);
    const reason = values.frame_interpolation ? '补帧需要无损画面' :
      values.timing_mode === 'cfr' ? '转换为恒定帧率需要无损画面' :
      !['hevc_nvenc', 'h264_nvenc', 'av1_nvenc'].includes(values.codec) ? '当前编码不支持分段直出' :
      !['mp4', 'mov', 'mkv'].includes(values.container) ? '当前文件格式不支持分段直出' :
      hdr && values.codec === 'h264_nvenc' ? 'HDR 转 SDR 需要无损画面' : '';
    if (values.checkpoint_mode === 'lossless') {
      return {enabled: !reason, text: '保留每段的无损画面。占用较大，改码率或换编码时可复用。'};
    }
    if (reason) return {enabled: false, text: reason + '，将保留无损分段。'};
    if (values.checkpoint_mode === 'append') {
      return {enabled: true, text: values.container === 'mp4' ?
        '首段保存后可实时对比。逐段写入同一文件，可断点续作。改画质或音轨需要重新增强。' :
        '当前格式不支持直接追加，已改为自动。'};
    }
    const text = values.checkpoint_mode === 'stream' ?
      '每段编码后保存，可断点续作。合并时另需成片空间。改码率或换编码需要重新增强。' :
      values.container === 'mp4' ? '长片优先直接追加 MP4，无需预留第二份成片空间。首段保存后可实时对比。' :
      '长片按段编码，可断点续作。合并时另需成片空间。';
    return {enabled: true, text};
  }
  const codecNames = {
    hevc_nvenc: 'HEVC / GPU', h264_nvenc: 'H.264 / GPU', h264_cpu: 'H.264 / CPU',
    av1_nvenc: 'AV1 / GPU', av1_svt: 'AV1 / CPU', prores: 'ProRes', ffv1: 'FFV1'
  };
  function outputSummary(job) {
    const profile = job?.output_profile;
    if (!profile) return '';
    const { codec, requested_codec, frame_rate, hdr_mode, interpolation_note } = profile;
    const parts = [];
    if (codec) parts.push(codecNames[codec] || codec);
    if (frame_rate) {
      const [num, den = 1] = String(frame_rate).split('/').map(Number);
      const fps = num / den;
      if (Number.isFinite(fps) && fps > 0) parts.push(Number(fps.toFixed(3)) + ' fps');
    }
    const hdr = { static_hdr: '静态 HDR', sdr_tonemapped: 'HDR 转 SDR', sdr: 'SDR' }[hdr_mode];
    if (hdr) parts.push(hdr);
    if (profile.checkpoint_mode === 'append') parts.push('直接追加 MP4');
    if (profile.checkpoint_mode === 'stream') parts.push('分段编码');
    if (requested_codec && requested_codec !== codec) parts.push((codecNames[requested_codec] || requested_codec) + ' 编码失败，已切换编码');
    if (interpolation_note) parts.push(interpolation_note);
    return parts.join(' · ');
  }
  function performanceRows(m) {
    if (!m) return [];
    const rows = [];
    const seconds = ms => (ms / 1000).toFixed(2) + ' 秒';
    const elapsed = (name, ms) => {
      if (Number.isFinite(ms) && ms >= 0) rows.push([name, seconds(ms)]);
    };
    elapsed('总耗时', m.task_wall_ms);
    if (m.cache_lookup_ms != null && m.nr_evaluated_frames === 0)
      elapsed('查找与复用结果', m.cache_lookup_ms);
    if (['checkpoint', 'source_cache'].includes(m.timeline_source)) rows.push(['时间轴扫描', '已复用']);
    else elapsed('时间轴扫描', m.timeline_scan_ms);
    elapsed('引擎初始化累计', m.initialization_ms);
    if (m.stack_processing_ms > 0) {
      const fps = Number(m.stack_processing_fps);
      const speed = fps > 0 ? ' · ' + fps.toFixed(2) + ' 帧/秒（含预热）' : '';
      rows.push([m.layers ? m.layers + ' 层串联' : '多层串联', seconds(m.stack_processing_ms) + speed]);
    }
    if (m.engine_gpu_stage_ms?.motion_compute > 0) {
      const engines = new Set(m.nr_layers?.length ? m.nr_layers.map(row => row.motion_backend) : [m.motion_backend]);
      const lk = engines.size === 1 && engines.has('lk');
      const name = lk ? 'LK 光流计算' :
        engines.size === 1 && engines.has('nvof') ? '运动向量校验' : '运动处理';
      rows.push([name, 'GPU ' + seconds(m.engine_gpu_stage_ms.motion_compute) +
        (lk ? '' : '（不含光流硬件耗时）')]);
    }
    elapsed('处理线程等待输入', m.engine_stage_ms?.input_wait);
    elapsed('处理线程等待输出', m.engine_stage_ms?.output_wait);
    elapsed('分段校验', m.validation_ms);
    if (m.preview_wall_ms > 0) elapsed('预览', m.preview_wall_ms);
    return rows;
  }
  // A source PTS is included when start <= PTS < end, matching plan_segments().
  const epsilon = 0.0000005;
  function sourceTimes(map) {
    if (!map?.exact || !map.frames?.length) throw Error('无法读取原片帧时间，请稍后重试。');
    return map.frames.map(frame => frame.source_time);
  }
  function containsFrame(map, range) {
    return sourceTimes(map).some(t => t >= range.start - epsilon && t < range.end - epsilon);
  }
  function trimBoundary(map, range, duration, edge, target, step = 0) {
    const pts = sourceTimes(map);
    const candidates = edge === 'start'
      ? pts.filter(t => t < range.end - epsilon)
      : pts.filter(t => t > range.start + epsilon);
    if (edge === 'end' && duration > range.start && map.frames.at(-1).index === map.total_frames - 1) candidates.push(duration);
    if (!candidates.length) return null;
    let time;
    if (step > 0) time = candidates.find(t => t > range[edge] + epsilon);
    else if (step < 0) time = candidates.filter(t => t < range[edge] - epsilon).at(-1);
    else time = candidates.reduce((a, b) => Math.abs(b - target) < Math.abs(a - target) ? b : a);
    if (time == null) return null;
    if (edge === 'start' && target <= 0 && !step) time = 0;
    const preview = edge === 'start' ? time : pts.filter(t => t < time - epsilon).at(-1);
    if (preview == null) return null;
    return { time, preview };
  }
  function adjustRegion([x, y, w, h], [dx, dy], resize) {
    const limit = (value, min, max) => Math.min(max, Math.max(min, value));
    if (resize) {
      w = limit(w + dx / 100, .01, 1 - x);
      h = limit(h + dy / 100, .01, 1 - y);
    } else {
      x = limit(x + dx / 100, 0, 1 - w);
      y = limit(y + dy / 100, 0, 1 - h);
    }
    return [x, y, w, h].map(n => Math.round(n * 100000) / 100000);
  }
  // Retain a single bounded frame window per clock. A hit needs a neighbor on
  // each side unless this is the physical first or last frame of the source.
  function timelineWindow(){
    let last=null;
    return (owner,time,read)=>{
      if(last&&last.owner===owner){
        if(last.time===time)return last.promise;
        const map=last.map,frames=map?.frames;
        if(frames?.length){
          const first=frames[0],end=frames.at(-1);
          if((first.index===0||time>first.source_time+.0005)&&
             (end.index===map.total_frames-1||time<end.source_time-.0005))return last.promise;
        }
      }
      const entry={owner,time};
      last=entry;
      entry.promise=read().then(map=>{
        if(map?.frames?.length)entry.map=map;
        else if(last===entry)last=null;
        return map;
      },error=>{
        if(last===entry)last=null;
        throw error;
      });
      return entry.promise;
    };
  }
  return { owner, belongs, audioAllowed, checkpointHint, outputSummary, performanceRows, sourceTimes, containsFrame, trimBoundary, adjustRegion, timelineWindow, parseTimecode };
})();
if (typeof module !== 'undefined') module.exports = StudioCore;
