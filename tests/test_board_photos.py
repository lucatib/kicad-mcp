"""Photos of a board's two faces made square, scaled, lined up and cut into readable tiles."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_model, board_photos, board_scan  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

W, H, S = 60, 40, 24                      # the board in mm, and its drawing's pixels per mm
HOLES = {"tl": (4, 4), "br": (56, 35)}    # seen from the front
QUAD = [[420, 300], [2010, 330], [1985, 1400], [440, 1380]]   # where the board's corners fall in the photo


def board(back=False):
    """A green board with fine detail and two holes; the back is what a left-right flip shows."""
    rng = np.random.default_rng(3 if back else 2)
    img = np.full((H * S, W * S, 3), (60, 110, 30), np.uint8)
    for _ in range(900):
        x, y = int(rng.integers(8, W * S - 20)), int(rng.integers(8, H * S - 20))
        img[y:y + 4, x:x + 10] = (200, 205, 200)
    for x, y in HOLES.values():
        cv2.circle(img, (int((W - x if back else x) * S), y * S), S, (10, 10, 10), -1)
    return img


def shoot(img, quad=QUAD, size=(2400, 1700), blur=0, background=(170, 168, 165)):
    """The photo of a board whose corners fall at `quad`, on a plain table."""
    h, w = img.shape[:2]
    m = cv2.getPerspectiveTransform(np.float32([[0, 0], [w, 0], [w, h], [0, h]]), np.float32(quad))
    out = cv2.warpPerspective(img, m, size, flags=cv2.INTER_AREA, borderMode=cv2.BORDER_CONSTANT,
                              borderValue=background)
    return cv2.GaussianBlur(out, (0, 0), blur) if blur else out


def seen(x, y, back=False):
    """The photo's pixel where the board point (x, y), in the front's mm, falls."""
    m = cv2.getPerspectiveTransform(np.float32([[0, 0], [W, 0], [W, H], [0, H]]), np.float32(QUAD))
    return cv2.perspectiveTransform(np.float32([[[W - x if back else x, y]]]), m)[0][0].tolist()


@pytest.fixture
def photos(tmp_path):
    paths = [tmp_path / "front.jpg", tmp_path / "back.jpg"]
    for p, back in zip(paths, (False, True)):
        cv2.imwrite(str(p), shoot(board(back)), [cv2.IMWRITE_JPEG_QUALITY, 95])
    return [str(p) for p in paths]


def prepare(photos, tmp_path, **kw):
    kw.setdefault("board_size_mm", [W, H])
    return board_photos.prepare(photos, str(tmp_path / "out"), **kw)


def dark_at(path, x, y, report):
    """Is there a hole at (x, y) mm of a prepared picture?"""
    img = cv2.imread(str(path))
    ox, oy = report["origin_px"]
    k = 1 / report["mm_per_px"]
    px, py = int(ox + x * k), int(oy + y * k)
    return img[py - 5:py + 5, px - 5:px + 5].mean() < 40


def test_the_board_is_found_made_square_and_scaled(photos, tmp_path):
    out, images = prepare(photos[:1], tmp_path)
    front = out["faces"]["front"]
    assert out["saved"] and front["corners"]["how"] == "detected"
    assert np.allclose(front["corners"]["px"], QUAD, atol=6)
    assert front["size_mm"] == [W, H]
    assert all(dark_at(front["file"], x, y, front) for x, y in HOLES.values())
    assert len(images) == 1


def wood(quad=QUAD, board_img=None):
    """The board on a wooden table, a pale connector and its cable over two edges, a buzzer over a third."""
    rng = np.random.default_rng(5)
    img = np.full((1700, 2400, 3), (120, 170, 215), np.uint8)
    for x in range(0, 2400, 300):
        cv2.line(img, (x, 0), (x + 90, 1700), (60, 100, 150), 5)
    img = np.clip(img + rng.normal(0, 6, img.shape), 0, 255).astype(np.uint8)
    photo = shoot(board() if board_img is None else board_img, quad, background=(0, 0, 0))
    inside = cv2.fillPoly(np.zeros((1700, 2400), np.uint8), [np.int32(quad)], 1) > 0
    img[inside] = photo[inside]
    for x0, x1, y0, y1 in ((900, 1500, 0, 480), (1000, 1400, 1250, 1700)):
        cv2.rectangle(img, (x0, y0), (x1, y1), (190, 215, 230), -1)
    cv2.circle(img, (430, 850), 150, (25, 25, 25), -1)
    return img


def test_the_corners_are_found_under_connectors_and_on_a_wooden_table():
    found = board_photos.find_corners(wood())
    assert found is not None and np.allclose(found, QUAD, atol=8)


def test_a_board_with_cut_corners_is_measured_to_where_its_edges_meet():
    img = wood()
    for (x, y), dx, dy in zip(QUAD, (1, -1, -1, 1), (1, 1, -1, -1)):
        cv2.fillPoly(img, [np.int32([[x - 9 * dx, y - 9 * dy], [x + 45 * dx, y - 9 * dy], [x - 9 * dx, y + 45 * dy]])],
                     (120, 170, 215))
    found = board_photos.find_corners(img)
    assert found is not None and np.allclose(found, QUAD, atol=8)


@pytest.mark.parametrize("centre, axes", [((1950, 420), (500, 230)), ((500, 1300), (350, 350)),
                                          ((2050, 850), (300, 650))])
def test_a_board_with_a_corner_or_an_edge_out_of_sight_gives_no_corners(centre, axes):
    img = wood()
    cv2.ellipse(img, centre, axes, 20, 0, 360, (140, 150, 220), -1)
    assert board_photos.find_corners(img) is None


def test_corners_found_that_do_not_fit_the_size_are_asked_for(tmp_path):
    """Half the board covered along a straight line looks like a smaller board."""
    img = wood()
    cv2.rectangle(img, (300, 200), (1000, 1500), (140, 150, 220), -1)
    p = tmp_path / "half.png"
    cv2.imwrite(str(p), img)
    out, _ = prepare([str(p)], tmp_path)
    assert out["saved"] is False and out["needs_corners"]["faces"] == ["front"]


def test_corners_given_are_used(photos, tmp_path):
    out, _ = prepare(photos[:1], tmp_path, corners={"front": [QUAD[2], QUAD[0], QUAD[3], QUAD[1]]})  # any order
    front = out["faces"]["front"]
    assert front["corners"]["how"] == "given" and dark_at(front["file"], *HOLES["br"], front)


def test_scale_points_give_the_size_when_it_is_not_known(photos, tmp_path):
    out, _ = prepare(photos[:1], tmp_path, board_size_mm=None, length_mm=52,
                     scale_points={"front": [seen(4, 20), seen(56, 20)]})
    assert out["faces"]["front"]["size_mm"] == pytest.approx([W, H], rel=0.03)
    with pytest.raises(ToolInputError, match="board_size_mm"):
        prepare(photos[:1], tmp_path / "x", board_size_mm=None)


def test_the_scale_can_be_given_on_the_back_alone(photos, tmp_path):
    out, _ = prepare(photos, tmp_path, board_size_mm=None, length_mm=52,
                     scale_points={"back": [seen(4, 20, True), seen(56, 20, True)]})
    assert list(out["faces"]) == ["front", "back"]
    for face in out["faces"].values():
        assert face["size_mm"] == pytest.approx([W, H], rel=0.03)


def test_the_back_is_lined_up_by_landmarks(photos, tmp_path):
    marks = {"front": {k: seen(*v) for k, v in HOLES.items()},
             "back": {k: seen(*v, back=True) for k, v in HOLES.items()}}
    out, _ = prepare(photos, tmp_path, landmarks=marks)
    assert out["alignment"]["by"] == "landmarks" and out["alignment"]["flip"] == "left-right"
    assert out["alignment"]["residual_mm"] < 0.3
    through = out["alignment"]["back_through_front"]
    front = out["faces"]["front"]
    assert all(dark_at(through, x, y, front) for x, y in HOLES.values())


def test_a_back_turned_over_its_long_edge_is_recognised(tmp_path, photos):
    turned = cv2.rotate(board(True), cv2.ROTATE_180)  # top-bottom flip = left-right flip, then half a turn
    cv2.imwrite(photos[1], shoot(turned))
    marks = {"front": {k: seen(*v) for k, v in HOLES.items()},
             "back": {k: seen(x, H - y) for k, (x, y) in HOLES.items()}}
    out, _ = prepare(photos, tmp_path, landmarks=marks)
    assert out["alignment"]["flip"] == "top-bottom" and out["alignment"]["residual_mm"] < 0.3


def test_without_landmarks_the_flip_is_an_assumption(photos, tmp_path):
    out, _ = prepare(photos, tmp_path)
    assert out["alignment"]["by"] == "assumed" and out["alignment"]["flip"] == "left-right"


def test_landmarks_that_do_not_match_are_reported(photos, tmp_path):
    marks = {"front": {"tl": seen(4, 4), "br": seen(56, 35)},
             "back": {"tl": seen(30, 20, True), "br": seen(50, 9, True)}}
    out, _ = prepare(photos, tmp_path, landmarks=marks)
    assert any("landmarks" in w for w in out["warnings"])


def test_tiles_cover_the_board_and_say_where_they_are(photos, tmp_path):
    out, _ = prepare(photos, tmp_path)
    for face in ("front", "back"):
        tiles = [t for t in out["tiles"] if t["face"] == face]
        covered = np.zeros((H, W), bool)
        for t in tiles:
            x0, y0, x1, y1 = t["box_mm"]
            covered[max(0, int(np.floor(y0))):int(np.ceil(y1)), max(0, int(np.floor(x0))):int(np.ceil(x1))] = True
            h, w = cv2.imread(t["file"]).shape[:2]
            assert max(w, h) <= board_photos.TILE_PX
            assert (x1 - x0) / w == pytest.approx(t["mm_per_px"], rel=0.02)
        assert covered.all()
    back = next(t for t in out["tiles"] if t["face"] == "back")
    x0, y0, x1, y1 = back["box_mm"]
    assert back["front_box_mm"] == pytest.approx([W - x1, y0, W - x0, y1], abs=0.1)


def test_parts_with_a_position_get_a_tile_of_their_own(photos, tmp_path):
    model = tmp_path / "m.json"
    board_model.update(str(model), {"parts": [{"ref": "U1", "position_mm": [30, 20]}, {"ref": "U2"},
                                              {"ref": "U3", "position_mm": [10, 30], "side": "back"}]})
    out, _ = prepare(photos, tmp_path, path=str(model))
    own = {t["ref"]: t for t in out["tiles"] if t.get("ref")}
    assert set(own) == {"U1", "U3"} and own["U3"]["face"] == "back"
    for ref, (x, y) in (("U1", (30, 20)), ("U3", (10, 30))):
        x0, y0, x1, y1 = own[ref]["front_box_mm"]
        assert (x0 + x1) / 2 == pytest.approx(x, abs=0.2) and (y0 + y1) / 2 == pytest.approx(y, abs=0.2)


def test_what_to_read_comes_back_in_the_models_shape(photos, tmp_path):
    out, _ = prepare(photos, tmp_path)
    shape = out["needs_reading"]["shape"]
    assert shape == {k: board_model.SHAPE[k] for k in ("parts", "connections")}
    model = tmp_path / "m.json"
    assert board_model.update(str(model), out["needs_reading"]["board"])["saved"]
    saved = json.loads((tmp_path / "out" / "board_photos.json").read_text(encoding="utf-8"))
    assert saved["faces"]["front"]["size_mm"] == [W, H]


@pytest.mark.parametrize("blur, noise, refused", [(0, 0, False), (1, 4, False), (4, 0, True), (4, 4, True),
                                                  (10, 4, True)])
def test_noise_does_not_hide_blur(blur, noise, refused):
    img = shoot(board(), blur=blur) + np.random.default_rng(0).normal(0, noise, (1700, 2400, 3))
    face = board_photos._Face("front", np.clip(img, 0, 255).astype(np.uint8), board_photos._ordered(QUAD), "given",
                              (W, H), None)
    assert ("blurred" in {r["reason"] for r in face.quality()[1]}) is refused


def test_a_sharp_photo_of_a_nearly_bare_board_is_not_called_blurred():
    img = np.full((H * S, W * S, 3), (60, 110, 30), np.uint8)
    cv2.polylines(img, [np.int32([[200, 240], [700, 240], [900, 430]])], False, (90, 160, 70), 10, cv2.LINE_AA)
    cv2.rectangle(img, (620, 480), (860, 670), (35, 35, 35), -1)
    face = board_photos._Face("front", shoot(img), board_photos._ordered(QUAD), "given", (W, H), None)
    values, refused, warned = face.quality()
    assert not refused and not warned, values


@pytest.mark.parametrize("spoil, reason", [
    (lambda: shoot(board(), blur=6), "blurred"),
    (lambda: cv2.circle(shoot(board()), (1200, 850), 420, (255, 255, 255), -1), "glare"),
    (lambda: shoot(board(), [[700, 300], [1700, 300], [2200, 1500], [200, 1500]]), "tilted"),
    (lambda: cv2.resize(shoot(board()), None, fx=0.12, fy=0.12, interpolation=cv2.INTER_AREA), "resolution"),
])
def test_a_photo_that_cannot_be_read_is_refused_with_the_reason(tmp_path, spoil, reason):
    p = tmp_path / "bad.png"
    cv2.imwrite(str(p), spoil())
    out, _ = prepare([str(p)], tmp_path)
    assert out["saved"] is False and reason in {r["reason"] for r in out["rejected"]}
    assert not (tmp_path / "out").exists()
    out, _ = prepare([str(p)], tmp_path, force=True)
    assert out["saved"] and any(reason in w for w in out["warnings"])


def test_a_board_that_cannot_be_told_from_the_table_asks_for_its_corners(tmp_path):
    p = tmp_path / "same.png"
    cv2.imwrite(str(p), shoot(board(), background=(60, 110, 30)))
    out, images = prepare([str(p)], tmp_path)
    assert out["saved"] is False and out["needs_corners"]["faces"] == ["front"]
    assert len(images) == 1 and out["needs_corners"]["photo_size_px"]["front"] == [2400, 1700]


def test_a_scan_folder_brings_its_faces_scale_and_landmarks(tmp_path):
    store = board_scan.Store(tmp_path / "scan")
    for face in ("front", "back"):
        back = face == "back"
        store.accept(face, shoot(board(back)), 5.0, [], 0.0377,
                     scale={"points": [seen(4, 20), seen(56, 20)], "length_mm": 52},
                     landmarks={k: seen(*v, back=back) for k, v in HOLES.items()})
    out, _ = board_photos.prepare([str(tmp_path / "scan")], str(tmp_path / "out"))
    assert set(out["faces"]) == {"front", "back"} and out["alignment"]["by"] == "landmarks"
    assert out["faces"]["front"]["size_mm"] == pytest.approx([W, H], rel=0.03)


def test_a_size_given_the_wrong_way_round_is_refused(photos, tmp_path):
    with pytest.raises(ToolInputError, match="40.*60|width"):
        prepare(photos[:1], tmp_path, board_size_mm=[H, W])


def test_bad_input_is_refused(photos, tmp_path):
    with pytest.raises(ToolInputError, match="No picture"):
        prepare([str(tmp_path / "none.png")], tmp_path)
    with pytest.raises(ToolInputError, match="front and back"):
        prepare([*photos, photos[0]], tmp_path)
    with pytest.raises(ToolInputError, match="four"):
        prepare(photos[:1], tmp_path, corners={"front": QUAD[:3]})
    prepare(photos[:1], tmp_path)
    with pytest.raises(ToolInputError, match="not empty"):
        prepare(photos[:1], tmp_path)
    assert prepare(photos[:1], tmp_path, overwrite=True)[0]["saved"]


def test_the_server_offers_it(photos, tmp_path):
    from kicad_mcp import server
    out = server.prepare_board_photos(photos, str(tmp_path / "o"), board_size_mm=[W, H])
    assert out[0]["saved"] and len(out) == 3  # the report and a picture of each face


def test_a_real_board_goes_from_photos_to_a_model(tmp_path):
    """examples/raise_fd10: a phone's photos on a wooden table, connectors over two edges, glare on a corner."""
    example = Path(__file__).parents[1] / "examples" / "raise_fd10"
    out, _ = board_photos.prepare([str(example / "front.jpg"), str(example / "back.jpg")], str(tmp_path / "out"),
                                  scale_points={"back": [[500, 424], [934, 427]]}, length_mm=18,
                                  path=str(example / "board_model.json"))
    # placed by hand on the photos
    by_hand = {"front": [[301, 205], [1721, 274], [1703, 2498], [368, 2609]],
               "back": [[243, 235], [1192, 257], [1163, 1821], [236, 1821]]}
    for face, corners in by_hand.items():
        assert np.allclose(out["faces"][face]["corners"]["px"], corners, atol=12)  # a third of a mm
        assert out["faces"][face]["size_mm"] == pytest.approx([39.2, 65.8], abs=0.3)
    assert out["saved"] and out["warnings"] == ["no landmarks shared by the two faces: the back is taken as turned "
                                                "over left-right; check a hole on back-through-front.png, or give "
                                                "landmarks"]
    assert len([t for t in out["tiles"] if t.get("ref")]) == 11
    assert board_model.check_file(str(example / "board_model.json"))["errors"] == []


def test_the_report_says_how_the_back_lies_on_the_front(photos, tmp_path):
    out, _ = prepare(photos, tmp_path)
    m = np.array(out["alignment"]["to_front_mm"])
    assert np.allclose(m @ [W - 4, 4, 1], [4, 4], atol=0.1)
