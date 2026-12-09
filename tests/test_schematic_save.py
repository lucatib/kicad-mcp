from pathlib import Path

import pytest

from kicad_mcp import editor as editor_module
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.errors import ToolInputError


@pytest.fixture
def schematic(tmp_path):
    path = tmp_path / "board.kicad_sch"
    path.write_text(
        '(kicad_sch (version 20250114) (generator "test") (paper "A4") '
        '(text "Original note" (at 100 100 0) (effects (font (size 1 1)))))\n',
        encoding="utf-8",
    )
    return path


def test_stale_editor_cannot_overwrite_a_newer_save(schematic):
    first, stale = (SchematicEditor.load(schematic) for _ in range(2))
    first.edit_notes({"Original note": "Keep this change"})
    stale.edit_notes({"Original note": "Stale edit"})
    first.save()
    latest = schematic.read_bytes()

    with pytest.raises(ToolInputError, match="changed since it was loaded"):
        stale.save()

    assert schematic.read_bytes() == latest
    assert list(schematic.parent.iterdir()) == [schematic]


def test_same_size_edit_with_unchanged_metadata_is_refused(schematic, monkeypatch):
    editor = SchematicEditor.load(schematic)
    editor.edit_notes({"Original note": "Prepared edit"})
    captured = editor_module._revision(schematic)
    external = schematic.read_bytes().replace(b"Original note", b"DifferentNote")
    assert len(external) == schematic.stat().st_size
    schematic.write_bytes(external)
    monkeypatch.setattr(editor_module, "_revision", lambda path: captured)

    with pytest.raises(ToolInputError, match="changed since it was loaded"):
        editor.save()

    assert schematic.read_bytes() == external


def test_schematic_editor_lock_is_preserved(schematic):
    editor = SchematicEditor.load(schematic)
    editor.edit_notes({"Original note": "Agent edit"})
    lock = schematic.with_name(f"~{schematic.name}.lck")
    lock.write_text("existing owner", encoding="utf-8")

    with pytest.raises(ToolInputError, match="locked by KiCad"):
        editor.save()

    assert "Original note" in schematic.read_text(encoding="utf-8")
    assert lock.read_text(encoding="utf-8") == "existing owner"


def test_schematic_editor_respects_a_lock_beside_a_symlink(schematic):
    alias = schematic.with_name("alias.kicad_sch")
    try:
        alias.symlink_to(schematic)
    except OSError:
        pytest.skip("the platform cannot create a symlink")
    lock = alias.with_name(f"~{alias.name}.lck")
    lock.write_text("existing owner", encoding="utf-8")

    with pytest.raises(ToolInputError, match=lock.name):
        SchematicEditor.load(alias).save()

    assert lock.read_text(encoding="utf-8") == "existing owner"
    assert not schematic.with_name(f"~{schematic.name}.lck").exists()


def test_open_root_schematic_blocks_edit_to_its_subsheet(schematic):
    root = schematic.with_name("root.kicad_sch")
    root.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
    root.write_text(
        f'(kicad_sch (uuid "root") (sheet (uuid "child") (property "Sheetfile" "{schematic.name}")))',
        encoding="utf-8",
    )
    root.with_name(f"~{root.name}.lck").touch()

    with pytest.raises(ToolInputError, match="root.kicad_sch is locked"):
        SchematicEditor.load(schematic).save()

    assert not schematic.with_name(f"~{schematic.name}.lck").exists()


def test_failed_atomic_replace_keeps_original_and_releases_lock(schematic, monkeypatch):
    original = schematic.read_bytes()
    editor = SchematicEditor.load(schematic)
    editor.edit_notes({"Original note": "Agent edit"})

    def fail(self, target):
        raise OSError("disk write failed")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="disk write failed"):
        editor.save()

    assert schematic.read_bytes() == original
    assert list(schematic.parent.iterdir()) == [schematic]


def _parent_sheet(path, child, *, project=False):
    if project:
        path.with_suffix(".kicad_pro").write_text("{}", encoding="utf-8")
    path.write_text(
        f'(kicad_sch (uuid "{path.stem}") (sheet (uuid "child") (property "Sheetfile" "{child.name}")))',
        encoding="utf-8",
    )
    return path


