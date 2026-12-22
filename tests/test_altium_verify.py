"""Checks that a converted project is really aligned.

Nets are compared as partitions of (reference, pad) sets, so a schematic net
called /power/SDA matches a board net called SDA when they join the same
pads; only a different grouping of pads is a topology difference.
"""

from __future__ import annotations

from kicad_mcp.altium import verify


def test_equal_partitions_match_despite_names():
    board = {"SDA": {("U1", "1"), ("R1", "2")}, "GND": {("U1", "2"), ("C1", "1")}}
    sch = {"/power/SDA": {("U1", "1"), ("R1", "2")}, "GND": {("U1", "2"), ("C1", "1")}}
    out = verify.compare_nets(board, sch, set())
    assert out["matched"] == {"SDA": "/power/SDA", "GND": "GND"}
    assert out["topology_differences"] == []


def test_split_net_is_topology_difference():
    board = {"N1": {("U1", "1"), ("R1", "2"), ("C1", "1")}}
    sch = {"A": {("U1", "1"), ("R1", "2")}, "B": {("C1", "1"), ("C2", "2")}}
    (diff,) = verify.compare_nets(board, sch, set())["topology_differences"]
    assert diff["board_net"] == "N1" and diff["closest_schematic_net"] == "A"
    assert diff["only_on_board"] == ["C1.1"] and diff["only_in_schematic"] == []


def test_excluded_refs_removed_first():
    board = {"N1": {("U1", "1"), ("R1", "2"), ("C22P", "1")}}
    sch = {"A": {("U1", "1"), ("R1", "2")}}
    out = verify.compare_nets(board, sch, {"C22P"})
    assert out["matched"] == {"N1": "A"} and out["excluded_parts"] == ["C22P"]


def test_single_pad_nets_ignored():
    # A board net on one pad and an unconnected schematic pin say the same thing.
    board = {"TP": {("TP1", "1")}, "N": {("R1", "1"), ("R2", "1")}}
    sch = {"unconnected-(TP1-Pad1)": {("TP1", "1")}, "/N": {("R1", "1"), ("R2", "1")}}
    out = verify.compare_nets(board, sch, set())
    assert out["topology_differences"] == []
    assert out["matched"] == {"N": "/N", "TP": "unconnected-(TP1-Pad1)"}


def test_schematic_only_net_reported():
    board = {"N": {("R1", "1"), ("R2", "1")}}
    sch = {"/N": {("R1", "1"), ("R2", "1")}, "/X": {("R3", "1"), ("R4", "1")}}
    (diff,) = verify.compare_nets(board, sch, set())["topology_differences"]
    assert diff["schematic_net"] == "/X" and diff["board_net"] is None


PARITY = {"schematic_parity": [
    {"type": "footprint_symbol_field_mismatch", "description": "x",
     "items": [{"description": "Footprint C10C"}]},
    {"type": "net_conflict", "description": "No corresponding pin found in schematic",
     "items": [{"description": "Pad 1 [C_EDP_TX1_N] of C10C on Top Layer"}]},
    {"type": "missing_footprint", "description": "Missing footprint R99 (Res)",
     "items": [{"description": "Symbol R99 [Res]"}]},
    {"type": "extra_footprint", "description": "x", "items": [{"description": "Footprint LOGO1"}]},
]}


def test_parity_summary_counts_and_unexplained():
    out = verify.summarize_parity(PARITY, known_refs={"C10C", "LOGO1"})
    assert (out["missing"], out["extra"], out["duplicates"]) == (1, 1, 0)
    assert out["other"] == {"footprint_symbol_field_mismatch": 1, "net_conflict": 1}
    assert [u["refs"] for u in out["unexplained"]] == [["R99"]]


def test_parity_refs_parsed():
    assert verify.refs_in({"description": "Pad 12 [N] of U10C on Top Layer"}) == {"U10C"}
    assert verify.refs_in({"description": "Footprint C10C"}) == {"C10C"}
    assert verify.refs_in({"description": "Symbol R99 [Res]"}) == {"R99"}


def test_auto_net_names_keep_kicads_slash_escape():
    assert verify.kicad_net_name("unconnected-(U11P-NC/ADJ-Pad5)") == "unconnected-(U11P-NC{slash}ADJ-Pad5)"
    assert verify.kicad_net_name("Net-(U1-A/B)") == "Net-(U1-A{slash}B)"
    assert verify.kicad_net_name("Net-(I/0F-SCA)") == "Net-(I/0F-SCA)"
    assert verify.kicad_net_name("/power/SDA") == "/power/SDA"


def test_single_pad_nets_matched_for_renaming():
    # A one-pad net is not a topology question, but its name still has to follow
    # the schematic, or KiCad's update renames it.
    board = {"EEM1_5_P": {("J2", "7")}, "N": {("R1", "1"), ("R2", "1")}}
    sch = {"/U_LVDS_EEM1/EEM1_5_P": {("J2", "7")}, "/N": {("R1", "1"), ("R2", "1")}}
    out = verify.compare_nets(board, sch, set())
    assert out["matched"] == {"EEM1_5_P": "/U_LVDS_EEM1/EEM1_5_P", "N": "/N"}
    assert out["topology_differences"] == []


