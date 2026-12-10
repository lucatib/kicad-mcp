"""Parts from distributors: search, offers (stock, price breaks, datasheet), and BOM costing.

Providers:
- lcsc: LCSC / JLCPCB parts. Search through jlcsearch.tscircuit.com (JLCPCB's
  catalogue, with basic/preferred flags for JLCPCB assembly), details and price
  breaks from LCSC. No key needed.
- octopart: Octopart through the Nexar API -- every authorised distributor's
  stock and prices for an MPN. Needs a Nexar app: KICAD_MCP_NEXAR_CLIENT_ID and
  KICAD_MCP_NEXAR_CLIENT_SECRET (or NEXAR_CLIENT_ID / NEXAR_CLIENT_SECRET).
- mouser: Mouser's search API. Needs KICAD_MCP_MOUSER_API_KEY (or MOUSER_API_KEY).
- digikey: Digi-Key's Product Information v4 API. Needs KICAD_MCP_DIGIKEY_CLIENT_ID
  and KICAD_MCP_DIGIKEY_CLIENT_SECRET (or DIGIKEY_CLIENT_ID / DIGIKEY_CLIENT_SECRET).

Every provider returns the same part shape, so results compare across them.
Queries send only what is asked (a part number, a value and package), nothing else
of the design. Answers are cached for the life of the server.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .errors import KicadMcpError, ToolInputError

USER_AGENT = "kicad-mcp/0.3 (+https://github.com)"
TIMEOUT = 20
PROVIDERS = ("lcsc", "octopart", "mouser", "digikey")

JLCSEARCH = os.environ.get("KICAD_MCP_JLCSEARCH_URL", "https://jlcsearch.tscircuit.com")
LCSC_DETAIL = "https://wmsc.lcsc.com/ftps/wm/product/detail"
NEXAR_TOKEN = "https://identity.nexar.com/connect/token"
NEXAR_API = "https://api.nexar.com/graphql"
MOUSER_API = "https://api.mouser.com/api/v1/search"
DIGIKEY_TOKEN = "https://api.digikey.com/v1/oauth2/token"
DIGIKEY_API = "https://api.digikey.com/products/v4/search"

_CACHE: dict[tuple, tuple[float, object]] = {}
_CACHE_TTL = 3600.0
_TOKENS: dict[str, tuple[float, str]] = {}


class ProviderError(KicadMcpError):
    pass


def _env(*names: str) -> str | None:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v.strip()
    return None


def configured() -> dict[str, bool]:
    return {
        "lcsc": True,
        "octopart": bool(_env("KICAD_MCP_NEXAR_CLIENT_ID", "NEXAR_CLIENT_ID")
                         and _env("KICAD_MCP_NEXAR_CLIENT_SECRET", "NEXAR_CLIENT_SECRET")),
        "mouser": bool(_env("KICAD_MCP_MOUSER_API_KEY", "MOUSER_API_KEY")),
        "digikey": bool(_env("KICAD_MCP_DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_ID")
                        and _env("KICAD_MCP_DIGIKEY_CLIENT_SECRET", "DIGIKEY_CLIENT_SECRET")),
    }


REMEDY = {
    "octopart": "Create a Nexar app (nexar.com, free tier) and set KICAD_MCP_NEXAR_CLIENT_ID and "
                "KICAD_MCP_NEXAR_CLIENT_SECRET in the server's env, then reconnect it.",
    "mouser": "Get a Search API key at mouser.com/api-hub and set KICAD_MCP_MOUSER_API_KEY in the "
              "server's env, then reconnect it.",
    "digikey": "Create an app at developer.digikey.com (Product Information v4) and set "
               "KICAD_MCP_DIGIKEY_CLIENT_ID and KICAD_MCP_DIGIKEY_CLIENT_SECRET, then reconnect.",
}


def _http(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None):
    key = (url, data, tuple(sorted((headers or {}).items())) if method != "TOKEN" else None)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL and method != "TOKEN":
        return hit[1]
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET",
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 - fixed https hosts
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise ProviderError(f"{urllib.parse.urlparse(url).netloc} answered {exc.code}: {detail}",
                            remedy="Check the API key, or try again later.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"Could not reach {urllib.parse.urlparse(url).netloc}: {exc}",
                            remedy="Check the internet connection (or a proxy) and try again.") from exc
    except ValueError as exc:
        raise ProviderError(f"{urllib.parse.urlparse(url).netloc} sent something that is not JSON.") from exc
    if method != "TOKEN":
        _CACHE[key] = (time.time(), body)
    return body


def _num(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    text = str(v).replace(" ", "").strip()
    text = re.sub(r"[^\d,.\-]", "", text)
    if text.count(",") and text.count("."):
        text = text.replace(",", "") if text.rfind(".") > text.rfind(",") else text.replace(".", "").replace(",", ".")
    elif text.count(",") == 1 and len(text.split(",")[1]) != 3:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _part(**kw) -> dict:
    base = {"provider": "", "part_number": "", "mpn": "", "manufacturer": "", "description": "",
            "package": "", "stock": None, "moq": None, "price_breaks": [], "currency": "USD",
            "datasheet": "", "url": "", "lifecycle": "", "jlcpcb_basic": None, "offers": []}
    base.update({k: v for k, v in kw.items() if v is not None})
    return base


def unit_price(part: dict, qty: int) -> float | None:
    """The price per piece at `qty` from the price breaks (the lowest break when below it)."""
    breaks = sorted((b for b in part.get("price_breaks", []) if b.get("price") is not None),
                    key=lambda b: b["qty"])
    if not breaks:
        return None
    price = breaks[0]["price"]
    for b in breaks:
        if qty >= b["qty"]:
            price = b["price"]
    return price


# --- LCSC / JLCPCB -----------------------------------------------------------


def _lcsc_code(n) -> str:
    s = str(n).strip().upper()
    return s if s.startswith("C") else f"C{s}"


_PKG = re.compile(r"(?<![\dx.])(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)(?![\dx])")
_CAP = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*([pnuµ])\s*f?(?![a-z])", re.I)
_RES = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s*([rkm]|ohm|Ω)(\d*)(?![a-z])", re.I)
_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6}


def parse_passive(query: str) -> tuple[str, float, str | None] | None:
    """("capacitors", farads, package) or ("resistors", ohms, package) when `query` names one."""
    pkg = _PKG.search(query)
    package = pkg.group(1) if pkg else None
    rest = _PKG.sub(" ", query)
    m = _CAP.search(rest)
    if m:
        return "capacitors", float(m.group(1).replace(",", ".")) * _SCALE[m.group(2).lower()], package
    m = _RES.search(rest)
    if m and not re.search(r"\d\s*(v|a|w|hz|h)\b", rest, re.I):
        n = float(m.group(1).replace(",", "."))
        unit = m.group(2).lower()
        tail = m.group(3)
        if tail:  # 4k7 -> 4.7k
            n = float(f"{m.group(1)}.{tail}")
        mult = {"k": 1e3, "m": 1e6}.get(unit, 1.0)
        return "resistors", n * mult, package
    return None


def _jlc_row(c: dict) -> dict:
    code = _lcsc_code(c.get("lcsc"))
    price = c.get("price") if c.get("price") is not None else c.get("price1")
    return _part(provider="lcsc", part_number=code, mpn=c.get("mfr") or "", package=c.get("package") or "",
                 description=c.get("description") or "", stock=c.get("stock"),
                 price_breaks=[{"qty": 1, "price": price}] if price is not None else [],
                 url=f"https://www.lcsc.com/product-detail/{code}.html",
                 jlcpcb_basic=bool(c.get("is_basic")), jlcpcb_preferred=bool(c.get("is_preferred")))


def lcsc_search(query: str, package: str | None = None, basic_only: bool = False,
                in_stock: bool = False, limit: int = 20) -> list[dict]:
    rows: list[dict] = []
    passive = parse_passive(query)
    if passive:
        kind, value, pkg = passive
        params = {"capacitance" if kind == "capacitors" else "resistance": f"{value:.6g}"}
        if package or pkg:
            params["package"] = package or pkg
        try:
            listed = _http(f"{JLCSEARCH}/{kind}/list.json?{urllib.parse.urlencode(params)}")
            rows.extend({**row, "_parametric": True} for row in listed.get(kind, []))
        except ProviderError:
            pass
    params = {"q": query, "limit": "100", "full": "true"}
    if package:
        params["package"] = package
    data = _http(f"{JLCSEARCH}/api/search?{urllib.parse.urlencode(params)}")
    rows.extend(data.get("components", []))
    out, seen = [], set()
    for c in rows:
        if c.get("lcsc") in seen:
            continue
        seen.add(c.get("lcsc"))
        p = _jlc_row(c)
        p["_parametric"] = bool(c.get("_parametric"))
        if basic_only and not (p["jlcpcb_basic"] or c.get("is_preferred")):
            continue
        # The parametric lists carry no stock for basic parts (JLCPCB keeps them stocked).
        known_empty = p["stock"] is not None and p["stock"] <= 0 and not c.get("in_stock")
        if in_stock and (known_empty or (p["stock"] is None and not (p["jlcpcb_basic"] or c.get("in_stock")))):
            continue
        out.append(p)
    # Basic and preferred parts first (no JLCPCB feeder fee), then the best stocked.
    want = package or (passive[2] if passive else None)
    out.sort(key=lambda p: (not p["_parametric"], bool(want) and p["package"] != want, not p["jlcpcb_basic"],
                            not p.get("jlcpcb_preferred"), -(p["stock"] or 0)))
    for p in out:
        p.pop("_parametric", None)
    return out[:limit]


def lcsc_part(code: str) -> dict:
    code = _lcsc_code(code)
    data = _http(f"{LCSC_DETAIL}?{urllib.parse.urlencode({'productCode': code})}")
    r = data.get("result") or {}
    if not r:
        raise ToolInputError(f"LCSC has no part {code}.", remedy="Check the number (C followed by digits).")
    breaks = [{"qty": int(b.get("ladder") or 0), "price": _num(b.get("usdPrice") or b.get("productPrice"))}
              for b in r.get("productPriceList") or []]
    basic = None
    try:
        hits = _http(f"{JLCSEARCH}/api/search?{urllib.parse.urlencode({'q': code, 'limit': '1'})}")
        for c in hits.get("components", []):
            if _lcsc_code(c.get("lcsc")) == code:
                basic = bool(c.get("is_basic"))
    except ProviderError:
        pass
    return _part(provider="lcsc", part_number=code, mpn=r.get("productModel") or "",
                 manufacturer=r.get("brandNameEn") or "", description=r.get("productIntroEn") or
                 r.get("productNameEn") or "", package=r.get("encapStandard") or "",
                 stock=r.get("stockNumber"), moq=r.get("minBuyNumber"), price_breaks=breaks,
                 datasheet=r.get("pdfUrl") or "", url=f"https://www.lcsc.com/product-detail/{code}.html",
                 category=r.get("catalogName") or "", jlcpcb_basic=basic)


# --- Octopart (Nexar) ----------------------------------------------------------

_NEXAR_QUERY = """
query Search($q: String!, $limit: Int!) {
  supSearch(q: $q, limit: $limit) {
    results { part {
      mpn manufacturer { name } shortDescription octopartUrl totalAvail
      bestDatasheet { url }
      specs { attribute { shortname } displayValue }
      sellers(authorizedOnly: true) { company { name } offers {
        sku inventoryLevel moq clickUrl prices { quantity price currency } } }
    } }
  }
}"""


def _nexar_token() -> str:
    cached = _TOKENS.get("nexar")
    if cached and cached[0] > time.time() + 60:
        return cached[1]
    cid = _env("KICAD_MCP_NEXAR_CLIENT_ID", "NEXAR_CLIENT_ID")
    secret = _env("KICAD_MCP_NEXAR_CLIENT_SECRET", "NEXAR_CLIENT_SECRET")
    if not (cid and secret):
        raise ProviderError("Octopart (Nexar) is not configured.", remedy=REMEDY["octopart"])
    body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cid,
                                   "client_secret": secret, "scope": "supply.domain"}).encode()
    data = _http(NEXAR_TOKEN, body, {"Content-Type": "application/x-www-form-urlencoded"}, method="TOKEN")
    _TOKENS["nexar"] = (time.time() + float(data.get("expires_in", 3600)), data["access_token"])
    return data["access_token"]


def octopart_search(query: str, limit: int = 10) -> list[dict]:
    token = _nexar_token()
    body = json.dumps({"query": _NEXAR_QUERY, "variables": {"q": query, "limit": int(limit)}}).encode()
    data = _http(NEXAR_API, body, {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    if data.get("errors"):
        raise ProviderError("Nexar: " + "; ".join(e.get("message", "") for e in data["errors"])[:400])
    out = []
    for res in ((data.get("data") or {}).get("supSearch") or {}).get("results") or []:
        part = res.get("part") or {}
        offers = []
        for seller in part.get("sellers") or []:
            for o in seller.get("offers") or []:
                prices = [{"qty": int(p["quantity"]), "price": _num(p["price"]), "currency": p.get("currency")}
                          for p in o.get("prices") or [] if p.get("currency") in (None, "USD", "EUR")]
                offers.append({"seller": (seller.get("company") or {}).get("name", ""), "sku": o.get("sku", ""),
                               "stock": o.get("inventoryLevel"), "moq": o.get("moq"), "url": o.get("clickUrl", ""),
                               "price_breaks": prices})
        specs = {s["attribute"]["shortname"]: s["displayValue"] for s in part.get("specs") or []
                 if s.get("attribute")}
        currencies = ("USD", "EUR")
        quotes = []
        for currency in currencies:
            for offer in offers:
                breaks = [p for p in offer["price_breaks"]
                          if (p["currency"] or "USD") == currency and p["price"] is not None]
                if breaks:
                    quotes.append({**offer, "price_breaks": breaks, "currency": currency})
            if quotes:
                break
        best = min(quotes, key=lambda o: unit_price(o, 1), default=None)
        out.append(_part(provider="octopart", part_number=part.get("mpn", ""), mpn=part.get("mpn", ""),
                         manufacturer=(part.get("manufacturer") or {}).get("name", ""),
                         description=part.get("shortDescription") or "", stock=part.get("totalAvail"),
                         package=specs.get("case_package") or specs.get("package") or "",
                         datasheet=(part.get("bestDatasheet") or {}).get("url", ""),
                         url=part.get("octopartUrl") or "", lifecycle=specs.get("lifecyclestatus", ""),
                         price_breaks=best["price_breaks"] if best else [],
                         currency=best["currency"] if best else None, offers=offers[:25]))
    return out


# --- Mouser ------------------------------------------------------------------------


def _mouser_key() -> str:
    key = _env("KICAD_MCP_MOUSER_API_KEY", "MOUSER_API_KEY")
    if not key:
        raise ProviderError("Mouser is not configured.", remedy=REMEDY["mouser"])
    return key


def _mouser_parts(data: dict) -> list[dict]:
    if data.get("Errors"):
        raise ProviderError("Mouser: " + "; ".join(e.get("Message", "") for e in data["Errors"])[:400])
    out = []
    for p in (data.get("SearchResults") or {}).get("Parts") or []:
        breaks = [{"qty": int(b.get("Quantity") or 0), "price": _num(b.get("Price")), "currency": b.get("Currency")}
                  for b in p.get("PriceBreaks") or []]
        stock = _num(p.get("AvailabilityInStock"))
        if stock is None:
            stock = _num((p.get("Availability") or "").split(" ")[0])
        out.append(_part(provider="mouser", part_number=p.get("MouserPartNumber", ""),
                         mpn=p.get("ManufacturerPartNumber", ""), manufacturer=p.get("Manufacturer", ""),
                         description=p.get("Description", ""), stock=int(stock) if stock is not None else None,
                         moq=_num(p.get("Min")), price_breaks=breaks,
                         currency=breaks[0]["currency"] if breaks else "USD",
                         datasheet=p.get("DataSheetUrl", ""), url=p.get("ProductDetailUrl", ""),
                         lifecycle=p.get("LifecycleStatus") or "", lead_time=p.get("LeadTime", "")))
    return out


def mouser_search(query: str, limit: int = 10) -> list[dict]:
    body = json.dumps({"SearchByKeywordRequest": {"keyword": query, "records": int(limit), "startingRecord": 0,
                                                  "searchOptions": "", "searchWithYourSignUpLanguage": ""}}).encode()
    url = f"{MOUSER_API}/keyword?{urllib.parse.urlencode({'apiKey': _mouser_key()})}"
    return _mouser_parts(_http(url, body, {"Content-Type": "application/json"}))


def mouser_part(number: str) -> list[dict]:
    body = json.dumps({"SearchByPartRequest": {"mouserPartNumber": number, "partSearchOptions": "Exact"}}).encode()
    url = f"{MOUSER_API}/partnumber?{urllib.parse.urlencode({'apiKey': _mouser_key()})}"
    return _mouser_parts(_http(url, body, {"Content-Type": "application/json"}))


# --- Digi-Key ------------------------------------------------------------------------


def _digikey_headers() -> dict:
    cid = _env("KICAD_MCP_DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_ID")
    secret = _env("KICAD_MCP_DIGIKEY_CLIENT_SECRET", "DIGIKEY_CLIENT_SECRET")
    if not (cid and secret):
        raise ProviderError("Digi-Key is not configured.", remedy=REMEDY["digikey"])
    cached = _TOKENS.get("digikey")
    if not cached or cached[0] < time.time() + 60:
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cid,
                                       "client_secret": secret}).encode()
        data = _http(DIGIKEY_TOKEN, body, {"Content-Type": "application/x-www-form-urlencoded"}, method="TOKEN")
        cached = (time.time() + float(data.get("expires_in", 600)), data["access_token"])
        _TOKENS["digikey"] = cached
    return {"Authorization": f"Bearer {cached[1]}", "X-DIGIKEY-Client-Id": cid,
            "X-DIGIKEY-Locale-Currency": os.environ.get("KICAD_MCP_DIGIKEY_CURRENCY", "USD"),
            "Content-Type": "application/json"}


def _digikey_part(p: dict) -> dict:
    variations = p.get("ProductVariations") or []
    best = variations[0] if variations else {}
    breaks = [{"qty": int(b.get("BreakQuantity") or 0), "price": _num(b.get("UnitPrice"))}
              for b in best.get("StandardPricing") or []]
    if not breaks and p.get("UnitPrice") is not None:
        breaks = [{"qty": 1, "price": _num(p.get("UnitPrice"))}]
    return _part(provider="digikey", part_number=best.get("DigiKeyProductNumber", ""),
                 mpn=p.get("ManufacturerProductNumber", ""),
                 manufacturer=(p.get("Manufacturer") or {}).get("Name", ""),
                 description=(p.get("Description") or {}).get("ProductDescription", ""),
                 stock=p.get("QuantityAvailable"), moq=best.get("MinimumOrderQuantity"), price_breaks=breaks,
                 datasheet=p.get("DatasheetUrl", ""), url=p.get("ProductUrl", ""),
                 lifecycle=(p.get("ProductStatus") or {}).get("Status", ""))


def digikey_search(query: str, limit: int = 10) -> list[dict]:
    body = json.dumps({"Keywords": query, "Limit": int(limit), "Offset": 0}).encode()
    data = _http(f"{DIGIKEY_API}/keyword", body, _digikey_headers())
    return [_digikey_part(p) for p in data.get("Products") or []]


# --- front doors ---------------------------------------------------------------------


def search(query: str, provider: str = "lcsc", package: str | None = None, basic_only: bool = False,
           in_stock: bool = False, limit: int = 10) -> dict:
    if not query or not query.strip():
        raise ToolInputError("Say what to look for: a value and package, an MPN, a description.")
    chosen = [p for p in PROVIDERS if configured()[p]] if provider == "all" else [provider]
    for p in chosen:
        if p not in PROVIDERS:
            raise ToolInputError(f"Unknown provider {p!r}.", remedy="Use lcsc, octopart, mouser, digikey or all.")
    results, errors = [], {}
    for p in chosen:
        try:
            if p == "lcsc":
                found = lcsc_search(query, package, basic_only, in_stock, limit)
            elif p == "octopart":
                found = octopart_search(query, limit)
            elif p == "mouser":
                found = mouser_search(query, limit)
            else:
                found = digikey_search(query, limit)
            if in_stock and p != "lcsc":
                found = [f for f in found if (f["stock"] or 0) > 0]
            results.extend(found)
        except KicadMcpError as exc:
            if provider != "all":
                raise
            errors[p] = exc.message
    out = {"query": query, "providers": chosen, "count": len(results), "parts": results}
    if errors:
        out["errors"] = errors
    not_set = [p for p, ok in configured().items() if not ok]
    if provider == "all" and not_set:
        out["not_configured"] = {p: REMEDY[p] for p in not_set}
    return out


def get_part(number: str, provider: str | None = None) -> dict:
    """Offers for one part: an LCSC number (C25804) goes to LCSC, anything else to the configured MPN providers."""
    number = number.strip()
    if provider is None:
        provider = "lcsc" if re.fullmatch(r"[Cc]\d+", number) else "all"
    if provider == "lcsc":
        return {"part_number": number, "parts": [lcsc_part(number)]}
    chosen = [p for p in ("octopart", "mouser", "digikey") if configured()[p]] if provider == "all" else [provider]
    if not chosen:
        found = lcsc_search(number, limit=5)
        exact = [f for f in found if f["mpn"].lower() == number.lower()] or found
        return {"part_number": number, "parts": exact,
                "note": "Only LCSC is configured; it was searched for this MPN. "
                        "Octopart, Mouser or Digi-Key give every distributor: " + REMEDY["octopart"]}
    parts, errors = [], {}
    for p in chosen:
        try:
            if p == "mouser":
                found = mouser_part(number)
            elif p == "octopart":
                found = octopart_search(number, 5)
            else:
                found = digikey_search(number, 5)
            exact = [f for f in found if f["mpn"].lower() == number.lower()]
            parts.extend(exact or found[:3])
        except KicadMcpError as exc:
            errors[p] = exc.message
    out = {"part_number": number, "parts": parts}
    if errors:
        out["errors"] = errors
    return out


def price_bom(lines: list[dict], boards: int = 1, provider: str = "auto") -> dict:
    """Cost and availability of BOM lines for `boards` boards.

    A line with an LCSC number is priced at LCSC; one with an MPN at the first
    configured MPN provider (Octopart, Mouser, Digi-Key) with stock for it.
    """
    priced, missing, short = [], [], []
    totals: dict[str, float] = {}
    for line in lines:
        need = line["quantity"] * boards
        lcsc = line.get("lcsc") or ""
        mpn = line.get("mpn") or ""
        part, source, err = None, None, None
        try:
            if lcsc and provider in ("auto", "lcsc"):
                part, source = lcsc_part(lcsc), "lcsc"
            elif mpn and provider != "lcsc":
                found = get_part(mpn, None if provider == "auto" else provider)["parts"]
                stocked = [f for f in found if (f.get("stock") or 0) >= need] or found
                if stocked:
                    quotes = [(unit_price(f, max(need, int(f.get("moq") or 0))), f)
                              for f in stocked]
                    priced_quotes = [(price, f) for price, f in quotes if price is not None]
                    part = stocked[0]
                    if priced_quotes:
                        currency = priced_quotes[0][1].get("currency") or "USD"
                        part = min(((price, f) for price, f in priced_quotes
                                    if (f.get("currency") or "USD") == currency),
                                   key=lambda quote: quote[0])[1]
                    source = part["provider"]
        except KicadMcpError as exc:
            err = exc.message
        row = {"references": line["references"], "value": line["value"], "footprint": line["footprint"],
               "quantity_per_board": line["quantity"], "quantity": need, "lcsc": lcsc, "mpn": mpn}
        if part is None:
            row["status"] = "no part number" if not (lcsc or mpn) else f"not found{': ' + err if err else ''}"
            missing.append(row)
            continue
        each = unit_price(part, max(need, int(part.get("moq") or 0)))
        buy = max(need, int(part.get("moq") or 0))
        row.update({"source": source, "part_number": part["part_number"], "manufacturer": part["manufacturer"],
                    "stock": part["stock"], "moq": part.get("moq"), "unit_price": each,
                    "buy": buy, "extended": round(each * buy, 4) if each is not None else None,
                    "jlcpcb_basic": part.get("jlcpcb_basic"), "datasheet": part.get("datasheet")})
        currency = part.get("currency") or "USD"
        row["currency"] = currency
        if part["stock"] is not None and part["stock"] < need:
            row["status"] = "short"
            short.append(row)
        else:
            row["status"] = "ok"
        if row["extended"] is not None:
            totals[currency] = totals.get(currency, 0.0) + row["extended"]
        priced.append(row)
    extended_parts = [r for r in priced if r.get("jlcpcb_basic") is False]
    currency = next(iter(totals), "USD") if len(totals) <= 1 else None
    total = totals.get(currency, 0.0) if currency is not None else None
    return {"boards": boards, "currency": currency, "total": round(total, 2) if total is not None else None,
            "per_board": round(total / boards, 4) if boards and total is not None else None,
            "totals_by_currency": {code: round(amount, 2) for code, amount in totals.items()},
            "lines_priced": len(priced), "lines_missing": len(missing), "lines_short": len(short),
            "jlcpcb_extended_parts": len(extended_parts),
            "lines": priced, "missing": missing, "short": [r["references"] for r in short]}
