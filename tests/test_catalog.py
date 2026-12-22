import pytest

from kicad_mcp import catalog, circuit
from kicad_mcp.errors import ToolInputError


def example():
    values = {"U1": "LM1117", "C1": "100n", "R2": "1k", "U2": "STM32"}
    parts = {r: circuit.Part(r, v, "", "", "", "", "/", {}) for r, v in values.items()}
    pin_nets = {"U1": {"1": "GND", "2": "+5V", "3": "VIN"}, "C1": {"1": "+5V", "2": "GND"},
                "R2": {"1": "PWM", "2": "GND"}, "U2": {"1": "PWM", "2": "GND"}}
    nets = {}
    for ref, pins in pin_nets.items():
        for pin, net in pins.items():
            nets.setdefault(net, circuit.Net(net, "", [])).nodes.append(circuit.Node(ref, pin, "", ""))
    return circuit.Circuit("x", parts, nets, pin_nets)


def test_build_and_search(tmp_path, monkeypatch):
    (tmp_path / "x.kicad_pro").write_text("{}")
    monkeypatch.setattr(circuit, "load", lambda *_: example())
    monkeypatch.setattr(catalog.explain, "explain", lambda _: {"blocks": [
        {"parts": ["U1"], "kind": "regulator", "text": "source", "values": {"output": "+5V"}},
        {"parts": ["U2"], "kind": "microcontroller", "text": "CPU"}]})
    assert catalog.build(None, tmp_path)["candidates"] == 1
    md = (tmp_path / "CATALOG.md").read_text("utf8")
    assert "[LDO regulators](#cat-ldo)" in md and "[x](x.kicad_pro)" in md
    assert "C1 100n" in md and "5 V" in md
    assert not (tmp_path / "REPORT.md").exists()
    # A catalog written before the titles were in English is still ours to update.
    (tmp_path / "CATALOG.md").write_text("# Catalogo dei circuiti\n", encoding="utf8")
    catalog.build(None, tmp_path)
    assert (tmp_path / "CATALOG.md").read_text("utf8").startswith("# Circuit catalog\n")
    assert catalog.find(tmp_path, "ldo", 3.3)["matches"] == 0
    hit, = catalog.find(tmp_path, "alimentatore", 5)["results"]
    entry = catalog.find(tmp_path, block_id=hit["id"])
    assert [p["ref"] for p in entry["parts"]] == ["U1", "C1"]
    assert entry["firmware"] == []
    with pytest.raises(ToolInputError):
        catalog.reuse(None, tmp_path, hit["id"], tmp_path/"draft", {"GND": "A", "+5V": "A"})
    with pytest.raises(ToolInputError):
        catalog.find(tmp_path, block_id="missing")


def test_firmware_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog.explain, "explain", lambda _: {"blocks": [
        {"parts": ["R2"], "kind": "series resistor", "text": "drive"},
        {"parts": ["U2"], "kind": "microcontroller", "text": "CPU"}]})
    entry, = catalog.extract(example(), "x.kicad_sch")
    assert entry["tags"] == ["pwm"]
    assert entry["firmware"] == [{"net": "PWM", "mcu": "U2", "pin": "1", "function": "", "type": ""}]


def test_lp2951_output_name_and_tlp291(monkeypatch):
    c = example()
    c.parts["U1"].value = "LP2951ACM"
    c.parts["U1"].pins = {"2": ("OUT", "output")}
    c.parts["U2"].value = "TLP291-4"
    monkeypatch.setattr(catalog.explain, "explain", lambda _: {"blocks": [
        {"parts": [r], "kind": "integrated circuit", "text": r} for r in ("U1", "U2")]})
    regulator, opto = catalog.extract(c, "x.kicad_sch")
    assert regulator["output_v"] == 5 and "ldo" in regulator["tags"]
    assert "optocoupler" in opto["tags"] and "ldo" not in opto["tags"]



def test_incremental_directory_catalog(tmp_path, monkeypatch):
    folder = tmp_path / "boards"
    folder.mkdir()
    for name in ("alpha", "beta"):
        (folder/f"{name}.kicad_pro").write_text("{}")
        (folder/f"{name}.kicad_sch").write_text("schematic")
    monkeypatch.setattr(circuit, "load", lambda *_: example())
    monkeypatch.setattr(catalog.explain, "explain", lambda _: {"blocks": [
        {"parts": ["U1"], "kind": "regulator", "text": "source"}]})
    first = catalog.build(None, folder, limit=1, refresh=True)
    assert first["remaining"] == 1 and "catalog_circuits" in first["next"]
    assert catalog.build(None, folder)["candidates"] == 2
    assert catalog.build(None, folder)["updated"] == 0
    (folder/"alpha.kicad_sch").write_text("changed schematic")
    assert catalog.build(None, folder)["updated"] == 1
    (folder/"beta.kicad_pro").unlink()
    result = catalog.build(None, folder, output=tmp_path/"overview.md")
    assert result["candidates"] == 1
    assert "(boards/alpha.kicad_pro)" in (tmp_path/"overview.md").read_text("utf8")
    with pytest.raises(ToolInputError):
        catalog.build(None, folder, output=folder/"REPORT.md")
