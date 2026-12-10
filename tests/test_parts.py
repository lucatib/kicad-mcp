"""Distributor providers, with their HTTP answers recorded here: no network, no keys."""

from __future__ import annotations

import json

import pytest

from kicad_mcp import parts


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    parts._CACHE.clear()
    parts._TOKENS.clear()
    for k in ("KICAD_MCP_NEXAR_CLIENT_ID", "KICAD_MCP_NEXAR_CLIENT_SECRET", "NEXAR_CLIENT_ID",
              "NEXAR_CLIENT_SECRET", "KICAD_MCP_MOUSER_API_KEY", "MOUSER_API_KEY",
              "KICAD_MCP_DIGIKEY_CLIENT_ID", "KICAD_MCP_DIGIKEY_CLIENT_SECRET",
              "DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)


def fake(monkeypatch, routes):
    calls = []

    def http(url, data=None, headers=None, method=None):
        calls.append((url, data, headers))
        for key, answer in routes.items():
            if key in url:
                return answer(url, data) if callable(answer) else answer
        raise AssertionError(f"unexpected {url}")
    monkeypatch.setattr(parts, "_http", http)
    return calls


def test_parse_passive():
    assert parts.parse_passive("100nF 0402")[0::2] == ("capacitors", "0402")
    assert parts.parse_passive("4k7 0603")[1] == pytest.approx(4700)
    assert parts.parse_passive("2.2uF")[1] == pytest.approx(2.2e-6)
    assert parts.parse_passive("AMS1117-3.3") is None
    assert parts.parse_passive("R_0603x4") is None


def test_unit_price_breaks():
    p = {"price_breaks": [{"qty": 10, "price": 1.0}, {"qty": 100, "price": 0.5}, {"qty": 1000, "price": 0.2}]}
    assert parts.unit_price(p, 1) == 1.0 and parts.unit_price(p, 150) == 0.5 and parts.unit_price(p, 5000) == 0.2
    assert parts.unit_price({"price_breaks": []}, 1) is None


def test_lcsc_search_ranks_basic_and_package(monkeypatch):
    listed = {"capacitors": [
        {"lcsc": 1, "mfr": "EXT", "package": "0402", "is_basic": False, "stock": 9, "price1": 0.01},
        {"lcsc": 1525, "mfr": "CL05B104KO5NNNC", "package": "0402", "is_basic": True, "stock": None,
         "in_stock": False, "price1": 0.001}]}
    text = {"components": [{"lcsc": 7, "mfr": "X", "package": "0201", "is_basic": True, "stock": 5, "price": 0.1}]}
    calls = fake(monkeypatch, {"/capacitors/list.json": listed, "/api/search": text})
    out = parts.lcsc_search("100nF 0402", basic_only=True, in_stock=True, limit=5)
    assert [p["part_number"] for p in out] == ["C1525", "C7"]
    assert "capacitance=1e-07" in calls[0][0] and "package=0402" in calls[0][0]


def test_lcsc_detail(monkeypatch):
    detail = {"result": {"productModel": "0603WAF1002T5E", "brandNameEn": "UNI-ROYAL", "encapStandard": "0603",
                         "stockNumber": 1000, "minBuyNumber": 100, "pdfUrl": "https://ds",
                         "productPriceList": [{"ladder": 100, "usdPrice": 0.0017}, {"ladder": 1000, "usdPrice": 0.0014}]}}
    fake(monkeypatch, {"product/detail": detail, "/api/search": {"components": [{"lcsc": 25804, "is_basic": True}]}})
    p = parts.get_part("C25804")["parts"][0]
    assert p["mpn"] == "0603WAF1002T5E" and p["moq"] == 100 and p["jlcpcb_basic"] is True
    assert parts.unit_price(p, 500) == 0.0017


def test_unconfigured_providers_say_how(monkeypatch):
    for name in ("mouser", "octopart", "digikey"):
        with pytest.raises(parts.ProviderError) as err:
            parts.search("NE555", provider=name)
        assert "KICAD_MCP_" in err.value.remedy
    fake(monkeypatch, {"/api/search": {"components": []}})
    out = parts.search("NE555", provider="all")
    assert out["providers"] == ["lcsc"] and set(out["not_configured"]) == {"octopart", "mouser", "digikey"}


def test_mouser(monkeypatch):
    monkeypatch.setenv("KICAD_MCP_MOUSER_API_KEY", "k")
    answer = {"Errors": [], "SearchResults": {"Parts": [{
        "MouserPartNumber": "595-NE555DR", "ManufacturerPartNumber": "NE555DR", "Manufacturer": "TI",
        "Description": "Timer", "AvailabilityInStock": "12,345", "Min": "1", "DataSheetUrl": "https://ds",
        "PriceBreaks": [{"Quantity": 1, "Price": "0,44 €", "Currency": "EUR"},
                        {"Quantity": 100, "Price": "0,20 €", "Currency": "EUR"}]}]}}
    calls = fake(monkeypatch, {"api.mouser.com": answer})
    p = parts.get_part("NE555DR", "mouser")["parts"][0]
    assert p["stock"] == 12345 and p["currency"] == "EUR" and parts.unit_price(p, 100) == pytest.approx(0.20)
    assert "partnumber?apiKey=k" in calls[0][0]


def test_octopart(monkeypatch):
    monkeypatch.setenv("KICAD_MCP_NEXAR_CLIENT_ID", "id")
    monkeypatch.setenv("KICAD_MCP_NEXAR_CLIENT_SECRET", "s")
    graph = {"data": {"supSearch": {"results": [{"part": {
        "mpn": "NE555DR", "manufacturer": {"name": "TI"}, "shortDescription": "Timer", "totalAvail": 50000,
        "octopartUrl": "https://octopart", "bestDatasheet": {"url": "https://ds"},
        "specs": [{"attribute": {"shortname": "case_package"}, "displayValue": "SOIC-8"}],
        "sellers": [{"company": {"name": "Digi-Key"}, "offers": [{"sku": "296-1", "inventoryLevel": 100, "moq": 1,
                     "clickUrl": "u", "prices": [{"quantity": 1, "price": 0.5, "currency": "EUR"}]}]},
                    {"company": {"name": "Mouser"}, "offers": [{"sku": "595-1", "inventoryLevel": 9, "moq": 1,
                     "clickUrl": "u", "prices": [{"quantity": 1, "price": 0.4, "currency": "EUR"}]}]}]}}]}}}
    calls = fake(monkeypatch, {"identity.nexar.com": {"access_token": "t", "expires_in": 3600},
                               "api.nexar.com": graph})
    p = parts.search("NE555DR", provider="octopart")["parts"][0]
    assert p["package"] == "SOIC-8" and len(p["offers"]) == 2 and parts.unit_price(p, 1) == 0.4
    assert p["currency"] == "EUR"
    assert calls[1][2]["Authorization"] == "Bearer t"
    parts.search("NE555", provider="octopart")
    assert sum("identity" in c[0] for c in calls) == 1  # the token is reused


def test_digikey(monkeypatch):
    monkeypatch.setenv("KICAD_MCP_DIGIKEY_CLIENT_ID", "id")
    monkeypatch.setenv("KICAD_MCP_DIGIKEY_CLIENT_SECRET", "s")
    answer = {"Products": [{"ManufacturerProductNumber": "NE555DR", "Manufacturer": {"Name": "TI"},
                            "Description": {"ProductDescription": "IC OSC"}, "QuantityAvailable": 777,
                            "ProductVariations": [{"DigiKeyProductNumber": "296-1-ND", "MinimumOrderQuantity": 1,
                                                   "StandardPricing": [{"BreakQuantity": 1, "UnitPrice": 0.48}]}]}]}
    fake(monkeypatch, {"oauth2/token": {"access_token": "t", "expires_in": 600}, "products/v4": answer})
    p = parts.search("NE555DR", provider="digikey")["parts"][0]
    assert p["part_number"] == "296-1-ND" and p["stock"] == 777


def test_price_bom(monkeypatch):
    def detail(url, _):
        code = url.rsplit("=", 1)[-1]
        stock = {"C1": 10**6, "C2": 3}[code]
        return {"result": {"productModel": code, "stockNumber": stock, "minBuyNumber": 10,
                           "productPriceList": [{"ladder": 10, "usdPrice": 0.01}, {"ladder": 100, "usdPrice": 0.005}]}}
    fake(monkeypatch, {"product/detail": detail, "/api/search": {"components": []}})
    lines = [{"references": ["R1", "R2"], "value": "10k", "footprint": "R", "quantity": 2, "lcsc": "C1", "mpn": ""},
             {"references": ["U1"], "value": "X", "footprint": "U", "quantity": 1, "lcsc": "C2", "mpn": ""},
             {"references": ["J1"], "value": "J", "footprint": "J", "quantity": 1, "lcsc": "", "mpn": ""}]
    out = parts.price_bom(lines, boards=50)
    r = out["lines"][0]
    assert r["quantity"] == 100 and r["unit_price"] == 0.005 and r["extended"] == pytest.approx(0.5)
    assert out["lines"][1]["buy"] == 50 and out["short"] == [["U1"]]
    assert out["missing"][0]["status"] == "no part number"
    assert out["total"] == pytest.approx(1.0)


def test_http_errors_are_tool_errors(monkeypatch):
    import urllib.error

    def boom(*a, **k):
        raise urllib.error.URLError("offline")
    monkeypatch.setattr(parts.urllib.request, "urlopen", boom)
    with pytest.raises(parts.ProviderError) as err:
        parts.lcsc_search("NE555")
    assert "internet" in err.value.remedy
    json.dumps({"ok": True})

def test_price_bom_keeps_currency_subtotals(monkeypatch):
    usd = parts._part(provider="lcsc", currency="USD", price_breaks=[{"qty": 1, "price": 1}])
    eur = parts._part(provider="mouser", currency="EUR", price_breaks=[{"qty": 1, "price": 1}])
    monkeypatch.setattr(parts, "lcsc_part", lambda _: usd)
    monkeypatch.setattr(parts, "get_part", lambda *_: {"parts": [eur]})
    line = {"references": ["R1"], "value": "R", "footprint": "R", "quantity": 1}
    out = parts.price_bom([{**line, "lcsc": "C1"}, {**line, "mpn": "R2"}])
    assert out["total"] is None and out["currency"] is None and out["per_board"] is None
    assert out["totals_by_currency"] == {"USD": 1, "EUR": 1}
    assert [row["currency"] for row in out["lines"]] == ["USD", "EUR"]
