"""Run a real, headless GPU smoke test on a private copy of a staged portable package.

Usage: python -B tests/headless_workbench.py --package "path/to/DLSS Studio" --out "path/to/evidence"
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

    page.goto(url, wait_until="networkidle")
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
    first = run_job(pause=True)
    assert first["metrics"]["nr_evaluated_frames"] > 0
    result = page.request.post(url + "/api/cache/lookup", data=first["settings"])
    assert result.ok and result.json()["exact"], result.text()
    results["exact_lookup"] = True
    second = run_job()
    assert second["id"] != first["id"] and second.get("reused_from") == first["id"]
    assert second["metrics"]["nr_evaluated_frames"] == 0 and first["result_sha256"] == second["result_sha256"]
    # Switch during playback, not just before starting both decoders. A result
    # seek used to trigger a waiting/pause loop with almost no media progress.
    page.wait_for_function("videoPlayer.canCompare()")
    page.locator('[data-view="original"]').click()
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
    page.wait_for_timeout(1300)
    playback = page.evaluate("""() => {
        const s=videoPlayer.source,r=videoPlayer.result;
        const report={...playStats,source:s.currentTime,result:r.currentTime,playing:!s.paused&&!r.paused};
        videoPlayer.pause();
        return report;
    }""")
    results["compare_playback"] = playback
    assert playback["playing"] and playback["source"] > 1.2 and playback["pauses"] <= 1, playback
    assert abs(playback["source"] - playback["result"]) < .12 and playback["seeks"] <= 2, playback
    page.wait_for_function("!videoPlayer.source.seeking && !videoPlayer.result.seeking")
    page.screenshot(path=out / "gpu-video.png", animations="disabled")
    # A shorter range cannot reuse the complete output. It should hit the v3 neural cache.
    settings = dict(first["settings"], job_kind="clip", clip_start=0., clip_duration=1., request_id=None)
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
    assert not results["errors"], results["errors"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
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
                    exercise(page, url, out, report, root)
                except Exception:
                    page.screenshot(path=out / "failure.png", animations="disabled", timeout=5000)
                    raise
                finally:
                    browser.close()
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
