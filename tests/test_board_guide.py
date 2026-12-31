"""Guided close-ups: grabbed while the phone moves, matched on a picture of the whole face, saved without review."""
import json
import time
from http.client import HTTPConnection

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_guide, board_scan, phone_relay  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

FRAME = (540, 960)                      # width, height of the phone's picture
BOARD = (400, 400, 1200, 1800)          # x, y, width, height in the world


def _world():
    """A green board with plenty of different marks, on a wooden table."""
    rng = np.random.default_rng(3)
    world = np.full((2600, 2000, 3), (90, 140, 185), np.uint8)
    x, y, w, h = BOARD
    cv2.rectangle(world, (x, y), (x + w, y + h), (60, 120, 20), -1)
    for i in range(1400):
        a = (int(rng.integers(x + 10, x + w - 60)), int(rng.integers(y + 20, y + h - 30)))
        kind = i % 3
        if kind == 0:
            cv2.putText(world, f"R{i}", a, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (235, 235, 235), 2)
        elif kind == 1:
            cv2.rectangle(world, a, (a[0] + int(rng.integers(6, 30)), a[1] + int(rng.integers(6, 30))),
                          (180, 190, 200), -1)
        else:
            b = (a[0] + int(rng.integers(-40, 40)), a[1] + int(rng.integers(-40, 40)))
            cv2.line(world, a, b, (110, 190, 60), 4)
    return world


WORLD = _world()


def view(cx: float, cy: float, zoom: float, blur: float = 0.0):
    """What the phone sees: centred on (cx, cy) of the board (0..1), `zoom` frame pixels for each of the world."""
    x, y, w, h = BOARD
    m = np.float32([[zoom, 0, FRAME[0] / 2 - (x + cx * w) * zoom], [0, zoom, FRAME[1] / 2 - (y + cy * h) * zoom]])
    frame = cv2.warpAffine(WORLD, m, FRAME, flags=cv2.INTER_AREA, borderValue=(90, 140, 185))
    return cv2.GaussianBlur(frame, (0, 0), blur) if blur else frame


WHOLE = dict(cx=0.5, cy=0.5, zoom=0.36)
CLOSE = 1.2      # 3.3 times the whole picture's detail


class Run:
    def __init__(self, reference=True, **kwargs):
        self.saved, self.wholes, self.now = [], [], 100.0
        ref = None
        if reference:
            picture = view(**WHOLE)
            ref = board_guide.Reference(picture, board_guide.board_quad(picture), "back-001.png")
        self.guide = board_guide.Guide("back", self._whole, self._tile, ref, **kwargs)

    def _whole(self, img):
        self.wholes.append(img)
        return "back-001.png"

    def _tile(self, img, info):
        self.saved.append(info)
        return {**info, "file": f"guided/back-{info['shot']:03d}.png"}

    def see(self, frame, times=1, step=0.25):
        for _ in range(times):
            self.guide.observe(frame, self.now)
            self.now += step
        return self.guide.state()


def test_the_grid_follows_the_shape_of_the_board():
    assert board_guide.grid_for(410, 630) == (4, 6)      # a 41 x 63 mm board
    assert board_guide.grid_for(630, 410) == (6, 4)
    assert board_guide.grid_for(800, 800) == (4, 4)
    assert board_guide.grid_for(500, 2000) == (4, 8)


def test_a_view_of_half_the_board_covers_nothing():
    run = Run()
    state = run.see(view(0.2, 0.15, 0.95), times=12)         # over square 1, 47 % of the board's width wide
    assert not run.saved and state["say"] == "closer"


def test_close_ups_are_grabbed_while_the_phone_sweeps_until_the_board_is_covered():
    run = Run()
    for cy in (0.12, 0.37, 0.63, 0.88):
        for cx in (0.17, 0.5, 0.83):
            run.see(view(cx, cy, CLOSE), times=3)
    state = run.guide.state()
    assert state["step"] == "finished" and sorted(state["done"]) == list(range(1, 25))
    assert 6 <= len(run.saved) <= 12                             # one close-up covers several squares
    assert all(s["located"] and not s["soft"] and s["tiles"] for s in run.saved)


def test_the_same_view_is_not_saved_twice():
    run = Run()
    run.see(view(0.17, 0.17, CLOSE), times=12)
    assert len(run.saved) == 1


def test_the_last_few_cells_of_a_square_are_still_grabbed():
    """Three cells left are too few new ones for a close-up elsewhere, but without them the square never ends."""
    run = Run(tiles=[1])
    left = np.flatnonzero(run.guide._owner == 1)[:3]
    run.guide._covered[:] = True
    run.guide._covered[left] = False
    state = run.see(view(0.17, 0.17, CLOSE), times=4)
    assert len(run.saved) == 1 and state["step"] == "finished"


def test_a_blurred_view_waits_and_is_marked_soft():
    run = Run()
    state = run.see(view(0.17, 0.17, CLOSE, blur=3), times=4)
    assert not run.saved and state["say"] == "hold"
    run.see(view(0.17, 0.17, CLOSE, blur=3), times=8)
    assert [s["soft"] for s in run.saved] == [True]


