"""read_datasheet: a datasheet's text and page pictures, from an LCSC number, a link or a file. No network."""

from __future__ import annotations

import io

import pytest

from test_datasheet import Doc

from kicad_mcp import access, datasheet, server
from kicad_mcp.errors import ToolInputError


@pytest.fixture(autouse=True)
def own_cache(tmp_path, monkeypatch):
    folder = tmp_path / "cache"
    folder.mkdir()
    monkeypatch.setattr(datasheet, "_cache", lambda: folder)


@pytest.fixture
def sheet(tmp_path):
    doc = Doc().text(20, 20, "BSC059N04LS6 power transistor").text(20, 40, "Features: low gate charge")
    doc.page().text(20, 20, "Table 4 Static characteristics")
    doc.row(40, {20: "On-state resistance", 80: "RDS", 100: "-", 110: "4.7", 120: "5.9", 130: "mOhm"}).text(86.2, 40.6, "(on)", 5)
    doc.page()
    return doc.write(tmp_path / "part.pdf")


def test_text_keeps_a_table_row_on_one_line(sheet):
    out = datasheet.read_text(sheet, pages=[2])
    assert [p["page"] for p in out["text"]] == [2] and out["page_count"] == 3
    line = next(ln for ln in out["text"][0]["text"].splitlines() if "On-state" in ln)
    assert line.split() == ["On-state", "resistance", "RDS(on)", "-", "4.7", "5.9", "mOhm"]


def test_search_returns_the_lines_around_a_hit(sheet):
    out = datasheet.read_text(sheet, search="rds (ON)")
    assert [(m["page"], m["matches"]) for m in out["found"]] == [(2, 1)] and "5.9" in out["found"][0]["text"]
    assert "text" not in out
    assert datasheet.read_text(sheet, search="nowhere")["found"] == []


def test_long_text_stops_at_a_page_and_says_where_to_go_on(sheet):
    out = datasheet.read_text(sheet, max_chars=30)
    assert [p["page"] for p in out["text"]] == [1] and out["next_page"] == 2
    one = datasheet.read_text(sheet, pages=[1], max_chars=10)["text"][0]
    assert len(one["text"]) == 10 and one["truncated"]


def test_the_expected_mpn_is_looked_for(sheet):
    assert datasheet.read_text(sheet, pages=[2], mpn="BSC059N04LS6")["mpn"] == {
        "expected": "BSC059N04LS6", "found": True, "pages": [1]}
    out = datasheet.read_text(sheet, mpn="BSC059N04LS5")
    assert out["mpn"]["found"] is False and out["mpn"]["closest"] == "BSC059N04LS"
    assert "BSC059N04LS5" in out["warnings"][0]


def test_a_scan_says_so(tmp_path):
    out = datasheet.read_text(Doc().write(tmp_path / "scan.pdf"), mpn="ABC123", search="x")
    assert out["pages_without_text"] == [1] and "scan" in out["warnings"][0] and "render" in out["warnings"][0]
    assert out["mpn"]["found"] is None                   # nothing to read is not the same as absent


def test_text_is_read_once(sheet, monkeypatch):
    datasheet.read_text(sheet)
    monkeypatch.setattr(datasheet.reader, "read", lambda *a, **more: pytest.fail("read again"))
    assert datasheet.read_text(sheet)["text"]


def test_pages_that_do_not_exist_are_refused(sheet):
    with pytest.raises(ToolInputError, match="3 page"):
        datasheet.read_text(sheet, pages=[9])
    with pytest.raises(ToolInputError, match="3 page"):
        datasheet.render_pages(sheet, [9])


def test_pages_are_drawn(sheet):
    pytest.importorskip("pypdfium2")
    from PIL import Image
    pictures = datasheet.render_pages(sheet, [1, 2], dpi=100)
    assert len(pictures) == 2
    width, height = Image.open(io.BytesIO(pictures[0])).size
    assert abs(width - 827) < 3 and abs(height - 1170) < 3
    with pytest.raises(ToolInputError, match="at most"):
        datasheet.render_pages(sheet, [1] * 9)


