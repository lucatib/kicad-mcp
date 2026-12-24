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
import http.client
import io
import ipaddress
import json
import re
import socket
import statistics
import threading
import time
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
MAX_BYTES = 100 * 1024 * 1024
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
    def fetch():
        with opener.open(req, timeout=TIMEOUT) as resp:
            return resp.read(MAX_BYTES + 1), str(resp.headers.get("Content-Length") or "")
    try:
        try:
            data, length = fetch()
        except TimeoutError:                    # LCSC's server stalls now and then; the next try is answered at once
            data, length = fetch()
    except urllib.error.HTTPError as exc:
        raise ToolInputError(f"{host} answered {exc.code} for the datasheet.",
                             remedy="Download the PDF in a browser and pass the file as `datasheet`.") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise ToolInputError(f"Could not fetch the datasheet from {host}: {exc}",
                             remedy="Check the link and the connection, or pass a downloaded PDF.") from exc
    if len(data) > MAX_BYTES:
        raise ToolInputError(f"The datasheet at {host} is over {MAX_BYTES // 2 ** 20} MB.",
                             remedy="Pass the PDF as a file, with `pages` for the pin table's pages.")
    if length.isdigit() and len(data) < int(length):
        raise ToolInputError(f"The download from {host} stopped after {len(data)} of {length} bytes.",
                             remedy="Try again, or download the PDF in a browser and pass the file as `datasheet`.")
    if b"%PDF" not in data[:1024]:
        raise ToolInputError(f"The link at {host} gives a web page, not a PDF.",
                             remedy="Pass the link to the PDF itself, or download it and pass the file.")
    target.write_bytes(data)
    return target


# --- text and pictures ----------------------------------------------------

TEXT_VERSION = 9    # bump when what `_page_text` or the reader returns changes
BATCH = 10          # pages read, at most, between looks at the time and at how much text there is
MPN_PAGES = 20      # an MPN is looked for this far, besides the pages asked for
WORD_GAP = 0.15     # of the font size: letters further apart are two words
FEW_LETTERS = 80    # a page with fewer holds a heading, not values
READ_SECONDS = 40   # reading a long manual, or pages of drawings, stops after this and goes on when asked again
MAX_RENDERED = 6
UNNAMED = "\ufffd"  # a character whose font does not say what it is
PDFIUM = threading.Lock()     # pdfium reads one file at a time


def _page_count(path: Path) -> int:
    try:
        with open(path, "rb") as handle:
            if b"%PDF" not in handle.read(1024):
                raise ToolInputError(f"{path.name} is not a PDF.",
                                     remedy="Pass the datasheet's PDF (a file, or the link to the PDF itself).")
            count = len(reader.listed_pages(handle))
    except ToolInputError:
        raise
    except Exception as exc:  # noqa: BLE001 - pdfminer raises many kinds on a damaged file
        raise ToolInputError(f"{path.name} cannot be read as a PDF: {exc or type(exc).__name__}",
                             remedy="Pass an undamaged, unencrypted PDF file.") from exc
    if not count:
        raise ToolInputError(f"{path.name} has no pages that can be read: it may be damaged.",
                             remedy="Download the PDF in a browser and pass the file as `datasheet`.")
    return count


def _check_pages(path: Path, count: int, pages: list[int]) -> None:
    if wrong := [n for n in pages if not 1 <= n <= count]:
        raise ToolInputError(f"{path.name} has {count} page(s); there is no page {wrong[0]}.")


def _end(t) -> float:
    """Where a text's last letter ends: `end` counts the spaces after it too."""
    return t.x + t.stops[-1] if t.stops else t.end[0]


def _rows(texts: list) -> list[list]:
    """The lines of a page, a subscript or superscript on the line of the letter it follows."""
    once: list = []
    for t in sorted(texts, key=lambda t: (t.text, t.y, t.x)):       # bold made by drawing a text twice
        if not (once and once[-1].text == t.text and abs(once[-1].y - t.y) < 0.15 * t.size
                and abs(once[-1].x - t.x) < 0.15 * t.size):
            once.append(t)
    lines = _lines(once)
    for i, line in enumerate(lines):
        for t in list(line):
            def carries(u, t=t):
                return u.size > 1.2 * t.size and abs(u.y - t.y) < 0.6 * u.size and u.x < t.x < _end(u) + 0.3 * u.size
            if any(carries(u) for u in line):
                continue
            for other in (*lines[max(i - 1, 0):i], *lines[i + 1:i + 2]):
                if any(carries(u) for u in other):
                    line.remove(t)
                    other.append(t)
                    break
    return [line for line in lines if line]


