"""Schematic edits never write over a change made on disk after they read the file."""
import threading
import time

import pytest

from kicad_mcp import schematic, server
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.schematic import StaleSchematicError, text_digest, write_checked

SCH = ('(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-2222-3333-4444-555555555555")\n'
       '  (paper "A4")\n'
       '  (text "spare GPIO8" (exclude_from_sim no) (at 50 50 0)\n'
       '    (effects (font (size 1.27 1.27)) (justify left bottom))\n'
       '    (uuid "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"))\n'
       '  (sheet_instances (path "/" (page "1"))))\n')


@pytest.fixture
def sch(tmp_path):
    p = tmp_path / "board.kicad_sch"
    p.write_text(SCH, encoding="utf-8")
    return p


def test_write_checked(tmp_path):
    p = tmp_path / "a.kicad_sch"
    p.write_text("one", encoding="utf-8")
    write_checked(p, "two", text_digest("one"))
    assert p.read_text() == "two"
    with pytest.raises(StaleSchematicError):
        write_checked(p, "three", text_digest("one"))
    assert p.read_text() == "two"
    write_checked(tmp_path / "new.kicad_sch", "fresh", None)  # a new file has nothing to compare


def test_a_failed_write_leaves_the_schematic_whole(tmp_path, monkeypatch):
    p = tmp_path / "a.kicad_sch"
    p.write_text("one", encoding="utf-8")

    def full_disk(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(schematic.os, "replace", full_disk)
    with pytest.raises(OSError):
        write_checked(p, "two" * 1000, text_digest("one"))
    assert p.read_text(encoding="utf-8") == "one"
    assert [f.name for f in tmp_path.iterdir()] == ["a.kicad_sch"]  # no temporary file left behind


def test_write_keeps_line_endings_and_writes_through_a_link(tmp_path):
    p = tmp_path / "a.kicad_sch"
    p.write_text("one\n", encoding="utf-8")
    write_checked(p, "two\nthree\n", text_digest("one\n"))
    expected = "two\nthree\n".encode().replace(b"\n", schematic.os.linesep.encode())
    assert p.read_bytes() == expected
    link = tmp_path / "link.kicad_sch"
    try:
        link.symlink_to(p)
    except OSError:
        return  # symlinks need privileges on Windows
    write_checked(link, "four\n", text_digest("two\nthree\n"))
    assert link.is_symlink() and p.read_text(encoding="utf-8") == "four\n"


def test_editor_refuses_to_save_over_a_change_on_disk(sch):
    editor = SchematicEditor.load(sch)
    saved_in_kicad = SCH.replace("A4", "A3")
    sch.write_text(saved_in_kicad, encoding="utf-8")
    with pytest.raises(StaleSchematicError):
        editor.save()
    assert sch.read_text() == saved_in_kicad


def test_editor_can_save_twice(sch):
    editor = SchematicEditor.load(sch)
    editor.save()
    editor.save()


def test_a_tool_reports_the_refusal_and_writes_nothing(sch, monkeypatch):
    real = SchematicEditor.edit_notes

    def edit_then_kicad_saves(self, replacements):
        out = real(self, replacements)
        sch.write_text(SCH.replace("A4", "A3"), encoding="utf-8")
        return out

    monkeypatch.setattr(SchematicEditor, "edit_notes", edit_then_kicad_saves)
    out = server.edit_notes(str(sch), {"spare GPIO8": "spare GPIO35"})
    assert out["error"] == "StaleSchematicError" and "remedy" in out
    assert "spare GPIO8" in sch.read_text() and "A3" in sch.read_text()


def test_unchanged_file_saves(sch):
    out = server.edit_notes(str(sch), {"spare GPIO8": "spare GPIO35"})
    assert "error" not in out
    assert "spare GPIO35" in sch.read_text()


def test_schematic_edits_run_one_at_a_time(sch):
    done = threading.Event()
    with schematic.EDIT_LOCK:
        t = threading.Thread(target=lambda: (server.edit_notes(str(sch), {"spare GPIO8": "x"}), done.set()))
        t.start()
        time.sleep(0.3)
        assert not done.is_set()  # waits for the edit holding the lock
    t.join(10)
    assert done.is_set()


def _finishes_while_locked(call) -> bool:
    """Whether `call` completes while another thread holds the edit lock."""
    done = threading.Event()
    holding, release = threading.Event(), threading.Event()

    def hold():
        with schematic.EDIT_LOCK:
            holding.set()
            release.wait(10)

    h = threading.Thread(target=hold)
    h.start()
    holding.wait(5)
    t = threading.Thread(target=lambda: (call(), done.set()))
    t.start()
    finished = done.wait(0.5)
    release.set()
    h.join(5), t.join(10)
    return finished


def test_slow_tools_that_pick_no_reference_do_not_wait_for_the_lock(tmp_path):
    missing = str(tmp_path / "missing.kicad_sch")
    assert _finishes_while_locked(lambda: server.route_nets(missing))
    assert _finishes_while_locked(lambda: server.assign_lcsc_parts(missing))


def test_tools_that_pick_references_wait_for_the_lock(sch):
    assert not _finishes_while_locked(lambda: server.add_symbol_to_schematic(str(sch), "Device:R", {}))
    assert not _finishes_while_locked(lambda: server.edit_notes(str(sch), {"spare GPIO8": "x"}))


def test_checking_and_writing_is_one_step(tmp_path):
    p = tmp_path / "a.kicad_sch"
    p.write_text("one", encoding="utf-8")
    assert not _finishes_while_locked(lambda: write_checked(p, "two", text_digest("one")))
    assert p.read_text() == "two"  # written once the lock was free

def test_reload_after_nested_saves(sch, monkeypatch):
    alerts = []
    monkeypatch.setattr(server.notify, "show", lambda title, message: alerts.append(message) or True)

    @server.tool_result
    def edit():
        original = sch.read_text()
        write_checked(sch, original + " ", text_digest(original))
        return {}

    @server.tool_result
    def twice():
        assert edit() == {}
        return edit()

    assert edit() == {}
    sch.with_name(f"~{sch.name}.lck").touch()
    result = twice()
    assert result["kicad_reload"] == {"message": alerts[0], "alert_shown": True}
    assert len(alerts) == 1
    assert all(s in alerts[0] for s in (sch.name, "File > Revert", "Do not save first", "unsaved"))

    @server.tool_result
    def fail():
        edit()
        raise ValueError("failed")

    assert "error" in fail()
    assert len(alerts) == 1


def test_tool_reload_without_kicad(sch, monkeypatch):
    alerts = []
    monkeypatch.setattr(server.notify, "show", lambda title, message: alerts.append(message) or False)
    monkeypatch.setattr(server, "install", lambda: None)
    monkeypatch.setattr(server, "symbol_index", lambda *_: None)

    def label(editor, *args, **kwargs):
        editor.tree.append(schematic.sexpr.make("comment", "test"))
        return {}

    def route(install, index, path, *, dry_run, **kwargs):
        if not dry_run:
            editor = SchematicEditor.load(path)
            label(editor)
            editor.save()
        return {"written": not dry_run}

    monkeypatch.setattr(SchematicEditor, "label_pins", label)
    monkeypatch.setattr(server.wiring, "route_and_verify", route)
    sch.with_name(f"~{sch.name}.lck").touch()
    assert server.route_nets(str(sch), dry_run=True) == {"written": False}
    assert not alerts
    assert server.label_pins(str(sch), "J1", {"1": "LED"})["kicad_reload"]["alert_shown"] is False
    assert server.route_nets(str(sch))["kicad_reload"]["alert_shown"] is False
    assert len(alerts) == 2