class Answer(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def answering(monkeypatch, body, length=None):
    def open_(*_, **__):
        a = Answer(body)
        a.headers = {"Content-Length": str(length if length is not None else len(body))}
        return a
    monkeypatch.setattr(datasheet.urllib.request, "build_opener", lambda *_: type("O", (), {"open": staticmethod(open_)}))


def test_a_cut_download_is_not_kept(monkeypatch):
    answering(monkeypatch, b"%PDF-1.4 half", 5000)
    with pytest.raises(ToolInputError, match="stopped"):
        datasheet.download("https://example.com/a.pdf")
    assert not list(datasheet._cache().iterdir())


def test_a_dropped_connection_is_a_clear_error(monkeypatch):
    import http.client

    def drop(*_, **__):
        raise http.client.IncompleteRead(b"")
    monkeypatch.setattr(datasheet.urllib.request, "build_opener", lambda *_: type("O", (), {"open": staticmethod(drop)}))
    with pytest.raises(ToolInputError, match="Could not fetch"):
        datasheet.download("https://example.com/a.pdf")


def test_over_ten_megabytes_is_fine(monkeypatch):
    answering(monkeypatch, b"%PDF-1.4" + b" " * (12 * 2**20))
    assert datasheet.download("https://example.com/big.pdf").stat().st_size > 12 * 2**20


# --- the tool ---------------------------------------------------------------


def test_by_lcsc_number(sheet, monkeypatch):
    monkeypatch.setattr(server.parts, "lcsc_part", lambda code: {"datasheet": "https://x/y.pdf", "mpn": "BSC059N04LS6"})
    monkeypatch.setattr(datasheet, "download", lambda url: sheet)
    out = server.read_datasheet("C534356", pages=[1])
    assert out["datasheet"] == {"source": "LCSC C534356", "location": "https://x/y.pdf"} and out["mpn"]["found"]
    pytest.importorskip("pypdfium2")
    out, picture = server.read_datasheet("c534356", render=[2])
    assert out["rendered_pages"] == [2] and "text" not in out and out["mpn"]["found"] and picture.data


def test_by_file_and_its_errors(sheet, monkeypatch, tmp_path):
    assert server.read_datasheet(str(sheet))["text"][0]["page"] == 1
    monkeypatch.setattr(server.parts, "lcsc_part", lambda code: {"datasheet": "", "mpn": "X"})
    assert "no datasheet" in server.read_datasheet("C1")["message"]
    (tmp_path / "page.pdf").write_text("<html>")
    assert "not a PDF" in server.read_datasheet(str(tmp_path / "page.pdf"))["message"]
    monkeypatch.setattr(access.POLICY, "roots", [tmp_path / "cache"])
    assert "outside" in server.read_datasheet(str(sheet))["message"]


# --- layouts met in real datasheets (JCET, AOS, Vishay, Samsung, Changjiang) ---------


def lines(doc, tmp_path):
    return datasheet.read_text(doc.write(tmp_path / "x.pdf"))["text"][0]["text"].splitlines()


def test_a_condition_after_a_subscript_stays_in_order(tmp_path):
    """Word leaves the room for a subscript as character spacing after the letter: V_EB=5V, not V=5EB V."""
    doc = Doc()
    doc.pages[-1].append("BT /F1 9 Tf 1 0 0 1 100 700 Tm 8 Tc (V) Tj 0 Tc (=5V) Tj ET")
    doc.pages[-1].append("BT /F1 6 Tf 1 0 0 1 106 699 Tm (EB) Tj ET")
    assert lines(doc, tmp_path) == ["VEB=5V"]


def test_a_low_subscript_joins_its_letter(tmp_path):
    doc = Doc().text(20, 40, "On-resistance (at", 12).text(55, 40.3, "R", 12).text(58.2, 41.5, "DS(ON)", 7).text(70, 40.3, "< 50", 12)
    assert [ln.split() for ln in lines(doc, tmp_path)] == [["On-resistance", "(at", "RDS(ON)", "<", "50"]]


def test_two_close_rows_stay_apart(tmp_path):
    doc = Doc().row(40, {20: "VGS=10V", 80: "1.1"}).row(43, {20: "VGS=4.5V", 80: "1.6"})
    assert [ln.split() for ln in lines(doc, tmp_path)] == [["VGS=10V", "1.1"], ["VGS=4.5V", "1.6"]]


def test_words_ending_in_spaces_keep_their_gap(tmp_path):
    doc = Doc().text(20, 40, "Resistance        ").text(37, 40, "RDS")
    assert lines(doc, tmp_path) == ["Resistance  RDS"]


def test_bold_made_by_drawing_twice_is_read_once(tmp_path):
    doc = Doc().text(20, 40, "SOT23").text(20.1, 40, "SOT23").text(60, 40, "100").text(80, 40, "100")
    assert lines(doc, tmp_path) == ["SOT23  100  100"]


@pytest.mark.parametrize("font, given, said", [
    ("SymbolMT", "W", "Ω"), ("ABCDEF+Symbol", "m", "μ"), ("ABCDEF+SymbolMT", "\uf057", "Ω"), ("Symbol", "\uf0a3", "≤"),
    ("Symbol", "Ω", "Ω"), ("Symbol", "5", "5"), ("Helvetica", "W", "W"), ("SegoeUISymbol", "W", "W"), ("Wingdings", "\uf0a3", "•")])
def test_symbol_font_letters_are_greek(font, given, said):
    assert datasheet.reader.symbols(given, font) == said


def test_characters_the_font_does_not_name_are_marked(sheet, monkeypatch):
    real = datasheet.reader.read

    def read(path, pages, **more):
        found = real(path, pages, **more)
        for p in found:
            for t in p.texts:
                t.text = t.text.replace("Features", "(cid:5)(cid:12)V/K")
        return found
    monkeypatch.setattr(datasheet.reader, "read", read)
    out = datasheet.read_text(sheet, pages=[1])
    assert "\ufffd\ufffdV/K" in out["text"][0]["text"] and "\ufffd" in out["warnings"][0]


@pytest.mark.parametrize("mpn, found, closest", [
    ("BSC059N04LS6(RANGE:200-350)", True, None),        # LCSC adds the bin to the MPN
    ("BSC059N04LS6(TPL,E", True, None),                 # or its packing, the bracket left open
    ("BSC059N04LS6,118", True, None),                   # Nexperia's packing code
    ("4.7WGF1000T5E", False, None),                     # a bare number names no series
])
def test_mpns_as_lcsc_writes_them(sheet, mpn, found, closest):
    got = datasheet.read_text(sheet, mpn=mpn)["mpn"]
    assert got["found"] is found and got.get("closest") == closest


def test_spaces_given_as_control_characters_are_spaces():
    text = datasheet.reader.Text("3\x02\x02\x02Gate\x02threshold\x02voltage", 20, 40, 0, 3, 50)
    page = datasheet.reader.Page(1, 210, 297)
    page.texts = [text]
    assert datasheet._page_text(page) == "3  Gate threshold voltage"


def test_words_set_close_are_still_words(tmp_path):
    """Chinese makers' files place each word on its own, 0.21 of the letter height apart."""
    from kicad_mcp.pdf.reader import Text
    page = type("P", (), {"texts": [Text("Provides", 10, 10, 0, 3, 12, stops=[1.5 * k for k in range(9)]),
                                    Text("year", 22.63, 10, 0, 3, 6, stops=[1.5 * k for k in range(5)])]})
    assert datasheet._page_text(page) == "Provides year"


@pytest.mark.parametrize("given, said", [
    ("\uf06c  High gain", "• High gain"),
    ("\ufffd DC/DC Converter", "• DC/DC Converter"),
    ("Features  \uf0d8  Fast switching", "Features  • Fast switching"),
    ("\ufffd 5 %", "\ufffd 5 %"),                                    # may be a sign of the value
    ("Ta=25 \ue00c", "Ta=25 \ufffd"),
])
def test_list_marks_are_bullets_and_other_private_letters_are_marked(given, said):
    from kicad_mcp.pdf.reader import Text
    assert datasheet._page_text(type("P", (), {"texts": [Text(given, 10, 10, 0, 3, 60)]})) == said


def test_a_scrambled_text_says_so(tmp_path):
    doc = Doc()
    for k in range(12):
        doc.text(20, 20 + 6 * k, "381>>5< >?B=1< <5F5< 71D5 381B75 H @B?4E3D  WKX JKLP QZWV")
    out = datasheet.read_text(doc.write(tmp_path / "own_codes.pdf"), mpn="BSC190N15NS3G")
    assert "scrambled" in out["warnings"][0] and "render" in out["warnings"][0]
    assert out["mpn"]["found"] is None


def test_a_plain_text_is_not_called_scrambled(sheet):
    assert not [w for w in datasheet.read_text(sheet)["warnings"] if "scrambled" in w]


@pytest.mark.parametrize("line, term, count", [("one of the parts", "fT", 0), ("Transition frequency  fT  100 MHz", "ft", 1),
                                               ("turned one on", "Eon", 0), ("Gate charge Qg(tot)", "Qg", 1),
                                               ("Drain-source on-state resistance", "source on", 1)])
def test_a_short_term_starts_a_word(line, term, count):
    assert datasheet._hits(line, term)[0] == count


def test_a_long_search_stops_and_goes_on_where_it_was(tmp_path, monkeypatch):
    doc = Doc().text(20, 20, "page one voltage")
    for k in range(24):
        doc.page().text(20, 20, f"page {k + 2} voltage")
    path = doc.write(tmp_path / "manual.pdf")
    monkeypatch.setattr(datasheet, "READ_SECONDS", 0)
    out = datasheet.read_text(path, search="voltage")
    assert 1 < out["next_page"] <= datasheet.BATCH + 1 and "again" in out["warnings"][0]
    assert datasheet.read_text(path, search="voltage")["next_page"] > out["next_page"]
    monkeypatch.setattr(datasheet, "READ_SECONDS", 40)
    out = datasheet.read_text(path, search="voltage")
    assert "next_page" not in out and len(out["found"]) == 25


def test_an_index_that_points_back_to_itself(tmp_path):
    path = Doc().text(20, 20, "looped index voltage").write(tmp_path / "loop.pdf")
    raw = path.read_bytes()
    start = int(raw.rsplit(b"startxref", 1)[1].split()[0])
    path.write_bytes(raw.replace(b"trailer\n<<", b"trailer\n<< /Prev %d" % start).replace(b"trailer <<", b"trailer << /Prev %d" % start))
    assert b"/Prev" in path.read_bytes()
    assert "looped" in datasheet.read_text(path)["text"][0]["text"]


def test_a_download_that_times_out_is_tried_again(monkeypatch):
    calls = []

    def open_(*_, **__):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("The read operation timed out")
        a = Answer(b"%PDF-1.4 whole")
        a.headers = {"Content-Length": "14"}
        return a
    monkeypatch.setattr(datasheet.urllib.request, "build_opener", lambda *_: type("O", (), {"open": staticmethod(open_)}))
    assert datasheet.download("https://example.com/slow.pdf").is_file() and len(calls) == 2


def test_a_long_reading_stops_too(tmp_path, monkeypatch):
    doc = Doc()
    for _ in range(24):
        doc.page()
    path = doc.write(tmp_path / "drawings.pdf")
    monkeypatch.setattr(datasheet, "READ_SECONDS", 0)
    out = datasheet.read_text(path)
    assert 1 < out["next_page"] <= datasheet.BATCH + 1 and any("again" in w for w in out["warnings"])


def test_slow_pages_are_read_a_few_at_a_time(tmp_path, monkeypatch):
    """Pages full of drawings take seconds each: ten of them at once went far beyond the time meant for a call."""
    doc = Doc()
    for _ in range(24):
        doc.page()
    path = doc.write(tmp_path / "drawings.pdf")
    now, read = [0.0], datasheet.reader.read

    def slow(path, pages, **more):
        now[0] += 15 * len(pages)
        return read(path, pages, **more)

    monkeypatch.setattr(datasheet.reader, "read", slow)
    monkeypatch.setattr(datasheet.time, "monotonic", lambda: now[0])
    out = datasheet.read_text(path)
    assert now[0] <= 60 and out["next_page"] > 1


def test_pages_with_only_a_heading_are_told(tmp_path):
    """IRFR120N at LCSC: scanned pages under a line of text. Its values are on the pictures only."""
    doc = Doc().text(20, 20, "PD - 95067A")
    for k in range(5):
        doc.page().text(20, 20, "IRFR/U120NPbF")
    out = datasheet.read_text(doc.write(tmp_path / "scan.pdf"))
    assert any("6 of the 6 page(s)" in w and "render" in w for w in out["warnings"])


def test_a_page_of_text_brings_no_such_warning(tmp_path):
    doc = Doc()
    for k in range(12):
        doc.text(20, 20 + 14 * k, "Drain-source on-state resistance max 5.9 mOhm")
    assert not datasheet.read_text(doc.write(tmp_path / "text.pdf")).get("warnings")


@pytest.mark.parametrize("text, hint", [("Propagation delay time max 12 ns", "full name"), ("传输延迟时间 最大值 电源电压 工作温度 12 ns", "Chinese")])
def test_a_search_without_a_hit_says_what_to_try(tmp_path, monkeypatch, text, hint):
    path = Doc().text(20, 20, "x").write(tmp_path / "one.pdf")
    monkeypatch.setattr(datasheet, "_page_text", lambda page: "\n".join([text] * 20))
    out = datasheet.read_text(path, search="tpd")
    assert out["found"] == [] and any(hint in w for w in out["warnings"])
    assert not datasheet.read_text(path, search="12 ns").get("warnings")


def test_a_chinese_table_of_numbers_is_not_scrambled():
    rows = "10  100pF～1.0nF\n16  330pF～330pF\n01005  4.7nF～10nF\n" * 20
    assert datasheet._scrambled(rows)
    assert not datasheet._scrambled("X7R系列容值范围表\n产品  尺寸  电压\n" + rows)


def test_looking_for_the_mpn_keeps_to_the_time_too(tmp_path, monkeypatch):
    doc = Doc()
    for _ in range(24):
        doc.page()
    path = doc.write(tmp_path / "drawings.pdf")
    now, read = [0.0], datasheet.reader.read

    def slow(path, pages, **more):
        now[0] += 15 * len(pages)
        return read(path, pages, **more)

    monkeypatch.setattr(datasheet.reader, "read", slow)
    monkeypatch.setattr(datasheet.time, "monotonic", lambda: now[0])
    datasheet.read_text(path, mpn="FNR4030S4R7MT")
    assert now[0] <= 60
    now[0] = 0
    datasheet.read_text(path, pages=[24], mpn="FNR4030S4R7MT")
    assert now[0] <= 60


def _shown(tmp_path, ops):
    doc = Doc()
    doc.pages[-1].append(f"BT /F1 8 Tf 56 700 Td {ops} ET")
    path = doc.write(tmp_path / "shown.pdf")
    return datasheet.read_text(path)["text"][0]["text"], datasheet.reader.read(path)[0]


def test_words_moved_apart_without_a_space(tmp_path):
    """TI and Mornsun leave the space out and move the next word instead."""
    text, page = _shown(tmp_path, "[(For)-278(input)-300(voltages)-278(up)-10(to)-278(30)-278(V)] TJ")
    assert text == "For input voltages upto 30 V"
    assert [t.text for t in page.texts] == ["Forinputvoltagesupto30V"]          # a schematic's texts stay as they were


def test_letters_spaced_out_are_one_word(tmp_path):
    assert _shown(tmp_path, "2 Tc (ELECTRICAL DATA) Tj")[0] == "ELECTRICAL DATA"


@pytest.mark.parametrize("written, read", [("7 . 12  7 .5  7 .88", "7.12  7.5  7.88"), ("0. 25", "0.25"), ("10 .5 V", "10.5 V"),
                                           ("4. 25% Resin", "4. 25% Resin"), ("pin 3 . 5 pins", "pin 3.5 pins")])
def test_a_number_cut_by_spaces_is_one(tmp_path, written, read):
    assert _shown(tmp_path, f"({written}) Tj")[0] == read
