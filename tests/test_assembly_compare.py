"""Boards of one model compared with each other, without their design, on photos of a real board."""
from __future__ import annotations

import json
import shutil

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

import assembly_variants as av  # noqa: E402
from kicad_mcp import assembly_compare, assembly_quality, server  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402


@pytest.fixture(scope="module")
def boards(tmp_path_factory):
    """The real board (a), two boards with faults (b, c) and another photo of a good one (d)."""
    root = tmp_path_factory.mktemp("compare")
    a = av.prepared(root / "a")
    return {"root": root, "a": a, "b": av.variant(a, root / "b", 1, av.FAULTS["b"]),
            "c": av.variant(a, root / "c", 2, av.FAULTS["c"]), "d": av.variant(a, root / "d", 3)}


def run(boards, names, tmp_path, **kw):
    return assembly_compare.compare([str(boards[n]) for n in names], list(names), parts=av.parts(),
                                    output_dir=str(tmp_path / "out"), **kw)


def odd(report_row):
    return {(f["kind"], f.get("ref")) for f in json.loads(open(report_row["report"], encoding="utf-8").read())
            ["findings"] if f.get("odd_one_out")}


def test_the_odd_board_out_is_found_part_by_part_and_good_boards_raise_nothing(boards, tmp_path):
    out, pictures = run(boards, "abcd", tmp_path, supplier="S")
    rows = {r["board"]: r for r in out["boards"]}
    assert odd(rows["b"]) == {("presence_differs", "R10"), ("orientation_differs", "U2"), ("skew_differs", "R13")}
    assert odd(rows["c"]) == {("presence_differs", "R12"), ("orientation_differs", "D1")}
    for good in "ad":
        assert not odd(rows[good]) and rows[good]["score"] == 100 and not rows[good]["differs"]
    assert rows["b"]["score"] < rows["c"]["score"] < 100
    # the painted bridge on U2 shows as a difference where it is
    assert any(f["kind"] == "differs" and abs(f["at_mm"][0] - 25.87) < .5 and abs(f["at_mm"][1] - 20.45) < .5
               for f in rows["b"]["worst"])
    batch = out["batch"]["S"]
    assert batch["boards"] == 4 and batch["boards_without_defects"] == 1.0 and batch["worst_board"] == "b"
    assert len(pictures) == 8


def test_readings_are_checked_against_the_same_place_on_the_other_boards(boards, tmp_path):
    # On board b, rotating U2's image 180 degrees puts the clearer gap on
    # the upper row. The gap beside the painted bridge below is near 50% mask.
    readings = [
        {"board": "b", "kind": "bridge", "between_mm": [[25.23, 20.45], [26.5, 20.45]]},
        {"board": "b", "kind": "bridge", "between_mm": [[26.5, 13.35], [27.78, 13.35]]},
        {"board": "c", "kind": "tombstone", "ref": "R12"},
        {"board": "a", "kind": "tombstone", "ref": "R11"},
    ] + [{"board": k, "kind": "polarity", "ref": "D1", "mark_mm": [22.16, 13.8 if k == "c" else 10.75]}
         for k in "abcd"]
    out, _ = run(boards, "abcd", tmp_path, readings=readings)
    found = {}
    bridges = []
    for r in out["boards"]:
        for f in json.loads(open(r["report"], encoding="utf-8").read())["findings"]:
            if f.get("source") == "reading":
                found.setdefault((r["board"], f["kind"]), []).append(f["status"])
                if r["board"] == "b" and f["kind"] == "bridge":
                    bridges.append((f["at_mm"], f["status"]))
    # Reports round to hundredths of a mm. The first midpoint can round either way.
    (lower, lower_status), (upper, upper_status) = sorted(bridges)
    assert lower == pytest.approx([25.865, 20.45], abs=0.006)
    assert upper == pytest.approx([27.14, 13.35], abs=0.006)
    assert (lower_status, upper_status) == ("defect", "refuted")
    assert found[("c", "tombstone")] == ["defect"] and found[("a", "tombstone")] == ["refuted"]
    assert found[("c", "orientation_differs")] == ["differs"]
    assert all(found[(k, "polarity")] == ["pass"] for k in "abd")


