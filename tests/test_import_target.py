"""Where imported pages go: a new project, or new sheets of an existing one (pdf/target.py)."""

import json
from pathlib import Path

import pytest

from kicad_mcp.errors import ToolInputError
from kicad_mcp.pdf import target


def _project(folder: Path, name: str = "board") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.kicad_pro").write_text("{}", encoding="utf-8")
    (folder / f"{name}.kicad_sch").write_text('(kicad_sch (version 20250114) (uuid "a"))', encoding="utf-8")
    return folder / f"{name}.kicad_pro"


@pytest.fixture
def kicad(monkeypatch, tmp_path):
    """What the machine shows: a live board, KiCad's window titles, its config."""
    state = {"board": None, "titles": [], "open": [], "history": []}
    cfg = tmp_path / "cfg" / "kicad.json"
    cfg.parent.mkdir()

    def config_files():
        cfg.write_text(json.dumps({"system": {"open_projects": [str(p) for p in state["open"]],
                                              "file_history": [str(p) for p in state["history"]]}}),
                       encoding="utf-8")
        return [cfg]

    monkeypatch.setattr(target, "_live_board", lambda: state["board"])
    monkeypatch.setattr(target, "_running_titles", lambda: state["titles"])
    monkeypatch.setattr(target, "_config_files", config_files)
    return state


def test_project_root_forms(tmp_path):
    pro = _project(tmp_path / "p")
    root = (tmp_path / "p" / "board.kicad_sch").resolve()
    assert target.project_root(pro) == root
    assert target.project_root(tmp_path / "p") == root
    assert target.project_root(root) == root
    sub = tmp_path / "p" / "power.kicad_sch"
    sub.write_text("(kicad_sch)", encoding="utf-8")
    assert target.project_root(sub) == root
    with pytest.raises(ToolInputError, match="No KiCad project"):
        target.project_root(tmp_path / "nothing")


def test_new_is_new(kicad, tmp_path):
    kicad["board"] = (tmp_path / "p" / "board.kicad_pcb")
    t = target.resolve(None, "new", None, pages=1, explicit_out=False)
    assert (t.mode, t.root) == ("new", None)


def test_bad_mode_refused(kicad):
    with pytest.raises(ToolInputError, match="mode"):
        target.resolve(None, "merge", None, pages=1, explicit_out=False)


def test_add_with_project(kicad, tmp_path):
    pro = _project(tmp_path / "p")
    t = target.resolve(None, "add", str(pro), pages=3, explicit_out=False)
    assert t.mode == "add" and t.root == (tmp_path / "p" / "board.kicad_sch").resolve()


def test_add_without_open_project_is_refused(kicad):
    with pytest.raises(ToolInputError, match="No project to add"):
        target.resolve(None, "add", None, pages=1, explicit_out=False)


def test_open_project_from_live_board(kicad, tmp_path):
    _project(tmp_path / "p")
    kicad["board"] = tmp_path / "p" / "board.kicad_pcb"
    root, why = target.open_project(None)
    assert root == (tmp_path / "p" / "board.kicad_sch").resolve() and "board" in why


def test_open_project_needs_kicad_running(kicad, tmp_path):
    kicad["open"] = [_project(tmp_path / "p")]          # left over from KiCad's last session
    kicad["titles"] = []
    root, why = target.open_project(None)
    assert root is None and "not running" in why


def test_open_project_title_must_match(kicad, tmp_path):
    kicad["open"] = [_project(tmp_path / "old", "old")]
    kicad["history"] = [_project(tmp_path / "p", "board"), tmp_path / "old" / "old.kicad_pro"]
    kicad["titles"] = ["board — KiCad 10.0"]
    root, why = target.open_project(None)
    assert root == (tmp_path / "p" / "board.kicad_sch").resolve()
    kicad["titles"] = ["Schematic Editor"]               # running, but no title names a known project
    assert target.open_project(None)[0] is None


def test_title_match_is_a_whole_name(kicad, tmp_path):
    kicad["history"] = [_project(tmp_path / "p", "Ki")]
    kicad["titles"] = ["KiCad 10.0"]
    assert target.open_project(None)[0] is None


def test_several_open_is_none(kicad, tmp_path):
    kicad["open"] = [_project(tmp_path / "a", "alpha"), _project(tmp_path / "b", "beta")]
    kicad["titles"] = ["alpha — KiCad 10.0", "beta [beta/] — Schematic Editor"]
    root, why = target.open_project(None)
    assert root is None and "several" in why


def test_auto_one_page_open_project_adds(kicad, tmp_path):
    _project(tmp_path / "p")
    kicad["board"] = tmp_path / "p" / "board.kicad_pcb"
    t = target.resolve(None, "auto", None, pages=1, explicit_out=False)
    assert t.mode == "add" and t.reason.startswith("one page and")


def test_auto_several_pages_is_new(kicad, tmp_path):
    _project(tmp_path / "p")
    kicad["board"] = tmp_path / "p" / "board.kicad_pcb"
    t = target.resolve(None, "auto", None, pages=2, explicit_out=False)
    assert (t.mode, t.reason) == ("new", "several pages")


def test_auto_output_dir_is_new(kicad, tmp_path):
    _project(tmp_path / "p")
    kicad["board"] = tmp_path / "p" / "board.kicad_pcb"
    t = target.resolve(None, "auto", None, pages=1, explicit_out=True)
    assert t.mode == "new" and "output_dir" in t.reason


def test_auto_nothing_open_is_new(kicad):
    t = target.resolve(None, "auto", None, pages=1, explicit_out=False)
    assert t.mode == "new" and t.root is None


def test_project_with_new_is_refused(kicad, tmp_path):
    with pytest.raises(ToolInputError, match="project"):
        target.resolve(None, "new", str(_project(tmp_path / "p")), pages=1, explicit_out=False)
