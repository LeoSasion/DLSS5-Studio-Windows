# DLSS Studio native renderer protocol 2

The capability field `video_nr_cache_version` identifies the on-disk model prediction cache. Version 3 validates per-frame SHA-256 digests and supports shorter temporal prefixes. Require a matching engine build manifest when packaging.

The Studio invokes this renderer directly for images and through `app/nr_video.py` for video. Query `video2dlssnr.exe --nr-capabilities` before using optional protocol features. A matched DLL is not proof that NGX evaluation works on a particular GPU or driver.

Build the renderer and its matching forwarder with:

```powershell
app/.venv/Scripts/python.exe -X utf8 -B packaging/build_engine.py --tests
```

The build script uses the extracted Microsoft compiler/SDK and NVIDIA import library prepared by `packaging/bootstrap_compiler.py`; it does not require a system Visual Studio installation. Outputs go to `source/out`, without overwriting the application runtime. Keep the forwarder and executable from the same validated build.

## Typed parameter ABI and NR model preset (2026-10-27)

The existing `--nr-preset` selects the NR creation hint; no additional UI or CLI is required. For the identified 310.9.16 runtimes, 1 selects legacy model A and 2 selects the lightweight, milder-output model B (not pixel-equivalent to A); 0 leaves selection automatic. This is independent of appearance style and the internal SR preset. Changing the hint requires a new feature, and the effective hint belongs in model/cache identity.

NR creation writes `DLSSNR.Hint.Render.Preset` as an I32. All host capability setters use the SDK's typed Parameter_Set APIs, and the forwarder uses the header's typed virtual Set overloads. Image, default video and high-precision video perform a typed I32/UInt32/float round trip before creating NR; a mismatch fails explicitly. There is no vtable scan or guessed fallback.

MSVC 19.44.35229 compilation of a small nonexecuted wrapper and disassembly of the pinned `nvsdk_ngx_d.lib` independently agree: float dispatch is at byte offset 48, UInt32 at 32, I32 at 24, D3D12-resource pointer at 8, void pointer at 0, and ULL at 56. MSVC places the overloaded Set group in reverse declaration order; the earlier claim that the core did not match the SDK came from treating textual header order as vtable order. The previous purported UInt slot 3 was I32, and the previous resource slot 0 was the void-pointer overload, not ULL. The implementation now leaves dispatch to those typed interfaces rather than copying these offsets into production code. Static evidence is in `packaging/build/native-abi-20261027/parameter_dispatch.asm` and `ngx-library-disassembly.txt` in the task workspace.

The forwarder retains `fwd_set_slots(int,int)`, `fwd_set_int_slot(int)` and the `NrModelParams` POD layout for old hosts; the two slot exports are compatibility no-ops. Deploy the executable and forwarder together. This source change does not rewrite GPU architecture, alter model binaries or promise compatibility with a new runtime/driver. Only static compilation/disassembly was performed for this ABI correction; no generated wrapper, rendering, GPU or tests were executed.

## Video pixels and color

- `--nr-pixel-format rgba`: interleaved unsigned 8-bit RGBA, the default.
- `--nr-pixel-format rgba64le`: interleaved unsigned 16-bit little-endian RGBA. Input and output use the same format and transfer.
- `--nr-transfer sdr|pq|hlg`: HDR requires `rgba64le`. `sdr` retains the existing sRGB approximation; it is not a claim of fully calibrated SDR mastering.
- `--nr-primaries auto|bt709|bt2020|smpte432`: HDR RGB primaries. `auto` uses BT.2020 for HDR. `smpte432` means P3-D65. Other HDR primaries need an explicitly supported conversion or a clear unsupported-format response in the caller.
- `--nr-fps <rate>`: media rate used by the temporal response, default 30. The caller owns source PTS and output time mapping; the native raw stream itself carries no timestamps.

PQ is converted to linear values relative to 203 cd/m² diffuse white. HLG uses scene-relative inverse OETF with code value 0.75 as diffuse white; no display-specific HLG OOTF is inferred. The model sees a fixed-exposure SDR proxy. HDR RGB is transformed to BT.709 for that proxy, with signed model corrections transformed back to the source gamut and added to the original linear anchor. The original HDR anchor is never round-tripped through a quantized SDR or different-gamut video file.

