"""render_pcb_3d: a headless 3D image of the board, via kicad-cli pcb render.

Checking milled cutouts or 3D models meant asking the user to open the 3D
viewer. kicad-cli renders the same scene to a PNG; the tool returns the file
and, by default, the image itself so the model can look at it.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import cli, server
from kicad_mcp.errors import CliError, ToolInputError
from mcp.server.mcpserver import Image
from pcb_fixture import pcb_file  # noqa: F401 - fixture


@pytest.fixture
def fake_cli(monkeypatch, tmp_path):
    seen = {}

    def fake_run(install, args, timeout=cli.DEFAULT_TIMEOUT):
        seen["args"] = args
        out = Path(args[args.index("-o") + 1])
        out.write_bytes(b"\x89PNG\r\n\x1a\n")
        return {"command": " ".join(args), "returncode": 0,
                "stdout": "Loading\n" + "Build Tech layer\n" * 80 + "Successfully created 3D render image",
                "stderr": ""}

    monkeypatch.setattr(cli, "run_cli", fake_run)
    board = tmp_path / "b.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    return seen, board


INSTALL = SimpleNamespace(cli_path=Path("kicad-cli.exe"))


def test_render_passes_the_view_through(fake_cli, tmp_path):
    seen, board = fake_cli
    out = cli.render_pcb(INSTALL, board, output=tmp_path / "iso.png", side="bottom",
                         width=800, height=600, quality="high", rotate="-45,0,45",
                         zoom=1.5, perspective=True)

    args = seen["args"]
    assert args[:2] == ["pcb", "render"]
    assert args[args.index("--side") + 1] == "bottom"
    assert args[args.index("--width") + 1] == "800"
    assert args[args.index("--height") + 1] == "600"
    assert args[args.index("--quality") + 1] == "high"
    assert args[args.index("--rotate") + 1] == "-45,0,45"
    assert args[args.index("--zoom") + 1] == "1.5"
    assert "--perspective" in args
    assert args[-1] == str(board)
    assert out["output_file"] == str(tmp_path / "iso.png")
    assert len(out["stdout"]) < 400  # progress chatter trimmed
    assert not list(tmp_path.glob(".kicad-mcp-render-*"))


def test_render_defaults_to_distinct_private_paths(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    temp_root = tmp_path / "previews"
    temp_root.mkdir()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(temp_root))
    other = tmp_path / "other" / board.name
    other.parent.mkdir()
    other.write_text("(kicad_pcb)", encoding="utf-8")
    out = cli.render_pcb(INSTALL, board)
    second = cli.render_pcb(INSTALL, other)

    path = Path(out["output_file"])
    assert path.parent.parent == temp_root
    assert path.name == "b-top.png"
    assert path != Path(second["output_file"])
    if os.name == "posix":
        assert path.parent.stat().st_mode & 0o077 == 0
        assert Path(second["output_file"]).parent.stat().st_mode & 0o077 == 0


def test_render_failure_keeps_previous_output_and_returns_no_image(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    existing = tmp_path / "top.png"
    existing.write_bytes(b"previous image")

    def fail(install, args):
        Path(args[args.index("-o") + 1]).write_bytes(b"incomplete image")
        return {"returncode": 3, "stdout": "", "stderr": "render failed"}

    monkeypatch.setattr(cli, "run_cli", fail)
    out = cli.render_pcb(INSTALL, board, output=existing)

    assert out["output_file"] is None
    assert existing.read_bytes() == b"previous image"
    assert not list(tmp_path.glob(".kicad-mcp-render-*"))


@pytest.mark.skipif(os.name != "posix", reason="checks POSIX output permissions")
def test_explicit_render_preserves_existing_file_permissions(fake_cli, tmp_path):
    _, board = fake_cli
    output = tmp_path / "private.png"
    output.write_bytes(b"previous image")
    output.chmod(0o600)
    result = cli.render_pcb(INSTALL, board, output=output)

    assert result["output_file"] == str(output)
    assert output.stat().st_mode & 0o777 == 0o600


def test_default_previews_are_retained_up_to_the_limit(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(cli, "_PREVIEW_LIMIT", 2)
    try:
        paths = [Path(cli.render_pcb(INSTALL, board)["output_file"]) for _ in range(3)]
        assert not paths[0].parent.exists()
        assert paths[1].is_file() and paths[2].is_file()
    finally:
        cli.clear_previews()
    assert not list(tmp_path.glob(".kicad-mcp-render-*"))


def test_failed_default_render_keeps_primary_error_and_cleans_up(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))

    def fail(install, args):
        raise CliError("render timed out")

    monkeypatch.setattr(cli, "run_cli", fail)
    with pytest.raises(CliError, match="render timed out"):
        cli.render_pcb(INSTALL, board)
    assert not list(tmp_path.glob(".kicad-mcp-render-*"))


def test_inline_render_uses_bytes_captured_before_publishing(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    output = tmp_path / "top.png"
    render = cli.render_pcb

    def publish_then_replace(*args, **kwargs):
        result = render(*args, **kwargs)
        output.write_bytes(b"another image")
        return result

    monkeypatch.setattr(cli, "render_pcb", publish_then_replace)
    monkeypatch.setattr(server, "install", lambda: INSTALL)
    info, image = server.render_pcb_3d(str(board), output=str(output))

    assert info["output_file"] == str(output)
    assert image.data == b"\x89PNG\r\n\x1a\n"
    assert "image_bytes" not in info


@pytest.mark.parametrize("kwargs", [
    {"side": "diagonal"}, {"quality": "ultra"}, {"output": "x.bmp"}, {"width": 0},
])
def test_render_rejects_bad_options(fake_cli, kwargs):
    _, board = fake_cli

    with pytest.raises(ToolInputError):
        cli.render_pcb(INSTALL, board, **kwargs)


@pytest.mark.requires_kicad
def test_render_tool_returns_the_image(pcb_file, tmp_path):
    result = server.render_pcb_3d(str(pcb_file), output=str(tmp_path / "top.png"),
                                  width=400, height=300)

    info, image = result
    assert isinstance(image, Image)
    assert info["returncode"] == 0
    assert Path(info["output_file"]).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.requires_kicad
def test_render_tool_without_inline_returns_only_the_path(pcb_file, tmp_path):
    info = server.render_pcb_3d(str(pcb_file), output=str(tmp_path / "top.png"),
                                width=400, height=300, inline=False)

    assert isinstance(info, dict)
    assert Path(info["output_file"]).is_file()


def test_render_tool_error_is_data(tmp_path):
    out = server.render_pcb_3d(str(tmp_path / "nope.kicad_pcb"))

    assert out["error"] == "ToolInputError"


@pytest.mark.parametrize("cleanup", ["eviction", "shutdown"])
def test_explicit_export_beside_a_default_preview_is_retained(fake_cli, monkeypatch, tmp_path, cleanup):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(cli, "_PREVIEW_LIMIT", 1)
    previous = Path(cli.render_pcb(INSTALL, board)["output_file"])
    explicit = previous.with_name("keep.jpg")
    assert cli.render_pcb(INSTALL, board, output=explicit)["output_file"] == str(explicit)

    if cleanup == "eviction":
        cli.render_pcb(INSTALL, board)
    else:
        cli.clear_previews()

    assert not previous.exists()
    assert explicit.is_file()
    cli.clear_previews()


def test_explicit_render_cannot_replace_a_managed_preview(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    path = Path(cli.render_pcb(INSTALL, board)["output_file"])
    before = path.read_bytes()

    with pytest.raises(ToolInputError, match="managed default preview"):
        cli.render_pcb(INSTALL, board, output=path)

    assert path.read_bytes() == before
    cli.clear_previews()


def test_explicit_output_rejects_an_alias_of_a_managed_preview(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    path = Path(cli.render_pcb(INSTALL, board)["output_file"])
    alias = path.with_name("alias.png")
    try:
        os.link(path, alias)
    except OSError:
        pytest.skip("the test volume cannot create a hard link")
    with pytest.raises(ToolInputError, match="managed default preview"):
        cli.render_pcb(INSTALL, board, output=alias)
    cli.clear_previews()


def test_cleanup_does_not_delete_a_replacement_at_a_preview_path(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    path = Path(cli.render_pcb(INSTALL, board)["output_file"])
    replacement = path.with_name("replacement.png")
    replacement.write_bytes(b"explicit export by another process")
    replacement.replace(path)

    cli.clear_previews()

    assert path.read_bytes() == b"explicit export by another process"


def test_cleanup_leaves_a_preview_modified_by_another_writer(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    path = Path(cli.render_pcb(INSTALL, board)["output_file"])
    path.write_bytes(b"preview replaced in place by another writer")

    cli.clear_previews()

    assert path.read_bytes() == b"preview replaced in place by another writer"


def test_cleanup_spares_an_edit_with_the_same_size_and_timestamps(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    path = Path(cli.render_pcb(INSTALL, board)["output_file"])
    original = path.stat()
    stamp = cli._preview_stamp(path)
    edited = b"x" * original.st_size
    path.write_bytes(edited)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    # Windows st_ctime can still be the original creation time after this edit.
    monkeypatch.setattr(cli, "_preview_stamp", lambda path: stamp)

    cli.clear_previews()

    assert path.read_bytes() == edited


def test_distinct_case_spelling_can_be_an_explicit_output(fake_cli, monkeypatch, tmp_path):
    _, board = fake_cli
    cli.clear_previews()
    monkeypatch.setattr(cli.tempfile, "tempdir", str(tmp_path))
    preview = Path(cli.render_pcb(INSTALL, board)["output_file"])
    explicit = preview.with_name(preview.name.upper())
    try:
        if explicit.exists():
            pytest.skip("requires a case-sensitive directory")
        explicit.write_bytes(b"old")

        result = cli.render_pcb(INSTALL, board, output=explicit)
        assert result["output_file"] == str(explicit)
    finally:
        cli.clear_previews()
    assert explicit.is_file()
