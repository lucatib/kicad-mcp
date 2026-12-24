"""search_parts at LCSC: what a query names, and which rows answer it. Rows recorded from jlcsearch on 2026-12-24."""

from __future__ import annotations

import urllib.parse

import pytest

from kicad_mcp import parts


@pytest.fixture(autouse=True)
def fresh():
    parts._CACHE.clear()


def row(lcsc, mfr, package, description, stock=100, price=0.1, **more):
    return {"lcsc": lcsc, "mfr": mfr, "package": package, "description": description, "stock": stock,
            "price": price, "is_basic": False, "is_preferred": False, **more}


ONE_OHM = row(2909329, "FRC0402F1R00TS", "0402", "1Ω 50V 62.5mW Thick Film Resistor ±1% 0402", resistance=1)
INDUCTOR = row(408461, "MWSA0605S-1R0MT", "SMD,7x6.6mm", "12A 16A 1uH 6.6mΩ ±20% Power Inductors ROHS", 2)


def catalogue(monkeypatch, text, resistors=(), capacitors=()):
    """The catalogue's text search answers `text`; its parametric lists answer the other two."""
    calls = []

    def http(url, *_, **__):
        calls.append(urllib.parse.unquote_plus(url))
        if "/resistors/list" in url:
            return {"resistors": list(resistors)}
        if "/capacitors/list" in url:
            return {"capacitors": list(capacitors)}
        return {"components": list(text)}
    monkeypatch.setattr(parts, "_http", http)
    return calls


@pytest.mark.parametrize("query", [
    "MWSA0605S-1R0MT", "FXL1040-1R0-M", "PCR0630-1R0-M", "RC0402FR-07100KL", "AMS1117-3.3", "2N7002",
    "screw terminal block 5.08mm 2P 300V 10A", "screw terminal block 2P", "ferrite bead 600ohm 0603",
    "NTC thermistor 10k 0402", "10k potentiometer", "MOSFET 3mΩ 40V", "crystal 20pF 8MHz", "1uH 3.3mΩ inductor",
    "resistor array 10k 0603",
])
def test_not_a_passive(query):
    assert parts.parse_passive(query) is None


@pytest.mark.parametrize("query, expected", [
    ("3mΩ 2512 ±1% current sense resistor", ("resistors", 0.003, "2512")),
    ("3.5 mohm 2512", ("resistors", 0.0035, "2512")),
    ("5mR 2512", ("resistors", 0.005, "2512")),
    ("0R005 2512", ("resistors", 0.005, "2512")),
    ("3MΩ 0603", ("resistors", 3e6, "0603")),
    ("1M 0402", ("resistors", 1e6, "0402")),
    ("1M5", ("resistors", 1.5e6, None)),
    ("0R", ("resistors", 0.0, None)),
    ("100kΩ 0402 1%", ("resistors", 1e5, "0402")),
    ("10 kΩ 0603 1/10W", ("resistors", 1e4, "0603")),
    ("4.7K/1% R_0603_1608Metric", ("resistors", 4700, "0603")),
    ("100nF/50V X7R 0402", ("capacitors", 1e-7, "0402")),
    ("100n-50V C_0402", ("capacitors", 1e-7, "0402")),
    ("22P 0402 C0G", ("capacitors", 22e-12, "0402")),
    ("4n7", ("capacitors", 4.7e-9, None)),
    ("10μF 25V ceramic capacitor 0805", ("capacitors", 1e-5, "0805")),
])
def test_passives(query, expected):
    kind, value, package = parts.parse_passive(query)
    assert (kind, package) == (expected[0], expected[2]) and value == pytest.approx(expected[1])


def test_an_mpn_with_a_value_inside_finds_the_part_itself(monkeypatch):
    calls = catalogue(monkeypatch, [INDUCTOR], resistors=[ONE_OHM])
    assert [p["mpn"] for p in parts.lcsc_search("MWSA0605S-1R0MT")] == ["MWSA0605S-1R0MT"]
    assert not any("/resistors/" in c for c in calls)


def test_an_unknown_mpn_finds_nothing(monkeypatch):
    catalogue(monkeypatch, [ONE_OHM, INDUCTOR])
    out = parts.search("MWSA0605S-9R9XX")
    assert out["count"] == 0 and "MWSA0605S-9R9XX" in out["notes"][0]


