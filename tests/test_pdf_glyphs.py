"""Letters whose PDF font does not name them, told by their glyph numbers or names once the widths agree."""

from __future__ import annotations

import pytest

from kicad_mcp.pdf import glyphs

from pdfminer.fontmetrics import FONT_METRICS
from pdfminer.pdffont import PDFUnicodeNotDefined

ARIAL = FONT_METRICS["Helvetica"][1]
TIMES = FONT_METRICS["Times-Roman"][1]
SYMBOL = FONT_METRICS["Symbol"][1]


def widths(text, number, table=ARIAL, scale=1.0):
    return {number(c): table[c] * scale for c in text}


def test_a_truetype_font_numbers_its_glyphs_from_the_space():
    """Identity-H without ToUnicode: Arial's glyph 3 is the space, 36 the A, 131 the degree sign."""
    given = widths("Quiescent Cur(V)", lambda c: ord(c) - 29) | {159: 768, 131: 400, 151: 576}
    found = glyphs.by_number(given, "ABCDEF+ArialMT")
    assert "".join(found[ord(c) - 29] for c in "Quiescent (V)") == "Quiescent (V)"
    assert (found[131], found[159], found[151]) == ("°", "Ω", "µ")


def test_only_microsofts_own_fonts_keep_the_order_beyond_ascii():
    given = widths("Quiescent Current", lambda c: ord(c) - 29) | {114: 400}
    assert glyphs.by_number(given, "KNFEOA+ArialMT")[114] == "ê"
    assert 114 not in glyphs.by_number(given, "KNFEOA+ArialUnicodeMS")          # there it is "°"


def test_symbol_numbers_its_glyphs_from_the_space_too():
    assert glyphs.by_number({58: 768, 80: 576, 84: 521}, "CFENJG+Symbol") == {58: "Ω", 80: "μ", 84: "θ"}


def test_an_adobe_font_numbers_its_glyphs_from_one():
    found = glyphs.by_number(widths("Drain Current (A)", lambda c: ord(c) - 31, scale=0.97), "ABCDEF+SourceHanSansCN-Normal")
    assert "".join(found[ord(c) - 31] for c in "Drain (A)") == "Drain (A)"


def test_numbers_whose_widths_fit_no_order_stay_unnamed():
    assert glyphs.by_number({1: 637, 2: 611, 3: 1000}, "BUQXNS+YDIYGO310") == {}
    assert glyphs.by_number(widths("0CHR", lambda c: ord(c) - 40), "TVOIEN+Calibri-Bold") == {}      # few letters, any fit
    assert glyphs.by_number({n: 600 for n in range(3, 90)}, "ABCDEF+Unheard") == {}      # one width says nothing


@pytest.mark.parametrize("name", ["G{}", "C{:04d}"])
def test_a_name_that_is_a_character_code(name):
    text = "IRFR/U120Nb"
    names = {n: name.format(ord(c)) for n, c in enumerate(dict.fromkeys(text), 1)}
    given = {n: round(ARIAL[c] * 0.994) for n, c in enumerate(dict.fromkeys(text), 1)}
    found = glyphs.by_name(names, given, "JGLKDJ+Arial083.313")
    assert "".join(found.values()) == "IRF/U120Nb"


def test_a_name_that_is_a_glyph_number():
    text = "www.cj-elec.com "
    names = {n: f"g{ord(c) - 29}" for n, c in enumerate(dict.fromkeys(text), 2)}
    given = {n: ARIAL[c] for n, c in enumerate(dict.fromkeys(text), 2)}
    assert "".join(glyphs.by_name(names, given, "OMIFGE+Arial").values()) == "".join(dict.fromkeys(text))


def test_a_name_that_is_a_hexadecimal_code():
    text = "Quiet Zone"
    names = {n: f"G{ord(c):02X}" for n, c in enumerate(dict.fromkeys(text), 1)}
    given = {n: TIMES[c] for n, c in enumerate(dict.fromkeys(text), 1)}
    assert "".join(glyphs.by_name(names, given, "AAAAAA+T1").values()) == "".join(dict.fromkeys(text))


def test_greek_letters_named_by_their_code_in_symbol():
    found = glyphs.by_name({2: "C0113", 3: "C0087", 4: "C0068", 5: "C0109"}, {2: 537, 3: 796, 4: 699, 5: 538},
                           "OAKLGH+IntDutch801G-Roman")
    assert found == {2: "θ", 3: "Ω", 4: "Δ", 5: "μ"}


def test_a_name_with_a_unicode_number():
    assert glyphs.by_name({2: "C8201", 3: "C8722"}, {2: 227, 3: 480}, "OAKLBH+Helvetica-Narrow") == {2: "\u2009", 3: "−"}


