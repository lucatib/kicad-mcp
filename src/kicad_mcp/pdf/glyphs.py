"""Letters whose PDF font does not say which they are, told by the numbers or names of their glyphs.

A font without a ToUnicode table still numbers its glyphs in a usual order
(Arial's 36 is A; Adobe's 34 is A) or names them after a code ("G65",
"C0087"). Which one a font follows is not written anywhere, so each reading
is tried and kept only when the widths the PDF gives agree with those letters
in Helvetica, Times or Symbol; otherwise the letter stays unnamed.
"""

from __future__ import annotations

import re

MIN_LETTERS = 3          # fewer different letters prove nothing
MIN_ELSEWHERE = 8        # in a font that is not one of the standard families
CLOSE = 0.09             # mean difference in width between a font and the standard one of its kind
CLEAR = 1.5              # how much worse the next reading must fit


def _metrics() -> dict[str, dict[str, float]]:
    from pdfminer.fontmetrics import FONT_METRICS
    out = {name: dict(FONT_METRICS[name][1]) for name in
           ("Helvetica", "Helvetica-Bold", "Times-Roman", "Times-Bold")}
    same = {"\u2126": "Ω", "\u2206": "Δ", "\u00b5": "μ"}              # the signs, where a text has the letters
    out["Symbol"] = {same.get(c, c): w for c, w in FONT_METRICS["Symbol"][1].items()}
    return out


#: fonts with the widths of the standard ones, and those with Microsoft's order beyond "~" too
_STANDARD = re.compile(r"Arial|Helvetica|Times|Dutch|Swiss|Nimbus", re.I)
_MICROSOFT = re.compile(r"(?:Arial|TimesNewRoman)(?!.*(?:Unicode|Narrow))|CourierNew", re.I)
_SYMBOL = re.compile(r"(?:FF\d+_\d+_)?Symbol(?:MT|PS)?(?:_\d+|[,-].*)?", re.I)
#: Greek letters under the codes of Symbol: Interleaf's fonts, in onsemi's and TI's older datasheets
_GREEK = re.compile(r"801G|grk|greek", re.I)
#: a family and a size, as International Rectifier's files name fonts: "G80" is there the code 80
_SIZED = re.compile(r"(?:Arial|TimesNewRoman|Wingdings|Symbol)(?:Bold|Italic)*\d{3,}", re.I)
#: Arial's glyphs after the Macintosh's, as fonts that name them have them
_LATER = {237: "−", 238: "×", 240: "²", 257: "·", 300: "Θ", 301: "Φ", 302: "α", 303: "δ", 307: "φ", 314: "→", 374: "■",
          404: "●", 507: "Δ", 525: "Ω", 533: "β", 536: "η", 537: "θ", 540: "λ", 541: "μ"}

_ADOBE = {n: chr(n + 31) for n in range(1, 96)}
#: Glyphs read by eye on the pages that draw them, by font and glyph name or number
_SEEN = {
    "PSOeqmbsmth": {"C0032": "×", "C0041": "+", "C0042": "−", "C0043": "="},
    "PSOsymclas": {"C0068": "©", "C0082": "®"},
    "PSOspsbsymbbb": {"C0041": "®", "C0069": "™", "C0093": "™"},
    "InterleafSymbols": {"C0071": "■", "C0095": "°"},
    "InterleafMathBT.*": {"C0041": "+", "C0042": "−", "C0082": "∞", "C0091": "≈", "C0093": "≃", "C0118": "≤", "C0119": "≥",
                          "C0173": "≥", "C0179": "→", "C0324": "√", "C0466": "(", "C0467": ")", "C0504": "√", "C0527": "ℓ"},
    "LucidaSansUnicode": {"g1071": "℃", 1071: "℃", 3: " "},
    "Calibri(?:-.*)?": {"g3": " ", 3: " ", 882: "-"},
    "SimSun": {3: " "},
    "FSEmeric": {3: " ", 64: ".", 65: ",", 66: ":", 70: "•", 71: "/", 72: "(", 74: ")", 81: "-", 158: "'", 159: '"',
                 **{5 + k: chr(65 + k) for k in range(26)},
                 **{31 + k: chr(97 + k) for k in range(26)}, **{122 + k: str(k) for k in range(10)}},
    "SourceHanSansSC.*": {**_ADOBE, **{63153 + k: str(k) for k in range(10)}},         # its digits of equal width
    "SourceHanSansCN.*": {**_ADOBE, **{30559 + k: str(k) for k in range(10)},
                          280: "Ω", 499: "℃", 29759: "(", 29760: ")"},
}

_TABLES: dict[str, dict[str, float]] = {}


def _tables() -> dict[str, dict[str, float]]:
    if not _TABLES:
        _TABLES.update(_metrics())
    return _TABLES


