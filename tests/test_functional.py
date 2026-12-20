import pytest
from types import SimpleNamespace

from kicad_mcp.functional import functional_cells


def test_supply_rows():
    refs = "C2 C1 U1 L1 D1 J1 J2 R1".split()
    parts = [SimpleNamespace(reference=r, lib_id="", value="78M08" if r == "U1" else "")
             for r in refs]

    def net(name, refs, pin=""):
        return dict(name=name, nodes=[dict(reference=r, function=pin) for r in refs.split()])

    nets = [net("BAT", "J1 D1"), net("protected", "D1 L1"), net("input", "L1 U1 C1", "VIN"),
            net("output", "U1 C2", "VOUT"), net("GND", "J1 J2 C1 C2 U1 R1")]
    cells = {p.reference: (row, col) for row, col, p in functional_cells(parts, nets, 2)}
    assert cells == dict(J1=(0, 0), D1=(0, 1), L1=(0, 2), U1=(0, 3),
                         C1=(1, 2), C2=(1, 4), J2=(2, 0), R1=(3, 0))


@pytest.mark.requires_kicad
def test_functional_preview_and_apply(tmp_path):
    from kicad_mcp import server as s
    from pathlib import Path

    path = s.create_project(str(tmp_path), "supply")["schematic"]
    for ref, lib, x in [("L1", "Device:L", 80), ("C1", "Device:C", 120)]:
        result = s.add_symbol_to_schematic(path, lib_id=lib, reference=ref,
                                           assignments={"1": "VIN", "2": "GND"}, x=x, y=80)
        assert "error" not in result, result
    before = Path(path).read_bytes()
    preview = s.auto_layout_schematic(path, mode="functional")
    assert not preview["applied"] and Path(path).read_bytes() == before
    assert preview["verification"]["verification"].startswith("passed"), preview
    saved = s.auto_layout_schematic(path, mode="functional", apply=True)
    assert saved["applied"] and saved["moves"] == preview["moves"], saved
