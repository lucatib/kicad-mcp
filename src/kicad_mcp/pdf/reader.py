"""The marks on a PDF page: straight strokes, curves, filled shapes and text, in mm with y down.

Nothing here knows which program wrote the file. Text arrives from most of
them in pieces ("oRa_M" + "OSI"), so pieces that continue each other on one
baseline are joined again.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ToolInputError

PT = 25.4 / 72


@dataclass
class Stroke:
    """An open or closed path: `points` in order, curves already flattened."""
    points: list[tuple[float, float]]
    width: float = 0.0
    color: tuple = (0.0,)
    stroked: bool = True
    filled: bool = False
    curved: bool = False

    @property
    def closed(self) -> bool:
        return len(self.points) > 2 and math.dist(self.points[0], self.points[-1]) < 1e-3

    @property
    def box(self) -> tuple[float, float, float, float]:
        xs, ys = [p[0] for p in self.points], [p[1] for p in self.points]
        return min(xs), min(ys), max(xs), max(ys)


@dataclass
class Text:
    text: str
    x: float              # start of the baseline
    y: float
    angle: int            # 0, 90, 180 or 270, counter-clockwise as read on the page
    size: float
    length: float         # along the baseline
    color: tuple = (0.0,)
    drawn: bool = True    # False for the invisible text some plotters add for searching
    stops: list[float] | None = None   # where each character starts along the baseline, then where the last ends
    paint: tuple | None = None         # (r, g, b) to write it in, in KiCad; None for KiCad's own colour

    def span(self, a: float, b: float) -> tuple[int, int] | None:
        """The characters whose middles lie between a and b along the baseline, as a slice."""
        stops = self.stops if self.stops and len(self.stops) == len(self.text) + 1 else \
            [self.length * k / max(len(self.text), 1) for k in range(len(self.text) + 1)]
        inside = [k for k in range(len(self.text)) if a <= (stops[k] + stops[k + 1]) / 2 <= b]
        return (inside[0], inside[-1] + 1) if inside else None

    @property
    def end(self) -> tuple[float, float]:
        a = math.radians(self.angle)
        return self.x + self.length * math.cos(a), self.y - self.length * math.sin(a)

    @property
    def box(self) -> tuple[float, float, float, float]:
        a = math.radians(self.angle)
        ux, uy = math.sin(a) * -self.size * 0.7, -math.cos(a) * self.size * 0.7
        ex, ey = self.end
        xs, ys = (self.x, ex, self.x + ux, ex + ux), (self.y, ey, self.y + uy, ey + uy)
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def center(self) -> tuple[float, float]:
        b = self.box
        return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


@dataclass
class Page:
    number: int
    width: float
    height: float
    strokes: list[Stroke] = field(default_factory=list)
    texts: list[Text] = field(default_factory=list)
    images: int = 0
    lettered: bool = False                 # its words were strokes or pictures and are read by OCR


def _color(value) -> tuple:
    if value is None:
        return (0.0,)
    if isinstance(value, (int, float)):
        return (round(float(value), 3),)
    try:
        return tuple(round(float(v), 3) for v in value)
    except (TypeError, ValueError):
        return (0.0,)


def _bezier(p0, p1, p2, p3, steps: int = 8):
    for k in range(1, steps + 1):
        t = k / steps
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3
        yield a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]


def _pieces(chars: list, fontsize: float, word_gap: float | None = None) -> list[list]:
    """One run of text split where it jumps further than any letter is wide: some printers (Microsoft
    Print to PDF) write a part's designator and its value as one run, "R10" and "1K4" a gap apart.

    `word_gap` (in font sizes) splits at smaller jumps too, beyond the run's own letter spacing: the words
    of a file that moves the next one instead of writing a space.
    """
    out = [[chars[0]]]
    jumps = []
    if word_gap is not None:
        for prev, c in zip(chars, chars[1:]):
            unit = math.hypot(*prev.matrix[:2])
            step = math.hypot(c.matrix[4] - prev.matrix[4], c.matrix[5] - prev.matrix[5])
            jumps.append((step / unit - abs(prev.adv)) / abs(fontsize) if unit and fontsize else 0)
        spacing = max(0, sorted(jumps)[len(jumps) // 2]) if len(jumps) > 2 else 0
        jumps = [j - spacing > word_gap and " " not in (prev.get_text(), c.get_text())
                 for j, prev, c in zip(jumps, chars, chars[1:])]
    for k, (prev, c) in enumerate(zip(chars, chars[1:])):
        a, b = prev.matrix[0], prev.matrix[1]
        em = math.hypot(a, b) * abs(fontsize)                  # the font size, in the page's units
        step = math.hypot(c.matrix[4] - prev.matrix[4], c.matrix[5] - prev.matrix[5])
        if em and (step > 1.2 * em or step - abs(prev.adv) * math.hypot(a, b) > 0.5 * em) or jumps and jumps[k]:
            out.append([c])
        else:
            out[-1].append(c)
    return out


def _join(texts: list[Text]) -> list[Text]:
    """Pieces of one string, back together: same baseline, size and angle, one starting where another ends."""
    out: list[Text] = []
    for t in texts:
        prev = out[-1] if out else None
        if prev and prev.angle == t.angle and prev.drawn == t.drawn and abs(prev.size - t.size) < 0.05:
            ex, ey = prev.end
            a = math.radians(t.angle)
            dx, dy = t.x - ex, t.y - ey
            along, across = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
            if abs(across) < 0.1 * t.size and -0.25 * t.size < along < 0.15 * t.size:
                if prev.stops is not None and t.stops is not None:
                    prev.stops = prev.stops[:-1] + [prev.length + along + v for v in t.stops]
                else:
                    prev.stops = None
                prev.text += t.text
                prev.length += along + t.length
                continue
        out.append(Text(**{**vars(t), "stops": list(t.stops) if t.stops is not None else None}))
    for t in out:
        lead, trail = len(t.text) - len(t.text.lstrip()), len(t.text) - len(t.text.rstrip())
        if t.stops is not None and len(t.stops) == len(t.text) + 1 and t.text.strip():
            t.stops = t.stops[lead:len(t.stops) - trail]
            t.x, t.y = _along(t, t.stops[0])
            t.stops = [v - t.stops[0] for v in t.stops]
        else:
            t.stops = None
        t.text = t.text.strip()
    return [t for t in out if t.text]


def _along(t: Text, d: float) -> tuple[float, float]:
    a = math.radians(t.angle)
    return t.x + d * math.cos(a), t.y - d * math.sin(a)


def listed_pages(handle) -> list:
    """The PDF's pages, as pdfminer gives them. An index that points back to itself is followed once."""
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser

    class Document(PDFDocument):
        def __init__(self, parser):
            self.followed: set[int] = set()
            super().__init__(parser)

        def read_xref_from(self, parser, start, xrefs):
            if start not in self.followed:
                self.followed.add(start)
                super().read_xref_from(parser, start, xrefs)

    return list(PDFPage.create_pages(Document(PDFParser(handle))))