def _page_text(page) -> str:
    """A page's lines, top to bottom: a table row stays on one line, its cells two spaces apart."""
    out = []
    for line in _rows([t for t in page.texts if t.angle == 0]):
        text, end = "", None
        for t in sorted(line, key=lambda t: t.x):
            gap = 0 if end is None else (t.x - end) / max(t.size, 0.1)
            text += ("" if gap < WORD_GAP else " " if gap < 1 else "  ") + t.text
            end = _end(t)
        out.append(text.strip())
    if turned := [t.text.strip() for t in page.texts if t.angle and t.text.strip()]:
        out.append("[text on its side] " + " | ".join(turned))
    text = re.sub(r"\(cid:\d+\)|[\ue000-\uf8ff]", UNNAMED, "\n".join(ln for ln in out if ln))
    text = re.sub(rf"(?m)(^|  ){UNNAMED}[ \xa0]*(?=[^\W\d_]{{2}})", r"\1• ", text)          # a list's mark, before a word
    text = re.sub(r" {3,}", "  ", re.sub(r"[\x00-\x08\x0b-\x1f\xa0]", " ", text))    # Infineon's spaces are \x02
    return re.sub(r"(?<=\d) \. ?(?=\d)|(?<=\b0)\. (?=\d)", ".", text)       # "7 . 12", "0. 25"; "4. 25%" may be a list's


class _Texts:
    """The text of a PDF's pages, each read when first asked for and cached by the file's contents."""

    def __init__(self, path: Path):
        self.path = path
        self.file = _cache() / f"{hashlib.sha256(path.read_bytes()).hexdigest()[:32]}-text.json"
        self.pages: dict[int, str | None] = {}
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8"))
            if raw["version"] == TEXT_VERSION:
                self.count, self.pages = raw["page_count"], {int(n): t for n, t in raw["pages"].items()}
                return
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        self.count = _page_count(path)

    def get(self, numbers: list[int]) -> dict[int, str | None]:
        """{page: text}; None for a page that cannot be read."""
        if missing := [n for n in numbers if n not in self.pages]:
            for k in range(0, len(missing), BATCH):
                batch = missing[k:k + BATCH]
                try:
                    self.pages.update({p.number: _page_text(p) for p in reader.read(self.path, batch, word_gap=WORD_GAP)})
                except Exception:  # noqa: BLE001 - one damaged page must not lose the others
                    for n in batch:
                        try:
                            self.pages[n] = _page_text(reader.read(self.path, [n], word_gap=WORD_GAP)[0])
                        except Exception:  # noqa: BLE001
                            self.pages[n] = None
            try:
                self.file.write_text(json.dumps({"version": TEXT_VERSION, "page_count": self.count,
                                                 "pages": self.pages}), encoding="utf-8")
            except OSError:
                pass
        return {n: self.pages[n] for n in numbers}


def _bare(text: str) -> str:
    return re.sub(r"[\W_]", "", text).upper()


def _find_mpn(mpn: str, texts: dict[int, str | None]) -> dict:
    # LCSC adds a bin or a packing: "SS8050(RANGE:200-350)", "TLP187(TPL,E", "BC847B,215"
    mpn = re.sub(r"\s*\([^)]*(?:\)|$)|,\d{3}$", "", mpn) or mpn
    bare = {n: _bare(t) for n, t in texts.items() if t}
    if not bare:
        return {"expected": mpn, "found": None}
    pages = [n for n, t in bare.items() if _bare(mpn) in t]
    out: dict = {"expected": mpn, "found": bool(pages)}
    if pages:
        out["pages"] = pages[:10]
    else:
        out["pages_searched"] = len(bare)
        for k in range(len(mpn) - 1, 3, -1):
            if not re.search(r"[A-Za-z]", mpn[:k]):
                break                                       # "0402": a size, not a series
            if mpn[k - 1].isalnum() and any(_bare(mpn[:k]) in t for t in bare.values()):
                out["closest"] = mpn[:k]
                break
    return out


