"""Pin tables read from datasheet PDFs, and how they compare with a symbol and a footprint.

A pin table is found by its header: a cell that names pins ("Pin name", "Pad
name", "Name", "Symbol", "Signal") over a column of names, beside aligned
columns of pin numbers, each under a header cell of its own. One number
column is one pinout: datasheets for several packages print a column per
package (the package name often rotated above it), or a table per package
under a caption that names it. Tables continued over pages are joined.

Names compare as sets of alternatives, so a symbol's "DO/IO_{1}" agrees with
a datasheet's "DO (IO1)", and "~{CS}" with "/CS" or "CS#".
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import statistics
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import access
from .errors import ToolInputError
from .pdf import reader

#: Bump when what `pinouts` returns changes: older cached readings are ignored.
READING_VERSION = 9
MAX_BYTES = 50 * 1024 * 1024
TIMEOUT = 60

NAME_HEADER = re.compile(
    r"^(?:(?:pin|pad|ball|terminal|signal|lead)s?\s*(?:/\s*(?:pin|pad|ball)\s*)?)?"
    r"(?:name|symbol|signal|mnemonic)s?$", re.I)
#: One pin number: 1 to 4 digits, or a BGA ball (JEDEC rows skip I, O, Q, S, X, Z).
NUMBER = re.compile(r"^(?:\d{1,4}|[A-HJ-NPRT-WY][1-9]\d?|[AB][A-HJ-NPRT-WY][1-9]\d?)$")
ABSENT = {"-", "–", "—", "−", "‒", "N/A", "n/a"}
FOOTNOTE = re.compile(r"^\(\d{1,2}\)$|^\d$")
#: A header over a column of pin numbers (a package name also is one); not "Min", "Max", "Value".
NUMBER_HEADER = re.compile(r"\b(?:pins?|pads?|balls?|terminals?|leads?|no\.?|nos\.?|numbers?|num\.?)(?:\b|$)|#", re.I)
#: Somewhere in a pin table's header, label or caption: what it is a table of.
PINNY = re.compile(r"\b(?:pins?|pads?|balls?|terminals?|leads?|pinout)\b|pin/|/ball", re.I)
CAPTION = re.compile(r"table|pin|pad|ball|terminal|package|description|assignment|configuration|function", re.I)
PACKAGE = re.compile(
    r"\b[A-Z]{0,3}(?:SOIC|SOP|SSOP|TSSOP|MSOP|QSOP|DIP|QFN|DFN|SON|SO|LQFP|TQFP|QFP|BGA|CSP|LGA|SOT|SC70|TO)"
    r"[-\s]?\d*(?:\+\d+)?\b", re.I)

#: Package families that are the same pinout under different names.
FAMILIES = [{"SOIC", "SOP", "SO", "SOIC-W", "SOP-W"}, {"SON", "WSON", "USON", "VSON", "DFN", "WDFN", "UDFN", "XSON"},
            {"QFN", "VQFN", "WQFN", "UQFN", "MLF", "HVQFN"}, {"LQFP", "TQFP", "QFP", "HTQFP"},
            {"BGA", "TFBGA", "UFBGA", "LFBGA", "FBGA", "VFBGA", "WFBGA"}, {"TSSOP", "HTSSOP"},
            {"MSOP", "VSSOP", "HVSSOP"}, {"SSOP", "QSOP"}, {"DIP", "PDIP"}, {"SOT", "SOT23", "SC70"},
            {"WLCSP", "CSP", "DSBGA"}]

ALIASES = {"SCLK": "CLK", "SCK": "CLK", "VSS": "GND", "GROUND": "GND", "VDD": "VCC", "DNU": "NC", "DNC": "NC", "NIC": "NC",
           "PAD": "EP", "EPAD": "EP", "TAB": "EP"}


@dataclass
class Row:
    number: str
    name: str


@dataclass
class Pinout:
    label: str            # the package (or column header) this pinout is for
    caption: str          # the table's caption, "(continued)" dropped
    pages: list[int]
    pins: list[Row] = field(default_factory=list)

    def summary(self) -> dict:
        return {"label": self.label, "caption": self.caption, "pages": self.pages, "pin_count": len(self.pins)}


# --- names ---------------------------------------------------------------


def _alternatives(name: str) -> set[str]:
    s = re.sub(r"[_^]\{([^}]*)\}", r"\1", name)          # IO_{1} -> IO1
    s = re.sub(r"~\{([^}]*)\}", r"\1", s)                 # ~{CS} -> CS
    s = s.upper().replace("N/C", "NC").replace("N.C.", "NC")
    s = re.sub(r"\b(?:EXPOSED|THERMAL)\s+PAD(?:DLE)?\b|\bE-PAD\b", "EP", s)
    s = re.sub(r"\(\d{1,2}\)", " ", s)                   # footnote marks
    s = re.sub(r"[#!*~{}]", "", s)
    out: set[str] = set()
    for token in re.split(r"[\s/(),;]+", s):
        if not token or token in ("OR", "AND"):
            continue
        out.add(token)
        if re.fullmatch(r"[A-Z]\w*-[A-Z]\w*", token):      # PC14-OSC32_IN: either name
            out.update(token.split("-"))
    whole = re.sub(r"[\s/(),;]+", "", s)
    if whole:
        out.add(whole)
    return {ALIASES.get(t, t) for t in out}


def names_agree(a: str, b: str) -> bool:
    """Do a symbol's pin name and a datasheet's name the same pin? Either may list alternatives."""
    return bool(_alternatives(a) & _alternatives(b))


def _is_nc(name: str) -> bool:
    return "NC" in _alternatives(name)


# --- cells --------------------------------------------------------------


def _cell(text: str) -> list[str] | None:
    """The pin numbers a table cell holds: [] for a dash (not in this package), None if it holds no numbers."""
    s = text.strip()
    if s in ABSENT:
        return []
    out: list[str] = []
    for part in re.split(r"\s*,\s*|\s+", s):
        m = re.fullmatch(r"(\d{1,4})\s*[-–]\s*(\d{1,4})", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if not a < b <= a + 200:
                return None
            out.extend(str(n) for n in range(a, b + 1))
        elif NUMBER.fullmatch(part):
            out.append(part)
        else:
            return None
    return out or None


# --- tables ---------------------------------------------------------------


def _lines(texts: list) -> list[list]:
    """Horizontal texts grouped by baseline, top to bottom."""
    out: list[list] = []
    for t in sorted(texts, key=lambda t: t.y):
        if out and abs(out[-1][0].y - t.y) < 1.0:
            out[-1].append(t)
        else:
            out.append([t])
    return out


def _cx(t) -> float:
    return t.center[0]


def _header_cells(page, h) -> list:
    """What else is printed on the header row of `h`'s table: the cells either side, rotated package names."""
    cells = []
    for t in page.texts:
        if t is h or FOOTNOTE.fullmatch(t.text) or t.text.lower().startswith("table") or t.length > 45:
            continue
        if t.angle == 0:
            if h.y - 10 <= t.y <= h.y + 3.5:
                cells.append(t)
        else:
            x0, y0, x1, y1 = t.box
            if y1 >= h.y - 30 and y0 <= h.y + 3.5 and y1 <= h.y + 25:   # rotated names hang below the line
                cells.append(t)
    return cells