@pytest.mark.parametrize("query", ["AMS1117-3.3", "ams1117 3.3", "AMS1117"])
def test_a_known_mpn_keeps_its_variants(monkeypatch, query):
    catalogue(monkeypatch, [row(6186, "AMS1117-3.3", "SOT-223", "LDO 3.3V"), row(1, "AMS1117-3.3S", "SOT-89", "")])
    assert parts.search(query)["count"] == 2


def test_a_word_of_the_description_is_not_taken_for_an_unknown_mpn(monkeypatch):
    catalogue(monkeypatch, [row(1, "SP3485EN", "SOP-8", "5V Half-Duplex Transceiver SOP-8 RS-485 / RS-422 ICs ROHS")])
    assert parts.search("RS485")["count"] == 1


def test_a_part_of_another_value_is_left_out(monkeypatch):
    exact = row(25741, "0402WGF1003TCE", "0402", "100kΩ 50V 62.5mW Thick Film Resistor ±1% 0402")
    catalogue(monkeypatch, [exact, row(25086, "0402WGF100KTCE", "0402", "1Ω 50V 62.5mW Thick Film Resistor ±1% 0402"),
                            row(713505, "TCC0402COG100K500AT", "0402", "10pF 50V C0G ±10% 0402 Ceramic Capacitors"),
                            row(174176, "RCT02100KJLF", "0402", "0402 Chip Resistor - Surface Mount ROHS")],
              resistors=[{**exact, "resistance": 100000}])
    out = parts.search("100kΩ 0402 1%")
    assert [(p["part_number"], p["match"]) for p in out["parts"]] == [("C25741", "exact"), ("C174176", "unverified")]
    assert any("2 " in n and "another value" in n for n in out["notes"])


def test_milliohms_ask_for_milliohms_and_other_values_are_left_out(monkeypatch):
    calls = catalogue(monkeypatch, [
        row(393074, "RLP25FEGMR005", "2512", "3W 5mΩ Current Sense Resistor SMD ±1% 2512"),
        row(46634460, "JER2512F3R005", "2512", "")],
        resistors=[row(49164686, "JER2512F3R3R5L", "2512", "", resistance=0.0035, tolerance_fraction=0.01)])
    out = parts.search("3.5mΩ 2512 ±1% current sense resistor")["parts"]
    assert "resistance=0.0035" in calls[0]
    assert [(p["part_number"], p["match"]) for p in out] == [("C49164686", "exact"), ("C46634460", "unverified")]


def test_a_looser_tolerance_or_lower_voltage_is_marked_and_comes_last(monkeypatch):
    catalogue(monkeypatch, [], resistors=[
        row(1, "J", "0402", "100kΩ 50V ±5% 0402", 10**7, resistance=1e5, is_basic=True),
        row(2, "F", "0402", "100kΩ 50V ±1% 0402", 5, resistance=1e5)])
    good, bad = parts.lcsc_search("100k 0402 1%")
    assert (good["part_number"], good["match"]) == ("C2", "exact")
    assert (bad["part_number"], bad["match"]) == ("C1", "differs") and "±5%" in bad["differs"][0]
    catalogue(monkeypatch, [], capacitors=[row(3, "V16", "0402", "100nF 16V X7R ±10% 0402", capacitance_farads=1e-7)])
    assert "16V" in parts.lcsc_search("100nF 50V 0402")[0]["differs"][0]


@pytest.mark.parametrize("query, wrong", [("P-Channel 40V DFN5x6 MOSFET", "N"), ("PMOS 40V", "N"), ("N-CH MOSFET 40V", "P")])
def test_the_other_channel_is_left_out(monkeypatch, query, wrong):
    catalogue(monkeypatch, [row(2890387, "HYG009N04LS1C2", "PDFN5x6-8L", "1 N-channel 1.4mΩ@4.5V 200A 40V N-Channel MOSFETs"),
                            row(5242051, "WSD40L60DN56", "DFN5x6-8", "1 P-Channel 10mΩ@10V 40V MOSFETs"),
                            row(3, "DUAL", "SOP-8", "1 N-channel + 1 P-Channel 40V MOSFETs"),
                            row(42420756, "ESEP4045GU", "PDFN5x6-8L", "")])
    found = {p["mpn"]: p.get("match") for p in parts.search(query)["parts"]}
    kept = "WSD40L60DN56" if wrong == "N" else "HYG009N04LS1C2"
    assert found == {kept: "exact", "DUAL": "exact", "ESEP4045GU": "unverified"}


