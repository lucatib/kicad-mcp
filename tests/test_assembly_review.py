"""Judging an assembled board against its design: what the program finds, and what it checks of a reading."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")
pytest.importorskip("pcbnew")

from assembly_fixture import make  # noqa: E402
from kicad_mcp import assembly_check, assembly_quality, assembly_review, board_photos, cli, server  # noqa: E402
from kicad_mcp.discovery import find_install  # noqa: E402
from kicad_mcp.errors import KicadMcpError, ToolInputError  # noqa: E402

pytestmark = pytest.mark.requires_kicad
FAULTS = {"bare": {"R2", "U1", "C9"}, "moved": {"C1": (.8, .6, 0), "D2": (0, .7, 0), "U2": (0, 0, 25)}}
W, H = 40, 28


@pytest.fixture(scope="module")
def boards(tmp_path_factory):
    """The design, and KiCad's 3D pictures of a good board, a faulty one and one with its diodes turned round."""
    try:
        install = find_install()
    except KicadMcpError:
        pytest.skip("no KiCad")
    if not (install.share_dir / "3dmodels").is_dir():
        pytest.skip("KiCad's 3D models are not installed")
    folder = tmp_path_factory.mktemp("review")
    design = make(folder / "design.kicad_pcb", install.share_dir)
    faulty = make(folder / "faulty.kicad_pcb", install.share_dir, bare=FAULTS["bare"], moved=FAULTS["moved"])
    turned = make(folder / "turned.kicad_pcb", install.share_dir, moved={"D1": (0, 0, 180), "D2": (0, 0, 180)})

    def shoot(job):
        board, side = job
        out = folder / f"{board.stem}-{side}.png"
        cli.render_pcb(install, board, out, side=side, width=1600, height=1200, quality="basic", perspective=True)
        return out
    jobs = [(b, s) for b in (design, faulty) for s in ("top", "bottom")] + [(turned, "top")]
    with ThreadPoolExecutor(2) as pool:
        assert all(p.is_file() for p in pool.map(shoot, jobs))
    return {"folder": folder, "design": design}


def prepared(boards, name, tmp_path, sides=("top", "bottom")):
    photos = [str(boards["folder"] / f"{name}-{side}.png") for side in sides]
    out, _ = board_photos.prepare(photos, str(tmp_path / name), board_size_mm=[W, H], force=True)
    assert out["saved"]
    return tmp_path / name


def by(report, kind=None, status=None, ref=None):
    return [f for f in report["findings"] if (kind is None or f["kind"] == kind)
            and (status is None or f["status"] == status) and (ref is None or f.get("ref") == ref)]


def picture_mm(boards, folder, ref, number=None, face="front"):
    """Where a part, or one of its pads, lies on the prepared picture of its face."""
    plan = assembly_check.design(str(boards["design"]))
    part = next(p for p in plan["parts"] if p["ref"] == ref)
    pic = assembly_check._load(*assembly_check.prepared(str(folder)), face)
    mine = [p for p in plan["parts"] if p["side"] == face]
    _, matrix, _, _ = assembly_check._orient(pic, mine, plan["size"], face == "back")
    pts = part["pads"][[p["number"] for p in part["pads"]].index(number)]["poly"] if number else [part["at"]]
    return assembly_check._apply(matrix, pts).mean(0), part


