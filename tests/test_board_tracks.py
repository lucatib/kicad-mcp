"""Following a track on the prepared photos: what holds becomes a hypothesis, what does not is refused."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_model, board_photos, board_tracks  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

W, H, K, M = 30, 20, 30, 90          # the board in mm, pixels per mm, margin in pixels
GAP, COPPER, SILK = (38, 72, 22), (58, 108, 34), (205, 212, 205)
UPPER = [(4, 5), (12, 5), (14, 7), (24, 7)]
LOWER = [(4, 5.4), (11.8, 5.4), (13.8, 7.4), (24, 7.4)]


def px(points):
    return np.int32(np.round(np.array(points, float) * K + M))


def face(tracks=(), vias=(), draw=None, light=0.0):
    """One face as a phone sees it: tracks a little lighter than the gaps, soft and noisy."""
    img = np.full((H * K + 2 * M, W * K + 2 * M, 3), (150, 160, 165), np.uint8)
    cv2.rectangle(img, (M, M), (M + W * K, M + H * K), GAP, -1)
    for t in tracks:
        cv2.polylines(img, [px(t)], False, COPPER, 6)
    for v in vias:
        c = tuple(int(n) for n in px([v])[0])
        cv2.circle(img, c, 9, COPPER, -1)
        cv2.circle(img, c, 4, (12, 14, 12), -1)
    if draw:
        draw(img)
    out = cv2.GaussianBlur(img, (0, 0), 2.2).astype(np.float32)
    out *= np.linspace(1 - light, 1 + light, img.shape[1])[None, :, None]
    return np.clip(out + np.random.default_rng(1).normal(0, 1.5, out.shape), 0, 255).astype(np.uint8)


@pytest.fixture
def scene(tmp_path):
    """Writes a prepared folder and a model; returns what follows routes on them."""
    model = tmp_path / "board_model.json"
    assert board_model.update(str(model), {"parts": [{"ref": r} for r in ("U1", "U2", "J1")]})["saved"]

    def make(front=None, back=None):
        faces = {}
        for name, img in (("front", front), ("back", back)):
            if img is not None:
                cv2.imwrite(str(tmp_path / f"{name}.png"), img)
                faces[name] = {"file": f"/elsewhere/{name}.png", "mm_per_px": 1 / K, "origin_px": [M, M],
                               "size_mm": [W, H]}
        report = {"saved": True, "faces": faces}
        if back is not None:
            report["alignment"] = {"to_front_mm": [[-1, 0, W], [0, 1, 0]]}
        (tmp_path / "board_photos.json").write_text(json.dumps(report), encoding="utf-8")

        def follow(*legs, a="U1.1", b="U2.1"):
            route = {"a": a, "b": b, "legs": [{"face": f, "points": [list(p) for p in pts]} for f, pts in legs]}
            return board_tracks.propose(str(tmp_path), str(model), [route])
        follow.model, follow.folder = model, tmp_path
        return follow
    return make


def connections(follow):
    return json.loads(follow.model.read_text(encoding="utf-8"))["connections"]


def test_a_track_followed_from_end_to_end_is_saved_as_a_guess(scene):
    follow = scene(face([UPPER, LOWER]))
    out = follow(("front", UPPER))
    assert out["saved"] and out["routes"][0]["verdict"] == "followed"
    [c] = connections(follow)
    assert (c["a"], c["b"], c["source"], c["status"]) == ("U1.1", "U2.1", "photo", "hypothesis")
    assert 0.5 < c["confidence"] < 0.9
    assert c["evidence"]["photo"] == "front.png"
    x0, y0, x1, y1 = c["evidence"]["box"]
    assert x0 <= px([(4, 5)])[0][0] and x1 >= px([(24, 7)])[0][0]


def test_slow_changes_of_light_do_not_matter(scene):
    assert scene(face([UPPER, LOWER], light=0.35))(("front", UPPER))["routes"][0]["verdict"] == "followed"


@pytest.mark.parametrize("jump", [8, 18])
def test_a_route_that_slips_onto_the_next_track_is_refused_where_it_slips(scene, jump):
    follow = scene(face([UPPER, LOWER]))
    y = 5 if jump == 8 else 7
    route = ([(4, 5), (8, 5), (8.4, 5.4), (11.8, 5.4)] if jump == 8 else
             [(14, 7), (18, 7), (18.4, 7.4), (24, 7.4)])
    out = follow(("front", route))
    [r] = out["routes"]
    assert r["verdict"] == "interrupted" and not out["saved"]
    assert abs(r["at_mm"][0] - jump) < 1 and abs(r["at_mm"][1] - y) < 1
    assert not connections(follow)


def test_a_cut_track_is_refused(scene):
    follow = scene(face([[(4, 5), (10, 5)], [(10.5, 5), (18, 5)]]))
    assert follow(("front", [(4, 5), (18, 5)]))["routes"][0]["verdict"] == "interrupted"


def test_a_track_goes_on_through_a_via_seen_on_both_faces(scene):
    one, two = [(4, 5), (12, 5)], [(W - 12, 5), (W - 12, 14)]
    follow = scene(face([one], [(12, 5)]), face([two], [(W - 12, 5)]))
    out = follow(("front", one), ("back", two))
    assert out["routes"][0]["verdict"] == "followed"
    alone = scene(face([one]))(("front", one))["routes"][0]["confidence"]
    assert out["routes"][0]["confidence"] < alone


@pytest.mark.parametrize("vias", [([], [(18, 5)]), ([(12, 5)], []), ([(12, 5)], [(16.5, 5)])])
def test_without_a_via_in_the_same_place_on_both_faces_the_route_is_refused(scene, vias):
    one, two = [(4, 5), (12, 5)], [(18 if vias[1] != [(16.5, 5)] else 16.5, 5), (16.5, 14)]
    follow = scene(face([one], vias[0]), face([two], vias[1]))
    out = follow(("front", one), ("back", two))
    assert out["routes"][0]["verdict"] == "no_via" and not connections(follow)


def test_an_outline_across_a_track_does_not_stop_it(scene):
    line = face([UPPER, LOWER], draw=lambda i: cv2.line(i, *map(tuple, px([(9, 2), (9, 12)]).tolist()), SILK, 5))
    assert scene(line)(("front", UPPER))["routes"][0]["verdict"] == "followed"


def test_under_a_block_of_text_the_track_cannot_be_told_from_the_next(scene):
    def text(img):
        for i, y in enumerate((4.7, 5.6, 6.5)):
            cv2.putText(img, "FD_NE05", tuple(px([(6 + i * .1, y)])[0].tolist()), 0, .8, SILK, 4)
    follow = scene(face([UPPER, LOWER], draw=text))
    assert follow(("front", UPPER))["routes"][0]["verdict"] in ("hidden", "interrupted")
    assert not connections(follow)


def test_nothing_is_followed_under_a_part(scene):
    body = face([UPPER], draw=lambda i: cv2.rectangle(i, *map(tuple, px([(7, 3), (11, 7)]).tolist()), (30, 30, 32), -1))
    assert scene(body)(("front", UPPER))["routes"][0]["verdict"] == "interrupted"


def test_where_copper_and_gap_look_the_same_the_photo_is_unreadable(scene):
    assert scene(face())(("front", UPPER))["routes"][0]["verdict"] == "unreadable"


def test_a_measured_connection_is_left_alone(scene):
    follow = scene(face([UPPER]))
    board_model.update(str(follow.model), {"connections": [{"a": "U1.1", "b": "U2.1", "source": "continuity"}]})
    out = follow(("front", UPPER))
    assert out["kept_measured"] == [["U1.1", "U2.1"]]
    assert connections(follow)[0]["status"] == "confirmed"


def test_a_board_with_inner_layers_is_refused(scene):
    follow = scene(face([UPPER]))
    board_model.update(str(follow.model), {"board": {"layers": 4}})
    with pytest.raises(ToolInputError, match="4 layers"):
        follow(("front", UPPER))


def test_an_unknown_part_writes_nothing(scene):
    follow = scene(face([UPPER]))
    out = follow(("front", UPPER), b="U9.1")
    assert not out["saved"] and out["errors"][0]["kind"] == "unknown_ref" and not connections(follow)


@pytest.mark.parametrize("routes, message", [
    ([], "routes"), ([{"a": "U1", "b": "U2.1", "legs": []}], "REF.PIN"),
    ([{"a": "U1.1", "b": "U2.1", "legs": []}], "legs"),
    ([{"a": "U1.1", "b": "U2.1", "legs": [{"face": "top", "points": [[1, 1], [2, 2]]}]}], "face"),
    ([{"a": "U1.1", "b": "U2.1", "legs": [{"face": "back", "points": [[1, 1], [2, 2]]}]}], "back"),
    ([{"a": "U1.1", "b": "U2.1", "legs": [{"face": "front", "points": [[1, 1]]}]}], "points"),
    ([{"a": "U1.1", "b": "U2.1", "legs": [{"face": "front", "points": [[1, 1], [99, 2]]}]}], "outside"),
    ([{"a": "U1.1", "b": "U2.1", "legs": [{"face": "front", "points": [[1, 1], [2, 2]]}] * 2}], "other face"),
])
def test_a_route_that_makes_no_sense_is_refused_with_the_reason(scene, routes, message):
    follow = scene(face([UPPER]))
    with pytest.raises(ToolInputError, match=message):
        board_tracks.propose(str(follow.folder), str(follow.model), routes)


def test_a_folder_that_was_not_prepared_is_refused(tmp_path):
    with pytest.raises(ToolInputError, match="prepare_board_photos"):
        board_tracks.view(str(tmp_path), "front", [0, 0, 5, 5])


def test_the_view_is_an_enlarged_piece_with_millimetres_on_it(scene):
    follow = scene(face([UPPER]))
    out, jpeg = board_tracks.view(str(follow.folder), "front", [2, 2, 14, 10])
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1)
    assert out["box_mm"] == [2, 2, 14, 10] and max(img.shape) <= 1600
    assert img.shape[1] / img.shape[0] == pytest.approx(12 / 8, abs=.02)
    with pytest.raises(ToolInputError, match="box_mm"):
        board_tracks.view(str(follow.folder), "front", [5, 5, 5, 9])
    with pytest.raises(ToolInputError, match="outside"):
        board_tracks.view(str(follow.folder), "front", [50, 5, 60, 9])


def test_the_tools_are_on_the_server(scene):
    from kicad_mcp import server
    follow = scene(face([UPPER]))
    out = server.propose_connections_from_photo(str(follow.folder), str(follow.model), [
        {"a": "U1.1", "b": "U2.1", "legs": [{"face": "front", "points": [list(p) for p in UPPER]}]}])
    assert out["routes"][0]["verdict"] == "followed"
    assert server.view_board_photo(str(follow.folder), "front", [2, 2, 14, 10])[0]["face"] == "front"


# --- the real board of examples/raise_fd10 ----------------------------------------------------------

# Read by eye on the prepared pictures, in mm of each face's own picture.
REAL = {
    "to a via": ("back", [(15.87, 42), (15.87, 42.6), (15.3, 43.2), (14.9, 43.6)]),
    "long, with glare": ("back", [(24.4, 42.05), (25.4, 42.05), (25.9, 42.25), (31.5, 42.25)]),
    "U1.32": ("front", [(13.5, 37.6), (12.4, 37.8), (11.7, 37.8), (11.2, 37.35)]),
    "J3.4": ("back", [(19.9, 45.5), (22.5, 42.9), (22.55, 42.1)]),
    "J3.1": ("back", [(25, 45.3), (25, 44.6), (24.4, 44), (24.3, 42.9)]),
    "back loop": ("back", [(21.1, 36.6), (21.2, 37.2), (21.35, 37.6), (21.3, 38.2), (20.9, 38.8)]),
    "U1.46": ("front", [(20.5, 42.1), (20.6, 42.4), (21.3, 43.2), (24, 43.2)]),
    "U1.47": ("front", [(21, 42.1), (21.5, 42.8), (24, 42.8)]),
    "U1.30": ("front", [(13.5, 36.6), (13, 36.7), (12.65, 36.85)]),
    "U1.13": ("front", [(21.4, 31.7), (20.8, 31), (14.7, 31), (14.2, 31.5), (12.6, 31.5)]),
}
WRONG = {
    "U1.46 to U1.47": ("front", [(20.5, 42.1), (20.6, 42.4), (21.3, 43.2), (22.5, 43.2), (23, 42.8), (24, 42.8)]),
    "U1.47 to U1.46": ("front", [(21, 42.1), (21.5, 42.8), (23, 42.8), (23.4, 43.2), (24, 43.2)]),
    "U1.13 to U1.14": ("front", [(21.4, 31.7), (20.8, 31), (18, 31), (17.6, 31.35), (15, 31.35)]),
    "U1.14 to U1.13": ("front", [(20.5, 31.35), (18, 31.35), (17.6, 31), (14.7, 31)]),
    "J3.4 to J3.2": ("back", [(19.9, 45.5), (22.5, 42.9), (22.95, 42.4)]),
    "J3.2 to J3.4": ("back", [(22.95, 45.4), (22.95, 43), (22.55, 42.4)]),
    "two long ones": ("back", [(24.6, 42.05), (26, 42.25), (27, 42.25), (27.4, 41.65), (30, 41.65)]),
    "J3.1 to ground": ("back", [(25, 45.3), (25, 44.6), (27, 44.6)]),
    "U1.45 to U1.44": ("front", [(19.9, 42.2), (19.4, 42.7)]),
    "J3.4 under the printed name": ("back", [(19.9, 45.5), (22.5, 42.9), (22.55, 42.1), (26.2, 38), (26.65, 36.8)]),
    "U1.30 to U1.32": ("front", [(12.65, 36.85), (13.1, 37.4), (13.5, 37.5)]),
}


@pytest.fixture(scope="module")
def raise_board(tmp_path_factory):
    folder = tmp_path_factory.mktemp("raise")
    example = Path(__file__).parents[1] / "examples" / "raise_fd10"
    marks = {"front": {"h1": [456, 723], "h2": [1597, 733], "h3": [504, 2456], "h4": [1593, 2383],
                       "swd1": [869, 1916], "swd5": [1147, 1905]},
             "back": {"h1": [1090, 578], "h2": [332, 570], "h3": [1073, 1719], "h4": [326, 1717],
                      "swd1": [831, 1365], "swd5": [643, 1365]}}
    board_photos.prepare([str(example / "front.jpg"), str(example / "back.jpg")], str(folder / "p"),
                         scale_points={"back": [[500, 424], [934, 427]]}, length_mm=18, landmarks=marks)
    return folder / "p"


@pytest.mark.parametrize("name", [*REAL, *WRONG])
def test_on_a_real_board_true_tracks_hold_and_wrong_ones_do_not(raise_board, tmp_path, name):
    where, points = {**REAL, **WRONG}[name]
    model = tmp_path / "m.json"
    board_model.update(str(model), {"parts": [{"ref": "A"}, {"ref": "B"}]})
    out = board_tracks.propose(str(raise_board), str(model), [
        {"a": "A.1", "b": "B.1", "legs": [{"face": where, "points": [list(p) for p in points]}]}])
    assert (out["routes"][0]["verdict"] == "followed") is (name in REAL), out["routes"][0]


@pytest.mark.parametrize("legs, verdict", [
    ([("front", [[18.5, 42.1], [18.43, 42.9]]), ("back", [[20.79, 42.79], [21.3, 41.9], [22.1, 41.1]])], "followed"),
    # the via of the next pin, 0.8 mm away
    ([("front", [[13.5, 36.07], [12.59, 36.07]]), ("back", [[26.68, 36.78], [26.7, 37.6]])], "no_via"),
])
def test_on_a_real_board_a_via_joins_the_faces_and_the_one_beside_it_does_not(raise_board, tmp_path, legs, verdict):
    model = tmp_path / "m.json"
    board_model.update(str(model), {"parts": [{"ref": "A"}, {"ref": "B"}]})
    out = board_tracks.propose(str(raise_board), str(model), [
        {"a": "A.1", "b": "B.1", "legs": [{"face": f, "points": p} for f, p in legs]}])
    assert out["routes"][0]["verdict"] == verdict, out["routes"][0]