def truetype(number: int) -> str | None:
    """The letter of a glyph in the order of Microsoft's fonts: the Macintosh's, less its hard space and its apple."""
    if 3 <= number <= 97:
        return chr(number + 29)
    if 98 <= number <= 223:
        return bytes([number + (30 if number < 172 else 31 if number < 209 else 32)]).decode("mac_roman")
    return _LATER.get(number)


def adobe(number: int) -> str | None:
    """The letter of a glyph in the order of Adobe's fonts: the space is 1. After "~" each font has its own."""
    return chr(number + 31) if 1 <= number <= 95 else None


def _latin(code: int) -> str | None:
    if 32 <= code < 127:
        return chr(code)
    if 128 <= code <= 255:
        try:
            return bytes([code]).decode("cp1252")
        except UnicodeDecodeError:
            return None
    return chr(code) if 0x2000 <= code < 0x2300 or 0x370 <= code < 0x400 else None


def _greek(code: int) -> str | None:
    from .reader import symbols
    return symbols(chr(code), "Symbol") if 32 < code < 256 else None


def _name(font: str) -> str:
    return re.sub(r"^[A-Z]{6}\+|[\s.]", "", font)


def _apart(letters: dict[int, str], widths: dict[int, float], table: dict[str, float], least: int = MIN_LETTERS) -> float | None:
    """The mean difference between the widths given and a table's; None when too few letters can be compared."""
    pairs = [(widths[n], table[c]) for n, c in letters.items() if table.get(c) and widths.get(n)]
    if len(pairs) < max(least, 0.5 * len(letters)) or len({b for _, b in pairs}) < MIN_LETTERS:
        return None
    ratio = sorted(a / b for a, b in pairs)[len(pairs) // 2]            # a narrow or wide cut of the same letters
    if not 0.7 < ratio < 1.35:
        return None
    return sum(abs(a / (b * ratio) - 1) for a, b in pairs) / len(pairs) + 0.1 * abs(ratio - 1)


def _best(readings: list[dict[int, str]], widths: dict[int, float], font: str) -> dict[int, str]:
    """The reading the widths agree with, when it is clearly the best one."""
    fits, least = [], MIN_LETTERS if _STANDARD.search(_name(font)) else MIN_ELSEWHERE
    for letters in readings:
        greek = sum("Α" <= c <= "ω" for c in letters.values()) > len(letters) / 2
        tables = [t for name, t in _tables().items() if (name == "Symbol") == greek]
        apart = [v for t in tables if (v := _apart(letters, widths, t, least)) is not None]
        if apart:
            fits.append((min(apart), letters))
    fits.sort(key=lambda f: f[0])
    if not fits or fits[0][0] > CLOSE:
        return {}
    rivals = [v for v, letters in fits[1:] if letters != fits[0][1]]
    return fits[0][1] if not rivals or rivals[0] > CLEAR * max(fits[0][0], 0.01) else {}


def _read(numbers: dict[int, int], order) -> dict[int, str]:
    return {n: c for n, k in numbers.items() if (c := order(k))}


def by_number(widths: dict[int, float], font: str) -> dict[int, str]:
    """{glyph number: letter} of a font that only numbers its glyphs."""
    if _SYMBOL.fullmatch(_name(font)):
        return _read({n: n + 29 for n in widths if 3 <= n <= 97}, _greek)
    own = {n: n for n in widths if n <= 97 or _MICROSOFT.search(_name(font))}
    ascii_ = {n: n for n in own if n <= 97}
    from_zero = {n: chr(n + 32) for n in widths if 0 <= n <= 94}
    return _best([_read(own, truetype), _read(ascii_, adobe), from_zero], widths, font)


def by_name(names: dict[int, str], widths: dict[int, float], font: str) -> dict[int, str]:
    """{code: letter} of glyphs named after a number: a character code, in decimal or hexadecimal, or a glyph number."""
    family = _name(font)
    decimal = {n: int(m[1]) for n, name in names.items() if (m := re.fullmatch(r"[A-Za-z]{1,3}0*(\d+)", name))}
    glyph = {n: k for n, k in decimal.items() if names[n].startswith("g")}
    if re.match("Wingdings", family, re.I):                              # its marks: see reader.symbols
        return {n: chr(0xF000 + k + (29 if n in glyph else 0)) for n, k in decimal.items() if k < 224}
    if _GREEK.search(family):
        return _read(decimal, _greek)
    if _SIZED.match(family) and all(name.startswith("G") for name in names.values()):
        return _read(decimal, _latin)
    if glyph and _MICROSOFT.match(family):
        return _read(glyph, truetype)
    names = {n: name for n, name in names.items() if re.fullmatch(r"[A-Za-z]{1,3}\d+|[A-Za-z][0-9A-Fa-f]{2,4}", name)}
    decimal = {n: int(m[1]) for n, name in names.items() if (m := re.fullmatch(r"[A-Za-z]{1,3}0*(\d+)", name))}
    if len(names) >= 5 and any(re.fullmatch(r"G\d?[A-F]\d?", name) for name in names.values()) and all(
            re.fullmatch(r"G[2-7][0-9A-F]", name) for name in names.values()):
        return {n: chr(int(name[1:], 16)) for n, name in names.items()}
    if not decimal or len(decimal) < len(names):
        hexadecimal = {n: int(m[1], 16) for n, name in names.items()
                       if (m := re.fullmatch(r"[A-Za-z]([0-9A-Fa-f]{2,4})", name))}
        return _best([_read(hexadecimal, _latin)], widths, font) if len(hexadecimal) == len(names) else {}
    if not glyph and all(k > 255 for k in decimal.values()):
        return _read(decimal, _latin)
    base16 = {n: int(m[1], 16) for n, name in names.items() if (m := re.fullmatch(r"[A-Za-z]([0-9]{2,4})", name))}
    readings = [_read(decimal, _latin), _read(decimal, truetype), _read(base16, _latin), _read(decimal, _greek)]
    return _best([r for r in readings if len(r) >= 0.8 * len(names)], widths, font)


def moved(widths: dict[int, float], font: str) -> dict[int, str]:
    """{code: letter} of a font whose codes are glyph numbers though it says they are characters; {} for any other."""
    given = {n: w for n, w in widths.items() if w}
    plain = {n: chr(n) for n in given if 32 <= n < 127}
    numbered = _read({n: n for n in given}, truetype)
    fits = [v for name, t in _tables().items() if name != "Symbol" and (v := _apart(numbered, given, t)) is not None]
    stays = [v for name, t in _tables().items() if name != "Symbol" and (v := _apart(plain, given, t)) is not None]
    if fits and min(fits) < 0.02 and (not stays or min(stays) > 0.1) and len(numbered) > MIN_LETTERS:
        return numbered
    return {}


def mend(font, spec) -> None:
    """Let a pdfminer font tell the letters it would call "(cid:n)", where they can be known."""
    from pdfminer.pdffont import PDFCIDFont, PDFTrueTypeFont, PDFUnicodeNotDefined
    from pdfminer.pdftypes import resolve1
    name = str(font.fontname)
    widths = {n: w for n, w in font.widths.items() if isinstance(n, int) and isinstance(w, (int, float)) and w}
    said = font.to_unichr
    letters: dict[int, str] = {}
    names: dict[int, str] = {}
    first = False                                            # the letters found come before those the font gives
    if isinstance(font, PDFCIDFont):
        if not font.unicode_map:
            letters = by_number(widths, name)
    else:
        encoding = resolve1(spec.get("Encoding"))
        if isinstance(encoding, dict):
            names = _unnamed(resolve1(encoding.get("Differences")) or [], said)
            letters = by_name(names, widths, name)
        elif isinstance(font, PDFTrueTypeFont) and not font.unicode_map and "FontFile2" in font.descriptor:
            letters = moved(widths, name)
            first = bool(letters)
        if _SYMBOL.fullmatch(_name(name)):
            letters = {**{n: c for n in range(3, 256) if (c := _greek(n if n > 32 else n + 29))}, **letters}
    if re.search(r"Helvetica|Arial", name):                  # no other letter there is as wide as its bullet
        letters = {**{n: "•" for n, w in widths.items() if n > 97 and abs(w - 350) < 1.5}, **letters}
    if ohm := next((w for family, w in (("Arial", 748), ("TimesNewRoman", 743)) if _name(name).startswith(family)), 0):
        letters = {**{n: "Ω" for n, w in widths.items() if abs(w - ohm) < 1}, **letters}         # nor as its ohm
    seen = next((t for family, t in _SEEN.items() if re.fullmatch(family, _name(name))), {})
    letters.update({n: seen[glyph] for n, glyph in names.items() if glyph in seen})
    if not names:
        letters.update({n: c for n, c in seen.items() if isinstance(n, int)})

    marks = _name(name).startswith("Wingdings")              # it holds nothing else: see reader.symbols

    def to_unichr(cid: int) -> str:
        if first and cid in letters:
            return letters[cid]
        try:
            text = said(cid)
        except (KeyError, PDFUnicodeNotDefined):
            if cid in letters:
                return letters[cid]
            if marks:
                return "\uf09f"
            raise
        return letters.get(cid, text) if text == "\ufffd" else text
    font.to_unichr = to_unichr


def _unnamed(differences: list, said) -> dict[int, str]:
    """{code: glyph name} for the codes of a Differences array that pdfminer finds no letter for."""
    from pdfminer.pdffont import PDFUnicodeNotDefined
    out, code = {}, 0
    for item in differences:
        if isinstance(item, (int, float)):
            code = int(item)
            continue
        try:
            said(code)
        except (KeyError, PDFUnicodeNotDefined):
            name = getattr(item, "name", item)
            out[code] = name.decode("latin-1") if isinstance(name, bytes) else str(name)
        code += 1
    return out
