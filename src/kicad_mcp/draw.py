"""A whole circuit onto a sheet in one go: its parts with their nets, then the layout by blocks, then the notes.

`draw_circuit` places every part on a sheet large enough to hold them all,
lets `rails` lay them out, and takes the smallest paper, from the sheet's own up,
that the result fits. Nothing is written unless all of it works.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from . import legibility, rails, sexpr
from .editor import SchematicEditor, _intersects, _reference
from .errors import ToolInputError
from .generator import GRID

PAPERS = ("A4", "A3", "A2", "A1", "A0")
PART_KEYS = {"lib_id", "assignments", "reference", "value", "footprint", "unit", "block", "dnp", "fields"}
NOTE_KEYS = {"text", "x", "y", "size", "block"}
TITLE_KEYS = ("title", "date", "rev", "company")


def _known(what: str, given: dict, keys: set[str], needed: str) -> None:
    if not isinstance(given, dict) or not given.get(needed):
        raise ToolInputError(f"Every {what} needs {needed!r}: {given!r}")
    if strange := sorted(set(given) - keys):
        raise ToolInputError(f"Unknown keys in a {what}: {', '.join(strange)}.",
                             remedy=f"Use {', '.join(sorted(keys))}.")


# --- notes ------------------------------------------------------------------


def _titled(tree) -> dict[str, tuple]:
    """Title -> frame of every titled frame on the sheet: its title is the text along its top edge."""
    out = {}
    for _, box in rails.frames(tree):
        head = (box[0], box[1], box[2], box[1] + rails.TITLE + GRID)
        text = next((t for t in sexpr.children(tree, "text") if rails._holds(head, rails._text_at(t))), None)
        if text is not None:
            out[str(text[1])] = box
    return out


def add_notes(editor: SchematicEditor, index, notes: list[dict]) -> list[dict]:
    """Write new notes: at x, y (their upper left corner), else where nothing is, in `block` or under the drawing."""
    out = []
    for note in notes:
        _known("note", note, NOTE_KEYS, "text")
        text, size = str(note["text"]), float(note.get("size") or 1.27)
        if (note.get("x") is None) != (note.get("y") is None):
            raise ToolInputError("A note needs both x and y, or neither.")
        frames = _titled(editor.tree)
        block = note.get("block")
        if block is not None and block not in frames:
            raise ToolInputError(f"No frame titled {block!r} on this sheet.",
                                 remedy=f"Its frames: {', '.join(frames) or 'none'}.")
        builder = editor._builder()
        builder.add_text(text, (0.0, 0.0), size=size)
        node = builder._texts[-1]
        sexpr.child(sexpr.child(node, "effects"), "justify")[1:] = [sexpr.sym("left"), sexpr.sym("top")]
        warning = None
        if note.get("x") is not None:
            at = (float(note["x"]), float(note["y"]))
        else:
            at, warning = _free(editor, index, legibility.note_box(node), frames.get(block), block)
        sexpr.child(node, "at")[1:3] = [round(at[0], 4), round(at[1], 4)]
        editor._merge(builder)
        out.append({"text": text, "position": {"x": round(at[0], 2), "y": round(at[1], 2)},
                    **({"warning": warning} if warning else {})})
    return out


def _free(editor, index, box, frame, block):
    """The corner for a note of the size of `box`, and a warning if it is not in its block."""
    w, h = box[2] - box[0], box[3] - box[1]
    things, _ = legibility._things(editor, index)
    busy = [t.box for t in things]
    if frame:
        x0, y0, x1, y1 = frame
        y = y1 - h - 2.54
        while y > y0 + rails.TITLE:  # from the foot of the frame up, left to right
            x = x0 + 2.54
            while x + w < x1 - 1.27:
                if not any(_intersects((x - 1, y - 1, x + w + 1, y + h + 1), b) for b in busy):
                    return (x, y), None
                x += 2.54
            y -= 2.54
    left, top, right, bottom = editor.drawing_area()
    edges = busy + [b for _, b in rails.frames(editor.tree)]
    x = min((b[0] for b in edges), default=left)
    y = max((b[3] for b in edges), default=top) + 3.81
    fits = x + w <= right and y + h <= bottom and not _intersects((x, y, x + w, y + h), editor.title_block())
    warning = f"No room in {block!r}: the note is under the drawing." if frame else None
    return (x, y), warning if fits else "No clear room on the sheet for this note: give it x and y."


# --- title block ------------------------------------------------------------


def set_title_block(editor: SchematicEditor, values: dict, comments: dict | None = None) -> dict:
    """Write the given fields of the sheet's title block; "" empties one, "today" is a date."""
    tree = editor.tree
    block = sexpr.child(tree, "title_block")
    if block is None:
        block = [sexpr.sym("title_block")]
        after = sexpr.child(tree, "paper") or sexpr.child(tree, "uuid") or sexpr.child(tree, "version")
        tree.insert(next(i for i, n in enumerate(tree) if n is after) + 1, block)
    for key, value in values.items():
        if value is None:
            continue
        value = date.today().isoformat() if key == "date" and value == "today" else str(value)
        node = sexpr.child(block, key)
        if node is None:
            block.append(sexpr.make(key, value))
        else:
            node[1] = value
    for number, text in (comments or {}).items():
        if str(number) not in "123456789" or len(str(number)) != 1:
            raise ToolInputError(f"Comments are numbered 1 to 9, not {number!r}.")
        old = next((n for n in sexpr.children(block, "comment") if int(n[1]) == int(number)), None)
        if old is None:
            block.append(sexpr.make("comment", int(number), str(text)))
        else:
            old[2] = str(text)
    block[1:] = sorted(block[1:], key=lambda n: (*TITLE_KEYS, "comment").index(str(n[0]))
                       if str(n[0]) in (*TITLE_KEYS, "comment") else 99)
    return {**{k: str(sexpr.value(block, k, "") or "") for k in TITLE_KEYS},
            "comments": {str(n[1]): str(n[2]) for n in sexpr.children(block, "comment")}}


