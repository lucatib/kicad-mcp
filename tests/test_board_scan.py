"""Live board photography: an RTMP stream from a phone, the sharpest frame of a burst, reviewed faces."""
from __future__ import annotations

import io
import json
import socket
import subprocess
import time

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import access, board_scan  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402


def _board(w=640, h=360, seed=1):
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 40, np.uint8)
    for _ in range(300):  # fine detail, like pads and silkscreen
        x, y = int(rng.integers(0, w - 8)), int(rng.integers(0, h - 8))
        img[y:y + 3, x:x + 6] = 220
    return img


def _blurred(img, k=15):
    return cv2.GaussianBlur(img, (k, k), 0)


def test_sharp_frame_scores_above_blurred():
    sharp = _board()
    assert board_scan.sharpness(sharp) > 3 * board_scan.sharpness(_blurred(sharp))


def test_burst_picks_the_sharpest_and_breaks_ties_with_the_newest():
    sharp, soft = _board(), _blurred(_board())
    best, scores = board_scan.rank([soft, sharp, soft, soft, soft])
    assert best == 1 and scores[1] == max(scores)
    best, _ = board_scan.rank([sharp, sharp, soft])
    assert best == 1


def test_warnings_name_glare_darkness_and_motion():
    assert "clipped_highlights" in board_scan.warnings([np.full((100, 100, 3), 255, np.uint8)], [1.0])
    assert "dark" in board_scan.warnings([np.full((100, 100, 3), 5, np.uint8)], [1.0])
    assert "motion" in board_scan.warnings([_board()] * 2, [100.0, 10.0])
    assert board_scan.warnings([_board()] * 2, [100.0, 90.0]) == []


def test_bmp_stream_is_split_into_frames():
    frames = [_board(seed=1), _board(320, 200, seed=2)]
    stream = io.BytesIO(b"".join(cv2.imencode(".bmp", f)[1].tobytes() for f in frames))
    got = list(board_scan.read_bmp_frames(stream))
    assert [g.shape for g in got] == [f.shape for f in frames]
    assert np.array_equal(got[1], frames[1])


def test_scale_from_two_points_and_a_length():
    assert board_scan.scale([[0, 0], [300, 400]], 50.0, (640, 480)) == pytest.approx(0.1)
    for points, length in (([[0, 0], [3, 4]], 1.0), ([[0, 0], [900, 0]], 10.0), ([[0, 0], [300, 0]], -1.0),
                           ([[0, 0]], 10.0)):
        with pytest.raises(ToolInputError):
            board_scan.scale(points, length, (640, 480))


def test_store_numbers_faces_and_keeps_earlier_ones(tmp_path):
    store = board_scan.Store(tmp_path)
    first = store.accept("front", _board(seed=1), score=5.0, warnings=[], mm_per_px=0.1)
    second = store.accept("front", _board(seed=2), score=6.0, warnings=["dark"], mm_per_px=None)
    back = store.accept("back", _board(seed=3), score=4.0, warnings=[], mm_per_px=0.1)
    assert (first["file"], second["file"], back["file"]) == ("front-001.png", "front-002.png", "back-001.png")
    before = (tmp_path / "front-001.png").read_bytes()
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == board_scan.SCHEMA
    assert manifest["active"] == {"front": 2, "back": 1}
    assert [r["revision"] for r in manifest["faces"]["front"]] == [1, 2]
    assert manifest["faces"]["front"][1]["warnings"] == ["dark"]
    assert (tmp_path / "front-001.png").read_bytes() == before
    assert cv2.imread(str(tmp_path / "back-001.png")).shape == (360, 640, 3)


def test_scan_is_offered_to_local_sessions_only(tmp_path):
    access.configure("http")
    try:
        with pytest.raises(ToolInputError, match="local"):
            board_scan.start(str(tmp_path), "127.0.0.1", _free_port())
    finally:
        access.configure("stdio")


def test_an_unknown_session_and_a_second_stop(tmp_path):
    with pytest.raises(ToolInputError, match="session"):
        board_scan.status("nope")
    assert board_scan.stop("nope")["stopped"] is False


def test_an_occupied_port_is_a_bind_error(tmp_path):
    if not board_scan.find_ffmpeg():
        pytest.skip("ffmpeg not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with pytest.raises(ToolInputError, match="in use"):
            board_scan.start(str(tmp_path), "127.0.0.1", s.getsockname()[1])


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(not board_scan.find_ffmpeg(), reason="ffmpeg not installed")
def test_end_to_end_sharp_frame_wins_and_face_is_saved(tmp_path):
    port = _free_port()
    session = board_scan.start(str(tmp_path), "127.0.0.1", port, duration_s=120)
    sid = session["session_id"]
    assert session["state"] == "listening"
    assert session["destination"] == f"rtmp://127.0.0.1:{port}/live/iphone"
    # A synthetic phone: sharp for 0.4 s of every second, heavily blurred otherwise.
    publisher = subprocess.Popen(
        [board_scan.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-re",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-vf", "boxblur=12:enable='gte(mod(t,1),0.4)'", "-t", "40",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-f", "flv", session["destination"]],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while board_scan.status(sid)["state"] != "streaming":
            assert time.monotonic() < deadline, board_scan.status(sid)
            time.sleep(0.3)
        status = board_scan.status(sid)
        assert status["dimensions"] == [640, 360]
        with pytest.raises(ToolInputError):
            board_scan.capture(sid, "side")
        shot = board_scan.capture(sid, "front")
        assert shot["dimensions"] == [640, 360]
        assert shot["score"] == max(shot["scores"]) and max(shot["scores"]) > 2 * min(shot["scores"])
        assert shot["preview_size"][0] <= board_scan.PREVIEW_WIDTH
        saved = board_scan.review(sid, shot["candidate_id"], True, scale_points=[[10, 10], [310, 10]],
                                  length_mm=30.0)
        assert saved["file"] == "front-001.png" and saved["mm_per_px"] == pytest.approx(0.1)
        with pytest.raises(ToolInputError, match="candidate"):
            board_scan.review(sid, shot["candidate_id"], True)  # already used
        out = board_scan.stop(sid)
        assert out["stopped"] and out["accepted"] == {"front": "front-001.png"}
        assert out["missing"] == ["back"]
        assert board_scan.stop(sid)["stopped"] is False  # stop is idempotent
        assert cv2.imread(str(tmp_path / out["folder"] / "front-001.png")).shape == (360, 640, 3)
        assert not any(p.name == ".candidates" for p in (tmp_path / out["folder"]).iterdir())
    finally:
        publisher.kill()
        publisher.wait()
        board_scan.stop(sid)
    with socket.socket() as s:  # the port is released
        s.bind(("127.0.0.1", port))


def test_server_offers_the_guide_and_the_scan_tools():
    import asyncio

    from kicad_mcp import server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"board_scan_guide", "start_board_scan", "board_scan_status", "capture_board_face",
            "review_board_face", "stop_board_scan"} <= names
    guide = server.board_scan_guide()
    assert {"computer", "phone_app", "stream_settings", "taking_the_picture", "steps"} <= set(guide)
    assert any("H.264" in line for line in guide["stream_settings"])
    assert server.board_scan_status("nope")["error"] == "ToolInputError"
