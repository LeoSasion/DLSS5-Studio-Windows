"""Run one owner of a workspace, with a private shutdown pipe for the desktop."""
import contextlib
import json
import os
from pathlib import Path
import socket
import sys
import threading


def check_updates(root):
    if (root / "preview-update/.installing").exists():
        raise RuntimeError("预览更新尚未完成，请重新运行 apply-preview.py。")
    for path in (root / "updates/history").glob("*/rollback.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("status") in ("prepared", "rolling_back"):
            raise RuntimeError("检测到未完成更新，请先运行 runtime\\python.exe tools\\incremental_update.py recover .")


@contextlib.contextmanager
def workspace_lock(root):
    # The portable updater owns this same byte while replacing application files.
    directory = root / "updates"
    directory.mkdir(exist_ok=True)
    with (directory / ".update.lock").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("工作台已运行或正在更新，请稍后重试。") from exc
        check_updates(root)
        yield


def read_control(server, stream):
    if stream.readline().lstrip("\ufeff").strip() == "shutdown":
        server.should_exit = True


def main():
    root = Path(__file__).resolve().parents[1]
    with workspace_lock(root), socket.socket() as listener:
        os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"
        port = int(os.environ.get("DLSS_STUDIO_PORT", "7860"))
        # Bind before loading the persisted queue. If another process won the
        # port race, this process must not run even a single recovered task.
        listener.bind(("127.0.0.1", port))
        (root / "logs").mkdir(exist_ok=True)
        (root / "logs/studio.port").write_text(str(port), encoding="ascii")
        import uvicorn
        from studio_server import api
        server = uvicorn.Server(uvicorn.Config(api, host="127.0.0.1", port=port))
        if os.environ.pop("DLSS_STUDIO_CONTROL", "") == "stdin":
            # A blocking Windows pipe read can stall child Python startup when
            # the child inherits that pipe as stdin. Keep it private to this
            # thread and give subsequent render/preview processes an EOF.
            control = open(os.dup(sys.stdin.fileno()), "r", encoding="utf-8")
            with open(os.devnull, "r") as empty:
                os.dup2(empty.fileno(), sys.stdin.fileno())
            threading.Thread(target=read_control, args=(server, control), daemon=True).start()
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
