"""A KiCad schematic from the board model: facts drawn as facts, guesses marked as guesses."""
from __future__ import annotations

import json

import pytest
from test_pdf_import import install  # noqa: F401 - a fixture

from kicad_mcp import board_model, model_schematic
from kicad_mcp.errors import ToolInputError
from kicad_mcp.image.reading import G

ORANGE = model_schematic.GUESS


def conn(a, b, source="continuity", confidence=None):
    out = {"a": a, "b": b, "source": source}
    return out if confidence is None else {**out, "confidence": confidence}


CAN = {
    "board": {"name": "CAN interface", "layers": 2},
    "parts": [
        {"ref": "U1", "package": "SOIC-8", "marking_raw": "SIT1044T", "function": "CAN",
         "candidates": [{"mpn": "TJA1044T", "confidence": 0.4}, {"mpn": "SIT1044T", "confidence": 0.9}]},
        {"ref": "U2", "package": "QFP-48", "function": "MCU"},
        {"ref": "J1", "package": "2x10", "confirmed_mpn": "Molex 2x10", "function": "Connectors"},
        {"ref": "R1", "marking_raw": "121", "function": "CAN"},
    ],
    "pins": [{"ref": "U1", "pin": "7", "name": "CANH", "net": "CANH"}, {"ref": "U1", "pin": "6", "name": "CANL"},
             {"ref": "U1", "pin": "2", "name": "GND", "net": "GND"}, {"ref": "U1", "pin": "5", "no_connect": True},
             {"ref": "U2", "pin": "9"}],
    "connections": [conn("U1.7", "J1.1.3"), conn("U1.6", "J1.1.4"), conn("U1.2", "J1.1.1"),
                    conn("U1.7", "R1.1"), conn("U1.6", "R1.2", "photo", 0.5), conn("U1.1", "U2.20", "photo", 0.6)],
}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "can.json"
    out = board_model.update(str(p), CAN)
    assert out["saved"], out
    return p


def plan(path):
    return model_schematic.plan(json.loads(path.read_text(encoding="utf-8")))


def nets(path):
    return {n["name"]: n for n in plan(path)["nets"]}


def test_a_measured_net_keeps_its_name(path):
    net = nets(path)["CANH"]
    assert net["pins"] == ["J1.1.3", "R1.1", "U1.7"] and net["guessed"] == []


def test_a_net_with_a_guess_is_named_with_a_question_mark_and_says_which_pins_are_guessed(path):
    net = next(n for n in plan(path)["nets"] if "R1.2" in n["pins"])
    assert net["name"].endswith("?") and net["guessed"] == ["R1.2"]
    only_guessed = next(n for n in plan(path)["nets"] if "U2.20" in n["pins"])
    assert only_guessed["name"].endswith("?") and only_guessed["guessed"] == ["U1.1", "U2.20"]


def test_a_guess_that_would_join_two_named_nets_is_not_drawn(path):
    board_model.update(str(path), {"connections": [conn("U1.7", "U1.2", "photo", 0.9)]})
    out = plan(path)
    assert [(c["a"], c["b"]) for c in out["not_drawn"]] == [("U1.7", "U1.2")]
    assert {"CANH", "GND"} <= {n["name"] for n in out["nets"]}


def test_pins_that_share_only_a_net_name_are_joined_as_a_guess(path):
    board_model.update(str(path), {"pins": [{"ref": "U2", "pin": "5", "net": "GND"}]})
    out = plan(path)
    net = next(n for n in out["nets"] if "U2.5" in n["pins"])
    assert net["name"] == "GND?" and net["guessed"] == ["U2.5"] and set(net["pins"]) == {"J1.1.1", "U1.2", "U2.5"}
    assert out["joined_by_name_only"] == [{"net": "GND", "pins": ["U2.5"]}]


def test_net_names_made_up_for_unnamed_nets_are_unique(path):
    board_model.update(str(path), {"pins": [{"ref": "U2", "pin": "9", "net": "NET_J1_1_4"}]})
    names = [n["name"] for n in plan(path)["nets"]]
    assert len(names) == len(set(names))


def circuit(path, **kw):
    model = json.loads(path.read_text(encoding="utf-8"))
    return model_schematic.to_circuit(model, model_schematic.plan(model), **kw)


def test_guessed_pins_carry_a_coloured_label_and_measured_ones_a_plain_one(path):
    c = circuit(path)
    at = {pin.at: f"{p.ref}.{pin.number}" for p in c.parts for pin in p.pins}
    paint = {at[n.at]: n.text.paint for n in c.names if n.at in at}
    assert paint["R1.2"] == ORANGE and paint["U2.20"] == ORANGE
    assert paint["U1.6"] is None and paint["U1.7"] is None
    assert [at[p] for p in c.no_connects] == ["U1.5"]
    assert "U2.9" not in paint  # nothing is known about it: left open


def test_a_supply_is_a_power_symbol_and_a_signal_a_label(path):
    board_model.update(str(path), {"pins": [{"ref": "U1", "pin": "3", "net": "5V"}]})
    kinds = {}
    for n in circuit(path).names:
        kinds.setdefault(n.name, []).append(n.kind)
    # On each pin, and once more where the supply's flag goes.
    assert kinds["5V"] == ["power"] * 2 and kinds["GND"] == ["power"] * 3
    assert set(kinds["CANH"]) == {"label"}


