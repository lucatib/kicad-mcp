"""The kicad-cli check every schematic edit goes through (wiring.verify_and_write)."""

from __future__ import annotations

import pytest

from kicad_mcp import project, sexpr, wiring
from kicad_mcp.editor import SchematicEditor

from tidy_fixtures import blank, index, install, place  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad


def _wire_at(editor, a, b):
    for w in sexpr.children(editor.tree, "wire"):
        pts = [tuple(float(v) for v in xy[1:3]) for xy in sexpr.children(sexpr.child(w, "pts"), "xy")]
        if set(pts) == {a, b}:
            return w
    raise AssertionError(f"no wire {a}-{b}")


@pytest.fixture
def hierarchy(install, index, tmp_path):
    """Top: R1 on label N, wired to sheet pin X. Sub: R2 on hierarchical label X."""
    top = blank(install, tmp_path / "top.kicad_sch")
    project.add_sheet(install, top, "Sub", file="sub.kicad_sch", x=50.8, y=50.8,
                      pins=[{"name": "X", "direction": "passive", "net": "N"}])
    pin_y = next(float(sexpr.values(p, "at")[1])
                 for p in sexpr.children(sexpr.child(SchematicEditor.load(top).tree, "sheet"), "pin"))
    place(index, top, "R1", (45.72, round(pin_y + 3.81, 2)))
    place(index, tmp_path / "sub.kicad_sch", "R2", (25.4, 29.21))
    return top, pin_y


def test_cut_to_a_sheet_pin_is_caught(install, hierarchy):
    top, pin_y = hierarchy
    original = top.read_text(encoding="utf-8")
    editor = SchematicEditor.load(top)
    wire = _wire_at(editor, (50.8, pin_y), (45.72, pin_y))
    editor.tree[:] = [n for n in editor.tree if n is not wire]

    res = wiring.verify_and_write(install, top, editor, original, {}, dry_run=True)

    assert res["verification"] == "failed: connectivity would change", res  # R2 sits on the sub-sheet
    assert top.read_text(encoding="utf-8") == original


def test_unchanged_hierarchy_passes(install, hierarchy):
    top, _ = hierarchy
    original = top.read_text(encoding="utf-8")

    res = wiring.verify_and_write(install, top, SchematicEditor.load(top), original, {}, dry_run=True)

    assert res["verification"].startswith("passed"), res


def test_a_repeated_check_reuses_its_results(install, hierarchy, monkeypatch):
    from kicad_mcp import cli as kcli, verify

    top, _ = hierarchy
    verify.clear()
    calls = []
    real = kcli.erc_violation_count
    monkeypatch.setattr(kcli, "erc_violation_count", lambda *a: calls.append(1) or real(*a))
    original = top.read_text(encoding="utf-8")

    for _ in range(2):  # a dry run, then the same edit again
        wiring.verify_and_write(install, top, SchematicEditor.load(top), original, {}, dry_run=True)

    assert len(calls) == 1  # before and after have the same content: one ERC in all


def test_the_four_checks_run_at_once(install, hierarchy, monkeypatch):
    import time

    from kicad_mcp import verify

    top, pin_y = hierarchy
    verify.clear()
    monkeypatch.setattr(verify, "_netlist_job", lambda *a: (time.sleep(0.5), {"nets": []})[1])
    monkeypatch.setattr(verify, "_erc_job", lambda *a: (time.sleep(0.5), 0)[1])
    editor = SchematicEditor.load(top)
    editor.tree[:] = [n for n in editor.tree if n is not _wire_at(editor, (50.8, pin_y), (45.72, pin_y))]

    t0 = time.perf_counter()
    wiring.verify_and_write(install, top, editor, top.read_text(encoding="utf-8"), {}, dry_run=True)

    assert time.perf_counter() - t0 < 1.2  # one after the other would take 2 s