@pytest.mark.parametrize("mask_pixels, expected", [(50, "refuted"), (49, "defect")])
def test_bridge_mask_takes_precedence_over_solder(monkeypatch, mask_pixels, expected):
    # Sample exactly 100 pixels without relying on photo registration or rounding.
    monkeypatch.setattr(assembly_compare, "_from_own", lambda board, face, pic, points: np.array(points))
    monkeypatch.setattr(assembly_compare, "_band", lambda pic, a, b, shape: np.ones(shape, bool))
    mask = np.arange(100).reshape(10, 10) < mask_pixels
    image = np.zeros((10, 10, 3), np.uint8)
    image.reshape(-1, 3)[-36:] = 200  # 36% solder, just above the 35% threshold
    peer = np.zeros_like(image)
    reading = {"board": "b", "kind": "bridge", "between_mm": [[0, 0], [1, 0]]}
    result = assembly_compare._readings(
        [reading], {"a": None, "b": None}, {"front": None},
        {"front": {"a": peer, "b": image}}, {"front": {"a": np.ones_like(mask), "b": mask}}, {})
    finding, = result["b"]
    assert finding[:2] == (expected, "bridge")


def test_two_boards_differ_but_neither_is_blamed(boards, tmp_path):
    out, _ = run(boards, "ab", tmp_path)
    for row in out["boards"]:
        assert row["score"] == 100 and row["differs"] >= 3 and not odd(row)
    report = json.loads(open(out["boards"][0]["report"], encoding="utf-8").read())
    assert "fewer than three" in report["note"]
    clean, _ = run(boards, "ad", tmp_path)
    assert all(r["differs"] == 0 for r in clean["boards"])


def test_a_photo_of_a_board_turned_round_is_laid_the_right_way(boards, tmp_path):
    turned = tmp_path / "turned"
    shutil.copytree(boards["b"], turned)
    for face in ("front", "back"):
        img = cv2.imread(str(turned / f"{face}.png"))
        cv2.imwrite(str(turned / f"{face}.png"), cv2.rotate(img, cv2.ROTATE_180))
    report = json.loads((turned / "board_photos.json").read_text(encoding="utf-8"))
    for face, info in report["faces"].items():     # the margin is the same all round, so only the image turns
        assert info["origin_px"][0] == info["origin_px"][1]
    out, _ = assembly_compare.compare([str(boards["a"]), str(turned), str(boards["d"])], ["a", "t", "d"],
                                      parts=av.parts(), output_dir=str(tmp_path / "out"))
    row = next(r for r in out["boards"] if r["board"] == "t")
    assert ("presence_differs", "R10") in odd(row)
    saved = json.loads(open(row["report"], encoding="utf-8").read())
    assert saved["faces"]["front"]["lies"] == "turned half round"
    # positions are on that board's own picture: R10 is at the other end of it
    r10 = next(f for f in saved["findings"] if f["kind"] == "presence_differs")
    size = report["faces"]["front"]["size_mm"]
    assert r10["at_mm"] == pytest.approx([size[0] - 19.55, size[1] - 17.83], abs=.6)


def test_one_board_alone_is_judged_only_against_its_own_symmetry(boards, tmp_path):
    out, _ = run(boards, "a", tmp_path)
    assert out["boards"][0]["score"] == 100
    assert not [f for f in out["boards"][0]["worst"] if f["kind"] != "asymmetric"]


def test_another_board_is_refused(boards, tmp_path):
    other = tmp_path / "other"
    shutil.copytree(boards["a"], other)
    img = cv2.imread(str(other / "front.png"))
    cv2.imwrite(str(other / "front.png"), cv2.flip(img, 1))      # a mirror board: not the same model
    with pytest.raises(ToolInputError, match="does not look like"):
        assembly_compare.compare([str(boards["a"]), str(other)], output_dir=str(tmp_path / "out"))


def test_wrong_arguments_are_refused(boards, tmp_path):
    with pytest.raises(ToolInputError, match="prepare_board_photos"):
        assembly_compare.compare([str(tmp_path)])
    with pytest.raises(ToolInputError, match="labels"):
        assembly_compare.compare([str(boards["a"])], ["x", "y"])
    with pytest.raises(ToolInputError, match="no board 'z'"):
        assembly_compare.compare([str(boards["a"])], ["a"], readings=[{"board": "z", "kind": "bridge"}])
    with pytest.raises(ToolInputError, match="between_mm"):
        assembly_compare.compare([str(boards["a"])], ["a"], readings=[{"board": "a", "kind": "bridge"}])


def test_the_tools_are_on_the_server(boards, tmp_path):
    out = server.compare_board_assemblies([str(boards["a"]), str(boards["b"]), str(boards["d"])], ["a", "b", "d"],
                                          parts=av.parts(), output_dir=str(tmp_path / "out"), supplier="S")
    assert out[0]["batch"]["S"]["boards"] == 3 and len(out) > 1
    files = [r["report"] for r in out[0]["boards"]]
    batch = server.score_assembly_batch(files)
    assert batch["suppliers"]["S"]["worst_board"] == "b"
    assert assembly_quality.batch(files, "T")["suppliers"]["T"]["boards"] == 3
