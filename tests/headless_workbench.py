"""Run a real, headless GPU smoke test on a private copy of a staged portable package.

Usage: python -B tests/headless_workbench.py --package "path/to/DLSS Studio" --out "path/to/evidence"
Use --still-layers with STUDIO_TEST_STILL_IMAGE pointing to a portrait PNG to exercise character presets.
Requires an RTX GPU and Playwright's Python bindings with Chromium in the test environment.
The service-only --smoke-test path returns before desktop creation or single-instance activation.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request

from playwright.sync_api import expect, sync_playwright


@contextmanager
def isolated_workspace():
    workspace = tempfile.TemporaryDirectory(prefix="studio-smoke-")
    try:
        yield Path(workspace.name).resolve()
    finally:
        # Windows may briefly retain a handle to a child's working directory.
        for delay in (0, .1, .25, .5, 1, 2):
            time.sleep(delay)
            try:
                workspace.cleanup()
                break
            except PermissionError:
                if delay == 2:
                    raise


def stage(package, root):
    # Never load a user's queue, uploads, results, logs, or an updater state.
    for name in ("DLSS Studio.exe", "WebView2Loader.dll", "Microsoft.Web.WebView2.Core.dll",
                 "Microsoft.Web.WebView2.WinForms.dll"):
        shutil.copy2(package / name, root / name)
    for folder in ("runtime", "app/web", "app/out"):
        shutil.copytree(package / folder, root / folder)
    for file in (package / "app").iterdir():
        if file.suffix == ".py" or file.name == "dlss5-components.json":
            shutil.copy2(file, root / "app" / file.name)


def exercise(page, url, out, results, root):
    def switch_dock(edge):
        page.locator("#preferences-button").click()
        page.locator(f'[name="dock"][value="{edge}"]').check()
        page.keyboard.press("Escape")
        expect(page.locator("#preferences-button")).to_be_focused()
        expect(page.locator("html")).to_have_attribute("data-dock", edge)
        panel = page.locator(".canvas-panel").bounding_box()
        dock = page.locator(".inspector").bounding_box()
        if edge == "right":
            assert dock["x"] >= panel["x"] + panel["width"] - 1
        else:
            assert dock["y"] >= panel["y"] + panel["height"] - 1

    def get(path):
        response = page.request.get(url + path)
        assert response.ok, (path, response.status)
        return response.json()

    def run_job(pause=False):
        with page.expect_response(lambda res: res.url == url + "/api/jobs" and res.request.method == "POST",
                                  timeout=30000) as accepted:
            page.locator("#start-button").click()
        resp = accepted.value
        assert resp.ok, resp.text()
        job_id = resp.json()["id"]
        path = "/api/jobs/" + job_id
        if pause:
            page.locator("#pause-job").click()
            expect(page.locator("#pause-job")).to_have_text("继续", timeout=60000)
            assert get(path)["status"] == "paused"
            assert any(row["id"] == job_id and row["status"] == "paused" for row in
                       json.loads((root / "app/studio-state.json").read_text(encoding="utf8"))["jobs"])
            page.locator("#pause-job").click()
            results["pause_resume"] = True
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            job = get(path)
            if job["status"] not in ("running", "queued", "pausing", "cancelling"):
                break
            page.wait_for_timeout(350)
        assert job["status"] == "done", (job.get("message"), str(job.get("log"))[-1200:])
        link = page.locator("#download")
        expect(link).to_have_attribute("href", path + "/download", timeout=15000)
        with page.expect_download() as saving:
            link.click()
        data = Path(saving.value.path()).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        assert sha == job["result_sha256"] and len(data) > 0
        results["jobs"].append(dict(status=job["status"], size=len(data), sha256=sha,
                                    title=link.get_attribute("title"), profile=job.get("output_profile"),
                                    mode=job.get("cache_mode"), metrics=job.get("metrics")))
        if job["asset"]["kind"] == "video":
            streams = json.loads(subprocess.check_output([
                root / "app/out/ffprobe.exe", "-v", "error", "-show_entries",
                "stream=codec_name,width,height,nb_frames,display_aspect_ratio", "-of", "json", saving.value.path()],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15))["streams"]
            assert [t["codec_name"] for t in streams] == ["h264", "aac"], streams
            assert int(streams[0]["nb_frames"]) == results["source_frames"]
            results["jobs"][-1]["streams"] = streams
        print("download", len(data), sha, flush=True)
        return job

    page.goto(url, wait_until="load")
    page.wait_for_function("window.StudioFinish && window.StudioQuick && document.querySelector('.brand-icon').naturalWidth")
    logo = page.locator(".brand-icon")
    expect(logo).to_be_visible()
    # CSS reserves the icon box before the bitmap is decoded.
    expect(logo).to_have_js_property("naturalWidth", 96)
    expect(logo).to_have_js_property("naturalHeight", 96)
    expect(page.locator('link[rel="icon"]')).to_have_attribute("href", "/assets/robot.ico")
    page.locator('[data-mode="video"]').click()
    fixture = Path(__file__).parent / "fixtures/video-compare.mp4"
    with page.expect_response(lambda res: res.url == url + "/api/upload") as upload:
        page.locator("#file-input").set_input_files(fixture)
    asset = upload.value.json()
    assert asset["audio_codecs"] == ["aac"], asset
    timeline = get("/api/assets/" + asset["id"] + "/timeline?time=1&count=5")
    assert timeline["exact"] and len(timeline["frames"]) == 5
    results["source_frames"] = timeline["total_frames"]
    expect(page.locator("#start-button")).to_be_enabled(timeout=30000)
    page.locator("#size-preset").select_option(index=0)
    page.locator("#video-settings summary").filter(has_text="视频导出").click()
    page.locator("#codec").select_option("h264_nvenc")
    page.locator("#container").select_option("mp4")
    page.locator("#settings-dialog .done").click()
    def stable_lookup(payload):
        # A concurrent render can leave driver-managed model metadata in
        # transition. Wait for a usable identity, never retry a cache miss.
        deadline = time.monotonic() + 150
        while True:
            reply = page.request.post(url + "/api/cache/lookup", data=payload)
            assert reply.ok, reply.text()
            if reply.json()["cacheable"]:
                return reply
            assert time.monotonic() < deadline, "Driver identity remained unavailable"
            page.wait_for_timeout(500)

    stable_lookup(page.evaluate("settings()"))
    first = run_job(pause=True)
    assert first["metrics"]["nr_evaluated_frames"] > 0
    page.locator("#status-button").click()
    panel = page.locator("#job-performance")
    expect(panel.locator("summary span")).to_contain_text("总耗时")
    panel.locator("summary").click()
    expect(panel.locator("dl")).to_be_visible()
    expect(panel.locator("dl")).to_contain_text("引擎初始化累计")
    page.locator("#close-log").click()
    result = stable_lookup(first["settings"])
    assert result.json()["exact"], (first.get("cache_safe"), first["cache_key"], result.text())
    results["exact_lookup"] = True
    second = run_job()
    assert second["id"] != first["id"] and second.get("reused_from") == first["id"]
    assert second["metrics"]["nr_evaluated_frames"] == 0 and first["result_sha256"] == second["result_sha256"]
    expect(panel.locator("summary span")).to_contain_text("查找与复用结果")
    expect(panel.locator("dl")).not_to_contain_text("引擎初始化累计")
    results["performance_panel"] = True
    # Switch during playback, not just before starting both decoders. A result
    # seek used to trigger a waiting/pause loop with almost no media progress.
    page.wait_for_function("videoPlayer.canCompare()")
    page.locator('[data-view="original"]').click()
    clock = page.locator("#video-time")
    clock.locator("button").click()
    clock.locator("input").fill("99:59:59")
    page.keyboard.press("Enter")
    assert clock.locator("input").evaluate("el=>!!el.validationMessage")
    clock.locator("input").fill("00:00.375")
    page.keyboard.press("Enter")
    page.wait_for_function("Math.abs(videoPlayer.source.currentTime - .375) < .01 && !videoPlayer.source.seeking")
    clock.locator("button").click()
    clock.locator("input").fill("0")
    page.keyboard.press("Escape")
    expect(clock.locator("button")).to_be_focused()
    assert abs(page.evaluate("videoPlayer.source.currentTime") - .375) < .01
    results["timecode"] = True
    page.evaluate("videoPlayer.seek(0)")
    page.wait_for_function("!videoPlayer.source.seeking && videoPlayer.canCapture()")
    page.evaluate("""() => {
        const s=videoPlayer.source,r=videoPlayer.result;
        window.playStats={pauses:0,seeks:0};
        s.addEventListener('pause',()=>playStats.pauses++);
        r.addEventListener('seeking',()=>playStats.seeks++);
        return videoPlayer.play();
    }""")
    page.wait_for_function("videoPlayer.source.currentTime > 0.35")
    page.locator('[data-view="compare"]').click()
    page.wait_for_function("videoPlayer.view==='compare' && !videoPlayer.result.hidden")
    switch_dock("bottom")
    expect(page.locator("#paired-view")).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(1300)
    playback = page.evaluate("""() => {
        const s=videoPlayer.source,r=videoPlayer.result;
        const report={...playStats,source:s.currentTime,result:r.currentTime,playing:!s.paused&&!r.paused};
        videoPlayer.pause();
        return report;
    }""")
    results["playback_diagnostics"] = page.evaluate("videoPlayer.playbackStats()")
    results["compare_playback"] = playback
    assert playback["playing"] and playback["source"] > 1.2 and playback["pauses"] <= 1, playback
    assert abs(playback["source"] - playback["result"]) < .12 and playback["seeks"] <= 2, playback
    page.wait_for_function("!videoPlayer.source.seeking && !videoPlayer.result.seeking")
    page.screenshot(path=out / "gpu-video.png", animations="disabled")
    # No duplicate videos or settings are created when changing the dock.
    assert page.locator("video").count() == 2
    assert page.locator("#settings-form").count() == 1
    before = page.evaluate("[state.asset.id,state.output.id,videoPlayer.source.currentTime,settings()]")
    page.locator("#more-button").click()
    expect(page.locator(".advanced summary")).to_be_focused()
    page.locator(".advanced summary").click()
    page.locator("#settings-dialog .done").click()
    expect(page.locator("#more-button")).to_be_focused()
    switch_dock("right")
    expect(page.locator("#video-compare-slider")).to_be_visible()
    assert page.evaluate("[state.asset.id,state.output.id,videoPlayer.source.currentTime,settings()]") == before
    page.locator("#next-frame").click()
    page.wait_for_function("t=>videoPlayer.source.currentTime>t&&!videoPlayer.source.seeking", arg=before[2])
    page.locator("#test-frame").click()
    page.wait_for_function("state.framePreview && !state.busy && videoPlayer.canCompare()", timeout=90000)
    expect(page.locator("#download-label")).to_have_text("下载此帧")
    switch_dock("bottom")
    expect(page.locator("#video-frame-result")).to_be_visible()
    # Exercise the same error handlers as a failed media decode. A failed
    # preview must never label the source as the enhanced result.
    page.locator("#video-frame-result").dispatch_event("error")
    expect(page.locator("#notice")).to_be_visible()
    expect(page.locator("#notice-text")).to_contain_text("单帧预览加载失败")
    page.locator("#previous-frame").click()
    page.wait_for_function("!state.framePreview && !videoPlayer.source.seeking")
    page.wait_for_function("videoPlayer.canCompare()")
    page.locator("#paired-view").click()
    download = page.locator("#download").get_attribute("href")
    assert download
    page.locator("#video-result").dispatch_event("error")
    expect(page.locator("#video-source-label")).to_be_visible()
    expect(page.locator("#video-result-label")).to_be_hidden()
    for selector in ("#paired-view", "[data-view=compare]", "[data-view=result]", "#difference-view"):
        expect(page.locator(selector)).to_be_disabled()
    expect(page.locator("#download")).to_have_attribute("href", download)
    results["failed_preview_fallback"] = True
    expect(page.locator(".view-switch")).to_be_hidden()
    previous = page.evaluate("state.output.preview")
    page.locator("#build-preview").click()
    page.wait_for_function("old=>state.output?.preview && state.output.preview!==old && videoPlayer.canCompare()",
                           arg=previous, timeout=90000)
    expect(page.locator("#build-preview")).to_be_hidden()
    expect(page.locator("#paired-view")).to_be_enabled()
    expect(page.locator("#download")).to_have_attribute("href", download)
    assert page.request.get(url + download, headers={"Range": "bytes=0-63"}).ok
    results["rebuilt_preview"] = True
    results["video_layouts"] = True
    # A shorter range cannot reuse the complete output. It should hit the v3 neural cache.
    settings = dict(first["settings"], job_kind="clip", clip_start=0., clip_duration=1., request_id=None)
    stable_lookup(settings)
    result = page.request.post(url + "/api/jobs", data=settings)
    assert result.ok, result.text()
    clip_id = result.json()["id"]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        clip = get("/api/jobs/" + clip_id)
        if clip["status"] not in ("running", "queued"):
            break
        page.wait_for_timeout(350)
    assert clip["status"] == "done", (clip.get("message"), str(clip.get("log"))[-1200:])
    results["clip"] = {"metrics": clip["metrics"], "profile": clip["output_profile"]}
    print("clip cached frames", clip["metrics"]["cached_nr_frames"], flush=True)
    assert clip["metrics"]["nr_evaluated_frames"] == 0, clip["metrics"]
    assert clip["metrics"]["cached_nr_frames"] == clip["metrics"]["frames"] == 8

    # Pause an actual direct-append job, open the saved prefix from history,
    # then complete it after closing the comparison. No prebuilt proxy.
    settings = dict(first["settings"], checkpoint_mode="append", segment_seconds=1,
                    request_id=None, intensity=.61)
    stable_lookup(settings)
    accepted = page.request.post(url + "/api/jobs", data=settings)
    assert accepted.ok, accepted.text()
    live_id = accepted.json()["id"]
    path = "/api/jobs/" + live_id
    deadline = time.monotonic() + 60
    # A pause before the first commit can legitimately leave no playable frames.
    while not get(path + "/live")["available"] and time.monotonic() < deadline:
        assert get(path)["status"] in ("queued", "running")
        page.wait_for_timeout(100)
    assert page.request.post(url + path + "/pause").ok
    while get(path)["status"] == "pausing" and time.monotonic() < deadline:
        page.wait_for_timeout(200)
    assert get(path)["status"] == "paused"
    available = get(path + "/live")["available"]
    assert available > 0
    page.locator("#history-button").click()
    page.locator(".history-actions").first.get_by_role("button", name="打开素材").click()
    expect(page.locator("#live-open")).to_be_enabled(timeout=10000)
    with page.expect_response(lambda r: "/live/window?" in r.url) as window:
        page.locator("#live-open").click()
    assert window.value.headers["cache-control"] == "no-store"
    page.wait_for_function("document.querySelector('#live-media').currentTime > .1")
    page.locator("[data-live-mode=pair]").click()
    page.wait_for_function("document.querySelector('#live-canvas').width === document.querySelector('#live-media').videoWidth")
    page.locator("#live-clock button").click()
    page.locator("#live-clock input").fill("0.25")
    page.keyboard.press("Enter")
    page.wait_for_function("Math.abs(document.querySelector('#live-media').currentTime - .25) < .02")
    expect(page.locator("#live-play")).to_have_text("播放")
    page.locator("#live-time").focus()
    page.keyboard.press("Home")
    page.wait_for_function("document.querySelector('#live-media').currentTime < .5")
    page.screenshot(path=out / "live-compare.png")
    page.locator("#live-close").click()
    expect(page.locator("#live-media")).to_have_count(0)
    stable_lookup(settings)
    page.locator("#pause-job").click()
    page.wait_for_function("state.jobRecord?.status === 'done'", timeout=120000)
    final = get(path)
    assert final["metrics"]["reused_frames"] > 0
    completed = get(path + "/live")
    assert completed["available"] == final["comparison"]["duration"] >= available
    assert completed["version"] == final["comparison"]["key"]
    results["live"] = dict(available=available, resumed=final["metrics"]["reused_frames"])
    # Opening a history item restores its settings, including shared image
    # intensity. Compare the two image frontends with the same defaults.
    page.evaluate("values => applySettings(values)", first["settings"])

    page.locator('[data-mode="image"]').click()
    expect(page.locator("#download")).not_to_have_attribute("href", second["download"])
    # Generate two distinct inputs with the same basename for both UIs.
    for index in (0, 1):
        folder = root / f"input{index}"
        folder.mkdir()
        subprocess.run([root / "app/out/ffmpeg.exe", "-v", "error", "-nostdin", "-ss", str(index),
                        "-i", fixture, "-frames:v", "1", folder / "sample.png"], check=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        page.locator("#file-input").set_input_files(folder / "sample.png")
        expect(page.locator("#start-button")).to_be_enabled(timeout=30000)
        page.locator("#size-preset").select_option(index=0)
        run_job()
    assert results["jobs"][-1]["sha256"] != results["jobs"][-2]["sha256"]
    page.locator("#paired-view").click()
    page.locator("#zoom-native").click()
    page.wait_for_function("document.querySelector('#result-image').naturalWidth>0")
    assert page.evaluate("""() => {
        const a=document.querySelector('#source-image').getBoundingClientRect();
        const b=document.querySelector('#result-image').getBoundingClientRect();
        return a.width===b.width&&a.x<b.x&&Math.abs(b.width-document.querySelector('#result-image').naturalWidth)<1
    }""")
    # The compact drawer must not be trapped behind a fullscreen preview.
    page.set_viewport_size({"width": 660, "height": 410})
    page.locator("#fullscreen").click()
    page.wait_for_function("!!document.fullscreenElement")
    page.locator(".mobile-settings").click()
    page.wait_for_function("!document.fullscreenElement")
    expect(page.locator(".inspector-close")).to_be_focused()
    page.locator(".inspector-close").click()
    expect(page.locator(".mobile-settings")).to_be_focused()
    assert page.evaluate("!document.querySelector('.canvas-panel').inert")
    results["compact_fullscreen"] = True
    page.set_viewport_size({"width": 1440, "height": 960})
    page.locator('[data-theme="light"][type=button]').click()
    page.reload(wait_until="networkidle")
    expect(page.locator("html")).to_have_attribute("data-dock", "bottom")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    switch_dock("right")
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    results["image_layouts"] = results["preferences_restored"] = True
    # Desktop scaling can leave just 660 × 410 CSS pixels for the preferences.
    page.set_viewport_size({"width": 660, "height": 410})
    page.add_init_script("""window.__DLSS_DESKTOP__=true;
        window.chrome=window.chrome||{};
        window.chrome.webview={postMessage(){},addEventListener(){}};""")
    page.reload(wait_until="networkidle")
    page.locator("#preferences-button").click()
    dialog = page.locator("#preferences-dialog")
    expect(dialog.locator(".theme-switch")).to_be_visible()
    expect(dialog.locator("#smooth-playback")).to_be_checked()
    expect(dialog.locator("#quick-enabled")).to_be_checked()
    assert dialog.evaluate("el => el.scrollHeight <= el.clientHeight + 1")
    dialog.locator('[data-theme="dark"]').click()
    if page.locator("html").get_attribute("data-glass") != "on":
        dialog.locator("#glass-toggle").click()
    for edge in ("bottom", "right"):
        dialog.locator(f'[name="dock"][value="{edge}"]').check()
        expect(page.locator(".workspace")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    dialog.locator(".done").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.set_viewport_size({"width": 1440, "height": 960})
    expect(page.locator(".appearance-controls .theme-switch")).to_be_visible()
    results["compact_preferences"] = True
    assert not results["errors"], results["errors"]


def first_run(page, url, out, report, root):
    """Use bundled media and the device recommendation with a real GPU."""
    page.goto(url, wait_until="load", timeout=45000)
    expect(page.locator("#try-sample")).to_be_enabled(timeout=30000)
    page.screenshot(path=out / "start.png")
    for mode in ("image", "video"):
        if mode == "video":
            page.locator("[data-mode=video]").click()
        with page.expect_response(lambda res: res.url == url + "/api/upload", timeout=30000) as uploaded:
            page.locator("#try-sample").click()
        assert uploaded.value.ok, uploaded.value.text()
        expect(page.locator("#start-button")).to_be_enabled(timeout=30000)
        page.locator("#preferences-button").click()
        version = json.loads((root / "app/web/version.json").read_bytes())["version"]
        expect(page.locator("#studio-updates")).to_contain_text(version)
        page.locator("#preferences-guide").click()
        report[mode + "_recommendation"] = page.locator("#device-guide").inner_text()
        page.screenshot(path=out / (mode + "-guide.png"))
        page.locator("#guide-apply").click()
        count = page.evaluate("state.layers.length")
        assert count in (1, 2)
        if mode == "video":
            report["codec"] = page.locator("#codec").input_value()
        with page.expect_response(lambda res: res.url == url + "/api/jobs" and res.request.method == "POST") as accepted:
            page.locator("#start-button").click()
        assert accepted.value.ok, accepted.value.text()
        job_id = accepted.value.json()["id"]
        page.wait_for_function("id=>state.output?.id===id&&!state.busy", arg=job_id, timeout=120000)
        job = page.request.get(url + "/api/jobs/" + job_id).json()
        assert len(job["settings"]["layers"]) == count
        report[mode] = job["metrics"]
        assert job["metrics"]["nr_evaluated_frames"] >= count
        page.screenshot(path=out / (mode + "-result.png"))
    assert not report["errors"], report["errors"]


def still_layers(page, url, out, report, root):
    """Image-only path. No timeline, video fixture, desktop window or Gradio launch."""
    page.goto(url, wait_until="load")
    expect(page.locator("#try-sample")).to_be_enabled(timeout=30000)
    portrait = os.environ.get("STUDIO_TEST_STILL_IMAGE")
    if portrait:
        page.locator("#file-input").set_input_files(Path(portrait).resolve(strict=True))
    else:
        page.locator("#try-sample").click()
    expect(page.locator("#start-button")).to_be_enabled(timeout=30000)
    page.locator("#open-layers").click()
    expect(page.locator("#layer-recipes [data-recipe=real3d]")).to_be_visible()
    expect(page.locator("#layer-recipes [data-recipe=cel]")).to_be_hidden()
    page.locator("[data-recipe=real3d] button").first.click()
    expect(page.locator("#layer-light_guard")).to_have_value("0.75")
    expect(page.locator("#layer-local_structure")).to_have_value("0.7")
    expect(page.locator("#layer-denoise")).to_have_value("0")
    page.locator("#layer-list button").nth(1).click()
    expect(page.locator("#layer-edge_restore")).to_have_value("0.4")
    page.locator("#layers-library").click()
    page.locator("[data-recipe=grain] button").first.click()
    expect(page.locator("#layer-list button")).to_have_count(1)
    expect(page.locator("#layer-denoise")).to_have_value("0.6")
    page.locator("#layers-library").click()
    page.locator("[data-recipe=jpeg] button").first.click()
    expect(page.locator("#layer-denoise")).to_have_value("0.85")
    expect(page.locator("#layer-edge_restore")).to_have_value("0")
    expect(page.locator("#layers-test")).to_have_text("处理并对比")
    page.locator("#layers-library").click()
    page.locator("#layer-recipes summary").click()
    expect(page.locator("#layer-recipes [data-recipe=scenery]")).to_be_visible()
    page.locator("#layers-dialog").screenshot(path=out / "library.png")
    page.locator("[data-recipe=acface] button").first.click()
    expect(page.locator("#layer-mask")).to_be_checked()
    expect(page.locator("#layer-ranges .skin-hint")).to_be_hidden()
    assert not page.evaluate("settings().auto_mask")
    page.locator("#layers-library").click()
    page.locator("[data-recipe=noisy] button").first.click()
    expect(page.locator("#layer-list button")).to_have_count(2)
    expect(page.locator("#layer-denoise")).to_have_value("1")
    expect(page.locator("#layer-ranges .skin-hint")).to_be_visible()
    page.locator("#layer-skin").focus()
    expect(page.locator("#layer-tip")).to_contain_text("自动遮罩已关闭")
    page.locator("#layer-mask").check()
    expect(page.locator("#layer-ranges .skin-hint")).to_be_hidden()
    expect(page.locator("#layer-tip")).to_contain_text("交给模型")
    assert not page.evaluate("settings().auto_mask")
    page.locator("#layer-mask").uncheck()
    page.locator("#layer-taper").click()
    expect(page.locator("#layer-detail")).to_have_value("0.7")
    page.locator("#layer-taper").click()
    expect(page.locator("#layer-detail")).to_have_value("0.35")
    if portrait:
        page.locator("#layer-add").click()
        expect(page.locator("#layer-detail")).to_have_value("0.15")
        expect(page.locator("#layer-denoise")).to_have_value("0")
        expect(page.locator("#layer-light_guard")).to_have_value("0.95")
        expect(page.locator("#layer-tip")).to_contain_text("未重复降噪")
        page.locator("#layer-remove").click()
        page.locator("#layer-copy").click()
        expect(page.locator("#layer-denoise")).to_have_value("0.55")
        page.locator("#layer-remove").click()
        page.locator("#layer-list button").first.click()
    page.locator("#layers-library").click()
    selected = "portrait5" if portrait else "scenery"
    page.locator(f"[data-recipe={selected}] button").first.click()
    expect(page.locator("#layer-list button")).to_have_count(5 if portrait else 3)
    expect(page.locator("#layer-mask")).to_be_checked(checked=bool(portrait))
    page.locator("#layers-dialog").screenshot(path=out / "editor.png")
    recipe = page.evaluate("key=>options.image_recipes.find(i=>i.id===key).layers", selected)
    for repeat in range(2):
        with page.expect_response(lambda r: r.url == url + "/api/jobs" and r.request.method == "POST") as accepted:
            page.locator("#layers-test").click()
        assert accepted.value.ok, accepted.value.text()
        jid = accepted.value.json()["id"]
        page.wait_for_function("id=>state.job===id&&!state.busy", arg=jid, timeout=120000)
        job = page.request.get(url + "/api/jobs/" + jid).json()
        assert job["status"] == "done", job.get("message")
        assert job["settings"]["layers"] == recipe
        assert job["settings"]["auto_mask"] is bool(portrait)
        assert len(job["layer_previews"]) == len(recipe) - 1
        identity = job.get("runtime", {})
        report.setdefault("attempts", []).append({
            "evaluated": job["metrics"]["nr_evaluated_frames"],
            "cache_hit": job.get("cache_hit", False),
            "cache_safe": job.get("cache_safe", True),
            "cache_key": job.get("cache_key"),
            "runtime": identity.get("digest"),
            "cacheable": identity.get("cacheable", True),
            "model": identity.get("model", {}).get("digest"),
            "unavailable_models": [
                [store["store"], entry["name"]] for store in identity.get("model", {}).get("stores", [])
                for entry in store.get("files", []) if entry.get("unavailable")],
            "reused_from": job.get("reused_from"),
        })
        assert job["metrics"]["nr_evaluated_frames"] == (0 if repeat else len(recipe)), report["attempts"]
        if repeat:
            assert job.get("cache_hit") and job.get("reused_from") == report["jobs"][0]["id"], report["attempts"]
        hashes = []
        for path in [*job["layer_previews"], job["download"]]:
            response = page.request.get(url + path)
            assert response.ok and response.body().startswith(b"\x89PNG")
            hashes.append(hashlib.sha256(response.body()).hexdigest())
        assert len(set(hashes)) == len(recipe)
        if repeat:
            assert hashes == report["jobs"][0]["png"]
        report["jobs"].append(dict(id=jid, png=hashes))
        expect(page.locator("#layer-comparison")).to_be_visible()
        page.locator(".lv-strip button").nth(1).click()
        expect(page.locator(".lv-pair select").first).to_have_value("1")
        expect(page.locator(".lv-pair select").last).to_have_value("2")
        expect(page.locator("#compare-download")).to_have_attribute("href", job["layer_previews"][1])
        with page.expect_download() as transfer:
            page.locator("#compare-download").click()
        assert hashlib.sha256(transfer.value.path().read_bytes()).hexdigest() == hashes[1]
        page.locator(".lv-zoom [data-zoom='1']").click()
        expect(page.locator(".lv-images")).to_be_visible()
        assert page.locator(".lv-images img").last.get_attribute("src") == job["layer_previews"][1]
        page.locator("#layer-comparison").screenshot(path=out / f"comparison-{repeat}.png")
        page.locator("#compare-close").click()
        expect(page.locator("#download")).to_have_attribute("href", job["download"])
        page.locator("#open-layers").click()
    page.locator("#layers-close").click()
    page.locator("#inspect-result").click()
    page.locator(".lv-strip button").first.click()
    page.locator("#compare-edit").click()
    expect(page.locator("#layer-list button")).to_have_count(1)
    expect(page.locator("#layer-mask")).to_be_checked(checked=bool(portrait))
    expect(page.locator("#layers-test")).to_have_text("处理并对比")
    expect(page.locator("#layers-test")).to_be_enabled()
    page.keyboard.press("Escape")
    assert page.evaluate("settings().layers") == recipe
    assert not report["errors"], report["errors"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--first-run", action="store_true", help="Test the device guide and both built-in samples")
    mode.add_argument("--still-layers", action="store_true", help="Only test image recipes and layer comparison")
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    report = dict(jobs=[], errors=[], passed=False)
    with isolated_workspace() as root, (out / "service.log").open("wb") as log:
        stage(args.package.resolve(), root)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = dict(os.environ, DLSS_STUDIO_PORT=str(port), PYTHONUTF8="1", HF_HUB_OFFLINE="1")
        for key in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        service = subprocess.Popen([root / "DLSS Studio.exe", "--smoke-test", "--hold"],
                                   cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            ready = root / "smoke-ready.txt"
            for _ in range(300):
                if service.poll() is not None:
                    raise RuntimeError((root / "smoke-result.txt").read_text(encoding="utf-8-sig"))
                if ready.exists() and ready.read_text(encoding="utf-8-sig").strip():
                    url = ready.read_text(encoding="utf-8-sig").strip().rstrip("/")
                    assert url == f"http://127.0.0.1:{port}", url
                    with urllib.request.urlopen(url + "/api/health", timeout=3) as response:
                        health = json.load(response)
                    break
                time.sleep(.2)
            else:
                raise TimeoutError("Service startup")
            assert health["instance"] == hashlib.sha256(str(root / "app").lower().encode()).hexdigest()
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--disable-gpu"])
                report["chromium"] = browser.version
                page = browser.new_page(viewport={"width": 1440, "height": 960}, locale="zh-CN")
                page.on("pageerror", lambda error: report["errors"].append(str(error)))
                page.on("console", lambda message: report["errors"].append(message.text)
                        if message.type == "error" else None)
                try:
                    run = still_layers if args.still_layers else first_run if args.first_run else exercise
                    run(page, url, out, report, root)
                except Exception:
                    page.screenshot(path=out / "failure.png", animations="disabled", timeout=5000)
                    raise
                finally:
                    browser.close()
            if not args.first_run and not args.still_layers:
                # Call the legacy handlers directly, without launching a Gradio UI.
                legacy = subprocess.check_output(
                    [root / "runtime/python.exe", "-X", "utf8", "-B", Path(__file__).resolve().with_name("gradio_outputs.py")],
                    cwd=out, env=dict(env, GRADIO_ANALYTICS_ENABLED="False"), stderr=log,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=120)
                report["gradio"] = json.loads(legacy.decode("utf8").splitlines()[-1])
                assert report["gradio"]["hashes"] == [entry["sha256"] for entry in report["jobs"][-2:]]
            report["passed"] = True
        finally:
            if service.poll() is None:
                (root / "smoke-release.txt").touch()
                try:
                    service.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    service.terminate()
                    service.wait(timeout=10)
            for path in (root / "logs").glob("*.log"):
                log.write(path.read_bytes())
            result = root / "smoke-result.txt"
            report["service_check"] = result.read_text(encoding="utf-8-sig") if result.is_file() else ""
            report["service_exit"] = service.returncode
            report["passed"] &= service.returncode == 0 and report["service_check"].startswith("PASS")
            (out / "gpu.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
            print("GPU smoke:", report["passed"], "service exit:", service.returncode)
    assert report["passed"]


if __name__ == "__main__":
    main()
