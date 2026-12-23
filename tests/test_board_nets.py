"""Finding the tracks of a face by itself: what it joins, and what it must keep apart."""
from __future__ import annotations

import json

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_model, board_nets  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

W, H, K, M = 24, 16, 30, 90          # the board in mm, pixels per mm, margin in pixels
COPPER, GAP = (120, 84, 30), (96, 58, 42)     # a blue board: its gaps are darker and redder
ONE = [(4, 4), (12, 4), (14, 6), (20, 6)]
TWO = [(4, 4.9), (11.6, 4.9), (13.6, 6.9), (20, 6.9)]    # beside it all along


def px(points):
    return np.int32(np.round((np.array(points, float) * K + M) * 16))


def face(tracks, vias=None, cut=None):
    """A poured face: every track lies between two gaps, every via in a ring."""
    img = np.full((H * K + 2 * M, W * K + 2 * M, 3), (165, 160, 150), np.uint8)
    cv2.rectangle(img, (M, M), (M + W * K, M + H * K), COPPER, -1)
    vias = [p for t in tracks for p in (t[0], t[-1])] if vias is None else vias
    for colour, wide, ring in ((GAP, .65, .5), (COPPER, .25, .3)):
        for t in tracks:
            cv2.polylines(img, [px(t)], False, colour, round(wide * K), cv2.LINE_AA, 4)
        for v in vias:
            cv2.circle(img, tuple(int(n) for n in px([v])[0]), round(ring * K * 16), colour, -1, cv2.LINE_AA, 4)
    if cut:
        cv2.line(img, *(tuple(int(n) for n in p) for p in px(cut)), GAP, round(.4 * K), cv2.LINE_AA, 4)
    for v in vias:
        cv2.circle(img, tuple(int(n) for n in px([v])[0]), round(.15 * K * 16), (14, 12, 12), -1, cv2.LINE_AA, 4)
    out = cv2.GaussianBlur(img, (0, 0), 1.5).astype(np.float32)
    return np.clip(out + np.random.default_rng(1).normal(0, 1.5, out.shape), 0, 255).astype(np.uint8)


@pytest.fixture
def prepared(tmp_path):
    def make(img, layers=2, front=None):
        cv2.imwrite(str(tmp_path / "back.png"), img)
        if front is not None:
            cv2.imwrite(str(tmp_path / "front.png"), front)
        info = {"mm_per_px": 1 / K, "origin_px": [M, M], "size_mm": [W, H]}
        (tmp_path / "board_photos.json").write_text(json.dumps(
            {"faces": {"back": info} | ({} if front is None else {"front": info}), "alignment": {"to_front_mm": [[-1, 0, W], [0, 1, 0]]}}), encoding="utf-8")
        model = tmp_path / "board_model.json"
        assert board_model.update(str(model), {"board": {"layers": layers}, "parts": [{"ref": "J1"}, {"ref": "U1"}]})["saved"]
        return str(tmp_path), str(model)
    return make


PINS = [{"ref": "J1", "pins": ["1", "2"], "from": [4, 4], "to": [4, 4.9]},
        {"ref": "U1", "pins": ["1", "2"], "from": [20, 6], "to": [20, 6.9]}]


def test_two_tracks_side_by_side_stay_apart_and_are_saved_as_guesses(prepared):
    source, model = prepared(face([ONE, TWO]))
    out, picture = board_nets.find(source, "back", model, PINS)
    assert sorted(n["pins"] for n in out["nets"]) == [["J1.1", "U1.1"], ["J1.2", "U1.2"]]
    assert out["saved"] and not out["pins_without_a_track"] and picture[:2] == b"\xff\xd8"
    saved = json.loads(open(model, encoding="utf-8").read())["connections"]
    assert {(c["a"], c["b"]) for c in saved} == {("J1.1", "U1.1"), ("J1.2", "U1.2")}
    assert all(c["source"] == "photo" and c["status"] == "hypothesis" for c in saved)


def test_vias_are_found_and_given_as_the_front_shows_them(prepared):
    source, _ = prepared(face([ONE]))
    out, _ = board_nets.find(source)
    [net] = out["nets"]
    assert np.allclose(sorted(net["vias_mm"]), [[4, 4], [20, 6]], atol=.15)
    assert np.allclose(sorted(net["vias_front_mm"]), [[4, 6], [20, 4]], atol=.15)
    assert net["length_mm"] == pytest.approx(16.5, abs=1)


def test_a_via_the_front_shows_too_is_listed(prepared):
    # on the front only one via comes out in view; the other hole is 0.5 mm off
    source, _ = prepared(face([ONE]), front=face([], vias=[(W - 4, 4), (W - 20.5, 6)]))
    [net] = board_nets.find(source)[0]["nets"]
    assert len(net["vias_mm"]) == 2
    assert np.allclose(net["vias_on_both_mm"], [[4, 4]], atol=.15)
    source, _ = prepared(face([ONE], vias=[(W - 4, 4)] + [ONE[-1], ONE[0]]))
    assert all(not n["vias_on_both_mm"] for n in board_nets.find(source)[0]["nets"])


def test_a_cut_track_joins_nothing(prepared):
    source, model = prepared(face([ONE], cut=[(8, 3.6), (8, 4.4)]))
    out, _ = board_nets.find(source, "back", model, [PINS[0] | {"pins": ["1"], "to": [4, 4]},
                                                    PINS[1] | {"pins": ["1"], "to": [20, 6]}])
    assert not out["nets"] and not out["saved"] and out["pins_without_a_track"] == ["J1.1", "U1.1"]


def test_vias_in_a_pour_are_not_joined(prepared):
    vias = [(6 + .9 * i, 8 + .9 * j) for i in range(4) for j in range(3)]
    img = face([])
    for v in vias:
        cv2.circle(img, tuple(int(n) for n in px([v])[0]), round(.15 * K * 16), (14, 12, 12), -1, cv2.LINE_AA, 4)
    source, _ = prepared(img)
    out, _ = board_nets.find(source)
    assert out["holes_seen"] >= len(vias) and not out["nets"]


def test_a_measurement_is_kept(prepared):
    source, model = prepared(face([ONE, TWO]))
    board_model.update(model, {"connections": [{"a": "J1.1", "b": "U1.1", "source": "continuity"}]})
    out, _ = board_nets.find(source, "back", model, PINS)
    assert out["kept_measured"]
    saved = json.loads(open(model, encoding="utf-8").read())["connections"]
    assert next(c for c in saved if c["a"] == "J1.1")["status"] == "confirmed"


@pytest.mark.parametrize("pins, message", [
    ([{"ref": "J1", "pins": ["1", "2"], "from": [4, 4]}], "from"),
    ([{"ref": "J1", "pins": ["1"], "from": [40, 4]}], "outside"),
    ([{"ref": "J1", "pins": []}], "not a row"),
    ([PINS[0], PINS[0]], "twice"),
    (None, "named pins"),
])
def test_wrong_pins_are_refused(prepared, pins, message):
    source, model = prepared(face([ONE]))
    with pytest.raises(ToolInputError, match=message):
        board_nets.find(source, "back", model, pins)


def test_a_board_with_inner_layers_is_refused(prepared):
    source, model = prepared(face([ONE]), layers=4)
    with pytest.raises(ToolInputError, match="layers"):
        board_nets.find(source, "back", model, PINS)
