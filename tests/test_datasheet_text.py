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
    monkeypatch.setattr(datasheet.reader, "read", lambda *a: pytest.fail("read again"))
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
    ("Symbol", "Ω", "Ω"), ("Symbol", "5", "5"), ("Helvetica", "W", "W"), ("SegoeUISymbol", "W", "W"), ("Wingdings", "\uf0a3", "\uf0a3")])
def test_symbol_font_letters_are_greek(font, given, said):
    assert datasheet.reader.symbols(given, font) == said


def test_characters_the_font_does_not_name_are_marked(sheet, monkeypatch):
    real = datasheet.reader.read

    def read(path, pages):
        found = real(path, pages)
        for p in found:
            for t in p.texts:
                t.text = t.text.replace("Features", "(cid:5)(cid:12)V/K")
        return found
    monkeypatch.setattr(datasheet.reader, "read", read)
    out = datasheet.read_text(sheet, pages=[1])
    assert "\ufffd\ufffdV/K" in out["text"][0]["text"] and "\ufffd" in out["warnings"][0]


@pytest.mark.parametrize("mpn, found, closest", [
    ("BSC059N04LS6(RANGE:200-350)", True, None),        # LCSC adds the bin to the MPN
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