def test_a_faulty_board_gets_its_defects_located_and_a_lower_score(boards, tmp_path):
    good, _ = assembly_review.review(str(prepared(boards, "design", tmp_path)), str(boards["design"]),
                                     board="good", supplier="A")
    bad, pictures = assembly_review.review(str(prepared(boards, "faulty", tmp_path)), str(boards["design"]),
                                           board="bad", supplier="A")
    assert {f["ref"] for f in by(bad, "missing", "defect")} == FAULTS["bare"]
    assert {f["ref"] for f in by(bad, "moved", "defect")} == {"C1", "D2"}
    assert {f["ref"] for f in by(bad, "turned", "defect")} == {"U2"}
    assert not by(good, status="defect")
    assert bad["summary"]["score"] < good["summary"]["score"] == 100
    # polarity cannot be told without a reading: unknown, never pass
    assert {f["ref"] for f in by(good, "polarity")} >= {"D1", "D2", "U1", "U2"}
    assert {f["status"] for f in by(good, "polarity")} == {"unknown"}
    assert "polarity" in good["next"]
    # each finding says where it is, and how sure
    for f in bad["findings"]:
        assert f["status"] in assembly_quality.STATUSES and 0 <= f["confidence"] <= 1
        assert len(f["at_mm"]) == 2 and f["face"] in ("front", "back")
    saved = json.loads((tmp_path / "faulty" / "assembly" / "bad.json").read_text(encoding="utf-8"))
    assert saved["summary"] == bad["summary"] and set(saved["pictures"]) == {"front", "back"}
    assert len(pictures) == 2 and cv2.imdecode(np.frombuffer(pictures[0], np.uint8), 1) is not None


def test_a_polarity_mark_is_checked_against_the_pad_the_design_names(boards, tmp_path):
    good = prepared(boards, "design", tmp_path, ("top",))
    turned = prepared(boards, "turned", tmp_path, ("top",))
    # the cathode band of D2 (SOD-123) is printed over its pad 1, the cathode
    cathode, _ = picture_mm(boards, good, "D2", "1")
    anode, _ = picture_mm(boards, good, "D2", "2")
    band_good = cathode + (anode - cathode) * .15
    band_turned = anode + (cathode - anode) * .25      # KiCad draws the turned band a little further in
    report, _ = assembly_review.review(str(good), str(boards["design"]), readings=[
        {"kind": "polarity", "ref": "D2", "mark_mm": band_good.tolist()}])
    assert by(report, "polarity", ref="D2")[0]["status"] == "pass"
    report, _ = assembly_review.review(str(turned), str(boards["design"]), readings=[
        {"kind": "polarity", "ref": "D2", "mark_mm": band_turned.tolist()}])
    found = by(report, "polarity", ref="D2")[0]
    assert found["status"] == "defect" and "wrong way round" in found["why"]
    # a mark where nothing stands out is not taken on trust
    report, _ = assembly_review.review(str(good), str(boards["design"]), readings=[
        {"kind": "polarity", "ref": "D2", "mark_mm": (anode + (cathode - anode) * .25).tolist()}])
    assert by(report, "polarity", ref="D2")[0]["status"] in ("unknown", "defect")
    report, _ = assembly_review.review(str(good), str(boards["design"]), readings=[
        {"kind": "polarity", "ref": "D2", "mark_mm": None}])
    assert by(report, "polarity", ref="D2")[0]["status"] == "unknown"


def test_a_bridge_between_two_pins_is_found_and_a_reading_of_one_where_mask_shows_is_refuted(boards, tmp_path):
    folder = prepared(boards, "design", tmp_path, ("top",))
    report_info = json.loads((folder / "board_photos.json").read_text(encoding="utf-8"))["faces"]["front"]
    a, _ = picture_mm(boards, folder, "U1", "2")
    b, _ = picture_mm(boards, folder, "U1", "3")
    img = cv2.imread(str(folder / "front.png"))
    k = 1 / report_info["mm_per_px"]
    to_px = (lambda mm: (np.asarray(mm) * k + report_info["origin_px"]).astype(int))
    cv2.line(img, tuple(to_px(a)), tuple(to_px(b)), (205, 205, 210), max(2, int(.45 * k)), cv2.LINE_AA)
    cv2.imwrite(str(folder / "front.png"), img)
    report, _ = assembly_review.review(str(folder), str(boards["design"]), readings=[
        {"kind": "bridge", "pads": ["U1.5", "U1.6"]}])
    bridges = by(report, "bridge", "defect", "U1")
    assert any(sorted(f["pads"]) == ["U1.2", "U1.3"] for f in bridges)
    assert by(report, "bridge", "refuted", "U1") and not any(f.get("pads") == ["U1.5", "U1.6"] for f in bridges)
    # an SOIC with no other fault: the mask parts its other pins
    assert not any(sorted(f["pads"]) != ["U1.2", "U1.3"] for f in bridges)
    # 0.5 mm pins: the mask between them is too thin to see, so it is unknown, never a pass or a defect
    assert {f["status"] for f in by(report, "bridge", ref="U2")} == {"unknown"}


