"""A multimeter's continuity table read into the board model."""
from __future__ import annotations

import json

import pytest

from kicad_mcp import board_model, continuity
from kicad_mcp.errors import ToolInputError

MODEL = {
    "parts": [{"ref": "J1", "package": "2x10"}, {"ref": "J2", "package": "2x8"}, {"ref": "U1"}, {"ref": "U2"}],
    "pins": [{"ref": "U1", "pin": "7", "name": "CANH"}],
}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "board_model.json"
    board_model.update(str(p), MODEL)
    return p


def table(tmp_path, text, name="table.md"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def rows(tmp_path, *lines):
    return table(tmp_path, "| Position | Connected to | Rest voltage | Notes |\n|---|---|---|---|\n" + "\n".join(lines))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def joined(path):
    return {frozenset((c["a"], c["b"])): c["source"] for c in read(path)["connections"]}


def pin(path, name):
    return next(p for p in read(path)["pins"] if f"{p['ref']}.{p['pin']}" == name)


def test_a_markdown_table_confirms_connections(tmp_path, path):
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | 2,5 V | twisted pair |",
                                       "| J1.1.4 | U1.6, U2.3 | | |"), str(path))
    assert out["saved"] and out["confirmed_count"] == 3
    assert out["conflicts"] == [] and out["unresolved"] == []
    assert joined(path) == {frozenset(("J1.1.3", "U1.7")): "continuity", frozenset(("J1.1.4", "U1.6")): "continuity",
                            frozenset(("J1.1.4", "U2.3")): "continuity"}
    assert pin(path, "J1.1.3")["rest_voltage_v"] == 2.5
    assert {"text": "J1.1.3: twisted pair"} in read(path)["notes"]


@pytest.mark.parametrize("sep", [",", ";", "\t"])
def test_a_csv_with_italian_headers_is_read(tmp_path, path, sep):
    text = "\n".join(sep.join(r) for r in (["Posizione", "Collegato a", "Tensione a riposo (V)", "Note"],
                                           ["J1.1.3", "U1 pin 7", "0", ""]))
    out = continuity.import_table(table(tmp_path, "\ufeff" + text, "t.csv"), str(path))
    assert out["confirmed_count"] == 1 and frozenset(("J1.1.3", "U1.7")) in joined(path)
    assert pin(path, "J1.1.3")["rest_voltage_v"] == 0


def test_bare_positions_belong_to_the_connector_given_or_named_in_the_heading(tmp_path, path):
    continuity.import_table(table(tmp_path, "Position,Connected to\n1.3,U1.7\n", "a.csv"), str(path), connector="J2")
    assert frozenset(("J2.1.3", "U1.7")) in joined(path)
    text = ("## J1 main connector\n\n| Position | Connected to |\n|---|---|\n| 1.5 | U2.1 |\n\n"
            "## J2\n\n| Position | Connected to |\n|---|---|\n| 1.5 | U2.2 |\n")
    continuity.import_table(table(tmp_path, text), str(path))
    assert {frozenset(("J1.1.5", "U2.1")), frozenset(("J2.1.5", "U2.2"))} <= set(joined(path))
    with pytest.raises(ToolInputError, match="J9"):
        continuity.import_table(table(tmp_path, text), str(path), connector="J9")


def test_a_net_name_names_the_pin_and_joins_the_positions_that_share_it(tmp_path, path):
    out = continuity.import_table(rows(tmp_path, "| J1.1.1 | GND | | |", "| J1.2.1 | GND | | |",
                                       "| J1.1.2 | +3.3V | | |"), str(path))
    assert pin(path, "J1.1.1")["net"] == "GND" and pin(path, "J1.1.2")["net"] == "+3.3V"
    assert joined(path) == {frozenset(("J1.1.1", "J1.2.1")): "continuity"}
    assert out["warnings"] == []


def test_rows_without_a_usable_reading_are_listed(tmp_path, path):
    out = continuity.import_table(rows(tmp_path, "| J1.1.1 | | | |", "| J1.1.2 | ? | | |", "| J1.1.3 | U9.4 | | |",
                                       "| J1.1.4 | U1 | | |", "| K7.1 | U1.2 | | |", "| 1.6 | U1.3 | | |"), str(path))
    assert out["not_measured"] == ["J1.1.1", "J1.1.2"]  # rows still to fill in are no mistake
    assert [u["position"] for u in out["unresolved"]] == ["J1.1.3", "J1.1.4", "K7.1", "1.6"]
    assert "U9" in out["unresolved"][0]["reason"]
    assert out["confirmed_count"] == 0


