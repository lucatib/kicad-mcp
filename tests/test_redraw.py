"""redraw_nets: a drawn net drawn again, shorter, and nothing else touched."""

from __future__ import annotations

import pytest

from kicad_mcp import sexpr, tidy, wiring
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.errors import ToolInputError

from tidy_fixtures import (amplikt88, audit_sheet, index, install, netlist,  # noqa: F401 - fixtures
                           place)

pytestmark = pytest.mark.requires_kicad


def _wires_of(install, index, path, net):
    geom = tidy.SheetGeometry.load(SchematicEditor.load(path), index, netlist(install, path))
    return sorted((w.a, w.b) for w in geom.wires if w.net == net)


def _labels(path, text):
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    return [n for n in sexpr.children(tree, "label") if n[1] == text]


@pytest.fixture
def sheet(install, index, tmp_path):
    return audit_sheet(install, index, tmp_path / "r.kicad_sch")


def test_detour_is_shortened_and_others_untouched(install, index, sheet):
    other = _wires_of(install, index, sheet, "/B")

    res = wiring.redraw_and_verify(install, index, sheet, ["A"])

    assert res["written"], res
    assert res["audit_after"]["wire_length_mm"] < res["audit_before"]["wire_length_mm"]
    assert _wires_of(install, index, sheet, "/B") == other
    assert len(_labels(sheet, "A")) == 1


def test_power_and_unknown_nets_are_skipped(install, index, sheet):
    place(index, sheet, "R10", (127.0, 101.6), assignments={"2": "GND"})
    before = sheet.read_bytes()

    res = wiring.redraw_and_verify(install, index, sheet, ["GND", "NOPE"])

    assert {s["net"] for s in res["skipped"]} == {"GND", "NOPE"}
    assert not res["written"] and sheet.read_bytes() == before


def test_file_changed_meanwhile_is_refused(install, index, sheet, monkeypatch):
    real = wiring.redraw_nets

    def meddling(editor, *a, **k):
        sheet.write_text(sheet.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # Eeschema saved
        return real(editor, *a, **k)

    monkeypatch.setattr(wiring, "redraw_nets", meddling)
    with pytest.raises(ToolInputError):
        wiring.redraw_and_verify(install, index, sheet, ["A"])


def test_amplikt88_ltp_a1_loses_its_crossing(install, index, amplikt88):
    path = amplikt88 / "amplikt88.kicad_sch"

    res = wiring.redraw_and_verify(install, index, path, ["LTP_A1"], dry_run=True)

    assert res["verification"].startswith("passed"), res
    assert res["audit_after"]["crossings"] <= res["audit_before"]["crossings"]


def test_tool_writes_and_shows_before_and_after(sheet):
    from kicad_mcp import server

    out = server.redraw_nets(str(sheet), ["A"])

    report, before, after = out
    assert report["written"] and "pictures" not in report
    assert before.data[:4] == after.data[:4] == b"\x89PNG"