def test_codes_moved_by_29_are_put_back():
    """TI's graphs: the codes are Arial's glyph numbers, though the font says WinAnsi: "4XLHVFHQW" for "Quiescent"."""
    text = "Quiescent Current (mA)"
    found = glyphs.moved({ord(c) - 29: ARIAL[c] for c in text}, "NPYKYB+Arial_00")
    assert "".join(found[ord(c) - 29] for c in text) == text


def test_codes_in_place_are_left_alone():
    assert glyphs.moved({ord(c): ARIAL[c] for c in "Quiescent Current (mA)"}, "NPYKYB+Arial_00") == {}
    assert glyphs.moved({ord(c): w for c, w in zip("ABCDEFGH", (610, 555, 640, 700, 520, 490, 700, 690))}, "X+Frutiger") == {}


class Font:
    """What `mend` uses of a pdfminer font."""
    unicode_map = None

    def __init__(self, name, widths, said=()):
        self.fontname, self.widths, self.said, self.descriptor = name, widths, dict(said), {}

    def to_unichr(self, cid):
        if cid not in self.said:
            raise PDFUnicodeNotDefined(None, cid)
        return self.said[cid]


def test_mending_adds_only_the_letters_a_font_does_not_give():
    from pdfminer.psparser import LIT
    text = "IRFR/U120Nb"
    order = list(dict.fromkeys(text))
    font = Font("JGLKDJ+Arial083.313", {n: ARIAL[c] for n, c in enumerate(order, 1)}, {1: "i"})
    glyphs.mend(font, {"Subtype": LIT("Type1"), "Encoding": {"Differences": [1, *(LIT(f"G{ord(c)}") for c in order)]}})
    assert [font.to_unichr(n) for n in range(1, len(order) + 1)] == ["i", *order[1:]]
    with pytest.raises(PDFUnicodeNotDefined):
        font.to_unichr(99)


@pytest.mark.parametrize("code, letter", [(0xC6, "∅"), (0xD7, "·"), (0xE3, "©"), (0xE6, "⎛"), (0xAE, "→"), (0xB0, "°"), (0x57, "Ω")])
def test_symbol_signs(code, letter):
    from kicad_mcp.pdf.reader import symbols
    assert symbols(chr(0xF000 + code), "ABCDEF+SymbolMT") == letter


def test_wingdings_marks():
    from kicad_mcp.pdf.reader import symbols
    assert [symbols(c, "ABCDEF+Wingdings-Regular") for c in "\uf06c\uf0fc\uf0e0\uf0a2"] == ["●", "✓", "→", "•"]


def named(font, names, given=None, encoding=True):
    """The letters `mend` gives a simple font whose Differences are `names`."""
    from pdfminer.psparser import LIT
    f = Font(font, given or {})
    glyphs.mend(f, {"Subtype": LIT("Type1"), "Encoding": {"Differences": [1, *map(LIT, names)]}} if encoding else {})
    out = []
    for n in range(1, len(names) + 1):
        try:
            out.append(f.to_unichr(n))
        except PDFUnicodeNotDefined:
            out.append(None)
    return out


@pytest.mark.parametrize("font, names, letters", [
    ("ABCDEF+IntDutch801G-Roman", ["C0109"], "μ"),                      # onsemi: one letter, "1.0 μA"
    ("ABCDEF+Arial050", ["G32", "G80"], " P"),                         # IRF: a size after the family's name
    ("ABCDEF+Wingdings033.313", ["zzz"], "\uf09f"),                     # some mark: a bullet
    ("ABCDEF+PSOeqmbsmth", ["C0043", "C0032", "C0041", "C0042"], "=×+−"),
    ("ABCDEF+PSOsymclas", ["C0068", "C0082"], "©®"),
    ("ABCDEF+Arial-BoldMT", ["g541", "g3"], "μ "),
    ("ABCDEF+LucidaSansUnicode", ["g1071"], "℃"),
    ("ABCDEF+Arial", ["G56", "G4E", "G54", "G47", "G44", "G49"], "VNTGDI"),     # hexadecimal, and no widths to go by
])
def test_names_known_from_the_pages_they_are_drawn_on(font, names, letters):
    assert named(font, names) == (list(letters) if letters else [None] * len(names))


def test_wingdings_named_by_code_are_its_marks():
    from kicad_mcp.pdf.reader import symbols
    font = "ABCDEF+Wingdings033.313"
    assert [symbols(c, font) for c in named(font, ["G108", "G129", "G131", "G32"])] == ["●", "①", "③", " "]
    assert symbols(named("ABCDEF+Wingdings-Regular", ["g122"])[0], "ABCDEF+Wingdings-Regular") == "•"