def read(path: str | Path, pages: list[int] | None = None, word_gap: float | None = None) -> list[Page]:
    """Every page of the PDF (or those numbered in `pages`, from 1). `word_gap`: see `_pieces`."""
    from pdfminer.converter import PDFLayoutAnalyzer
    from pdfminer.layout import LTCurve, LTFigure, LTImage
    from pdfminer.pdfdocument import PDFPasswordIncorrect, PDFTextExtractionNotAllowed
    from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
    from pdfminer.pdfparser import PDFSyntaxError
    from pdfminer.utils import translate_matrix

    from . import glyphs

    class Manager(PDFResourceManager):
        def get_font(self, objid, spec):
            known = objid and objid in self._cached_fonts
            font = super().get_font(objid, spec)
            if not known and not hasattr(font, "mended"):
                font.mended = True
                glyphs.mend(font, spec)
            return font

    class Device(PDFLayoutAnalyzer):
        def __init__(self, manager):
            super().__init__(manager, laparams=None)
            self.runs: list[tuple] = []
            self.page = None

        def render_string(self, textstate, seq, ncs, graphicstate):
            before = len(self.cur_item._objs)
            super().render_string(textstate, seq, ncs, graphicstate)
            chars = [c for c in self.cur_item._objs[before:] if hasattr(c, "matrix")]
            if chars:
                self.runs.append((chars, textstate.fontsize, textstate.render, graphicstate.ncolor))

        def render_string_horizontal(self, seq, matrix, pos, font, fontsize, scaling, charspace, wordspace, rise,
                                     dxscale, ncs, graphicstate):
            """Character spacing follows every glyph. pdfminer drops it after a string's last one, where Word
            leaves the room for a subscript: "V_EB=5V" would read "V=5EB V"."""
            x, y = pos
            for part in seq:
                if isinstance(part, (int, float)):
                    x -= part * dxscale
                elif isinstance(part, bytes):
                    for cid in font.decode(part):
                        x += self.render_char(translate_matrix(matrix, (x, y)), font, fontsize, scaling, rise, cid,
                                              ncs, graphicstate) + charspace
                        if cid == 32:
                            x += wordspace
            return x, y

        def paint_path(self, gstate, stroke, fill, evenodd, path):
            """A line is as wide as the scale in force when it is painted says."""
            a, b, c, d = self.ctm[:4]
            scaled = gstate.copy()
            scaled.linewidth = gstate.linewidth * math.sqrt(abs(a * d - b * c))
            super().paint_path(scaled, stroke, fill, evenodd, path)

        def receive_layout(self, ltpage):
            self.page = ltpage

    class Interpreter(PDFPageInterpreter):
        def do_w(self, linewidth):
            """pdfminer scales a line's width when it is set, but some programs (Altium) set the scale after it."""
            if isinstance(linewidth, (int, float)):
                self.graphicstate.linewidth = float(linewidth)

    path = Path(path).expanduser()
    out: list[Page] = []
    with open(path, "rb") as handle:
        try:
            listed = listed_pages(handle)
        except (PDFSyntaxError, PDFPasswordIncorrect, PDFTextExtractionNotAllowed) as exc:
            raise ToolInputError(f"{path.name} cannot be read as a PDF: {exc or type(exc).__name__}",
                                 remedy="Pass an unencrypted PDF file.") from exc
        wrong = [n for n in pages or [] if not 1 <= n <= len(listed)]
        if wrong:
            raise ToolInputError(f"{path.name} has {len(listed)} page(s); there is no page {wrong[0]}.")
        manager = Manager()                 # one for all pages, so that a font is read once
        for number, pdf_page in enumerate(listed, 1):
            if pages and number not in pages:
                continue
            device = Device(manager)
            Interpreter(manager, device).process_page(pdf_page)
            x0, y0, x1, y1 = device.page.bbox
            page = Page(number, (x1 - x0) * PT, (y1 - y0) * PT)

            def at(p, x0=x0, y1=y1):
                return round((p[0] - x0) * PT, 4), round((y1 - p[1]) * PT, 4)

            def walk(items):
                for item in items:
                    if isinstance(item, LTFigure):
                        walk(item)
                    elif isinstance(item, LTImage):
                        page.images += 1
                    elif isinstance(item, LTCurve):
                        page.strokes.extend(_paths(item, at))

            walk(device.page)
            texts = []
            for run, fontsize, render, color in device.runs:
                for chars in _pieces(run, fontsize, word_gap):
                    first, last = chars[0], chars[-1]
                    a, b, _, _, e, f = first.matrix
                    angle = round(math.degrees(math.atan2(b, a)) / 90) % 4 * 90
                    unit = math.hypot(a, b) * PT      # text space to mm; `adv` already includes the font size
                    size = unit * abs(fontsize)
                    le, lf = last.matrix[4], last.matrix[5]
                    x, y = at((e, f))
                    length = math.hypot(le - e, lf - f) * PT + abs(last.adv) * unit
                    letters = [symbols(c.get_text(), c.fontname) for c in chars]
                    stops = [math.hypot(c.matrix[4] - e, c.matrix[5] - f) * PT for c in chars] + [length]
                    texts.append(Text(_decoded("".join(letters)), x, y, angle, size, length, _color(color), render != 3,
                                      stops if all(len(c) == 1 for c in letters) else None))
            page.texts = _join(texts)
            out.append(page)
    return out


