"""No user server, rendering process, browser or window is started in these tests."""
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


launcher = load(ROOT / "start_studio.py")
service = load(ROOT / "app/serve_local.py")
CSC = Path(os.environ.get("SystemRoot", ".")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


@contextmanager
def health_stub(app_dir):
    state = SimpleNamespace(name="dlss-studio", busy=False, delay=0)
    instance = hashlib.sha256(str(app_dir.resolve()).lower().encode()).hexdigest()

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(state.delay)
            if self.path != "/api/health":
                self.send_error(404)
                return
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"app": state.name, "instance": instance, "busy": state.busy}).encode())
            except OSError:
                pass  # Deliberately slow health responses can outlive the probe.

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        state.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join(2)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.app = self.root / "app"
        self.app.mkdir()

    def test_wrong_instance_is_never_reused_and_custom_fallback_port_is_remembered(self):
        with health_stub(self.app) as actual, health_stub(self.root / "other") as wrong:
            self.assertTrue(launcher.ready(actual.port, self.app))
            self.assertFalse(launcher.ready(wrong.port, self.app))
            self.assertNotEqual(launcher.free_port(wrong.port), wrong.port)
            actual.name = "something-else"
            self.assertFalse(launcher.ready(actual.port, self.app))
            actual.name = "dlss-studio"
            (self.root / "logs").mkdir()
            (self.root / "logs/studio.port").write_text(str(actual.port), encoding="ascii")
            with patch.multiple(launcher, root=self.root, app=self.app), patch.dict(
                    os.environ, DLSS_STUDIO_PORT=str(wrong.port)), patch.object(launcher.subprocess, "Popen") as start:
                self.assertEqual(launcher.launch(), actual.port)
                start.assert_not_called()

    def test_only_private_control_input_stops_the_server(self):
        server = SimpleNamespace(should_exit=False)
        service.read_control(server, io.StringIO("unexpected\n"))
        self.assertFalse(server.should_exit)
        service.read_control(server, io.StringIO("shutdown\r\n"))
        self.assertTrue(server.should_exit)

    def test_shutdown_pipe_reaches_lifespan_of_isolated_loopback_stub(self):
        shutil.copy2(ROOT / "app/serve_local.py", self.app)
        (self.app / "studio_server.py").write_text("""
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
import hashlib, subprocess, sys
@asynccontextmanager
async def lifespan(api):
    # A render worker must start while the desktop control pipe is waiting.
    subprocess.run([sys.executable, "-c", "print(42)"], capture_output=True, check=True, timeout=3,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    yield
    Path("finished").touch()
api = FastAPI(lifespan=lifespan)
@api.get("/api/health")
def health():
    return {"app":"dlss-studio", "instance":hashlib.sha256(str(Path.cwd().resolve()).lower().encode()).hexdigest()}
""", encoding="utf-8")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = dict(os.environ, DLSS_STUDIO_PORT=str(port), DLSS_STUDIO_CONTROL="stdin")
        with subprocess.Popen([sys.executable, "-B", "-u", "serve_local.py"], cwd=self.app, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            try:
                until = time.monotonic() + 20
                while not launcher.ready(port, self.app):
                    if process.poll() is not None:
                        self.fail(process.stdout.read().decode(errors="replace"))
                    self.assertLess(time.monotonic(), until)
                    time.sleep(.05)
                output, _ = process.communicate(b"shutdown\r\n", timeout=8)
                self.assertEqual(process.returncode, 0, output)
                self.assertTrue((self.app / "finished").exists())
            finally:
                if process.poll() is None:
                    process.kill()

    def test_workspace_lock_rejects_second_worker_and_incomplete_updates(self):
        with service.workspace_lock(self.root), self.assertRaises(RuntimeError):
            with service.workspace_lock(self.root):
                self.fail("second worker acquired lock")
        record = self.root / "updates/history/1-abcd1234/rollback.json"
        record.parent.mkdir(parents=True)
        for state in ("prepared", "rolling_back"):
            record.write_text(json.dumps({"status": state}))
            with self.assertRaisesRegex(RuntimeError, "recover"):
                with service.workspace_lock(self.root):
                    self.fail("mixed version started")
        record.write_text(json.dumps({"status": "rolled_back"}))
        with service.workspace_lock(self.root):
            pass
        (self.root / "preview-update").mkdir()
        (self.root / "preview-update/.installing").touch()
        with self.assertRaisesRegex(RuntimeError, "apply-preview"):
            service.check_updates(self.root)

    @unittest.skipUnless(os.name == "nt" and CSC.is_file(), "Windows .NET Framework required")
    def test_desktop_health_has_unknown_state_on_overdue_or_foreign_response(self):
        probe = self.root / "Probe.cs"
        probe.write_text("""
using System;
class Probe {
    static void Main(string[] args) {
        using(var service = new StudioService()) {
            service.Port = int.Parse(args[0]);
            Console.WriteLine(service.Busy().ToString());
        }
    }
}""", encoding="ascii")
        exe = self.root / "Probe.exe"
        subprocess.run([str(CSC), "/nologo", "/codepage:65001", "/reference:System.Windows.Forms.dll",
                        "/reference:System.Drawing.dll", "/reference:System.Web.Extensions.dll", "/out:" + str(exe),
                        str(ROOT / "packaging/StudioService.cs"), str(probe)], check=True,
                       timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        with health_stub(self.app) as stub:
            for stub.name, stub.busy, stub.delay, expected in (
                    ("dlss-studio", False, 0, b"False"), ("dlss-studio", True, 0, b"True"),
                    ("different", False, 0, b""), ("dlss-studio", True, 1.3, b"")):
                result = subprocess.check_output([str(exe), str(stub.port)], timeout=10,
                                                 creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.strip(), expected)