def _caption(page, h) -> str:
    best = None
    for t in page.texts:
        if t.angle == 0 and h.y - 45 <= t.y < h.y - 1 and len(t.text) > 8 and CAPTION.search(t.text) \
                and not NAME_HEADER.fullmatch(t.text.strip()):
            if best is None or t.y > best.y:
                best = t
    text = best.text if best else ""
    return re.sub(r"\s*\((?:continued|cont(?:inued)?\.?)\)\s*$", "", text, flags=re.I).strip()


def _joined(texts: list) -> str:
    """Texts of one cell in reading order; a subscript (V + SS) joins its letter without a space."""
    lines: list[list] = []
    for t in sorted(texts, key=lambda t: t.y):
        if lines and abs(lines[-1][0].y - t.y) < 1.0:
            lines[-1].append(t)
        else:
            lines.append([t])
    words = []
    for line in lines:
        prev = None
        for t in sorted(line, key=lambda t: t.x):
            if prev is not None and t.x - prev.end[0] < 0.3 * min(t.size, prev.size):
                words[-1] += t.text
            else:
                words.append(t.text)
            prev = t
    return " ".join(" ".join(words).split())


def _packages(text: str) -> list[str]:
    return [m.group(0).strip() for m in PACKAGE.finditer(text)]


def _page_tables(page) -> list[tuple[str, str, list[Row]]]:
    """(label, caption, rows) for each number column of each pin table on one page."""
    flat = [t for t in page.texts if t.angle == 0]
    headers = sorted((t for t in flat if NAME_HEADER.fullmatch(t.text.strip())), key=lambda t: t.y)
    out = []
    for i, h in enumerate(headers):
        below = [g.y for g in headers[i + 1:] if g.y > h.y + 5]
        end = below[0] - 1 if below else page.height
        cells = _header_cells(page, h)
        hc = _cx(h)
        left = [_cx(c) for c in cells if _cx(c) < hc - 4]
        right = [_cx(c) for c in cells if _cx(c) > hc + 4]
        lo = (max(left) + hc) / 2 if left else hc - 25
        hi = (min(right) + hc) / 2 if right else hc + 40
        body = [t for t in flat if h.y + 1 < t.y < end]

        def in_name(t, lo=lo, hi=hi):
            return lo - 5 <= t.x < hi

        # Number columns: aligned number cells outside the name column, under a header cell.
        columns: list[list] = []
        for t in sorted((t for t in body if not in_name(t) and _cell(t.text) is not None), key=_cx):
            if columns and abs(_cx(columns[-1][-1]) - _cx(t)) < 3:
                columns[-1].append(t)
            else:
                columns.append([t])
        kept = []
        for col in columns:
            if len(col) < 3 or not any(_cell(t.text) for t in col):
                continue  # a pinout needs three rows, but over pages: a page may hold one pin and dashes
            cc = statistics.median(_cx(t) for t in col)
            over = [c for c in cells if abs(_cx(c) - cc) < 6 and c.box[1] < h.y + 3.5]
            if not over:
                continue
            labels = [c for c in over if _packages(c.text)] or [c for c in over if NUMBER_HEADER.search(c.text)]
            if not labels:
                continue  # numbers under "Min", "Max", "Value": an electrical table
            # A column holds pin numbers or BGA balls, not both: a drawn pin name ("P4") beside it is neither.
            balls = sum(1 for t in col if any(ch.isalpha() for ch in t.text))
            col = [t for t in col if not _cell(t.text) or
                   any(ch.isalpha() for ch in t.text) == (balls * 2 > len(col))]
            kept.append((cc, col, " ".join(c.text for c in sorted(labels, key=lambda c: c.box[1]))))
        if not kept:
            continue

        anchors = sorted({round(t.y, 1) for _, col, _ in kept for t in col})
        merged: list[float] = []
        for y in anchors:
            if not merged or y - merged[-1] > 1.0:
                merged.append(y)
        gaps = [b - a for a, b in zip(merged, merged[1:])]
        step = statistics.median(gaps) if gaps else 6.0
        names = [t for t in body if in_name(t) and not FOOTNOTE.fullmatch(t.text)]
        rows_by_anchor = []
        for k, y in enumerate(merged):
            top = (merged[k - 1] + y) / 2 if k else max(h.y + 1, y - step / 2)
            bottom = (y + merged[k + 1]) / 2 if k + 1 < len(merged) else y + step / 2
            name = _joined([t for t in names if top <= t.y < bottom])
            rows_by_anchor.append((y, re.sub(r"(?<=\w)- (?=[A-Z])", "-", name)))   # PC14- / OSC32_IN
        named = [n for _, n in rows_by_anchor if n]
        if not named or sum(1 for n in named if _cell(n) is not None) * 2 > len(named):
            continue  # the "name" column holds numbers: a group header, not this table's names
        caption = _caption(page, h)
        for _, col, label in kept:
            context = f"{h.text} {label} {caption}"
            if not PINNY.search(context) and not _packages(context):
                continue  # a register's bits, a command list: names with numbers, but no pins
            rows: list[Row] = []
            for t in col:
                name = next((n for y, n in rows_by_anchor if abs(y - t.y) < 1.0), "")
                if name:
                    rows.extend(Row(num, name) for num in _cell(t.text) or [])
            if rows:
                out.append((label, caption, rows))
    return out