def test_parity_without_a_report_is_an_error(monkeypatch, tmp_path):
    from kicad_mcp import cli
    pcb = tmp_path / "b.kicad_pcb"
    pcb.write_text("(kicad_pcb)", encoding="utf-8")
    stale = tmp_path / "parity.json"
    stale.write_text('{"schematic_parity": []}', encoding="utf-8")
    monkeypatch.setattr(cli, "run_cli", lambda *a, **k: {"returncode": 1, "stdout": "", "stderr": "boom"})
    out = verify.parity(None, pcb, set(), output=stale)
    assert out.get("error") and out["unexplained"]


def test_net_missing_from_the_board_reported_twice():
    """Two schematic-only nets in a row: the second look at the differences found no closest net."""
    schematic = {"A": {("R1", "1"), ("R2", "1")}, "B": {("R3", "1"), ("R4", "1")}}
    got = verify.compare_nets({}, schematic, set())
    assert [d["schematic_net"] for d in got["topology_differences"]] == ["A", "B"]


def test_slashes_in_labels_and_sheet_names_are_escaped():
    sheets = ["/", "/I/O/", "/LOGIC/"]
    assert verify.kicad_net_name("/I/O/FC1", sheets) == "/I{slash}O/FC1"
    assert verify.kicad_net_name("/LOGIC/I_FC1/ENC1", sheets) == "/LOGIC/I_FC1{slash}ENC1"
    assert verify.kicad_net_name("/I_TL/RL", sheets) == "/I_TL{slash}RL"


def test_pads_and_pins_that_do_not_pair():
    pads = {"FM1": {"0"}, "R1": {"1", "2"}, "H1": {"1"}}
    nets = {"GND": {("FM1", "1"), ("R1", "1")}, "x": {("R1", "2")}}
    assert verify.pad_pin_differences(pads, nets) == [
        {"kind": "pad_without_pin", "ref": "FM1", "pads": ["0"]},
        {"kind": "pin_without_pad", "ref": "FM1", "pins": ["1"]}]
    report = {"schematic_parity": [
        {"type": "net_conflict", "description": "No pad found for pin 1 in schematic",
         "items": [{"description": "Footprint FM1"}]},
        {"type": "net_conflict", "description": "Pad net (A) doesn't match net given by schematic (B)",
         "items": [{"description": "PTH pad 0 [A] of FM1"}]}]}
    left = verify.summarize_parity(report, set(), {"FM1"})["unexplained"]
    assert [e["refs"] for e in left] == [["FM1"]] and "doesn't match" in left[0]["description"]


def test_a_global_net_that_starts_with_a_slash_is_no_sheet_path(tmp_path):
    (tmp_path / "a.kicad_sch").write_text(
        '(kicad_sch (global_label "/CS_EXP1" (shape passive)) (global_label "{slash}CS/2") (label "/LOCAL"))',
        encoding="utf-8")
    names = verify.slash_globals(tmp_path)
    assert names == {"/CS_EXP1", "/CS/2"}
    assert verify.kicad_net_name("/CS_EXP1", ["/"], names) == "{slash}CS_EXP1"
    assert verify.kicad_net_name("/OTHER", ["/"], names) == "/OTHER"


def test_a_symbol_without_pins_still_shows_its_boards_pads():
    # A screw drawn without pins whose pad the board ties to GND.
    pads = {"V6": {"1"}, "V5": set(), "LOGO": {"1"}}
    assert verify.pad_pin_differences(pads, {}, drawn={"V6", "V5"}) == [
        {"kind": "pad_without_pin", "ref": "V6", "pads": ["1"]}]


def test_a_duplicated_footprint_without_pads_is_no_net_question():
    twice = {"schematic_parity": [
        {"type": "duplicate_footprints", "description": "Duplicate footprints",
         "items": [{"description": f"Footprint {ref}"}] * 2} for ref in ("TITLE", "R1")]}
    out = verify.summarize_parity(twice, set(), padless={"TITLE"})
    assert out["duplicates"] == 2
    assert [e["refs"] for e in out["unexplained"]] == [["R1"]]


def test_a_net_whose_other_parts_are_not_on_the_board_leaves_a_lone_pin():
    nets = {"UHCONX": {("U2", "43"), ("R28", "1")}, "unconnected-(U2-Pad5)": {("U2", "5")},
            "GND": {("U2", "1"), ("C1", "2")}, "B": {("R28", "2"), ("Q1", "1")}}
    assert verify.lone_pins(nets, {"R28", "Q1"}) == {
        ("U2", "43"): "UHCONX", ("U2", "5"): "unconnected-(U2-Pad5)"}