def test_digits_of_source_han_sans():
    """Its second set of digits: the file's own table says they have no letter."""
    f = Font("ABCDEF+SourceHanSansSC-Regular", {}, {63153 + k: "\ufffd" for k in range(10)})
    glyphs.mend(f, {})
    assert "".join(f.to_unichr(63153 + k) for k in range(10)) == "0123456789"
    f = Font("ABCDEF+SourceHanSansCN-Normal-GBK-EUC-H", {})
    glyphs.mend(f, {})
    assert "".join(f.to_unichr(30559 + k) for k in range(10)) == "0123456789"


def test_a_bullet_is_the_only_letter_of_its_width():
    f = Font("ABCDEF+Helvetica", {65: 667, 129: 350, 130: 400})
    glyphs.mend(f, {})
    assert f.to_unichr(129) == "•"
    with pytest.raises(PDFUnicodeNotDefined):
        f.to_unichr(130)


def test_signs_of_adobes_and_toshibas_private_use():
    from kicad_mcp.pdf.reader import symbols
    assert [symbols(c, "ABCDEF+SymbolMT") for c in "\uf8eb\uf8f6\uf8e8"] == ["⎛", "⎞", "®"]
    assert [symbols(c, "ABCDEF+EUDC") for c in "\ue00c\ue025\ue00d"] == ["℃", "—", "·"]
    assert symbols("\ue00c", "ABCDEF+Other") == "\ue00c"


@pytest.mark.parametrize("font, names, letters", [
    ("ABCDEF+InterleafSymbols", ["C0071", "C0095"], "■°"),
    ("ABCDEF+InterleafMathBT-Regular",
     ["C0041", "C0042", "C0082", "C0091", "C0093", "C0118", "C0119", "C0173", "C0179", "C0324", "C0466", "C0467"],
     "+−∞≈≃≤≥≥→√()"),
    ("ABCDEF+PSOspsbsymbbb", ["C0069", "C0093", "C0041"], "™™®"),
])
def test_signs_of_onsemis_fonts(font, names, letters):
    assert named(font, names) == list(letters)


def cid(font, numbers, widths=None, said=(), coding="Adobe-Identity"):
    f = Font(font, widths or {}, said)
    f.cidcoding = coding
    glyphs.mend(f, {})
    out = []
    for n in numbers:
        try:
            out.append(f.to_unichr(n))
        except PDFUnicodeNotDefined:
            out.append(None)
    return out


def test_source_han_sans_is_in_adobes_order():
    assert cid("ABCDEF+SourceHanSansSC-Regular", [52, 34, 14, 35, 30], said={30: "\ufffd"}) == list("SA-B=")
    assert cid("ABCDEF+SourceHanSansCN-Normal-GBK-EUC-H", [55, 499, 280, 29759, 29760], coding="Adobe-GB1") == list("V℃Ω()")
    assert cid("ABCDEF+SourceHanSansSC-Medium", [0], said={0: "\ufffd"}) == ["\ufffd"]      # a logo


def test_muratas_font_and_calibris_space():
    text = [5, 42, 42, 3, 22, 45, 12, 23, 64, 124, 122, 123, 123, 71]
    assert "".join(cid("ABCDEF+FSEmeric", text)) == "All RoHS.2011/"
    assert cid("ABCDEF+Calibri", [3, 882]) == [" ", "-"]
    assert cid("SimSun", [3]) == [" "]
    assert cid("SimSun-GBK-EUC-H", [3], coding="Adobe-GB1") == [None]                       # there it is a quote


def test_numbers_that_start_with_the_space_as_zero():
    text = "All the products comply"
    found = glyphs.by_number(widths(text, lambda c: ord(c) - 32), "ABCDEF+Helvetica")
    assert "".join(found[ord(c) - 32] for c in text) == text


def test_an_ohm_is_the_only_unnamed_letter_of_its_width_in_arial():
    f = Font("ABCDEF+Arial_02", {13: 748, 14: 760})
    glyphs.mend(f, {})
    assert f.to_unichr(13) == "Ω"
    with pytest.raises(PDFUnicodeNotDefined):
        f.to_unichr(14)


def test_the_last_signs_read_by_eye():
    from kicad_mcp.pdf.reader import symbols
    assert cid("ABCDEF+TimesNewRomanPSMT", [1, 2], {1: 743, 2: 760}) == ["Ω", None]
    assert "".join(cid("ABCDEF+FSEmeric", [159, 158, 65, 66, 72, 74, 81])) == "\"',:()-"
    assert symbols(cid("ABCDEF+Wingdings-Regular", [131])[0], "ABCDEF+Wingdings-Regular") == "•"
