"""get_part_offers for several numbers, and find_equivalent_parts with ranges and units. No network."""

from __future__ import annotations

import pytest

from kicad_mcp import advanced, part_match, parts, server  # noqa: F401 - advanced registers its tools on server
from kicad_mcp.errors import ToolInputError


def offers(monkeypatch):
    def get(number, provider=None):
        if number == "C404":
            raise ToolInputError("LCSC has no part C404.", remedy="Check the number.")
        return {"part_number": number, "parts": [] if number == "NOPE" else [{"part_number": number}]}
    monkeypatch.setattr(parts, "get_part", get)


def test_one_number_answers_as_before(monkeypatch):
    offers(monkeypatch)
    assert server.get_part_offers("C1") == {"part_number": "C1", "parts": [{"part_number": "C1"}]}
    assert server.get_part_offers("C404")["error"] == "ToolInputError"


def test_several_numbers_keep_their_order_and_their_own_errors(monkeypatch):
    offers(monkeypatch)
    out = server.get_part_offers(["C1", "C404", "NOPE", " ", "C1", "C2"])
    assert [r["part_number"] for r in out["results"]] == ["C1", "C404", "NOPE", " ", "C2"]
    ok, bad, none, blank, _ = out["results"]
    assert ok["parts"] and "error" not in ok
    assert bad["message"] == "LCSC has no part C404." and bad["remedy"]
    assert none["error"] == "NotFound" and blank["error"]
    assert (out["count"], out["failed"]) == (5, ["C404", "NOPE", " "])
    assert "error" in server.get_part_offers([])


# --- quantities -------------------------------------------------------------


@pytest.mark.parametrize("text, value, unit", [
    ("5mΩ", 0.005, "Ω"), ("5 mohm", 0.005, "Ω"), ("1.5kΩ", 1500, "Ω"), ("2MΩ", 2e6, "Ω"), ("30nC", 30e-9, "C"), ("3.876nF", 3.876e-9, "F"),
    ("29pF", 29e-12, "F"), ("40V", 40, "V"), ("±20V", 20, "V"), ("160A", 160, "A"), ("1uH", 1e-6, "H"),
    ("62.5mW", 0.0625, "W"), ("±1%", 1, "%"), (12, 12, ""), ("1,000", 1000, ""), ("40 V", 40, "V"),
])
def test_quantities(text, value, unit):
    got = part_match.quantity(text)
    assert got[0] == pytest.approx(value) and got[1] == unit


@pytest.mark.parametrize("text", ["", "-", "N-Channel", None, "1/2"])
def test_not_a_quantity(text):
    assert part_match.quantity(text) is None


# --- requirements -----------------------------------------------------------

FET = {"provider": "octopart", "part_number": "A", "package": "PDFN5x6-8L", "stock": 5000,
       "price_breaks": [{"qty": 1, "price": 0.9}, {"qty": 100, "price": 0.4}], "currency": "USD",
       "specs": {"Drain to Source Voltage": "40V", "Current - Continuous Drain(Id)": "160A",
                 "RDS(on)": "1.1mΩ@10V;1.6mΩ@4.5V", "Gate Charge(Qg)": "30nC@4.5V", "Input Capacitance(Ciss)": "3.876nF",
                 "Type": "N-Channel"}}


def judge(requirements, **changes):
    part = {**FET, **changes}
    return part_match.judge(part, part_match.read_requirements(requirements))[0]