def test_a_pad_without_solder_is_told_from_one_like_its_neighbours(boards, tmp_path):
    folder = prepared(boards, "design", tmp_path, ("top",))
    info = json.loads((folder / "board_photos.json").read_text(encoding="utf-8"))["faces"]["front"]
    pad, part = picture_mm(boards, folder, "U1", "7")
    poly = part["pads"][[p["number"] for p in part["pads"]].index("7")]["poly"]
    k = 1 / info["mm_per_px"]
    _, matrix, _, _ = assembly_check._orient(assembly_check._load(*assembly_check.prepared(str(folder)), "front"),
                                             [part], [W, H], False)
    pts = (assembly_check._apply(matrix, poly) * k + info["origin_px"]).astype(np.int32)
    img = cv2.imread(str(folder / "front.png"))
    cv2.fillPoly(img, [pts], (40, 110, 200))          # bare copper
    cv2.imwrite(str(folder / "front.png"), img)
    report, _ = assembly_review.review(str(folder), str(boards["design"]), readings=[
        {"kind": "solder", "pads": ["U1.7"], "seen": "none"},
        {"kind": "solder", "pads": ["U1.2"], "seen": "none"}])
    seen = {f["pads"][0]: f["status"] for f in by(report, "solder") if f.get("source") == "reading"}
    assert seen["U1.7"] == "defect" and seen["U1.2"] in ("refuted", "unknown")


def test_a_tombstone_reading_needs_the_mask_to_show_under_the_part(boards, tmp_path):
    report, _ = assembly_review.review(str(prepared(boards, "design", tmp_path, ("top",))), str(boards["design"]),
                                       readings=[{"kind": "tombstone", "ref": "R1"}])
    assert by(report, "tombstone", ref="R1")[0]["status"] in ("refuted", "unknown")


def test_readings_that_name_what_the_design_lacks_are_refused(boards, tmp_path):
    folder = str(prepared(boards, "design", tmp_path, ("top",)))
    for reading, match in (({"kind": "polarity", "ref": "D7", "mark_mm": [1, 1]}, "no part 'D7'"),
                           ({"kind": "bridge", "pads": ["U1.2", "U1.99"]}, "no pad U1.99"),
                           ({"kind": "solder", "pads": ["U1.2"], "seen": "maybe"}, "'seen'"),
                           ({"kind": "glue"}, "'kind'")):
        with pytest.raises(ToolInputError, match=match):
            assembly_review.review(folder, str(boards["design"]), readings=[reading])


def test_suppliers_are_scored_from_the_reports_of_their_boards(boards, tmp_path):
    files = []
    for name, supplier in (("design", "A"), ("faulty", "B")):
        out, _ = assembly_review.review(str(prepared(boards, name, tmp_path)), str(boards["design"]), board=name,
                                        supplier=supplier, output_dir=str(tmp_path / "reports"))
        files.append(out["report"])
    batch = server.score_assembly_batch(files)
    assert batch["ranking"] == ["A", "B"]
    assert batch["suppliers"]["A"]["boards_without_defects"] == 1.0
    assert batch["suppliers"]["B"]["faults_by_kind"]["missing"] == 3
    with pytest.raises(ToolInputError, match="not an assembly report"):
        assembly_quality.batch([str(boards["design"])])


def test_the_tool_is_on_the_server(boards, tmp_path):
    out = server.review_board_assembly(str(prepared(boards, "faulty", tmp_path, ("top",))), str(boards["design"]))
    assert out[0]["summary"]["defects"] >= 5 and len(out) == 2
