"""Live board photography: an RTMP stream from a phone, the sharpest frame of a burst, reviewed faces."""
from __future__ import annotations

import errno
import io
import json
import socket
import subprocess
import sys
import threading
import time
from collections import namedtuple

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


def test_a_frame_in_small_pieces_is_read_into_one_buffer():
    """A pipe's pieces must not cost a frame's memory each, or a 4K stream falls behind."""
    class Pipe(io.RawIOBase):
        def __init__(self, data):
            self.data, self.at = data, 0

        def readable(self):
            return True

        def read(self, n=-1):
            raise AssertionError("read(n) sets aside n bytes for every piece")

        def readinto(self, into):
            piece = self.data[self.at:self.at + min(len(into), 4096)]
            into[:len(piece)] = piece
            self.at += len(piece)
            return len(piece)
    frame = _board()
    data = cv2.imencode(".bmp", frame)[1].tobytes()
    [got] = board_scan.read_bmp_frames(Pipe(data + data[:5000]))     # the second one is cut short
    assert np.array_equal(got, frame)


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


def _streaming(tmp_path):
    """A session as it is while a phone streams, without a decoder."""
    s = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg")
    s.state, s.connection = "streaming", 1
    return s


def _with_candidate(tmp_path):
    s = _streaming(tmp_path)
    s.candidate = {"candidate_id": "c1", "face": "front", "image": _board(), "score": 5.0,
                   "warnings": [], "connection": 1}
    return s


@pytest.mark.parametrize("wrong", [
    {"scale_points": [[0, 0], [9000, 0]], "length_mm": 30.0},
    {"scale_points": [[10, 10], [310, 10]]},
    {"landmarks": {"hole": [9000, 0]}},
])
def test_a_wrong_scale_or_landmark_keeps_the_candidate(tmp_path, wrong):
    s = _with_candidate(tmp_path)
    with pytest.raises(ToolInputError):
        s.review("c1", True, **wrong)
    assert not list(tmp_path.glob("*.png"))
    saved = s.review("c1", True, scale_points=[[10, 10], [310, 10]], length_mm=30.0)
    assert saved["file"] == "front-001.png" and saved["mm_per_px"] == pytest.approx(0.1)


def test_scale_points_and_landmarks_are_recorded(tmp_path):
    s = _with_candidate(tmp_path)
    s.review("c1", True, scale_points=[[10, 10], [310, 10]], length_mm=30.0,
             landmarks={"hole": [5, 6], "via": [100, 50]})
    row = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["faces"]["front"][0]
    assert row["scale"] == {"points": [[10.0, 10.0], [310.0, 10.0]], "length_mm": 30.0}
    assert row["landmarks"] == {"hole": [5.0, 6.0], "via": [100.0, 50.0]}


def test_landmarks_must_be_named_points():
    assert board_scan.landmarks({" hole ": [1, 2]}, (640, 480)) == {"hole": [1.0, 2.0]}
    for bad in ([[1, 2]], {"": [1, 2]}, {"a": [1]}, {"a": ["x", 2]}, {"a": [float("nan"), 2]}, {"a": [640, 2]}):
        with pytest.raises(ToolInputError):
            board_scan.landmarks(bad, (640, 480))


def test_stop_names_the_landmarks_found_on_both_faces(tmp_path):
    s = _streaming(tmp_path)
    for face, marks in (("front", {"hole": [1, 2], "via": [3, 4]}), ("back", {"hole": [9, 9], "tab": [5, 5]})):
        s.store.accept(face, _board(), 5.0, [], 0.1, landmarks=marks)
    assert s.stop()["shared_landmarks"] == ["hole"]


def test_a_full_disk_keeps_the_candidate_and_earlier_pictures(tmp_path, monkeypatch):
    s = _with_candidate(tmp_path)
    s.store.accept("front", _board(seed=9), 4.0, [], None)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    write = board_scan._write_atomic

    def full(path, data):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(board_scan, "_write_atomic", full)
    with pytest.raises(ToolInputError, match="could not be saved"):
        s.review("c1", True)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    monkeypatch.setattr(board_scan, "_write_atomic", write)
    assert s.review("c1", True)["file"] == "front-002.png"


