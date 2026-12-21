"""The board model: what is known of an undocumented board, facts apart from guesses."""
from __future__ import annotations

import copy
import json

import pytest

from kicad_mcp import board_model
from kicad_mcp.errors import ToolInputError

CAN = {
    "board": {"name": "CAN interface", "outline_mm": [60, 40], "layers": 2, "scale_mm_per_px": {"front-001.png": 0.02}},
    "parts": [
        {"ref": "U1", "package": "SOIC-8", "position_mm": [10, 12], "rotation": 90, "marking_raw": "SIT1044T",
         "candidates": [{"mpn": "SIT1044T", "description": "CAN transceiver", "confidence": 0.9}]},
        {"ref": "J1", "package": "2x10"},
        {"ref": "U2", "package": "QFP-48"},
    ],
    "pins": [{"ref": "U1", "pin": "7", "name": "CANH", "net": "CANH"}, {"ref": "U1", "pin": "1", "name": "TXD"}],
    "connections": [
        {"a": "U1.7", "b": "J1.1.3", "source": "continuity"},
        {"a": "U1.1", "b": "U2.20", "source": "photo", "confidence": 0.6,
         "evidence": {"photo": "front-001.png", "box": [10, 20, 110, 90]}},
    ],
    "notes": [{"text": "R5 is missing", "photo": "front-001.png"}],
}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "board_model.json"


@pytest.fixture
def model(path):
    board_model.update(str(path), CAN)
    return json.loads(path.read_text(encoding="utf-8"))


def kinds(problems):
    return {p["kind"] for p in problems}


def test_a_new_model_is_written_with_facts_apart_from_guesses(path):
    out = board_model.update(str(path), CAN)
    assert out["counts"] == {"parts": 3, "unconfirmed_parts": 3, "pins": 4, "connections": 2, "confirmed": 1,
                             "hypotheses": 1}
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema"] == board_model.SCHEMA
    assert [c["status"] for c in data["connections"]] == ["confirmed", "hypothesis"]
    assert {"ref": "J1", "pin": "1.3", "name": "", "net": None} in data["pins"]  # connector row 1, column 3


def test_a_saved_model_checks_clean(path, model):
    out = board_model.check_file(str(path))
    assert out["valid"] and out["errors"] == []


@pytest.mark.parametrize("spoil, kind", [
    (lambda m: m["connections"][0].update(b="U9.1"), "unknown_ref"),
    (lambda m: m["pins"].append({"ref": "U9", "pin": "1"}), "unknown_ref"),
    (lambda m: m["pins"].append(dict(m["pins"][0], net="OTHER")), "duplicate_pin"),
    (lambda m: m["parts"].append(dict(m["parts"][0])), "duplicate_ref"),
    (lambda m: m["connections"].append({**m["connections"][0], "a": "J1.1.3", "b": "U1.7"}), "duplicate_connection"),
    (lambda m: m["connections"][1].update(status="confirmed"), "photo_cannot_confirm"),
    (lambda m: m["connections"][0].update(b="U1.7"), "self_connection"),
    (lambda m: m["connections"][0].update(b="J1"), "bad_value"),
    (lambda m: m["connections"][1].update(confidence=1.5), "bad_value"),
    (lambda m: m["connections"][1].update(confidence=True), "bad_value"),
    (lambda m: m["connections"][1].update(source="guess"), "bad_value"),
    (lambda m: m["parts"][0].update(position_mm=[1]), "bad_value"),
    (lambda m: m["parts"][0].update(ref="U1.A"), "bad_value"),
    (lambda m: m["parts"][0].update(pakage="SO8"), "unknown_field"),
    (lambda m: m["parts"].append("U5"), "bad_value"),
    (lambda m: m.update(pins={}), "bad_value"),
    (lambda m: m.update(schema=99), "bad_value"),
])
def test_problems_are_named(model, spoil, kind):
    spoil(model)
    assert kind in kinds(board_model.problems(model)[0])


def test_two_net_names_joined_by_measurements_are_an_error_and_by_a_guess_a_warning(model):
    for p in model["pins"]:
        p["net"] = {"U1.7": "CANH", "J1.1.3": "GND", "U1.1": "TXD", "U2.20": "RXD"}[f"{p['ref']}.{p['pin']}"]
    errors, warnings = board_model.problems(model)
    assert [(e["kind"], e["nets"]) for e in errors] == [("net_conflict", ["CANH", "GND"])]
    assert ("net_conflict", ["RXD", "TXD"]) in [(w["kind"], w.get("nets")) for w in warnings]