The P3-D65 matrices were derived by multiplying the linear RGB/XYZ rational matrices in the [W3C CSS Color 4 conversion reference](https://www.w3.org/TR/css-color-4/#color-conversion-code). PQ/HLG definitions follow BT.2100 transfer conventions. These transforms do not turn SDR input into a mastered HDR source.

## Postprocessing controls

- `--nr-stability 0..1`: stabilize signed enhancement corrections, default 0. History is motion compensated and rejected on source mismatch, off-frame motion or scene cuts. It does not average the original image.
- `--nr-protect x,y,width,height`: normalized original-image protection rectangle. `--nr-protect-region` is an alias. The inside is fully protected, with a narrow outer feather.
- `--nr-protect-skin 0..1`: conservative color-based skin protection. This is not semantic face recognition or identity restoration.
- `--nr-protect-highlights 0..1`: reduce enhancement corrections in source highlights.
- `--nr-edge-aware 0|1` enables a luminance-guided 4×4 reconstruction of bounded per-channel log gains for reduced SDR inference. Full-size inference and HDR retain their original correction path. Off by default.
- `--nr-protect-subtitles 0|1` restores high-contrast light strokes detected in the lower 40% of each video frame from the pre-NR anchor. The mask is rebuilt each frame with no temporal carry. Coloured, faint or unusually placed text may need manual protection. This step precedes external frame interpolation. Off by default.
- `--nr-render-scale .5..1`: scale only the NR proxy and motion guides, then reconstruct corrections onto the full-resolution anchor. Output dimensions and original high-frequency texture are retained. Default 1 does not reduce inference resolution.

Edge-aware reconstruction and subtitle protection change composition only. They may reuse the same raw model cache. A completed output or resumed composition must match both settings.

The existing model controls keep their previous ranges, including 0–200% controls and 0–100% color blending. `--nr-detail` and `--nr-color` are output composition controls; they do not change the model identity.

The SDR/default route keeps its GPU composition. Since the 2026-11-05 development preview, high precision, HDR, protection, temporal stability and model-stage replay use GPU FP32 proxy/residual/composition with integer RGBA8/16 packing. Source pixels are uploaded once; proxy generation, model encoding and temporal motion remain on the device. Model-cache writes still read the raw model output back. This path has only source review and shader/native compilation, not runtime or performance validation. See VIDEO-QUALITY.md.

## Ordered image layers

An engine with `image_layers_max: 5` supports one to five `--nr-image-layer` arguments with `--nr-run`. Their order is the entire chain. Omitting them keeps the single-pass options and image stage cache. With explicit layers the engine ignores the global model and blend values and skips the single-stage cache. Each argument is one CSV record.

```text
preset,style,intensity,local_structure,local_tone,global_tone,skin,detail,color,render_scale,protect_skin,protect_highlights,edge_aware
```

Preset hints are integers 1–3. The runtime decides which network a hint selects. A successful request for 3 does not establish the existence of a distinct model C. Style is 0–2, strengths through detail are 0–2, color and protection are 0–1, render scale is 0.5–1, and edge-aware is 0 or 1. Auto mask, UI correction, manual protection region, HDR mode and output geometry apply to every pass. Temporal stability has no effect on still images.

The renderer upscales once before the chain. Each pass computes a correction on its own grid and applies it to the previous full-size linear float result. No intermediate PNG is written. A failed pass stops processing that image before the final save. Each successful explicit pass emits `NRLAYER` JSON with its one-based index, requested preset and style, inference dimensions and elapsed wall time including any network rebuild. The final `NRMETRIC` counts completed images in `frames`, requested passes per image in `layers`, and successful evaluations across all images in `nr_evaluated_frames`.

## Bounded stage reuse

Images: `--nr-cache-dir <directory>` alongside `--nr-run` writes a `.nrstage` with the full-resolution linear anchor and native-resolution signed model correction. The complete stage is limited to 256 MiB. `--nr-recompose <stage> --out <directory>` applies detail, color and protection without initializing the GPU or NGX. Malformed, truncated, unsupported or oversized stages are rejected. Image stages are linear SDR.

Video callers pass `--nr-cache-dir <directory> --nr-cache-frames <N> --nr-cache-key <identity>`. The identity covers source content, decoded geometry, first decoded frame, warmup/reset policy, actual runtime/driver/model identity and native model/motion settings. The caller supplies the requested frame count separately. A complete stage can serve a shorter prefix from the same first frame. Detail, color, protection, stability and delivery settings are applied again on replay.

The native header also binds model parameters, dimensions, motion, SR preset, transfer, raw format and primaries. The 2026-11-05 algorithm identity binds scene/motion/proxy version 7, the selected VSR/DLSS upscaler, source FPS and the actual NVOFA/LK backend used for model motion; every frame binds the full-resolution linear anchor fingerprint and the stored NR payload checksum. Only complete model stages whose estimated size is at most 1 GiB are enabled. Native half-float NR output is stored; original full-resolution floating frames are not duplicated in this video cache. The caller still decodes the source and reconstructs the anchor and flow on replay.

The writer publishes the file after every expected frame has completed. The reader checks the complete file size and format version, then verifies SHA-256 of the linear input and half-float prediction for each frame it consumes. A bad frame raises `NR cache identity mismatch` and the video pipeline retries that segment once. An incomplete file, a different header identity, or an older cache format triggers fresh inference. Oversized stages use normal processing.

## Timing and ownership

`NRMETRIC {JSON}` reports version, frame/reset counts, initialization and wall time, synchronized stage wall times and available GPU timestamp durations. Model-cache replay reports `cached_nr_frames` and zero `stage_ms.nr`/`gpu_stage_ms.nr`. Image recomposition reports `cache: "recompose"`.

`NRTRANSFER {JSON}` records upload/readback buffer allocation counts and fence waits. Upload and readback staging resources are reused only after the synchronous transfer fence has completed. Default GPU composition and the following readback copy share a submission; allocator and descriptor lifetime still extends to the completed fence. Pipeline stage wall durations are diagnostic components and can overlap threaded I/O; do not add them to infer total elapsed time.

Reader and writer queues are bounded by frame memory. Truncated input, broken output or evaluation exceptions close queues and cancel synchronous pipe I/O before joining threads. Application-level cancellation and process ownership remain the responsibility of `ProcessGroup`.

## Validation

`tests/nr_post_tests.cpp` checks PQ reference points, HLG diffuse white, transfer round trips, more than 256 retained levels, P3 matrix reversibility, full-resolution anchor preservation, alpha, protection and temporal motion/disocclusion behavior. `tests/test_main.cpp` covers CLI validation and GPU resource/transfer behavior, including buffer reuse and one-fence producer/readback submission.

Integration evidence is under `outputs/core-optimization-validation` and `outputs/optimization-video-2026-10-26` in the task workspace. GPU support and performance claims remain specific to the tested hardware, runtime, sample and settings; no cross-GPU or blanket 4K speedup is implied.


2026-11-05 R2: native-size `--nr-detail 0` without motion visualization copies decoded raw frames directly, using at most 1 MiB of transfer memory and no GPU/NGX initialization. It reports `bypassed_nr_frames` and `nr_evaluated_frames: 0`. New engines report actual successful `nr_evaluated_frames` explicitly; callers retain a frames-minus-cache-minus-bypass fallback for old engines. This count includes pre-roll and excludes motion visualization. GPU post metrics include `gpu_stage_ms.composite` (compute only), while wall composite time includes synchronization and packed readback. Raw cache transfer now preserves FP16 payloads without float expansion; uncached frames do not calculate a source fingerprint. Packaged engines embed the six new post/flow shaders; `--runtime-shaders` selects source-build fallback compilation.

## R2 review revision — 2026-11-05

The application pipeline identity is `studio-render-6-fps-flow-bound-history`. Native model-stage identity includes source FPS because scene debounce and temporal evaluation depend on it. Automatic motion selection binds the backend that actually initialized, so a hardware-flow failure cannot replay predictions created with another motion backend. Stability-only flow remains a post control when model motion is disabled.

Scene initialization resets history without starting the weak-cut debounce window. The next frame can therefore reset a genuine cut; actual cuts still debounce weak transient evidence. NVOFA owns its registered resources until shutdown and cleans partially initialized state before LK fallback. Fence bookkeeping advances only after a successful API submission.

This revision was exercised on an NVIDIA RTX PRO 6000 Blackwell Workstation Edition, driver 591.86, signed NR 310.9.16.0, preset 2. Actual image/video NR, full/scaled GPU post paths, FP16 cache replay, FPS cache invalidation, RGBA8/16 passthrough (including truncated input rejection), PQ/HLG and LK execution passed. A 4-frame cache replay produced the same raw output SHA-256 as its fresh render. Full-frame HDR protection differed from the original by at most 1 LSB for PQ and 0 for HLG in the synthetic 16-bit fixture. These are functional and precision checks on short fixtures, not a general image-quality score or cross-GPU benchmark.

The isolated desktop E2E also passed real upload, render/download, synchronized source/result playback, current-frame capture, clip offsets, narrow-window layout, 4K landscape/portrait *preview layout*, themes, history/presets, polling/submission recovery and service cleanup after close. The 4K preview checks do not represent a long 4K NR export test. NVIDIA VSR remains disabled without the official SDK.


### Performance counters for the ordered video pipeline

The optional `stage_ms.cache_write` counter measures the CPU work to hash and write prediction records. It can overlap GPU rendering. The `readback` counter now includes the wait for the NR command and copy when they share a submission. Use `gpu_stage_ms.nr` to compare the actual GPU work and `wall_ms` for elapsed time. Stage counters must not be summed. Cache format 3, record order, payload identity and the completion check remain unchanged.

### Ordered video layers

`app/nr_video.py --nr-layers` accepts a JSON array of up to five objects in processing order. An omitted flag or `[]` keeps the original single-pass settings. A nonempty array replaces the single-pass model and composite controls. Each object gets its own defaults. For example, the following two passes use different models and working resolutions.

```json
[{"preset":1,"render_scale":0.5,"edge_aware":true},{"preset":3,"local_tone":0.5,"detail":0.6}]
```

| Field | Values | Default |
| --- | --- | --- |
| `preset` | 1, 2 or 3 (A, B or C model hint) | 2 |
| `style` | 0, 1 or 2 (default, natural or cinematic) | 1 |
| `intensity`, `local_structure`, `local_tone`, `global_tone`, `skin`, `detail` | 0–2 | 1 |
| `color` | 0–1 | 1 |
| `render_scale` | 0.5–1 | 1 |
| `stability`, `protect_skin`, `protect_highlights` | 0–1 | 0 |
| `edge_aware` | Boolean, active for reduced-resolution SDR | false |

The adapter, output size, motion settings, UI correction, automatic mask, protected rectangle and subtitle protection apply across the chain. Motion visualization requires the ordinary single-pass mode. The runtime decides which network fulfills each model hint.

Each segment is decoded once. Every layer processes the complete sequence, including warm-up and look-ahead, before its composite feeds the next layer. The first layer performs any requested native enlargement. If external Maxine VSR is selected, all layers run at source size and VSR runs once at the end. Changing `render_scale` changes the model grid while preserving output geometry. The final stage trims warm-up, restores source timestamps and writes the lossless checkpoint. Interpolation and delivery encoding follow segment processing.

`--nr-stack-mode auto` chooses a path for the entire selection. When complete model predictions would exceed 1 GiB across all segments and layers, the worker requests a resident stack. Shorter jobs retain per-layer model reuse. Native enlargement, subtitle protection or any layer with `detail=0` requires serial processing. Explicit `resident` and `serial` select a path subject to those constraints.

**Resident mode** invokes one native process for each segment, with raw `rgba64le` input and output. It passes `--nr-video-layer` once for each layer including the first. Each argument is a 14-field CSV record in this order.

```text
preset,style,intensity,local_structure,local_tone,global_tone,skin,detail,color,render_scale,protect_skin,protect_highlights,edge_aware,stability
```

The boolean is encoded as 0 or 1. The intermediate layers remain on the GPU. A successful native run emits a single `NRMETRIC` with `stack_mode` set to `resident` and a one-based `nr_layers` array in request order. The worker checks every layer's model and frame counts. In automatic mode, an initial `NRSTACK_UNAVAILABLE` failure triggers a fresh disk-space check and a serial retry. Once any segment has been committed, resource exhaustion pauses the job so it can resume with the same processing path.

**Serial mode** starts a separate native process for each layer. At most two temporary raw files are live. Each uses `width × height × 8 × segment_frames` bytes including warm-up and look-ahead. Automatic serial processing targets 4 GiB per file, subject to a minimum cap of one second of visible frames plus temporal padding. Explicit serial mode keeps the requested segment duration. A pause between layers preserves committed segments. The current segment restarts at layer one and may reuse verified predictions. Multi-layer jobs share a 1 GiB prediction-cache budget across layers and segments. Cache identity includes every upstream composite. A corrupt record causes one retry of that layer from the same input.

The checkpoint records the execution path in `metrics.stack_mode`, whether automatic fallback occurred in `metrics.stack_fallback` and peak raw intermediate file bytes in `metrics.stack_temp_bytes`. This byte count excludes model caches, lossless checkpoints and final output.

The checkpoint stores the normalized recipe in `nr_layers`, the number of passes in `metrics.layers` and per-pass totals in `metrics.nr_layers`. Each segment retains its native records in `metrics.layers`. The sum of evaluated, cached and bypassed frames must equal the expected input count in every pass. These counters include temporal padding. Fully reused segments contribute no new model work. For delivered throughput use the number of delivered source frames and elapsed wall time. Summed layer evaluations can exceed the source frame count.
