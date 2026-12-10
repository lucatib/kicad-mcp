from kicad_mcp import server


def test_view_pcb_net_filters_copper_layers(tmp_path):
    path = tmp_path / "board.kicad_pcb"
    path.write_text("""(kicad_pcb
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (net 1 "/CLK")
      (segment (start 1 1) (end 4 1) (width 0.2) (layer "F.Cu") (net 1))
      (arc (start 4 1) (mid 5 2) (end 4 3) (width 0.2) (layer "B.Cu") (net 1))
      (via (at 4 1) (size 0.6) (layers "F.Cu" "B.Cu") (net 1)))""")
    info, image = server.view_pcb_net(str(path), "/CLK", "F.Cu")
    assert info["highlighted_items"] == 2
    assert image.data.startswith(b"\x89PNG")
    info, _ = server.view_pcb_net(str(path), "/CLK")
    assert info["highlighted_items"] == 3
    assert server.view_pcb_net(str(path), "/MISSING")["error"] == "ToolInputError"


def test_schematic_pin_map_reports_exact_pin_and_peer(monkeypatch):
    peer = {"reference": "U2", "pin": "6", "function": "SCK"}
    nodes = [{"reference": "U1", "pin": "12", "function": "GPIO8"}, peer]
    monkeypatch.setattr(server, "_read_schematic_netlist", lambda *_: {
        "components": [{"reference": "U1"}, {"reference": "U2"}],
        "nets": [{"name": "/CLK", "nodes": nodes}],
    })
    assert server.schematic_pin_map("board.kicad_sch", "U1") == {
        "reference": "U1",
        "pins": [{"pin": "12", "name": "GPIO8", "net": "/CLK", "peers": [peer], "peer_count": 1}],
    }
    assert server.schematic_pin_map("board.kicad_sch", "U3")["error"] == "ToolInputError"

def test_schematic_pin_map_filter_matches_pin_name_number_and_net(monkeypatch):
    monkeypatch.setattr(server, "_read_schematic_netlist", lambda *_: {
        "components": [{"reference": "U1"}],
        "nets": [
            {"name": "/IO/CLK", "nodes": [{"reference": "U1", "pin": "12", "function": "GPIO8"}]},
            {"name": "/IO/DATA", "nodes": [{"reference": "U1", "pin": "13", "function": "GPIO9"}]},
        ],
    })
    for pattern in ("12", "gpio8", "clk", "/IO/CL*"):
        result = server.schematic_pin_map("board.kicad_sch", "U1", match=pattern)
        assert [row["pin"] for row in result["pins"]] == ["12"]
    assert server.schematic_pin_map("board.kicad_sch", "U1", match="missing")["pins"] == []


def test_schematic_pin_map_caps_peers_on_rails(monkeypatch):
    gnd = [{"reference": "U1", "pin": "1", "function": "GND"}]
    gnd += [{"reference": f"C{i}", "pin": "2", "function": ""} for i in range(300)]
    monkeypatch.setattr(server, "_read_schematic_netlist", lambda *_: {
        "components": [{"reference": "U1"}], "nets": [{"name": "GND", "nodes": gnd}]})
    row = server.schematic_pin_map("board.kicad_sch", "U1")["pins"][0]
    assert len(row["peers"]) == 10 and row["peer_count"] == 300 and row["peers_truncated"]
    row = server.schematic_pin_map("board.kicad_sch", "U1", max_peers=500)["pins"][0]
    assert len(row["peers"]) == 300 and "peers_truncated" not in row
