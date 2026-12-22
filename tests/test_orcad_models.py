"""3D models borrowed from KiCad's library for footprints read from OrCAD Layout."""

import math
from pathlib import Path

import pytest

from kicad_mcp.orcad import layout, models

TO220 = [("1", True, 0.0, 0.0), ("2", True, 2.54, 0.0), ("3", True, 5.08, 0.0)]


def turned(pads, deg, shift):
    th = math.radians(deg)
    co, si = math.cos(th), math.sin(th)
    return [(n, t, co * x - si * y + shift[0], si * x + co * y + shift[1]) for n, t, x, y in pads]


def test_fit_by_number_recovers_turn_and_shift():
    th, (tx, ty), worst = models._fit_numbered(turned(TO220, -90, (3, -2)), TO220)
    assert math.degrees(th) == pytest.approx(-90) and (tx, ty) == pytest.approx((3, -2)) and worst < 1e-6


def test_mounting_holes_are_not_pins():
    ours = TO220 + [("Hole9", True, 9.0, 9.0)]
    theirs = TO220 + [("", True, 9.0, 9.0)]
    assert models._fit_numbered(ours, theirs)[2] < 1e-6


def test_other_numbering_fits_by_position():
    ours = [("3", False, 0, 0), ("2", False, 1.88, 0), ("1", False, 0.94, -2.01)]      # SOT-23 numbered 3-2-1
    theirs = [("1", False, -0.94, 1.0), ("2", False, 0.94, 1.0), ("3", False, 0, -1.0)]
    assert models._fit_numbered(ours, theirs)[2] > 1
    assert models._fit_unnumbered(ours, theirs)[2] < 0.05


def test_model_turns_and_shifts_with_the_pads():
    # Checked against KiCad's renderer: a footprint turned by its "at" angle and one whose
    # pads were turned here, model placed by place(), render the same.
    m = {"path": "x.wrl", "offset": (1.0, 2.0, 0.0), "scale": (1, 1, 1), "rotate": (0.0, 0.0, 0.0)}
    th = -math.pi / 2       # a quarter turn counter-clockwise on screen (y down)
    (placed,) = models.place([m], (th, (3.0, -2.0), 0))
    assert placed["rotate"][2] == pytest.approx(270)
    # offset (1, 2) up is (1, -2) in footprint axes; turned: (-2, -1); shifted: (1, -3); model axes: (1, 3)
    assert placed["offset"][:2] == pytest.approx((1.0, 3.0))


def test_two_pads_need_a_name():
    assert models.find("WHATEVER", [("1", True, 0, 0), ("2", True, 5.08, 0)], "/nonexistent") is None


def test_layout_resolution_is_read():
    rec = bytearray(1054)
    rec[72:76] = (60).to_bytes(4, "little")
    assert layout._units_per_mil([(2, [], bytes(rec))]) == 60
    assert layout._units_per_mil([(2, [], bytes(1054))]) == 30


ROOT = None
for base in (Path(r"C:\Users\user\AppData\Local\Programs\KiCad\10.0\share\kicad\footprints"),
             Path("/usr/share/kicad/footprints")):
    if base.is_dir():
        ROOT = str(base)


@pytest.mark.skipif(ROOT is None, reason="KiCad footprint libraries not installed")
def test_finds_models_in_the_kicad_library():
    key, placed, worst = models.find("TO220AB", TO220, ROOT)
    assert key == "Package_TO_SOT_THT:TO-220-3_Vertical" and placed and worst < 0.01
    soic = [(str(i + 1), False, 1.27 * i, 0.0) for i in range(4)] + \
           [(str(8 - i), False, 1.27 * i, -4.98) for i in range(4)]
    key, placed, _ = models.find("SOG.050/8/WG.244/L.200", soic, ROOT)
    assert key.startswith("Package_SO:SOIC-8") and placed[0]["rotate"][2] == pytest.approx(270)


def test_elstmux_u4_mirrored_instance_keeps_library_model():
    pads = [(str(i+1), True, 2.54*i, 0) for i in range(14)] + [
        (str(28-i), True, 2.54*i, -15.24) for i in range(14)]
    original = [{"rotate": (0, 0, 270), "offset": (0, 0, 0)}]
    mirrored = [(n, t, -x, y) for n, t, x, y in pads]
    model, = models.for_instance(original, pads, mirrored)
    assert model["rotate"] == (0, 180, 90)
    assert model["offset"] == (0, 0, -1.6)
    assert original[0]["rotate"] == (0, 0, 270)
    back = [(n, t, x, -y) for n, t, x, y in pads]
    assert models.for_instance(original, pads, back, bottom=True) == original
    assert not models.for_instance(original, pads, mirrored[:-1])
    rotated, = models.for_instance(original, pads, turned(pads, 90, (3, 4)))
    assert rotated["rotate"] == (0, 0, 0)
    assert rotated["offset"] == (3, -4, 0)