def test_a_scan_needs_free_disk_space(tmp_path, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(board_scan.shutil, "disk_usage", lambda p: usage(10**12, 10**12 - 10**6, 10**6))
    monkeypatch.setattr(board_scan, "find_ffmpeg", lambda: "ffmpeg")
    with pytest.raises(ToolInputError, match="free"):
        board_scan.start(str(tmp_path / "new" / "scans"), "127.0.0.1", _free_port())
    assert not list(tmp_path.iterdir())


def test_status_counts_dropped_frames_of_this_connection():
    # 5 frames a second: after 2 s, 11 frames are due counting the first.
    assert board_scan.dropped(first=100.0, last=102.0, received=11) == 0
    assert board_scan.dropped(first=100.0, last=102.0, received=7) == 4
    assert board_scan.dropped(first=100.0, last=100.1, received=3) == 0  # a burst after a stall


def test_a_stream_lost_during_the_burst_captures_nothing(tmp_path):
    s = _streaming(tmp_path)
    failed = []

    def capture():
        try:
            s.capture("front")
        except ToolInputError as exc:
            failed.append(str(exc))
    t = threading.Thread(target=capture)
    t.start()
    deadline = time.monotonic() + 2
    while s.burst is None and time.monotonic() < deadline:
        time.sleep(0.01)
    with s.lock:
        s.burst[1].append(_board())
        s._go_stale("The publisher disconnected.")
    t.join(5)
    assert failed and "interrupted" in failed[0]
    assert s.candidate is None and s.burst is None


def _publish(destination):
    return subprocess.Popen(
        [board_scan.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-re",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-t", "60",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-f", "flv", destination],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wait_for(sid, state, seconds=30):
    deadline = time.monotonic() + seconds
    while board_scan.status(sid)["state"] != state:
        assert time.monotonic() < deadline, board_scan.status(sid)
        time.sleep(0.1)


@pytest.mark.skipif(not board_scan.find_ffmpeg(), reason="ffmpeg not installed")
def test_a_phone_that_reconnects_can_capture_again_and_an_expired_scan_frees_the_port(tmp_path):
    port = _free_port()
    session = board_scan.start(str(tmp_path), "127.0.0.1", port, duration_s=120)
    sid, phone = session["session_id"], _publish(session["destination"])
    try:
        _wait_for(sid, "streaming")
        first = board_scan.capture(sid, "front")
        board_scan.review(sid, first["candidate_id"], True)
        lost = board_scan.capture(sid, "back")
        assert isinstance(board_scan.status(sid)["dropped_frames"], int)
        phone.kill()
        phone.wait()
        _wait_for(sid, "stale")
        with pytest.raises(ToolInputError, match="candidate"):
            board_scan.review(sid, lost["candidate_id"], True)
        with pytest.raises(ToolInputError, match="stale"):
            board_scan.capture(sid, "back")
        time.sleep(1)  # the listener is back
        phone = _publish(session["destination"])
        _wait_for(sid, "streaming")
        again = board_scan.capture(sid, "back")
        assert board_scan.review(sid, again["candidate_id"], True)["file"] == "back-001.png"
        board_scan._SESSIONS[sid].deadline = time.monotonic()  # its time is up
        _wait_for(sid, "stopped")
        assert board_scan.status(sid)["accepted"] == {"front": "front-001.png", "back": "back-001.png"}
        with pytest.raises(ToolInputError, match="stopped"):
            board_scan.capture(sid, "front")
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
    finally:
        phone.kill()
        phone.wait()
        board_scan.stop(sid)


@pytest.mark.skipif(not board_scan.find_ffmpeg(), reason="ffmpeg not installed")
def test_a_server_that_exits_releases_the_port(tmp_path):
    port = _free_port()
    code = ("import sys; from kicad_mcp import board_scan; "
            "print(board_scan.start(sys.argv[1], '127.0.0.1', int(sys.argv[2]))['state'])")
    run = subprocess.run([sys.executable, "-c", code, str(tmp_path), str(port)], capture_output=True,
                         text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert run.stdout.strip() == "listening", run.stderr
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_server_offers_the_guide_and_the_scan_tools():
    import asyncio

    from kicad_mcp import server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"board_scan_guide", "start_board_scan", "board_scan_status", "capture_board_face",
            "review_board_face", "stop_board_scan"} <= names
    guide = server.board_scan_guide()
    assert {"computer", "phone_app", "stream_settings", "taking_the_picture", "steps"} <= set(guide)
    assert any("PWA Camera" in line for line in guide["phone_app"])  # the main source
    assert any("H.264" in line for line in server.board_scan_guide("rtmp")["stream_settings"])
    assert server.board_scan_status("nope")["error"] == "ToolInputError"