TWO = """# Measurements

## 20-pin connector (2x10, top)

| Posizione | Collegato a (chip e pin, o altro) | Tensione a riposo (scheda alimentata) | Note |
| --- | --- | --- | --- |
| R1-C3 | U1.7 |  |  |
| R2-C10 |  |  |  |

## %s

| Posizione | Collegato a (chip e pin, o altro) | Tensione a riposo (scheda alimentata) | Note |
| --- | --- | --- | --- |
| R1-C3 | U2.2 |  |  |
"""


@pytest.mark.parametrize("second", ["16 pin connector", "Connettore 2x8, in basso", "J2"])
def test_rows_and_columns_under_a_connector_told_by_its_size(tmp_path, path, second):
    out = continuity.import_table(table(tmp_path, TWO % second), str(path))
    assert out["unresolved"] == [] and out["not_measured"] == ["R2-C10"]
    assert set(joined(path)) == {frozenset(("J1.1.3", "U1.7")), frozenset(("J2.1.3", "U2.2"))}


def test_the_connector_given_does_not_take_the_rows_of_another_table(tmp_path, path):
    continuity.import_table(table(tmp_path, TWO % "J2"), str(path), connector="J1")
    assert frozenset(("J2.1.3", "U2.2")) in joined(path)


def test_two_unnamed_tables_are_not_both_given_to_one_connector(tmp_path, path):
    text = TWO.replace("20-pin connector (2x10, top)", "Left") % "Right"
    out = continuity.import_table(table(tmp_path, text), str(path), connector="J1")
    assert out["confirmed_count"] == 0 and len(out["unresolved"]) == 2
    assert all("heading" in u["reason"] for u in out["unresolved"])


def test_a_size_two_connectors_share_names_neither(tmp_path, path):
    board_model.update(str(path), {"parts": [{"ref": "J3", "package": "2x10"}]})
    out = continuity.import_table(table(tmp_path, TWO % "J2"), str(path))
    assert [u["position"] for u in out["unresolved"]] == ["R1-C3"]


def test_one_bad_target_does_not_lose_the_good_one(tmp_path, path):
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7, U9.4 | | |"), str(path))
    assert out["confirmed_count"] == 1 and out["unresolved"][0]["position"] == "J1.1.3"


def test_a_position_written_twice_with_different_targets_is_a_conflict_and_not_applied(tmp_path, path):
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |", "| J1.1.3 | U2.5 | | |",
                                       "| J1.1.4 | U1.6 | | |", "| J1.1.4 | U1.6 | | |"), str(path))
    assert [(c["kind"], c["position"]) for c in out["conflicts"]] == [("repeated_position", "J1.1.3")]
    assert set(joined(path)) == {frozenset(("J1.1.4", "U1.6"))}


def guess(path, a, b):
    board_model.update(str(path), {"connections": [{"a": a, "b": b, "source": "photo", "confidence": 0.6}]})


def test_the_tester_wins_over_a_photo_and_the_conflict_is_listed(tmp_path, path):
    board_model.update(str(path), {"pins": [{"ref": "U2", "pin": "20", "net": "+5V"}]})
    guess(path, "J1.1.3", "U2.20")
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7, GND | | |"), str(path))
    assert [(c["kind"], c["position"], c["photo"]) for c in out["conflicts"]] == [
        ("photo_against_tester", "J1.1.3", "U2.20")]
    assert joined(path) == {frozenset(("J1.1.3", "U1.7")): "continuity"}
    assert any("U2.20" in n["text"] for n in read(path)["notes"])  # the guess is not lost without a trace


def test_a_guess_the_measurements_bear_out_or_do_not_touch_is_kept(tmp_path, path):
    guess(path, "J1.1.3", "U2.20")   # joined through U1.7 below
    guess(path, "U1.7", "U2.9")      # U1.7 is a target here, it was not probed for everything
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |", "| U2.20 | U1.7 | | |"), str(path))
    assert out["conflicts"] == []
    assert joined(path)[frozenset(("J1.1.3", "U2.20"))] == "photo"
    assert joined(path)[frozenset(("U1.7", "U2.9"))] == "photo"


def test_a_guess_the_measurements_do_not_contradict_is_kept(tmp_path, path):
    """A row says what a pin reaches, not everything it reaches: a net has more than two pins."""
    guess(path, "J1.1.3", "U2.20")
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |"), str(path))
    assert out["conflicts"] == []
    assert joined(path) == {frozenset(("J1.1.3", "U1.7")): "continuity", frozenset(("J1.1.3", "U2.20")): "photo"}
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | GND | | |"), str(path))  # U2.20 has no name of its own
    assert out["conflicts"] == [] and joined(path)[frozenset(("J1.1.3", "U2.20"))] == "photo"


