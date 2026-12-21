"""Photos of an assembled board against its design: missing, moved and turned parts are found."""
from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")
pytest.importorskip("pcbnew")

from assembly_fixture import H, PARTS, W, make  # noqa: E402
from kicad_mcp import assembly_check, board_photos, cli, server  # noqa: E402
from kicad_mcp.discovery import find_install  # noqa: E402
from kicad_mcp.errors import KicadMcpError, ToolInputError  # noqa: E402

pytestmark = pytest.mark.requires_kicad
FAULTS = {"bare": {"R2", "U1", "C9"}, "moved": {"C1": (.8, .6, 0), "D2": (0, .7, 0), "U2": (0, 0, 25)}}


@pytest.fixture(scope="module")
def boards(tmp_path_factory):
    """The design, and photos of a good and a faulty assembly of it: KiCad's 3D pictures in perspective."""
    try:
        install = find_install()
    except KicadMcpError:
        pytest.skip("no KiCad")
    if not (install.share_dir / "3dmodels").is_dir():
        pytest.skip("KiCad's 3D models are not installed")
    folder = tmp_path_factory.mktemp("assembly")
    design = make(folder / "design.kicad_pcb", install.share_dir)
    faulty = make(folder / "faulty.kicad_pcb", install.share_dir, bare=FAULTS["bare"], moved=FAULTS["moved"])

    def shoot(job):
        board, side = job
        out = folder / f"{board.stem}-{side}.png"
        cli.render_pcb(install, board, out, side=side, width=1600, height=1200, quality="basic", perspective=True)
        return out
    with ThreadPoolExecutor(2) as pool:
        pool_out = list(pool.map(shoot, [(b, s) for b in (design, faulty) for s in ("top", "bottom")]))
    assert all(p.is_file() for p in pool_out)
    return {"folder": folder, "design": design, "install": install}


def prepared(boards, name, tmp_path, sides=("top", "bottom"), turn=None):
    photos = []
    for side in sides:
        photo = boards["folder"] / f"{name}-{side}.png"
        if turn is not None:
            turned = tmp_path / f"{name}-{side}-turned.png"
            cv2.imwrite(str(turned), cv2.rotate(cv2.imread(str(photo)), turn))
            photo = turned
        photos.append(str(photo))
    size = [W, H] if turn in (None, cv2.ROTATE_180) else [H, W]
    out, _ = board_photos.prepare(photos, str(tmp_path / "p"), board_size_mm=size, force=True)
    assert out["saved"]
    return str(tmp_path / "p")


def verdicts(report):
    return {r["ref"]: r["verdict"] for r in report["parts"]}


def test_a_faulty_assembly_shows_its_missing_moved_and_turned_parts(boards, tmp_path):
    report, sheets = assembly_check.inspect(prepared(boards, "faulty", tmp_path), str(boards["design"]),
                                            install=boards["install"])
    seen = verdicts(report)
    rows = {r["ref"]: r for r in report["parts"]}
    assert {r for r, v in seen.items() if v == "missing"} == FAULTS["bare"], rows
    assert {r for r, v in seen.items() if v == "moved"} == {"C1", "D2"}
    assert {r for r, v in seen.items() if v == "turned"} == {"U2"}, str(rows["U2"])
    assert {r for r, v in seen.items() if v == "ok"} == set(PARTS) - FAULTS["bare"] - set(FAULTS["moved"])
    c1 = next(r for r in report["parts"] if r["ref"] == "C1")
    assert c1["shift_mm"] == pytest.approx([.8, .6], abs=.25)
    assert next(r for r in report["parts"] if r["ref"] == "U2")["turn_deg"] == pytest.approx(25, abs=4)
    assert report["faces"]["back"]["lies"] == "turned over left-right"
    assert sorted(report["to_check"]) == sorted(FAULTS["bare"] | set(FAULTS["moved"]))
    assert sheets and cv2.imdecode(np.frombuffer(sheets[0], np.uint8), 1) is not None