def _label(column: str, caption: str) -> str:
    found = _packages(column)
    if found:
        return " ".join(found)
    return " ".join(_packages(caption)) or column or caption or "pin table"


def read_pinouts(path: Path, pages: list[int] | None = None) -> list[Pinout]:
    """Each page's tables; a table for the same package on the next page, with other pins, continues it."""
    found: list[Pinout] = []
    for page in reader.read(path, pages):
        for column, caption, rows in _page_tables(page):
            label = _label(column, caption)
            numbers = {r.number for r in rows}
            p = next((p for p in reversed(found) if p.label == label and p.pages[-1] in (page.number - 1, page.number)
                      and not numbers & {r.number for r in p.pins}), None)
            if p is None:
                p = Pinout(label, caption, [])
                found.append(p)
            if page.number not in p.pages:
                p.pages.append(page.number)
            p.caption = p.caption or caption
            p.pins.extend(rows)
    return [p for p in found if len(p.pins) >= 3]


def _cache() -> Path:
    from .symbols import _cache_dir
    d = _cache_dir() / "datasheets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def pinouts(path: str | Path, pages: list[int] | None = None) -> list[Pinout]:
    """Every pinout in the PDF's pin tables, cached by the file's contents."""
    path = Path(path).expanduser()
    data = path.read_bytes()
    if b"%PDF" not in data[:1024]:
        raise ToolInputError(f"{path.name} is not a PDF.",
                             remedy="Pass the datasheet's PDF (a file, or the link to the PDF itself).")
    key = hashlib.sha256(data).hexdigest()[:32] + ("" if not pages else "-" + "_".join(map(str, sorted(pages))))
    cached = _cache() / f"{key}.json"
    try:
        raw = json.loads(cached.read_text(encoding="utf-8"))
        if raw.get("version") == READING_VERSION:
            return [Pinout(p["label"], p["caption"], p["pages"], [Row(**r) for r in p["pins"]])
                    for p in raw["pinouts"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    out = read_pinouts(path, pages)
    try:
        cached.write_text(json.dumps({"version": READING_VERSION, "pinouts": [asdict(p) for p in out]}),
                          encoding="utf-8")
    except OSError:
        pass
    return out


# --- fetching -----------------------------------------------------------


def check_url(url: str) -> None:
    """Refuse what a datasheet link may not be: anything but http(s), and over HTTP/SSE a non-public address."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ToolInputError(f"{url!r} is not an http(s) link.",
                             remedy="Pass the datasheet as a PDF file path or an http(s) link.")
    if access.POLICY.local:
        return
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as exc:
        raise ToolInputError(f"Cannot resolve {parts.hostname}: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise ToolInputError(f"{parts.hostname} is not a public address ({ip}): this server does not "
                                 "fetch from private networks for remote clients.",
                                 remedy="Pass a public link to the PDF, or a PDF inside the server's folders.")


class _Checked(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str) -> Path:
    """The PDF behind `url`, from the cache when it was fetched before."""
    check_url(url)
    target = _cache() / (hashlib.sha256(url.encode()).hexdigest()[:32] + ".pdf")
    if target.is_file() and target.stat().st_size:
        return target
    opener = urllib.request.build_opener(_Checked)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (kicad-mcp datasheet check)",
                                               "Accept": "application/pdf,*/*"})
    host = urllib.parse.urlparse(url).netloc
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            data = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ToolInputError(f"{host} answered {exc.code} for the datasheet.",
                             remedy="Download the PDF in a browser and pass the file as `datasheet`.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ToolInputError(f"Could not fetch the datasheet from {host}: {exc}",
                             remedy="Check the link and the connection, or pass a downloaded PDF.") from exc
    if len(data) > MAX_BYTES:
        raise ToolInputError(f"The datasheet at {host} is over {MAX_BYTES // 2 ** 20} MB.",
                             remedy="Pass the PDF as a file, with `pages` for the pin table's pages.")
    if b"%PDF" not in data[:1024]:
        raise ToolInputError(f"The link at {host} gives a web page, not a PDF.",
                             remedy="Pass the link to the PDF itself, or download it and pass the file.")
    target.write_bytes(data)
    return target


# --- comparing -----------------------------------------------------------


def _family(text: str) -> set[str]:
    words = {w.upper() for w in re.findall(r"[A-Za-z]+", text)}
    out: set[str] = set()
    for fam in FAMILIES:
        if words & fam:
            out |= fam
    return out


def footprint_family(footprint: str) -> set[str]:
    """The package family a footprint's name says (SOIC-8_... -> SOIC, SOP, SO): empty for a connector."""
    return _family(footprint.split(":")[-1].split("_")[0])


def same_package(footprint: str, pinout: Pinout) -> bool:
    """Is `pinout` for the footprint's package family (SOIC = SOP, WSON = DFN, ...)?"""
    return bool(footprint_family(footprint) & _family(f"{pinout.label} {pinout.caption}"))


def choose(found: list[Pinout], symbol: list[tuple[str, str]], package: str | None = None,
           footprint: str | None = None, pads: list[str] | None = None) -> Pinout | None:
    """The pinout to compare with: named by `package`, else of the footprint's family and size, else the best fit."""
    if not found:
        return None
    if package:
        want = re.sub(r"[^A-Z0-9]", "", package.upper())
        found = [p for p in found if want in re.sub(r"[^A-Z0-9]", "", f"{p.label} {p.caption}".upper())]
        if not found:
            raise ToolInputError(f"No pin table in the datasheet is for package {package!r}.",
                                 remedy="Leave out `package`, or use one of the labels in the result's pinouts.")
    names = dict(symbol)

    counts = {len(names), len(set(pads or ()))} - {0}

    def fit(p: Pinout):
        agree = sum(1 for r in p.pins if r.number in names and names_agree(names[r.number], r.name))
        size = len({r.number for r in p.pins})
        near = any(abs(size - n) <= 1 for n in counts)      # an exposed pad more or less
        same_family = bool(footprint) and same_package(footprint, p)
        return same_family and near, agree, near, same_family, -min(abs(size - n) for n in counts or {size})

    return max(found, key=fit)


def compare(symbol: list[tuple[str, str]], pinout: Pinout, pads: list[str] | None) -> dict:
    """What differs between a symbol's pins (and footprint's pads) and one datasheet pinout."""
    sym: dict[str, str] = {}
    for number, name in symbol:
        sym.setdefault(number, name)
    ds: dict[str, str] = {}
    for r in pinout.pins:
        ds.setdefault(r.number, r.name)

    def key(n):
        return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", n)]

    differences: list[dict] = []
    notes: list[str] = []
    wrong = sorted((n for n in sym.keys() & ds.keys() if not names_agree(sym[n], ds[n])), key=key)
    swapped: dict[str, str] = {}
    for a in wrong:
        for b in wrong:
            if a != b and a not in swapped and b not in swapped \
                    and names_agree(sym[a], ds[b]) and names_agree(sym[b], ds[a]):
                swapped[a], swapped[b] = b, a
    for n in wrong:
        row = {"pin": n, "issue": "swapped" if n in swapped else "name_differs", "symbol": sym[n], "datasheet": ds[n]}
        if n in swapped:
            row["swapped_with"] = swapped[n]
        differences.append(row)
    omitted = sorted((n for n in ds.keys() - sym.keys() if _is_nc(ds[n])), key=key)
    for n in sorted(ds.keys() - sym.keys(), key=key):
        if n not in omitted:
            differences.append({"pin": n, "issue": "missing_in_symbol", "symbol": None, "datasheet": ds[n]})
    if omitted:
        notes.append(f"Pins {', '.join(omitted)} are unconnected in the datasheet and absent from the symbol.")
    for n in sorted(sym.keys() - ds.keys(), key=key):
        differences.append({"pin": n, "issue": "not_in_datasheet", "symbol": sym[n], "datasheet": None})
    if pads is not None:
        have = set(pads)
        for n in sorted(ds.keys() - have, key=key):
            differences.append({"pin": n, "issue": "no_pad", "symbol": sym.get(n), "datasheet": ds[n]})
        for n in sorted(have - ds.keys(), key=key):
            differences.append({"pin": n, "issue": "pad_not_in_datasheet", "symbol": sym.get(n), "datasheet": None})
    return {
        "verdict": "differs" if differences else "match",
        "counts": {"matched": len(sym.keys() & ds.keys()) - len(wrong), "symbol_pins": len(sym),
                   "datasheet_pins": len(ds), **({"pads": len(set(pads))} if pads is not None else {})},
        "differences": differences,
        "notes": notes,
    }