@pytest.mark.parametrize("requirements, verdict", [
    ({"voltage": {"min": 40}}, "match"),
    ({"voltage": {"min": "60V"}}, "differs"),
    ({"rds_on": {"max": "2mΩ"}}, "match"),
    ({"rds_on": {"max": "1mΩ"}}, "differs"),
    ({"RDS(on)": {"max": 0.002}}, "match"),
    ({"rds_on": {"max": "1.2mΩ"}}, "unknown"),                 # met at 10 V, not at 4.5 V: which one counts?
    ({"rds_on": {"max": "1.2mΩ", "at": "10V"}}, "match"),
    ({"rds_on": {"max": "1.2mΩ", "at": "4.5V"}}, "differs"),
    ({"rds_on": {"max": "9mΩ", "at": "2.5V"}}, "unknown"),
    ({"qg": {"max": "35nC"}}, "match"),
    ({"ciss": {"max": "3000pF"}}, "differs"),
    ({"current": {"min": 50, "max": 200}}, "match"),
    ({"stock": {"min": 1000}}, "match"),
    ({"stock": {"min": 6000}}, "differs"),
    ({"price": {"max": 0.5}}, "differs"),
    ({"price": {"max": 0.5, "qty": 100}}, "match"),
    ({"vgs_th": {"max": "2.5V"}}, "unknown"),
    ({"vgs_th": {"max": "2.5V"}, "voltage": {"min": 60}}, "differs"),
    ({"type": "n-channel"}, "match"),
    ({"voltage": "40 V"}, "match"),
    ({"voltage": 40}, "match"),
    ({"qg": {"max": "5V"}}, "unknown"),                       # another unit cannot be compared
])
def test_requirements(requirements, verdict):
    assert judge(requirements) == verdict


def test_a_missing_value_is_unknown_and_named():
    verdict, checked = part_match.judge({**FET, "stock": None}, part_match.read_requirements({"stock": {"min": 1}}))
    assert verdict == "unknown" and "stock" in checked["unknown"]


@pytest.mark.parametrize("bad", [{"voltage": {}}, {"voltage": {"min": "lots"}}, {"voltage": {"above": 3}},
                                 {"stock": {"min": 5, "max": 1}}])
def test_a_range_that_says_nothing_is_refused(bad):
    with pytest.raises(ToolInputError):
        part_match.read_requirements(bad)


def test_equivalents_sort_matches_from_unknowns(monkeypatch):
    rows = [FET, {**FET, "part_number": "B", "specs": {}},
            {**FET, "part_number": "C", "specs": {**FET["specs"], "RDS(on)": "9mΩ@10V"}}, {**FET, "part_number": "D", "package": "SO-8"}]
    asked = {}
    monkeypatch.setattr(parts, "search", lambda *a, **k: asked.update(k) or {"parts": rows, "notes": ["n"]})
    out = server.find_equivalent_parts("mosfet", "pdfn5x6-8l", {"rds_on": {"max": "2mΩ"}}, provider="octopart")
    assert [p["part_number"] for p in out["candidates"]] == ["A"]
    assert [(p["part_number"], list(p["unknown"])) for p in out["unknown"]] == [("B", ["rds_on"])]
    assert out["checked"] == 4 and out["rejected"] == 2 and out["requirements"]["rds_on"] == "at most 0.002 Ω"


def test_lcsc_candidates_are_judged_on_their_detail_page(monkeypatch):
    row = {"provider": "lcsc", "part_number": "C1", "package": "PDFN5x6-8L", "stock": 9, "source": "JLCPCB"}
    monkeypatch.setattr(parts, "search", lambda *a, **k: {"parts": [row, {**row, "part_number": "C2"}]})

    def detail(code):
        if code == "C2":
            raise ToolInputError("down")
        return {**FET, "provider": "lcsc", "part_number": code, "source": "LCSC"}
    monkeypatch.setattr(parts, "lcsc_part", detail)
    out = server.find_equivalent_parts("mosfet", "PDFN5x6-8L", {"voltage": {"min": 40}, "stock": {"min": 1000}})
    assert [p["part_number"] for p in out["candidates"]] == ["C1"]
    assert out["unknown"][0]["part_number"] == "C2" and "down" in out["unknown"][0]["unknown"]["voltage"]


def test_distributor_specs_are_kept(monkeypatch):
    p = parts._digikey_part({"Parameters": [{"ParameterText": "Rds On (Max)", "ValueText": "5 mOhm"}]})
    assert p["specs"] == {"Rds On (Max)": "5 mOhm"} and judge({"rds_on": {"max": "6mΩ"}}, specs=p["specs"]) == "match"