def test_a_good_assembly_raises_nothing(boards, tmp_path):
    report, _ = assembly_check.inspect(prepared(boards, "design", tmp_path), str(boards["design"]), compare=False)
    assert set(verdicts(report).values()) == {"ok"} and not report["to_check"] and not report["warnings"]


@pytest.mark.parametrize("turn, lies", [(cv2.ROTATE_180, "turned half round"),
                                        (cv2.ROTATE_90_CLOCKWISE, "turned a quarter clockwise")])
def test_a_photo_taken_the_other_way_round_is_read_the_right_way(boards, tmp_path, turn, lies):
    report, _ = assembly_check.inspect(prepared(boards, "faulty", tmp_path, ("top",), turn), str(boards["design"]),
                                       compare=False)
    assert report["faces"]["front"]["lies"] == lies
    assert {r for r, v in verdicts(report).items() if v == "missing"} == {"R2", "U1"}


def test_without_a_photo_of_the_back_its_parts_are_not_visible(boards, tmp_path):
    report, _ = assembly_check.inspect(prepared(boards, "design", tmp_path, ("top",)), str(boards["design"]),
                                       compare=False)
    assert {r["ref"] for r in report["parts"] if r["verdict"] == "not_visible"} == {"R9", "C9"}
    assert "no photo of the back" in report["warnings"][0]


def test_a_part_the_design_leaves_out_is_reported_when_fitted(boards, tmp_path):
    folder = prepared(boards, "faulty", tmp_path)
    design = tmp_path / "dnp.kicad_pcb"
    text = boards["design"].read_text(encoding="utf-8")
    # R1 and R2 marked not to be fitted: R2 is not there, R1 is
    for ref in ("R1", "R2"):
        at = text.index(f'"Reference" "{ref}"')
        start = text.rindex("(footprint ", 0, at)
        text = text[:start] + text[start:].replace("(attr smd", "(attr smd dnp", 1)
    design.write_text(text, encoding="utf-8")
    seen = verdicts(assembly_check.inspect(folder, str(design), compare=False)[0])
    assert seen["R1"] == "fitted_but_dnp" and seen["R2"] == "ok"


def test_selected_parts_get_their_sheets(boards, tmp_path):
    report, sheets = assembly_check.inspect(prepared(boards, "design", tmp_path), str(boards["design"]),
                                            refs=["R1", "C2"], compare=False)
    img = cv2.imdecode(np.frombuffer(sheets[0], np.uint8), 1)
    assert len(sheets) == 1 and img.shape[1] < 2 * (assembly_check.CELL_PX + 10)


def test_a_photo_of_another_board_is_refused(boards, tmp_path):
    out, _ = board_photos.prepare([str(boards["folder"] / "design-top.png")], str(tmp_path / "p"),
                                  board_size_mm=[60, 42], force=True)
    with pytest.raises(ToolInputError, match="60 x 42"):
        assembly_check.inspect(str(tmp_path / "p"), str(boards["design"]), compare=False)


def test_a_board_without_coloured_mask_is_refused(boards, tmp_path):
    folder = Path(prepared(boards, "design", tmp_path, ("top",)))
    img = cv2.imread(str(folder / "front.png"))
    cv2.imwrite(str(folder / "front.png"), cv2.cvtColor(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR))
    with pytest.raises(ToolInputError, match="solder mask"):
        assembly_check.inspect(str(folder), str(boards["design"]), compare=False)


def test_a_folder_that_was_not_prepared_is_refused(boards, tmp_path):
    with pytest.raises(ToolInputError, match="prepare_board_photos"):
        assembly_check.inspect(str(tmp_path), str(boards["design"]))


def test_the_tool_is_on_the_server(boards, tmp_path):
    out = server.check_board_assembly(prepared(boards, "faulty", tmp_path, ("top",)), str(boards["design"]),
                                      compare=False)
    assert out[0]["counts"]["missing"] == 2 and len(out) >= 2