def test_parts_without_a_confirmed_number_ask_to_be_verified(path):
    parts = {p.ref: p for p in circuit(path).parts}
    verify = {ref: next((v for n, v, text in p.fields if n == "Verify" and text is not None), None)
              for ref, p in parts.items()}
    assert parts["U1"].value == "SIT1044T?" and "SIT1044T" in verify["U1"] and "90%" in verify["U1"]
    assert parts["R1"].value == "121?" and "121" in verify["R1"]
    assert parts["U2"].value == "QFP-48?" and verify["U2"]
    assert parts["J1"].value == "Molex 2x10" and verify["J1"] is None


def _boxes(c):
    """What each part covers: its body, pins, labels and texts."""
    names = {n.at: n for n in c.names}
    for p in c.parts:
        xs = [x for s in p.art for x, _ in s.points] + [q.at[0] for q in p.pins]
        ys = [y for s in p.art for _, y in s.points]
        for t in [p.ref_at, p.value_at] + [t for *_, t in p.fields if t]:
            xs += [t.box[0], t.box[2]]
            ys += [t.box[1], t.box[3]]
        for q in p.pins:
            n = names.get(q.at)
            if n:
                if n.kind == "power":
                    xs += [n.text.box[0], n.text.box[2]]
                else:
                    xs.append(q.at[0] + (-1 if n.angle == 180 else 1) * n.text.length)
        yield p.ref, (min(xs), min(ys), max(xs), max(ys))


@pytest.mark.parametrize("grouped", [True, False])
def test_nothing_on_the_sheet_overlaps(path, grouped):
    many = [{"ref": f"U{k}", "package": "SOIC-16", "function": "AMP" if k % 2 else None} for k in range(10, 30)]
    pins = [{"ref": f"U{k}", "pin": str(n), "name": "LONG_PIN_NAME" if n == 3 else "", "net": f"NET_NUMBER_{k}_{n}"}
            for k in range(10, 30) for n in range(1, 17)]
    assert board_model.update(str(path), {"parts": many, "pins": pins})["saved"]
    c = circuit(path, group_by_function=grouped)
    boxes = list(_boxes(c))
    for i, (ra, a) in enumerate(boxes):
        for rb, b in boxes[i + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (ra, rb)
    assert all(0 <= b[0] and 0 <= b[1] and b[2] <= c.page.width and b[3] <= c.page.height for _, b in boxes)
    assert all(abs(v / G - round(v / G)) < 1e-9 for p in c.parts for q in p.pins for v in q.at)


def test_parts_are_framed_by_function(path):
    c = circuit(path)
    titles = [t.text for t in c.notes]
    assert {"CAN", "MCU", "Connectors"} <= set(titles)
    assert len(c.graphics) == 3
    boxes = dict(_boxes(c))
    frames = [s.box for s in c.graphics]
    inside = {ref: [i for i, f in enumerate(frames) if f[0] <= b[0] and f[1] <= b[1] and b[2] <= f[2] and b[3] <= f[3]]
              for ref, b in boxes.items()}
    assert inside["U1"] == inside["R1"] and len(inside["U1"]) == 1 and inside["U1"] != inside["U2"]
    assert circuit(path, group_by_function=False).graphics == []


def test_a_model_that_cannot_be_drawn_is_refused(tmp_path, path):
    data = json.loads(path.read_text(encoding="utf-8"))
    data["connections"][0]["b"] = "U9.1"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ToolInputError, match="U9"):
        model_schematic.generate(None, str(path))
    empty = tmp_path / "empty.json"
    board_model.update(str(empty), {})
    with pytest.raises(ToolInputError, match="no parts"):
        model_schematic.generate(None, str(empty))
    board_model.update(str(empty), {"parts": [{"ref": "MCU"}]})
    with pytest.raises(ToolInputError, match="MCU"):
        model_schematic.generate(None, str(empty))


def test_the_project_matches_the_model_and_counts_what_is_unconfirmed(install, path, tmp_path):  # noqa: F811
    from kicad_mcp import server
    out = server.generate_schematic_from_model(str(path), str(tmp_path / "out"), "can")
    assert "error" not in out, out
    assert out["aligned"] is True and out["netlist_check"]["matched"] == 4
    assert [(c["a"], c["b"]) for c in out["unconfirmed_connections"]] == [("U1.6", "R1.2"), ("U1.1", "U2.20")]
    assert out["unconfirmed_parts"] == ["U1", "U2", "R1"]
    assert out["unmeasured_pins"] == ["U2.9"]
    assert json.loads((tmp_path / "out" / "board_report.json").read_text(encoding="utf-8"))["aligned"] is True
    sheet = (tmp_path / "out" / "can.kicad_sch").read_text(encoding="utf-8")
    assert "(color 204 102 0 1)" in sheet and '"Verify"' in sheet
    assert not [e for e in out["erc"]["by_type"] if e["severity"] == "error" and e["type"] != "pin_not_connected"]
    again = server.generate_schematic_from_model(str(path), str(tmp_path / "out"), "can")
    assert "not empty" in again["message"]