def row(n, pitch=2.54):
    return [(str(i + 1), True, pitch * i, 0.0) for i in range(n)]


@pytest.mark.skipif(ROOT is None, reason="KiCad footprint libraries not installed")
@pytest.mark.parametrize("name, pads, library, word", [
    ("SIP/TM/L.800/8", row(8), "Resistor_THT", "R_Array_SIP8"),          # was an OLED display
    ("TO92/100", row(3), "Package_TO_SOT_THT", "TO-92"),                 # was a three-lead LED
    ("TO226AB/R050", [("1", True, 0, 0), ("2", True, 1.27, -1.27), ("3", True, 2.54, 0)],
     "Package_TO_SOT_THT", "TO-92"),                                     # was an optocoupler
    ("VRES27", row(3), "Potentiometer_THT", "Potentiometer"),
])
def test_a_known_package_takes_its_own_kind_of_model(name, pads, library, word):
    key, placed, _ = models.find(name, pads, ROOT)
    assert key.split(":")[0] == library and word in key and placed


@pytest.mark.skipif(ROOT is None, reason="KiCad footprint libraries not installed")
def test_a_name_no_rule_knows_takes_no_model():
    # An EMI filter: three pads in a row also fit LEDs, transistors and terminal blocks.
    assert models.find("ZJSR-EMIF", row(3), ROOT) is None


@pytest.mark.skipif(ROOT is None, reason="KiCad footprint libraries not installed")
def test_a_connector_on_a_sip_footprint_is_a_pin_header():
    # TO220_BP_IRDRV_A's JP1 and JP2: only the reference tells them from a resistor network.
    assert models.find("SIP/TM/L.600/6", row(6), ROOT, reference="JP2")[0] == \
        "Connector_PinHeader_2.54mm:PinHeader_1x06_P2.54mm_Vertical"
    assert models.find("SIP/TM/L.600/6", row(6), ROOT, reference="R43")[0].startswith("Resistor_THT:R_Array_SIP6")


@pytest.mark.parametrize("name, library", [
    ("SM/SOT223/1234", "Package_TO_SOT_SMD"), ("SM/LED/PLCC/W126/H/110", "LED_SMD"),
    ("LED_RGB_SAM/1", "LED_SMD"), ("1220/8P", "Resistor_SMD"),
])
def test_layouts_separators_do_not_hide_a_known_package(name, library):
    assert library in models._hint(name)[0]


def _kicad(tmp_path, installed, folder=True):
    """A KiCad share folder with two TO-220 footprints, and only the `installed` model files."""
    lib = tmp_path / "footprints" / "Package_TO_SOT_THT.pretty"
    lib.mkdir(parents=True)
    rows = "\n".join(f'\t(pad "{n}" thru_hole oval\n\t\t(at {x} {y})\n\t)' for n, _, x, y in TO220)
    for name in ("TO-220-3_Vertical", "TO-220-3_Vertical_Long"):
        (lib / f"{name}.kicad_mod").write_text(
            f'(footprint "{name}"\n{rows}\n\t(model "${{KICAD10_3DMODEL_DIR}}/Package_TO_SOT_THT.3dshapes/{name}.step"\n'
            "\t\t(offset\n\t\t\t(xyz 0 0 0)\n\t\t)\n\t)\n)\n", encoding="utf-8")
    if folder:
        shapes = tmp_path / "3dmodels" / "Package_TO_SOT_THT.3dshapes"
        shapes.mkdir(parents=True)
        for name in installed:
            (shapes / f"{name}.step").write_text("")
    return str(tmp_path / "footprints")


def test_a_model_kicad_names_but_does_not_install_is_passed_over(tmp_path):
    root = _kicad(tmp_path, ["TO-220-3_Vertical_Long"])
    assert models.find("TO220/X", TO220, root)[0] == "Package_TO_SOT_THT:TO-220-3_Vertical_Long"


def test_no_installed_model_means_none(tmp_path):
    assert models.find("TO220/X", TO220, _kicad(tmp_path, [])) is None


def test_without_kicads_model_folder_the_names_are_kept(tmp_path):
    # The models are a separate package on Linux: they may be installed after the import.
    assert models.find("TO220/X", TO220, _kicad(tmp_path, [], folder=False)) is not None


@pytest.mark.skipif(ROOT is None, reason="KiCad footprint libraries not installed")
def test_a_toroid_is_never_drawn_as_an_axial_inductor():
    hit = models.find("IT/1000X.400/LS.400/.042", row(2, 10.16), ROOT)
    assert hit is None or "Toroid" in hit[0]
