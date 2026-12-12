"""Idempotent desktop launcher: reuse an existing studio, otherwise launch quietly."""
from pathlib import Path
import hashlib
import json
import os
import socket
import subprocess
import time
import urllib.request
import webbrowser

root = Path(__file__).parent.resolve()
app = root / "app"
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ready(port, app_dir):
    url = f"http://127.0.0.1:{port}/api/health"
    identity = hashlib.sha256(str(app_dir.resolve()).lower().encode()).hexdigest()
    try:
        with http.open(url, timeout=1) as response:
            if response.status != 200 or response.geturl() != url:
                return False
            health = json.loads(response.read(16384))
            return (isinstance(health, dict) and health.get("app") == "dlss-studio"
                    and health.get("instance") == identity)
    except (OSError, ValueError):
        return False


def free_port(preferred):
    for port in dict.fromkeys((preferred, *range(7860, 7960))):
        with socket.socket() as listener:
            try:
                listener.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("没有可用端口，请设置 DLSS_STUDIO_PORT 后重试。")


def launch():
    try:
        preferred = int(os.environ.get("DLSS_STUDIO_PORT", "7860"))
        if not 1 <= preferred <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("DLSS_STUDIO_PORT 必须是 1–65535 的端口号。") from None
    # The same workspace may have selected a fallback port on an earlier launch.
    candidates = [preferred]
    try:
        last = int((root / "logs/studio.port").read_text(encoding="ascii"))
        if 1 <= last <= 65535 and last != preferred:
            candidates.append(last)
    except (OSError, ValueError):
        pass
    for port in candidates:
        if ready(port, app):
            return port
    port = free_port(preferred)
    env = dict(os.environ, DLSS_STUDIO_PORT=str(port))
    env.pop("DLSS_STUDIO_CONTROL", None)
    with (app / "server.log").open("a", encoding="utf-8") as out, (app / "server-error.log").open("a", encoding="utf-8") as err:
        proc = subprocess.Popen([str(app / ".venv/Scripts/python.exe"), "-u", "serve_local.py"],
            cwd=app, stdout=out, stderr=err, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        (app / "server.pid").write_text(str(proc.pid), encoding="ascii")
    for _ in range(60):
        if ready(port, app):
            return port
        if proc.poll() is not None:
            raise SystemExit("启动失败，请查看 app/server-error.log。")
        time.sleep(1)
    raise SystemExit("启动超时，请查看 app/server-error.log。")


if __name__ == "__main__":
    webbrowser.open(f"http://127.0.0.1:{launch()}/")