# --- the circuit ------------------------------------------------------------


def draw_circuit(install, index, path, symbols: list[dict], notes: list[dict] | None = None,
                 layout: bool = True, global_nets: list[str] | None = None) -> dict:
    path = Path(path)
    if not symbols:
        raise ToolInputError("Give at least one symbol.")
    for part in symbols:
        _known("symbol", part, PART_KEYS, "lib_id")
    for note in notes or []:
        _known("note", note, NOTE_KEYS, "text")
    original = path.read_bytes()
    try:
        out = _draw(install, index, path, symbols, notes or [], layout, global_nets)
    except BaseException:
        path.write_bytes(original)
        raise
    if not out["written"]:
        path.write_bytes(original)
    return out


def _draw(install, index, path: Path, symbols, notes, layout: bool, global_nets) -> dict:
    editor = SchematicEditor.load(path)
    paper = [sexpr.as_text(v) for v in sexpr.values(editor.tree, "paper")] or ["A4"]
    papers = PAPERS[PAPERS.index(paper[0]):] if paper[0] in PAPERS and len(paper) == 1 else ()
    blocks = [{"title": title, "parts": held} for title, held in _held(editor).items()] if layout else []
    if layout and papers:
        _set_paper(editor, "A0")  # room to put them down; the layout finds them their places
    placed = []
    for part in symbols:
        ref = part.get("reference")
        got = editor.place_symbol(index, part["lib_id"], part.get("assignments") or {}, reference=ref,
                                  value=part.get("value"), footprint=part.get("footprint") or "",
                                  unit=int(part.get("unit") or 1), global_nets=global_nets)
        ref = got["reference"]
        if got["unmatched_assignments"]:
            raise ToolInputError(f"{ref} ({part['lib_id']}) has no pin {', '.join(got['unmatched_assignments'])}.",
                                 remedy=f"Its pins: {', '.join(got['available_pin_names'][:60])}. Or use their numbers.")
        if part.get("fields"):
            editor.set_fields(ref, part["fields"])
        if part.get("dnp") is not None:
            editor.set_shown(ref, dnp=bool(part["dnp"]))
        title = str(part.get("block") or "").strip()
        if title and not ref.startswith("#"):
            block = next((b for b in blocks if b["title"] == title), None)
            if block is None:
                blocks.append(block := {"title": title, "parts": []})
            if ref not in block["parts"]:
                block["parts"].append(ref)
        placed.append({"reference": ref, "lib_id": part["lib_id"], **({"block": title} if title else {}),
                       **({"warnings": got["warnings"]} if got["warnings"] else {})})
    out = {"schematic": str(path), "written": True, "symbols": placed}
    if layout:
        for size in papers or (None,):
            if size:
                _set_paper(editor, size)
            editor.save()
            done = rails.layout_and_verify(install, index, path, blocks=blocks or None, feed=True)
            if "larger paper" not in (done.get("message") or ""):
                break
        done.pop("moves", None)
        out.update(layout=done, paper=size or paper[0], written=bool(done.get("written")))
        if not out["written"]:
            out["message"] = (f"Nothing was written: {done.get('verification') or done.get('message')} "
                              "With layout=False the parts are placed without re-arranging the sheet.")
            return out
        editor = SchematicEditor.load(path)
    if notes:
        out["notes"] = add_notes(editor, index, notes)
    editor.save()
    out["legibility"] = legibility.review(editor, index, max_items=20)
    if layout:
        out["layout"].pop("legibility", None)
    return out


def _set_paper(editor, size: str) -> None:
    node = sexpr.child(editor.tree, "paper")
    if node is None:
        editor.tree.insert(next(i for i, n in enumerate(editor.tree) if n is sexpr.child(editor.tree, "version")) + 1,
                           sexpr.make("paper", size))
    else:
        node[1:] = [size]


def _held(editor) -> dict[str, list[str]]:
    """The titled frames already on the sheet and the parts in them, which keep their blocks."""
    out: dict[str, list[str]] = {}
    for title, box in _titled(editor.tree).items():
        for symbol in sexpr.children(editor.tree, "symbol"):
            ref = _reference(symbol) or "#"
            if not ref.startswith("#") and rails._holds(box, rails._text_at(symbol)):
                out.setdefault(title, []).append(ref)
    return out
