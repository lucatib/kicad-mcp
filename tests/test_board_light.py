"""One picture from several under a moving lamp."""
from __future__ import annotations

import threading
import time

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_light, board_scan  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

W, H = 900, 600


def board(seed=1):
    rng = np.random.default_rng(seed)
    img = np.full((H, W, 3), (90, 60, 30), np.uint8)
    for _ in range(500):
        x, y, w, h = (int(v) for v in (rng.integers(0, W - 30), rng.integers(0, H - 20), rng.integers(4, 26), rng.integers(3, 14)))
        cv2.rectangle(img, (x, y), (x + w, y + h), tuple(int(v) for v in rng.integers(60, 200, 3)), -1)
    return img


def lit(img, x, shift=0):
    """The lamp shows one side, burns a spot out, and leaves the rest dim and flat."""
    xx, yy = np.meshgrid(np.arange(W), np.arange(H))
    light = np.exp(-((xx - x) / 260) ** 2)[..., None]
    out = img * (.25 + .75 * light)
    out[np.hypot(xx - x, yy - H / 2) < 45] = 255
    return cv2.warpAffine(np.clip(out, 0, 255).astype(np.uint8), np.float32([[1, 0, shift], [0, 1, shift]]), (W, H))


def write(folder, images):
    paths = []
    for i, img in enumerate(images):
        paths.append(str(folder / f"{i}.png"))
        cv2.imwrite(paths[-1], img)
    return paths


def test_what_one_picture_burns_out_comes_from_another(tmp_path):
    paths = write(tmp_path, [lit(board(), x, s) for x, s in ((150, 0), (450, 3), (750, -2), (300, 1), (600, 2))])
    out, jpeg = board_light.combine(paths, str(tmp_path / "out" / "front.png"))
    assert out["used"] == 5 and not out["left_out"] and jpeg[:2] == b"\xff\xd8"
    img = cv2.imread(out["path"])
    assert img.shape == (H, W, 3)
    assert all((cv2.imread(p).min(axis=2) > 245).mean() > .008 for p in paths)
    assert (img.min(axis=2) > 245).mean() < .001


def test_a_picture_of_something_else_is_left_out(tmp_path):
    paths = write(tmp_path, [lit(board(), 300), lit(board(), 600), board(seed=9)])
    out, _ = board_light.combine(paths, str(tmp_path / "front.png"))
    assert out["used"] == 2 and out["left_out"] == ["2.png"]     # though it is the sharpest


def test_a_source_or_an_existing_file_is_not_overwritten(tmp_path):
    paths = write(tmp_path, [lit(board(), 300), lit(board(), 600)])
    with pytest.raises(ToolInputError, match="exists"):
        board_light.combine(paths, paths[0], overwrite=True)
    (tmp_path / "front.png").write_bytes(b"kept")
    with pytest.raises(ToolInputError, match="exists"):
        board_light.combine(paths, str(tmp_path / "front.png"))
    assert (tmp_path / "front.png").read_bytes() == b"kept"


@pytest.mark.parametrize("sources", [[], ["nowhere.png", "nor_here.png"]])
def test_missing_pictures_are_refused(tmp_path, sources):
    with pytest.raises(ToolInputError):
        board_light.combine(sources, str(tmp_path / "front.png"))


@pytest.fixture
def phone(tmp_path):
    """A streaming session, and frames that arrive as slowly as a 4K stream's."""
    s = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg")
    s.state, s.connection = "streaming", 1
    done = threading.Event()

    def send(every, images):
        def run():
            for i in range(1000):
                if done.wait(every):
                    return
                with s.lock:
                    s.newest, s.newest_at = images[i % len(images)], time.monotonic()
                    if s.burst is not None:
                        s.burst[1].append(s.newest)
                    s.lock.notify_all()
        threading.Thread(target=run, daemon=True).start()
    yield s, send
    done.set()


def test_a_slow_stream_still_gives_a_burst(phone, monkeypatch):
    monkeypatch.setattr(board_scan, "BURST_TIMEOUT_S", .3)
    s, send = phone
    send(.2, [board()])
    out, _ = s.capture("front")
    assert len(out["scores"]) == 3 and s.candidate["face"] == "front" and s.burst is None


def test_a_stream_too_slow_is_refused(phone, monkeypatch):
    monkeypatch.setattr(board_scan, "BURST_TIMEOUT_S", .1)
    monkeypatch.setattr(board_scan, "SLOW_TIMEOUT_S", .4)
    s, send = phone
    send(.3, [board()])
    with pytest.raises(ToolInputError, match="Only 1 of 5"):
        s.capture("front")
    assert s.burst is None and s.candidate is None


def test_a_light_sweep_becomes_one_candidate(phone):
    s, send = phone
    send(.25, [lit(board(), x) for x in (150, 300, 450, 600, 750)])
    out, _ = s.capture("back", light_sweep_s=5)
    assert out["light_sweep"]["combined"] >= 3 and out["dimensions"] == [W, H]
    assert (s.candidate["image"].min(axis=2) > 245).mean() < .008


@pytest.mark.parametrize("seconds", [1, 400, True])
def test_a_sweep_too_short_or_too_long_is_refused(phone, seconds):
    with pytest.raises(ToolInputError, match="light_sweep_s"):
        phone[0].capture("front", light_sweep_s=seconds)