def test_a_guess_becomes_a_fact_when_measured(tmp_path, path):
    guess(path, "U1.7", "J1.1.3")
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |"), str(path))
    assert out["conflicts"] == [] and joined(path) == {frozenset(("J1.1.3", "U1.7")): "continuity"}


def test_a_pin_measured_as_open_is_recorded_and_drops_the_guess(tmp_path, path):
    guess(path, "J1.1.5", "U2.20")
    out = continuity.import_table(rows(tmp_path, "| J1.1.5 | NC | | |"), str(path))
    assert pin(path, "J1.1.5")["no_connect"] is True and joined(path) == {}
    assert [c["kind"] for c in out["conflicts"]] == ["photo_against_tester"]


def test_measurements_that_disagree_keep_the_earlier_one(tmp_path, path):
    continuity.import_table(rows(tmp_path, "| J1.1.5 | U2.20 | | |", "| J1.1.6 | NC | | |"), str(path))
    out = continuity.import_table(rows(tmp_path, "| J1.1.5 | NC | | |", "| J1.1.6 | U2.21 | | |"), str(path))
    assert [(c["kind"], c["position"]) for c in out["conflicts"]] == [
        ("measurements_disagree", "J1.1.5"), ("measurements_disagree", "J1.1.6")]
    assert joined(path) == {frozenset(("J1.1.5", "U2.20")): "continuity"}
    assert not pin(path, "J1.1.5").get("no_connect") and pin(path, "J1.1.6")["no_connect"]


def test_a_different_net_name_is_a_conflict_and_the_table_wins(tmp_path, path):
    board_model.update(str(path), {"pins": [{"ref": "J1", "pin": "1.1", "net": "VBAT"}]})
    out = continuity.import_table(rows(tmp_path, "| J1.1.1 | GND | | |"), str(path))
    assert [(c["kind"], c["model"], c["table"]) for c in out["conflicts"]] == [("net_name", "VBAT", "GND")]
    assert pin(path, "J1.1.1")["net"] == "GND"


def test_importing_the_same_table_again_changes_nothing(tmp_path, path):
    source = rows(tmp_path, "| J1.1.3 | U1.7 | 2.5 | a |", "| J1.1.1 | GND | | |", "| J1.1.5 | NC | | |")
    continuity.import_table(source, str(path))
    before = path.read_bytes()
    out = continuity.import_table(source, str(path))
    assert path.read_bytes() == before and out["conflicts"] == [] and out["confirmed_count"] == 0


def test_measurements_that_join_two_net_names_write_nothing(tmp_path, path):
    board_model.update(str(path), {"pins": [{"ref": "U1", "pin": "7", "net": "CANH"}]})
    before = path.read_bytes()
    out = continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7, GND | | |"), str(path))
    assert out["saved"] is False and out["errors"][0]["kind"] == "net_conflict"
    assert path.read_bytes() == before


def test_a_voltage_that_is_not_a_number_becomes_a_note(tmp_path, path):
    continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | pulses | |", "| J1.1.4 | U1.6 | 350 mV | |"), str(path))
    assert "rest_voltage_v" not in pin(path, "J1.1.3")
    assert {"text": "J1.1.3: rest voltage: pulses"} in read(path)["notes"]
    assert pin(path, "J1.1.4")["rest_voltage_v"] == pytest.approx(0.35)


def test_files_that_hold_no_table_are_refused(tmp_path, path):
    with pytest.raises(ToolInputError, match="Position"):
        continuity.import_table(table(tmp_path, "Pin,Colour\n1,red\n", "x.csv"), str(path))
    with pytest.raises(ToolInputError, match="No file"):
        continuity.import_table(str(tmp_path / "none.md"), str(path))
    with pytest.raises(ToolInputError, match="md"):
        continuity.import_table(table(tmp_path, "x", "t.xlsx"), str(path))
    with pytest.raises(ToolInputError, match="No board model"):
        continuity.import_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |"), str(tmp_path / "other.json"))


def test_a_no_connect_pin_with_a_connection_is_a_problem(path):
    out = board_model.update(str(path), {"pins": [{"ref": "U2", "pin": "1", "no_connect": True}],
                                         "connections": [{"a": "U2.1", "b": "U1.1", "source": "photo"}]})
    assert "open_pin_connected" in {w["kind"] for w in out["warnings"]}
    out = board_model.update(str(path), {"connections": [{"a": "U2.1", "b": "U1.1", "source": "continuity"}]})
    assert out["saved"] is False and "open_pin_connected" in {e["kind"] for e in out["errors"]}


def test_the_server_offers_the_import(tmp_path, path):
    from kicad_mcp import server
    assert server.import_continuity_table(rows(tmp_path, "| J1.1.3 | U1.7 | | |"), str(path))["confirmed_count"] == 1