def test_figures_say_where_and_when_they_come_from(monkeypatch):
    text = row(534356, "BSC059N04LS6", "TDSON-8FL", "N-channel", 1315, 0.7262, stock_checked_at="2026-12-22T22:44:00.000Z")
    detail = {"result": {"productModel": "BSC059N04LS6", "stockNumber": 7101, "minBuyNumber": 1,
                         "productPriceList": [{"ladder": 1, "usdPrice": 0.7908}],
                         "paramVOList": [{"paramNameEn": "Gate Charge(Qg)", "paramValueEn": "9.4nC@10V"}]}}
    catalogue(monkeypatch, [text])
    out = parts.search("BSC059N04LS6")
    assert "JLCPCB" in out["parts"][0]["source"] and out["parts"][0]["checked_at"].startswith("2026-12-22")
    assert any("get_part_offers" in n for n in out["notes"])
    monkeypatch.setattr(parts, "_http", lambda url, *a, **k: detail if "detail" in url else {"components": [text]})
    offer = parts.get_part("C534356")["parts"][0]
    assert "LCSC" in offer["source"] and offer["stock"] == 7101 and offer["jlcpcb_stock"] == 1315
    assert offer["specs"] == {"Gate Charge(Qg)": "9.4nC@10V"}


def test_a_part_in_both_lists_keeps_the_dated_figures(monkeypatch):
    one = row(1, "X", "0402", "1Ω ±1% 0402", 10, 0.0015, stock_checked_at="2026-12-24")
    param = {k: v for k, v in one.items() if k not in ("price", "stock_checked_at")} | {"price1": 0.004, "resistance": 1}
    catalogue(monkeypatch, [one], resistors=[param])
    p = parts.lcsc_search("1Ω 0402")[0]
    assert p["price_breaks"][0]["price"] == 0.0015 and p["checked_at"] == "2026-12-24"


def test_what_the_description_leaves_out_comes_from_the_parametric_list_or_is_unverified(monkeypatch):
    listed = [row(22435936, "CGA0402X5R104K160GT", "0402", "", capacitance_farads=1e-7, voltage_rating=None,
                  attributes='{"Voltage Rating":"16V"}'),
              row(5, "SILENT", "0402", "", capacitance_farads=1e-7),
              row(6, "GOOD", "0402", "", 1, capacitance_farads=1e-7, voltage_rating=50, tolerance_fraction=0.1)]
    catalogue(monkeypatch, [], capacitors=listed)
    out = {p["mpn"]: p for p in parts.lcsc_search("100nF 50V 10% 0402")}
    assert [p["match"] for p in out.values()] == ["exact", "unverified", "differs"]
    assert "16V" in out["CGA0402X5R104K160GT"]["differs"][0]


def test_ohm_in_letters_is_asked_as_the_sign(monkeypatch):
    """The catalogue finds 600Ω and nothing for "600 ohm"."""
    asked = []
    monkeypatch.setattr(parts, "_http", lambda url, *a, **k: asked.append(url) or {"components": []})
    parts.search("ferrite bead 600 ohm 0603")
    parts.search("NTC 10 kOhm 0402")
    assert "600%CE%A9" in asked[0] and "ohm" not in asked[0].lower() and "10k%CE%A9" in asked[-1]


def test_a_part_only_jlcpcb_lists_says_so(monkeypatch):
    listed = {"components": [{"lcsc": 1002, "mfr": "GZ1608D601TF", "stock": 708831}]}
    monkeypatch.setattr(parts, "_http", lambda url, *a, **k: listed if "jlcsearch" in url else {"result": None})
    with pytest.raises(parts.ToolInputError, match="JLCPCB.*GZ1608D601TF"):
        parts.lcsc_part("C1002")
