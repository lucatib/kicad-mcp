"""A small but complete KiCad project, built once per test session and copied per test.

demo.kicad_sch: J1 (3-pin header) feeds VIN through R1 (10k, 0603) to OUT,
C1 (100n, 0603) from OUT to GND, R2 (1k, 0402) from OUT to GND marked DNP.
R1 and C1 carry an LCSC field. demo.kicad_pcb: 30 x 20 mm, two layers, the
parts placed and every net routed by the grid router.

Real files, written by the same code the tools use, so every export and check
runs against what KiCad itself would read.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

#: (reference, lib_id, value, footprint, pins -> nets, extra fields)
PARTS = [
    ("J1", "Connector_Generic:Conn_01x03", "IN",
     "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical",
     {"1": "VIN", "2": "OUT", "3": "GND"}, {}),
    ("R1", "Device:R", "10k", "Resistor_SMD:R_0603_1608Metric",
     {"1": "VIN", "2": "OUT"}, {"LCSC": "C25804"}),
    ("C1", "Device:C", "100n", "Capacitor_SMD:C_0603_1608Metric",
     {"1": "OUT", "2": "GND"}, {"LCSC": "C14663"}),
    ("R2", "Device:R", "1k", "Resistor_SMD:R_0402_1005Metric",
     {"1": "OUT", "2": "GND"}, {}),
]

PLACEMENT = [
    {"reference": "J1", "x": 5, "y": 10, "angle": 0},
    {"reference": "R1", "x": 14, "y": 6, "angle": 0},
    {"reference": "C1", "x": 22, "y": 10, "angle": 90},
    {"reference": "R2", "x": 14, "y": 15, "angle": 0},
]


def _build(folder: Path) -> Path:
    from kicad_mcp import board_edit
    from kicad_mcp.discovery import find_install
    from kicad_mcp.editor import SchematicEditor
    from kicad_mcp.generator import SchematicBuilder
    from kicad_mcp.symbols import SymbolIndex
    from kicad_mcp import cli as kcli

    install = find_install()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "demo.kicad_pro").write_text("{}", encoding="utf-8")
    sch = folder / "demo.kicad_sch"
    builder = SchematicBuilder("demo", paper="A4", title="Demo")
    builder.version = kcli.schematic_format_version(install)
    builder.write(sch)
    index = SymbolIndex(install, folder)
    for ref, lib_id, value, footprint, pins, fields in PARTS:
        editor = SchematicEditor.load(sch)
        editor.place_symbol(index, lib_id, pins, reference=ref, value=value, footprint=footprint)
        if fields:
            editor.set_fields(ref, fields)
        editor.save()
    # R2 is not fitted.
    text = sch.read_text(encoding="utf-8")
    start = text.index('"R2"')
    head = text.rfind("(symbol", 0, start)
    dnp = text.index("(dnp no)", head)
    sch.write_text(text[:dnp] + "(dnp yes)" + text[dnp + len("(dnp no)"):], encoding="utf-8")

    out = board_edit.update_from_schematic(install, sch)
    board = Path(out["board"])
    board_edit.set_outline(board, 0, 0, 30, 20)
    board_edit.place_footprints(board, PLACEMENT)
    board_edit.route(board, grid=0.25)
    return folder


@pytest.fixture(scope="session")
def _demo_template(tmp_path_factory):
    pytest.importorskip("pcbnew")
    try:
        return _build(tmp_path_factory.mktemp("demo-template") / "demo")
    except Exception as exc:  # pragma: no cover - no KiCad
        pytest.skip(f"KiCad project could not be built: {exc}")


@pytest.fixture
def demo(_demo_template, tmp_path) -> Path:
    """A fresh copy of the demo project folder; returns the folder."""
    dest = tmp_path / "demo"
    shutil.copytree(_demo_template, dest)
    return dest
