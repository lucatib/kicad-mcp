"""Sheets for the tidy tools: hand-drawn wiring at known coordinates.

Everything sits on multiples of 2.54 mm so every pin and wire end is on the
1.27 mm connection grid. Device:R is vertical: pin 1 at y - 3.81, pin 2 at
y + 3.81.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kicad_mcp import cli as kcli
from kicad_mcp.discovery import find_install
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.generator import SchematicBuilder
from kicad_mcp.symbols import SymbolIndex

FIXTURES = Path(__file__).parent / "fixtures"
R = "Device:R"


@pytest.fixture(scope="module")
def install():
    try:
        return find_install()
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"KiCad not available: {exc}")


@pytest.fixture(scope="module")
def index(install):
    return SymbolIndex(install)


@pytest.fixture
def amplikt88(tmp_path) -> Path:
    """A copy of the amplikt88 project, before D7 was wired to the cathode bus."""
    dest = tmp_path / "amplikt88"
    shutil.copytree(FIXTURES / "amplikt88", dest)
    return dest


def blank(install, path: Path) -> Path:
    builder = SchematicBuilder("t", paper="A4", title="Tidy")
    builder.version = kcli.schematic_format_version(install)
    builder.write(path)
    return path


def place(index, path: Path, ref: str, at, lib_id: str = R, assignments=None) -> None:
    editor = SchematicEditor.load(path)
    editor.place_symbol(index, lib_id, assignments or {}, reference=ref, value="1k", at=at)
    editor.save()


def draw(path: Path, *points, label: str | None = None, label_at=None, junctions=()) -> None:
    """A polyline through `points`, optionally named by a local label."""
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    for a, b in zip(points, points[1:]):
        builder.add_wire(a, b)
    if label:
        builder.add_label(label, label_at or points[0])
    for j in junctions:
        builder.add_junction(j)
    editor._merge(builder)
    editor.save()


def netlist(install, path: Path) -> dict:
    return kcli.parse_kicadxml_netlist(kcli.export_netlist(install, path)["output_file"])


def pin1(at):
    return (at[0], round(at[1] - 3.81, 2))


def pin2(at):
    return (at[0], round(at[1] + 3.81, 2))


# Part positions of the audit sheet.
R1, R2, R3, R4 = (50.8, 50.8), (76.2, 50.8), (63.5, 76.2), (88.9, 50.8)
R5, R6 = (50.8, 101.6), (63.5, 101.6)
R7, R8 = (127.0, 50.8), (147.32, 50.8)
R9 = (254.0, 160.02)


def audit_sheet(install, index, path: Path) -> Path:
    """Net A and net B cross at (63.5, 63.5); net D detours; L and R9 join by labels."""
    blank(install, path)
    for ref, at in (("R1", R1), ("R2", R2), ("R3", R3), ("R4", R4), ("R5", R5), ("R6", R6)):
        place(index, path, ref, at)
    place(index, path, "R7", R7, assignments={"1": "L"})
    place(index, path, "R8", R8, assignments={"1": "L"})
    place(index, path, "R9", R9, assignments={"1": "D"})
    # A: R1.2 down, across, up to R2.2.
    draw(path, pin2(R1), (50.8, 63.5), (76.2, 63.5), pin2(R2), label="A", label_at=(55.88, 63.5))
    # B: R3.1 straight up through A's horizontal run, across, down to R4.1.
    draw(path, pin1(R3), (63.5, 38.1), (88.9, 38.1), pin1(R4), label="B", label_at=(76.2, 38.1))
    # D: R5.1 and R6.1 joined by a U far above them.
    draw(path, pin1(R5), (50.8, 88.9), (63.5, 88.9), pin1(R6), label="D", label_at=(55.88, 88.9))
    # The other ends of R1..R6 stay unconnected: no net, no wire.
    return path