_GREEK = dict(zip("ABGDEZHQIKLMNXOPRSTUFCYWabgdezhqiklmnxoprstufcyw", "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩαβγδεζηθικλμνξοπρστυφχψω"))
_SIGNS = {0x2D: "−", **dict(zip(range(0xA1, 0xFF),
                                "ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓°±″≥×∝∂•÷≠≡≈…⏐⎯↵ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉∠∇®©™∏√·¬∧∨⇔⇐⇑⇒⇓◊〈®©™∑⎛⎜⎝⎡⎢⎣⎧⎨⎩⎪\0〉∫⌠⎮⌡⎞⎟⎠⎤⎥⎦⎫⎬⎭"))}
del _SIGNS[0xF0]                       # the apple
_PRIVATE = {0xF6D9: "©", 0xF6DA: "®", 0xF6DB: "™", 0xF8E8: "®", 0xF8E9: "©", 0xF8EA: "™",       # Adobe's own codes
            **dict(zip(range(0xF8EB, 0xF8FF), "⎛⎜⎝⎡⎢⎣⎧⎨⎩⎪⎮⎞⎟⎠⎤⎥⎦⎫⎬⎭"))}
_TOSHIBA = {0xE00C: "℃", 0xE00D: "·", 0xE025: "—", 0xE033: "Ⅷ"}             # its datasheets' font EUDC
_WINGDINGS = {**{0x81 + k: chr(0x2460 + k) for k in range(10)}, **{0x8C + k: chr(0x2776 + k) for k in range(10)},
              0x6C: "●", 0x6E: "■", 0x75: "◆", 0xA7: "▪", 0xA8: "□", 0xE0: "→", 0xFB: "✗", 0xFC: "✓", 0xFE: "☑", 0x20: " "}