def test_mcp_lock_owner_is_distinct_from_current_kicad_user(schematic, monkeypatch):
    import json

    monkeypatch.setattr(editor_module.getpass, "getuser", lambda: "reviewer")
    lock = schematic.with_name(f"~{schematic.name}.lck")
    with editor_module._lock_schematic(schematic):
        owner = json.loads(lock.read_text(encoding="utf-8"))
        assert owner["username"] != "reviewer"
        assert "KiCad MCP" in owner["username"]
    assert not lock.exists()


def test_open_intermediate_blocks_a_subsheet_edit(schematic):
    intermediate = _parent_sheet(schematic.with_name("intermediate.kicad_sch"), schematic)
    _parent_sheet(schematic.with_name("root.kicad_sch"), intermediate, project=True)
    intermediate.with_name(f"~{intermediate.name}.lck").touch()

    with pytest.raises(ToolInputError, match="intermediate.kicad_sch is locked"):
        SchematicEditor.load(schematic).save()


def test_other_root_of_shared_sheet_blocks_edits(schematic):
    _parent_sheet(schematic.with_name("first.kicad_sch"), schematic, project=True)
    other = _parent_sheet(schematic.with_name("second.kicad_sch"), schematic, project=True)
    other.with_name(f"~{other.name}.lck").touch()

    with pytest.raises(ToolInputError, match="second.kicad_sch is locked"):
        SchematicEditor.load(schematic).save()


def test_changes_to_other_sheets_invalidate_prepared_annotation(schematic):
    from kicad_mcp import sexpr

    root = _parent_sheet(schematic.with_name("root.kicad_sch"), schematic, project=True)
    first = SchematicEditor.load(root)
    second = SchematicEditor.load(schematic)
    for editor in (first, second):
        reference = editor.next_reference("R")
        assert reference == "R1"
        editor.tree.append(sexpr.parse(f'(symbol (property "Reference" "{reference}"))'))
    first.save()

    with pytest.raises(ToolInputError, match="hierarchy changed"):
        second.save()

    assert 'Reference" "R1' not in schematic.read_text(encoding="utf-8")


def test_schematic_save_through_an_unlocked_alias_keeps_the_link(schematic):
    alias = schematic.with_name("alias.kicad_sch")
    try:
        alias.symlink_to(schematic)
    except OSError:
        pytest.skip("the platform cannot create a symlink")
    editor = SchematicEditor.load(alias)
    editor.edit_notes({"Original note": "Edit through alias"})

    editor.save()

    assert alias.is_symlink()
    assert "Edit through alias" in schematic.read_text(encoding="utf-8")
    assert not list(schematic.parent.glob("~*.lck"))


@pytest.mark.parametrize("alias_kind", ["file", "directory_with_parent"])
def test_symlinked_child_discovers_project_annotation_and_root_lock(schematic, tmp_path, alias_kind):
    from kicad_mcp import sexpr

    root = _parent_sheet(schematic.with_name("root.kicad_sch"), schematic, project=True)
    editor = SchematicEditor.load(root)
    editor.tree.append(sexpr.parse('(symbol (property "Reference" "R1"))'))
    editor.save()

    try:
        if alias_kind == "file":
            alias = schematic.with_name("alias.kicad_sch")
            alias.symlink_to(schematic)
        else:
            directory = schematic.parent / "inside"
            directory.mkdir()
            outside = tmp_path / "outside"
            outside.mkdir()
            link = outside / "link"
            link.symlink_to(directory, target_is_directory=True)
            alias = link / ".." / schematic.name
    except OSError:
        pytest.skip("the platform cannot create a symlink")
    if alias_kind == "directory_with_parent" and not alias.is_file():
        pytest.skip("the platform normalizes parent components before following directory symlinks")
    assert alias.resolve() == schematic.resolve()
    child = SchematicEditor.load(alias)
    assert child.place.root is not None and child.place.root.resolve() == root.resolve()
    assert child.next_reference("R") == "R2"
    root.with_name(f"~{root.name}.lck").touch()

    with pytest.raises(ToolInputError, match="root.kicad_sch is locked"):
        child.save()