_COMMON = re.compile(
    r"the|and|for|with|voltage|current|temperature|power|package|type|max|min|unit|test|size|parameters?|features?|date|"
    r"pages?|description|product|operating|dimensions?|data|supply|value|range|input|output|low|high|case|pin|rev(?:ision)?", re.I)


def _scrambled(text: str) -> bool:
    """Is this a long text in Latin letters without one word that every datasheet has?"""
    letters = len(re.findall(r"[^\W_]", text))
    foreign = len(re.findall(r"[^\W\d_a-zA-Z]", text))
    chinese = len(re.findall(r"[\u4e00-\u9fff]", text))         # they label a table of numbers
    return letters > 300 and foreign < 0.1 * letters and chinese < 10 and not _COMMON.search(text)


def _hits(text: str, term: str) -> tuple[int, str]:
    """How many lines hold `term` (spaces and case aside), and those lines with two either side.

    A term of up to four letters must start a word: "fT" is not in "of the".
    """
    lines, want = text.splitlines(), re.sub(r"\s", "", term)
    found = re.compile((r"(?<![A-Za-z])" if len(want) <= 4 and want.isalnum() else "")
                       + r"\s*".join(map(re.escape, want)), re.I)
    at = [i for i, ln in enumerate(lines) if found.search(ln)]
    keep = sorted({j for i in at for j in range(max(i - 2, 0), min(i + 3, len(lines)))})
    out = []
    for prev, j in zip([None, *keep], keep):
        if prev is not None and j > prev + 1:
            out.append("...")
        out.append(lines[j])
    return len(at), "\n".join(out)


