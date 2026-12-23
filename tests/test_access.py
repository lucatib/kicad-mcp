"""What clients may reach: path roots, and whether run_kicad_script is offered."""
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from kicad_mcp import access, transport
from kicad_mcp.access import PathOutsideRootsError, check_call
from kicad_mcp.errors import NotConnectedError


@pytest.fixture(autouse=True)
def _reset_policy():
    saved = (access.POLICY.script, list(access.POLICY.roots), access.POLICY.require_live_placement)
    yield
    access.POLICY.script, access.POLICY.roots, access.POLICY.require_live_placement = saved


def tool(path=None, output=None, sources=None, old=None, parent=None, file=None, name=None):
    return "ran"


@pytest.mark.parametrize("transport_name, roots, allow, expected", [
    ("stdio", None, None, True),
    ("http", None, None, False),
    ("sse", None, None, False),
    ("stdio", "root", None, False),
    ("http", None, True, True),
    ("stdio", None, False, False),
])
def test_script_default_follows_transport_and_roots(tmp_path, transport_name, roots, allow, expected):
    policy = access.configure(transport_name, [str(tmp_path)] if roots else None, allow)
    assert policy.script is expected


def test_root_must_be_a_folder(tmp_path):
    with pytest.raises(SystemExit):
        access.configure("stdio", [str(tmp_path / "missing")])


def test_no_roots_means_no_check(tmp_path):
    access.configure("stdio")
    check_call(tool, (), {"path": "/anywhere/board.kicad_pcb"})


def test_paths_inside_roots_pass(tmp_path):
    access.configure("http", [str(tmp_path)])
    (tmp_path / "proj").mkdir()
    check_call(tool, (str(tmp_path / "proj" / "a.kicad_sch"),), {"output": str(tmp_path / "out")})
    check_call(tool, (), {"sources": [str(tmp_path / "a.SchDoc"), str(tmp_path / "b.PcbDoc")]})
    check_call(tool, (), {"name": "/etc/passwd"})  # not a path parameter