def symbols(text: str, font: str) -> str:
    """What a character of Adobe's Symbol font shows: files often give Ω as its code there, "W", so mΩ reads mW.

    Wingdings holds marks and no letters: one without a sign of its own is a list's bullet.
    """
    if len(text) == 1 and "\ue000" <= text <= "\uf8ff":
        if sign := _PRIVATE.get(ord(text)) or (_TOSHIBA.get(ord(text)) if font.endswith("EUDC") else None):
            return sign
    if len(text) == 1 and re.match(r"(?:[A-Z]{6}\+)?Wingdings", font) and (ord(text) < 256 or 0xF000 <= ord(text) <= 0xF0FF):
        return _WINGDINGS.get(ord(text) & 0xFF, "•")
    if len(text) != 1 or not re.fullmatch(r"(?:[A-Z]{6}\+)?Symbol(?:MT|PS)?(?:[,-].*)?", font):
        return text
    code = ord(text) - 0xF000 if 0xF020 <= ord(text) <= 0xF0FF else ord(text)
    if text != chr(code):
        return _GREEK.get(chr(code)) or _SIGNS.get(code) or (chr(code) if code < 0x7F else text)
    return _GREEK.get(text, text)


def _decoded(text: str) -> str:
    """Text a Chinese CAD program wrote in GB2312 that the PDF's font does not say: "¡À" for "±".

    Only pairs from GB2312's rows of signs and symbols (lead byte A1-A9) are taken back, so that
    Latin-1 text such as "µF" is left alone.
    """
    if not any(0xA1 <= ord(c) <= 0xA9 for c in text) or any(ord(c) > 0xFF for c in text):
        return text
    out, k, raw = [], 0, text.encode("latin-1")
    while k < len(raw):
        if 0xA1 <= raw[k] <= 0xA9 and k + 1 < len(raw) and 0xA1 <= raw[k + 1] <= 0xFE:
            try:
                out.append(raw[k:k + 2].decode("gb2312"))
                k += 2
                continue
            except UnicodeDecodeError:
                return text
        if raw[k] >= 0x80:
            return text
        out.append(chr(raw[k]))
        k += 1
    return "".join(out)


def _paths(item, at) -> list[Stroke]:
    """One Stroke per subpath of a painted path."""
    out: list[Stroke] = []
    points: list[tuple[float, float]] = []
    curved = False
    color = _color(item.stroking_color if item.stroke else item.non_stroking_color)

    def flush():
        nonlocal points, curved
        if len(points) > 1:
            out.append(Stroke(points, item.linewidth * PT, color, bool(item.stroke), bool(item.fill) and len(points) > 2, curved))
        points, curved = [], False

    for op in item.original_path or []:
        kind, args = op[0], op[1:]
        if kind == "m":
            flush()
            points = [at(args[0])]
        elif kind == "l":
            points.append(at(args[0]))
        elif kind in "cvy" and points:
            start = points[-1]
            ctrl = [at(a) for a in args]
            if kind == "v":
                ctrl = [start, *ctrl]
            elif kind == "y":
                ctrl = [ctrl[0], ctrl[1], ctrl[1]]
            points.extend(_bezier(start, *ctrl))
            curved = True
        elif kind == "h" and points and points[-1] != points[0]:
            points.append(points[0])
    flush()
    return out