def read_text(path: str | Path, pages: list[int] | None = None, search: str | None = None,
              mpn: str | None = None, max_chars: int = 20000, text: bool = True) -> dict:
    """The PDF's text by page, or the lines around `search`; whether `mpn` is in it; what could not be read."""
    path = Path(path).expanduser()
    doc = _Texts(path)
    pages = sorted(set(pages or []))
    _check_pages(path, doc.count, pages)
    wanted = pages or list(range(1, doc.count + 1))
    out: dict = {"page_count": doc.count}
    used, rows, paused, started = 0, [], [], time.monotonic()

    def batches(numbers, asked_for=True):
        """{page: text}, some pages at a time, until the time is up."""
        any_read, k, size = not asked_for, 0, 2
        while k < len(numbers):
            batch, asked = numbers[k:k + size], time.monotonic()
            if fresh := [n for n in batch if n not in doc.pages]:
                if any_read and asked - started >= READ_SECONDS:
                    if asked_for:
                        out["next_page"] = fresh[0]
                        paused.append(fresh[0])
                    return
                any_read = True
            texts = doc.get(batch)
            if fresh:                                         # slow pages a few at a time
                each = (time.monotonic() - asked) / len(fresh)
                size = max(1, min(BATCH, int(READ_SECONDS / 5 / max(each, 0.001))))
            k += len(batch)
            yield texts

    if search:
        for batch in batches(wanted):
            for n, body in batch.items():
                count, found = _hits(body or "", search)
                if not count:
                    continue
                if rows and used + len(found) > max_chars:
                    out["next_page"] = n
                    break
                rows.append({"page": n, "matches": count, "text": found[:max_chars]})
                used += len(found)
            if "next_page" in out:
                break
        out["search"], out["found"] = search, rows
    elif text:
        for batch in batches(wanted):
            for n, body in batch.items():
                if rows and used + len(body or "") > max_chars:
                    out["next_page"] = n
                    break
                row = {"page": n, "text": (body or "")[:max_chars]}
                if len(body or "") > max_chars:
                    row["truncated"] = True
                rows.append(row)
                used += len(row["text"])
            if "next_page" in out:
                break
        out["text"] = rows
    if mpn:
        for _ in batches(list(range(1, min(doc.count, MPN_PAGES) + 1)), asked_for=False):
            pass
    looked = sorted(n for n in pages or doc.pages if n in doc.pages) or pages
    seen = doc.get(looked)
    scrambled = _scrambled("\n".join(t for t in seen.values() if t))
    if mpn:
        out["mpn"] = _find_mpn(mpn, {} if scrambled else dict(sorted(doc.pages.items())))
    empty = [n for n, t in seen.items() if t is not None and not t.strip()]
    broken = [n for n, t in seen.items() if t is None]
    warnings = []
    if scrambled:
        warnings.append("The text looks scrambled: the PDF's fonts use letter codes of their own. Read the pages with `render`.")
    if paused:
        warnings.append(f"The reading stopped before page {paused[0]} of {doc.count} after {READ_SECONDS} s. "
                        "Ask again to go on: the pages already read are kept.")
    bare = [n for n, t in seen.items() if t is not None and len(_bare(t)) < FEW_LETTERS]
    pictures = len(bare) > len(empty) and len(bare) >= len(seen) / 2
    if empty:
        out["pages_without_text"] = empty
    if empty and not pictures:
        warnings.append(("No text on any page read: this looks like a scan." if len(empty) == len(seen) else
                         f"{len(empty)} page(s) hold no text (scans or drawings).") + " Look at them with `render`.")
    if broken:
        out["unreadable_pages"] = broken
        warnings.append(f"The text of {len(broken)} page(s) cannot be read. Look at them with `render`.")
    if out.get("mpn", {}).get("found") is False:
        near = out["mpn"].get("closest")
        warnings.insert(0, f"{out['mpn']['expected']} is not in the text of the {out['mpn']['pages_searched']} page(s) searched"
                        + (f"; {near} is, so this may be the datasheet of its series" if near else
                           ": it may cover the series without naming this part, or be another part's datasheet") + ". Check before using its values.")
    if search and not rows and not (paused or scrambled or pictures or len(empty) == len(seen)):
        body = "".join(t for t in seen.values() if t)
        chinese = len(re.findall(r"[\u4e00-\u9fff]", body)) > len(re.findall(r"[A-Za-z]", body)) / 2
        warnings.append(f"No line has {search!r}. " + (
            "The text is mostly Chinese: search the value's symbol, unit or Chinese name, or read the pages without `search`." if chinese else
            "Datasheets differ in what they call a value: try its symbol, its full name or its unit."))
    if UNNAMED in json.dumps(rows, ensure_ascii=False):
        warnings.append(f"{UNNAMED} stands for a character the PDF does not name (often −, µ, Ω, ±): "
                        "read it on the page with `render`.")
    if pictures:
        warnings.append(f"{len(bare)} of the {len(seen)} page(s) read hold a line or two of text at most: the rest is a scan or a drawing. "
                        "Look at them with `render`.")
    if warnings:
        out["warnings"] = warnings
    return out


def render_pages(path: str | Path, pages: list[int], dpi: int = 150) -> list[bytes]:
    """Pages drawn as PNG pictures, at `dpi` (72 to 300)."""
    path = Path(path).expanduser()
    if len(pages) > MAX_RENDERED:
        raise ToolInputError(f"Render at most {MAX_RENDERED} pages per call.")
    if not 72 <= dpi <= 300:
        raise ToolInputError("`dpi` goes from 72 to 300.")
    _check_pages(path, _page_count(path), pages)
    from .image._deps import need
    pdfium = need("pypdfium2", "pypdfium2", "draw PDF pages")
    out = []
    with PDFIUM:
        try:
            pdf = pdfium.PdfDocument(str(path))
            try:
                for n in pages:
                    page = pdf[n - 1]
                    scale = min(dpi / 72, 4000 / max(page.get_size()))      # a drawing sheet may be metres wide
                    buffer = io.BytesIO()
                    page.render(scale=scale).to_pil().convert("RGB").save(buffer, "PNG", optimize=True)
                    out.append(buffer.getvalue())
            finally:
                pdf.close()
        except pdfium.PdfiumError as exc:
            raise ToolInputError(f"{path.name} cannot be drawn: {exc}", remedy="Pass an undamaged, unencrypted PDF.") from exc
    return out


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