def test_a_net_name_shared_without_a_connection_is_a_warning(model):
    for p in model["pins"]:
        p["net"] = "CANH" if p["ref"] in ("U1", "J1") else None
    errors, warnings = board_model.problems(model)
    assert not errors and "net_without_connection" in kinds(warnings)  # U1.1 is not wired to U1.7


def test_more_than_two_layers_is_a_warning(model):
    model["board"]["layers"] = 4
    assert "hidden_layers" in kinds(board_model.problems(model)[1])


def test_nets_say_whether_measurements_alone_hold_them(model):
    model["connections"].append({"a": "J1.1.3", "b": "U2.5", "status": "hypothesis", "source": "photo",
                                 "confidence": 0.3})
    nets = {tuple(n["pins"]): n for n in board_model.nets(model)}
    assert nets[("J1.1.3", "U1.7", "U2.5")]["status"] == "hypothesis"
    assert nets[("J1.1.3", "U1.7", "U2.5")]["name"] == "CANH"
    model["connections"].pop()
    assert {n["name"]: n["status"] for n in board_model.nets(model)}["CANH"] == "confirmed"


def test_what_to_measure_first_is_the_least_certain(path, model):
    board_model.update(str(path), {"connections": [{"a": "U2.5", "b": "J1.2.1", "source": "photo",
                                                    "confidence": 0.2}]})
    assert [(c["a"], c["b"]) for c in board_model.check_file(str(path))["to_measure"]] == [
        ("U2.5", "J1.2.1"), ("U1.1", "U2.20")]


def test_an_update_merges_by_designator_and_pin(path, model):
    board_model.update(str(path), {"parts": [{"ref": "U1", "confirmed_mpn": "SIT1044T"}],
                                   "pins": [{"ref": "U1", "pin": 1, "net": "TXD"}]})
    data = json.loads(path.read_text(encoding="utf-8"))
    u1 = next(p for p in data["parts"] if p["ref"] == "U1")
    assert u1["confirmed_mpn"] == "SIT1044T" and u1["package"] == "SOIC-8"
    assert {"ref": "U1", "pin": "1", "name": "TXD", "net": "TXD"} in data["pins"]
    assert len(data["pins"]) == 4


def test_a_measurement_replaces_a_guess_and_a_guess_never_a_measurement(path, model):
    board_model.update(str(path), {"connections": [{"a": "U2.20", "b": "U1.1", "source": "continuity"}]})
    data = json.loads(path.read_text(encoding="utf-8"))
    assert [c["status"] for c in data["connections"]] == ["confirmed", "confirmed"]
    out = board_model.update(str(path), {"connections": [{"a": "U1.1", "b": "U2.20", "source": "photo",
                                                          "confidence": 0.9}]})
    assert out["kept_measured"] == [["U1.1", "U2.20"]]
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_an_update_with_errors_writes_nothing(path, model):
    before = path.read_bytes()
    out = board_model.update(str(path), {"connections": [{"a": "U1.2", "b": "U9.1", "source": "photo"}]})
    assert out["saved"] is False and "unknown_ref" in kinds(out["errors"])
    assert path.read_bytes() == before


def test_removing_a_part_removes_its_pins_and_connections(path, model):
    out = board_model.update(str(path), remove=["U2"])
    assert out["removed"] == {"parts": 1, "pins": 1, "connections": 1}
    out = board_model.update(str(path), remove=["U1.7 - J1.1.3"])
    assert out["removed"] == {"parts": 0, "pins": 0, "connections": 1}
    with pytest.raises(ToolInputError, match="U77"):
        board_model.update(str(path), remove=["U77"])


def test_another_json_file_is_never_overwritten(tmp_path):
    other = tmp_path / "package.json"
    other.write_text('{"name": "x"}', encoding="utf-8")
    with pytest.raises(ToolInputError, match="not a board model"):
        board_model.update(str(other), CAN)
    with pytest.raises(ToolInputError, match="json"):
        board_model.update(str(tmp_path / "board.kicad_pcb"), CAN)
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(ToolInputError, match="JSON"):
        board_model.check_file(str(tmp_path / "bad.json"))
    with pytest.raises(ToolInputError, match="No board model"):
        board_model.check_file(str(tmp_path / "none.json"))


def test_the_callers_changes_are_left_alone(path):
    given = copy.deepcopy(CAN)
    board_model.update(str(path), given)
    assert given == CAN


def test_the_server_offers_the_model_tools(path):
    from kicad_mcp import server
    out = server.update_board_model(str(path), CAN)
    assert out["saved"] is True
    out = server.check_board_model(str(path))
    assert out["valid"] and out["nets"]
    assert "shape" in server.update_board_model(str(path.with_name("new.json")), {"part": []})
