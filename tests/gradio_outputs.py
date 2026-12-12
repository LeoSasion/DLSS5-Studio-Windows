"""Run by headless_workbench.py with the embedded Python in an isolated package."""
import hashlib
import json
from pathlib import Path


def verify():
    import app
    from PIL import Image

    base = Path(app.ROOT).parent
    results = []
    for index in (0, 1):
        source = base / f"input{index}" / "sample.png"
        assert source.is_file()
        result, message = app.run_image(
            str(source), "原始尺寸（不放大）", 0, 0, 1, next(iter(app.SR_PRESETS)),
            "默认", "默认", 1, 1, 1, 1, 1, 1, 1, False, False, False)
        assert result, message
        with Image.open(result) as im:
            assert im.size == (640, 360)
            im.verify()
        results.append(Path(result))
    assert results[0].parent != results[1].parent
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in results]
    assert hashes[0] != hashes[1]
    print(json.dumps(dict(separate_directories=True, hashes=hashes)))


if __name__ == "__main__":
    verify()