def test_the_phone_is_told_where_to_go():
    run = Run()
    far = run.see(view(**WHOLE))
    assert far["say"] in ("move", "closer") and far["target"] == 1 and not run.saved
    right = run.see(view(0.85, 0.17, CLOSE, blur=3))             # square 1 is to the left of this view
    assert right["quad"] is not None and max(x for x, _ in right["quad"]) < 0.5
    run = Run(tiles=[1])
    state = run.see(view(0.85, 0.17, CLOSE))
    assert state["say"] == "move" and 150 < state["arrow"] < 210
    assert run.see(view(0.17, 0.85, CLOSE))["arrow"] > 240       # up


def test_another_board_is_not_recognised_but_a_new_view_of_it_is_still_kept():
    run = Run()
    other = cv2.flip(view(0.5, 0.5, CLOSE), 1)                   # mirrored: as the other face would be
    assert run.see(other)["say"] == "lost" and not run.saved
    run.see(other, times=30)
    assert [s["located"] for s in run.saved] == [False]          # once, not at every frame


def test_take_and_skip_from_the_phone():
    run = Run()
    run.see(view(**WHOLE))
    assert run.guide.ask("skip") and not run.guide.ask("format c:")
    assert run.see(view(**WHOLE))["skipped"] == [1]
    run.guide.ask("shoot")
    state = run.see(view(**WHOLE))
    assert state["shots"] == 1 and run.saved[0]["located"]


def test_without_a_picture_of_the_whole_face_the_guide_takes_it_first():
    run = Run(reference=False)
    assert run.see(view(0.5, 0.5, 0.9))["say"] == "farther"
    assert run.see(view(0.5, 0.5, 0.15))["say"] == "closer"
    assert not run.wholes
    state = run.see(view(**WHOLE), times=6)
    assert len(run.wholes) == 1 and state["step"] == "tiles" and state["total"] == 24


@pytest.mark.parametrize("kwargs", [{"columns": 0}, {"rows": 9}, {"tiles": [25]}, {"tiles": []}])
def test_wrong_grids_are_refused(kwargs):
    with pytest.raises(ToolInputError):
        Run(**kwargs)


def _jpeg(img):
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()


def _wait(ready, seconds=30):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.05)


def test_a_scan_leads_the_phone_and_saves_the_close_ups(tmp_path, monkeypatch):
    monkeypatch.setattr(board_scan.notify, "tell", lambda *a: None)
    gateway = phone_relay.Gateway("secret", 1)

    class Relay:
        endpoint, path, rtsp_port = "https://a.srv.us/secret/whip", "secret", 4321

        def stop(self):
            gateway.stop()

        def failure(self):
            return None

    relay = Relay()
    session = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg", "pwa", None, 8554, relay)
    gateway.on_guide = session.phone_guide
    board_scan._SESSIONS[session.id] = session

    def ask(method, path, body=None):
        c = HTTPConnection("127.0.0.1", gateway.port, timeout=10)
        c.request(method, path, body)
        r = c.getresponse()
        return r.status, r.getheader("Access-Control-Allow-Origin"), r.read()

    def send(frame, until, times=200):
        for _ in range(times):
            assert session.take_jpeg(_jpeg(frame))
            time.sleep(0.1)
            if until():
                return
        raise AssertionError(session.guide.state())

    try:
        assert json.loads(ask("GET", "/secret/guide")[2]) == {"active": False}
        assert ask("GET", "/other/guide")[0] == 404
        session.start_guide("back")
        send(view(**WHOLE), lambda: session.guide.reference is not None)
        send(view(0.17, 0.17, CLOSE), lambda: session.guide.shots)

        status, origin, body = ask("GET", "/secret/guide")
        state = json.loads(body)
        assert (status, origin) == (200, phone_relay.PWA_ORIGIN) and state["shots"] == 1
        status, _, picture = ask("GET", f"/secret/guide.jpg?v={state['map']}")
        assert status == 200 and picture[:2] == b"\xff\xd8"
        assert ask("POST", "/secret/guide", "skip")[0] == 204 and ask("POST", "/secret/guide", "nonsense")[0] == 400

        out, pictures = board_scan.guide_report(session.id)
        assert out["files"] == [str(tmp_path / "guided" / "back-001.png")] and len(pictures) == 2
        assert out["reference"] == str(tmp_path / "back-001.png") and out["shown_on_phone"]
        manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["active"] == {"back": 1}                  # close-ups are no revision of the face
        assert [r["file"] for r in manifest["guided"]] == ["guided/back-001.png"]

        guide = session.guide
        session.start_guide("back")                               # called again: it goes on
        assert session.guide is guide
        session.start_guide("back", tiles=[9])
        assert session.guide is not guide and session.guide.reference is guide.reference
    finally:
        out = board_scan.stop(session.id)
    assert out["guided"] == ["guided/back-001.png"]


def test_the_tool_waits_and_says_what_went_wrong():
    import asyncio

    from kicad_mcp import server
    assert asyncio.run(server.guide_board_face("nope", "back"))["error"] == "ToolInputError"