@pytest.mark.parametrize("kwargs", [
    {"path": "/etc/passwd"},
    {"output": "{root}/../outside.pdf"},
    {"sources": ["{root}/ok.SchDoc", "/tmp/elsewhere.SchDoc"]},
])
def test_paths_outside_roots_are_refused(tmp_path, kwargs):
    root = tmp_path / "root"
    root.mkdir()
    access.configure("http", [str(root)])
    kwargs = {k: ([x.format(root=root) for x in v] if isinstance(v, list) else v.format(root=root))
              for k, v in kwargs.items()}
    with pytest.raises(PathOutsideRootsError):
        check_call(tool, (), kwargs)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlink_out_of_a_root_is_refused(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir(), outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    access.configure("http", [str(root)])
    with pytest.raises(PathOutsideRootsError):
        check_call(tool, (), {"path": str(root / "link" / "board.kicad_pcb")})


def test_old_may_be_a_git_revision_but_not_a_file_outside(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "old.kicad_pcb"
    outside.write_text("")
    access.configure("http", [str(root)])
    check_call(tool, (), {"path": str(root / "new.kicad_pcb"), "old": "HEAD~3"})
    with pytest.raises(PathOutsideRootsError):
        check_call(tool, (), {"path": str(root / "new.kicad_pcb"), "old": str(outside)})


def test_sheet_file_is_checked_against_its_parent_folder(tmp_path):
    access.configure("http", [str(tmp_path)])
    parent = str(tmp_path / "main.kicad_sch")
    check_call(tool, (), {"parent": parent, "file": "power.kicad_sch"})
    with pytest.raises(PathOutsideRootsError):
        check_call(tool, (), {"parent": parent, "file": "../../power.kicad_sch"})


def test_a_tool_returns_the_refusal_as_data(tmp_path):
    from kicad_mcp import server
    access.configure("http", [str(tmp_path)])
    out = server.open_schematic("/etc/passwd")
    assert out["error"] == "PathOutsideRootsError"
    assert "remedy" in out


def _editor(monkeypatch, path, *, project_dir=None, session=None):
    from kicad_mcp import server
    project_dir = path.parent if project_dir is None else project_dir

    def expand(variable):
        assert variable == "${FILEPATH}"
        return str(path)

    board = SimpleNamespace(name=path.name, get_project=lambda: SimpleNamespace(path=str(project_dir)),
                            expand_text_variables=expand)
    client = SimpleNamespace(get_board=lambda: board, get_version=lambda: "10.0.8",
                             get_api_version=lambda: "0.5")
    monkeypatch.setattr(session or server.SESSION, "connect", lambda **kwargs: client)
    return board


def test_pathless_read_checks_the_active_board_each_time(tmp_path, monkeypatch):
    from kicad_mcp import server
    root = tmp_path / "project"
    other = tmp_path / "project-other"
    root.mkdir()
    other.mkdir()
    board = root / "board.kicad_pcb"
    board.touch()
    outside = other / board.name
    outside.touch()
    access.configure("stdio", [str(root)])
    _editor(monkeypatch, board, project_dir=other)
    monkeypatch.setattr(server.pcb_live, "summary", lambda live: {"name": live.name})
    assert server.get_board_summary() == {"name": board.name, "path": str(board.resolve())}

    _editor(monkeypatch, outside, project_dir=root)
    assert server.get_board_summary()["error"] == "PathOutsideRootsError"
    assert server.list_footprints()["error"] == "PathOutsideRootsError"
    status = server.SESSION.status()
    assert status["connected"] and not status["board_open"]
    assert "board_name" not in status

    monkeypatch.setattr(server.pcb_file, "summary", lambda path: {"saved": path})
    assert server.get_board_summary(path=str(board)) == {"saved": str(board)}


@pytest.mark.parametrize("kind", ["unsaved", "relative", "directory", "symlink"])
def test_rooted_live_reads_require_a_saved_pcb(tmp_path, monkeypatch, kind):
    from kicad_mcp import server
    root = tmp_path / "project"
    root.mkdir()
    board = root / "board.kicad_pcb"
    if kind == "relative":
        board.touch()
        monkeypatch.chdir(root)
        board = board.relative_to(root)
    elif kind == "directory":
        board.mkdir()
    elif kind == "symlink":
        outside = tmp_path / board.name
        outside.touch()
        try:
            board.symlink_to(outside)
        except OSError:
            pytest.skip("the platform cannot create a symlink")

    access.configure("stdio", [str(root)])
    _editor(monkeypatch, board)
    out = server.get_board_summary()
    assert out["error"] == ("PathOutsideRootsError" if kind == "symlink" else "ToolInputError")
    assert "remedy" in out


def test_unrooted_live_reads_work_without_a_saved_file(tmp_path, monkeypatch):
    from kicad_mcp import server
    access.configure("stdio")
    board = _editor(monkeypatch, tmp_path / "untitled.kicad_pcb")
    monkeypatch.setattr(server.pcb_live, "summary", lambda live: {"name": live.name})
    assert server.get_board_summary() == {"name": board.name, "path": None}


def test_unrooted_summary_names_the_saved_board(tmp_path, monkeypatch):
    from kicad_mcp import server
    access.configure("stdio")
    board = tmp_path / "board.kicad_pcb"
    board.touch()
    _editor(monkeypatch, board, project_dir=tmp_path / "elsewhere")
    monkeypatch.setattr(server.pcb_live, "summary", lambda live: {"name": live.name})
    assert server.get_board_summary()["path"] == str(board.resolve())


@pytest.mark.parametrize("problem, error", [
    ("different_board", "ToolInputError"),
    ("unsaved_board", "ToolInputError"),
    ("out_of_scope", "PathOutsideRootsError"),
    ("offline", "NotConnectedError"),
    ("no_editor", "NoEditorOpenError"),
])
def test_require_live_placement_refuses_file_fallback(tmp_path, monkeypatch, problem, error):
    from kicad_mcp import server
    root = tmp_path / "project"
    root.mkdir()
    board = root / "board.kicad_pcb"
    if problem != "unsaved_board":
        board.write_text("saved")
    access.configure("stdio", [str(root)] if problem == "out_of_scope" else None,
                     require_live_placement=True)

    if problem == "offline":
        def offline(**kwargs):
            raise NotConnectedError("KiCad disconnected")

        monkeypatch.setattr(server._PLACEMENT_SESSION, "connect", offline)
    elif problem == "no_editor":
        def no_editor():
            raise RuntimeError("Expected to be able to retrieve at least one board")

        client = SimpleNamespace(get_board=no_editor)
        monkeypatch.setattr(server._PLACEMENT_SESSION, "connect", lambda **kwargs: client)
    else:
        active = board if problem == "unsaved_board" else tmp_path / board.name
        if problem != "unsaved_board":
            active.touch()
        _editor(monkeypatch, active, project_dir=root, session=server._PLACEMENT_SESSION)

    def unexpected(*args, **kwargs):
        pytest.fail("the placement must be refused before any edit")

    monkeypatch.setattr(server.board_edit, "place_footprints", unexpected)
    monkeypatch.setattr(server.pcb_live, "place", unexpected)
    result = server.place_footprints(str(board), [{"reference": "J1", "x": 12, "y": 14}])
    assert result["error"] == error
    assert "remedy" in result


def test_required_live_placement_uses_the_existing_undo_and_drag_path(tmp_path, monkeypatch):
    from kicad_mcp import server
    board = tmp_path / "board.kicad_pcb"
    board.touch()
    live = _editor(monkeypatch, board, session=server._PLACEMENT_SESSION)
    access.configure("stdio", [str(tmp_path)], require_live_placement=True)
    placements = [{"reference": "J1", "x": 12, "y": 14}]
    connect = server._PLACEMENT_SESSION.connect

    def connect_for_placement(**kwargs):
        assert server._PLACEMENT_LOCK.locked()
        return connect(**kwargs)

    def unexpected_read_client(**kwargs):
        pytest.fail("required placement must use its own IPC client")

    monkeypatch.setattr(server._PLACEMENT_SESSION, "connect", connect_for_placement)
    monkeypatch.setattr(server.SESSION, "connect", unexpected_read_client)

    def place(editor, specs, drag_tracks):
        assert server._PLACEMENT_LOCK.locked()
        assert editor is live and specs == placements and drag_tracks
        return placements, 2

    monkeypatch.setattr(server.pcb_live, "place", place)
    assert server.place_footprints(str(board), placements, drag_tracks=True) == {
        "board": str(board), "live": True, "placed": placements, "tracks_dragged": 2,
    }


def test_placement_uses_file_fallback_by_default(tmp_path, monkeypatch):
    from kicad_mcp import server
    root = tmp_path / "project"
    root.mkdir()
    board = root / "board.kicad_pcb"
    board.touch()
    other = tmp_path / "other.kicad_pcb"
    other.touch()
    _editor(monkeypatch, other)
    access.configure("stdio", [str(root)])
    monkeypatch.setattr(server.board_edit, "place_footprints",
                        lambda path, placements, drag_tracks: {"board": path, "placed": placements})
    placements = [{"reference": "J1", "x": 12, "y": 14}]
    assert server.place_footprints(str(board), placements) == {"board": str(board), "placed": placements}


def test_parse_reads_trust_project_code_from_flag_and_env():
    assert not transport.parse(["--http"], env={}).trust_project_code
    assert transport.parse(["--http", "--trust-project-code"], env={}).trust_project_code
    assert transport.parse(["--http"], env={"KICAD_MCP_TRUST_PROJECT_CODE": "1"}).trust_project_code
    assert not transport.parse(["--http"], env={"KICAD_MCP_TRUST_PROJECT_CODE": "0"}).trust_project_code


def test_trusted_project_code_runs_over_http_but_datasheets_stay_public():
    access.configure("http", trust_project_code=True)
    try:
        assert access.describe()["kikit_panels"] == "enabled"
        assert access.describe()["spice_project_config"] == "honoured"
        access.check_kikit()
        assert access.POLICY.project_code and not access.POLICY.local
        with pytest.raises(access.ToolInputError, match="public address"):
            from kicad_mcp import datasheet
            datasheet.check_url("http://127.0.0.1/x.pdf")
    finally:
        access.configure("stdio")


def test_parse_reads_roots_and_script_from_flags_and_env(tmp_path):
    o = transport.parse(["--root", str(tmp_path), "--root", str(tmp_path / "b")], env={})
    assert o.roots == [str(tmp_path), str(tmp_path / "b")] and o.allow_script is None
    o = transport.parse([], env={"KICAD_MCP_ROOTS": os.pathsep.join(["/a", "/b"]), "KICAD_MCP_ENABLE_SCRIPT": "1"})
    assert o.roots == ["/a", "/b"] and o.allow_script is True
    assert transport.parse([], env={"KICAD_MCP_ENABLE_SCRIPT": "0"}).allow_script is False
    assert transport.parse([], env={"KICAD_MCP_ENABLE_SCRIPT": "true"}).allow_script is None
    assert transport.parse(["--no-script"], env={"KICAD_MCP_ENABLE_SCRIPT": "1"}).allow_script is False
    assert transport.parse(["--http", "--allow-script"], env={}).allow_script is True


def test_require_live_placement_is_a_server_option(tmp_path):
    assert not transport.parse([], env={}).require_live_placement
    opts = transport.parse(["--require-live-placement", "--root", str(tmp_path)], env={})
    access.configure(opts.transport, opts.roots, opts.allow_script,
                     require_live_placement=opts.require_live_placement)
    assert access.describe()["require_live_placement"] is True


@pytest.mark.parametrize("args, offered", [
    (("stdio",), True),
    (("http",), False),
    (("http", None, True), True),
    (("stdio", None, False), False),
])
def test_script_tool_is_listed_only_when_allowed(args, offered):
    code = ("import asyncio, json, sys; from kicad_mcp.server import mcp, apply_access; "
            f"apply_access(*{args!r}); "
            "print(json.dumps([t.name for t in asyncio.run(mcp.list_tools())]))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KICAD_MCP_")}
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                         check=True, timeout=60, stdin=subprocess.DEVNULL)
    names = json.loads(res.stdout.strip().splitlines()[-1])
    assert "list_footprints" in names
    assert ("run_kicad_script" in names) is offered



@pytest.mark.parametrize("transport_name, roots, allow, enabled", [
    ("stdio", None, None, True),
    ("stdio", "root", False, True),
    ("http", None, True, False),
    ("sse", None, None, False),
])
def test_kikit_panels_only_over_stdio(tmp_path, transport_name, roots, allow, enabled):
    access.configure(transport_name, [str(tmp_path)] if roots else None, allow)
    assert access.describe()["kikit_panels"] == ("enabled" if enabled else "disabled")
    assert access.describe()["spice_project_config"] == ("honoured" if enabled else "ignored")
    if enabled:
        access.check_kikit()
    else:
        with pytest.raises(access.ToolInputError, match="HTTP/SSE"):
            access.check_kikit()
    access.configure("stdio")
