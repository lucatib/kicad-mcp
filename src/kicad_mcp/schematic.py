"""Read `.kicad_sch` files directly.

KiCad 10 exposes no schematic IPC API -- the 10.0 release branch defines zero
schematic commands -- so schematic access is file-based. That turns out to be an
advantage for generation: we can produce schematics without KiCad running at all.

Everything here is read-only. Generation lives in `generator.py`.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from . import sexpr
from .errors import ToolInputError
from .sexpr import Sym

LABEL_KINDS = ("label", "global_label", "hierarchical_label")
#: Text drawn on the sheet that names no net: free text and text boxes.
NOTE_KINDS = ("text", "text_box")


@dataclass
class SymbolInstance:
    reference: str
    value: str
    lib_id: str
    x: float
    y: float
    angle: float
    unit: int
    uuid: str
    footprint: str = ""
    dnp: bool = False
    properties: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "reference": self.reference,
            "value": self.value,
            "lib_id": self.lib_id,
            "position": {"x": self.x, "y": self.y},
            "rotation": self.angle,
            "unit": self.unit,
            "uuid": self.uuid,
            "footprint": self.footprint,
            "dnp": self.dnp,
            "properties": self.properties,
        }


def _prop_map(node: sexpr.SExpr) -> dict:
    out: dict = {}
    for prop in sexpr.children(node, "property"):
        if len(prop) >= 3 and isinstance(prop[1], str):
            out[prop[1]] = prop[2] if isinstance(prop[2], str) else str(prop[2])
    return out


def _bool(v, default: bool = False) -> bool:
    if v is None:
        return default
    text = v.name if isinstance(v, Sym) else str(v)
    return text.lower() in ("yes", "true", "1")


def _instance(node: sexpr.SExpr) -> SymbolInstance:
    props = _prop_map(node)
    at = sexpr.values(node, "at")
    return SymbolInstance(
        reference=props.get("Reference", ""),
        value=props.get("Value", ""),
        lib_id=str(sexpr.value(node, "lib_id", "")),
        x=float(at[0]) if len(at) > 0 else 0.0,
        y=float(at[1]) if len(at) > 1 else 0.0,
        angle=float(at[2]) if len(at) > 2 else 0.0,
        unit=int(sexpr.value(node, "unit", 1) or 1),
        uuid=str(sexpr.value(node, "uuid", "")),
        footprint=props.get("Footprint", ""),
        dnp=_bool(sexpr.value(node, "dnp")),
        properties=props,
    )


# Tool calls run on worker threads. Tools that pick references or read the
# whole hierarchy before writing hold this lock for the whole edit, so two of
# them cannot both pick R5. Every checked write, and the project's library
# files, take it too, so checking a file and writing it is one step. Slow
# tools that pick no reference (route_nets, assign_lcsc_parts) do their work
# outside it and rely on the check at save.
EDIT_LOCK = threading.RLock()
tool_writes: ContextVar[set[Path] | None] = ContextVar("tool_writes", default=None)


class StaleSchematicError(ToolInputError):
    remedy = ("Read the schematic again and redo the edit. If it is open in KiCad, "
              "save it there first, and use File > Revert after the edit.")


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def current_digest(path: str | Path) -> str | None:
    try:
        return text_digest(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _replace_text(path: Path, text: str) -> None:
    """Write `text` to a temporary file beside `path`, then swap it in.

    A crash or a full disk mid-write leaves the old file whole, never a
    truncated schematic. A symlink is followed, so the link stays a link.
    Line endings are the platform's, as Path.write_text writes them.
    """
    target = Path(os.path.realpath(path))
    if not target.exists():
        # nothing to lose, and the umask's usual mode rather than mkstemp's 0600
        target.write_text(text, encoding="utf-8")
        return
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        temp.chmod(target.stat().st_mode)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def write_checked(path: str | Path, text: str, loaded: str | None) -> None:
    """Write `path` only if it still holds what was read (`loaded`, a text_digest).

    KiCad, or another process, may have saved the file since: writing then
    would silently drop their change. None means a new file, written as is.
    """
    with EDIT_LOCK:
        if loaded is not None and current_digest(path) != loaded:
            raise StaleSchematicError(f"{Path(path).name} changed on disk after this edit read it "
                                      "(saved in KiCad or by another edit); nothing was written.")
        _replace_text(Path(path), text)
        writes = tool_writes.get()
        if writes is not None and loaded is not None and text_digest(text) != loaded:
            writes.add(Path(path).resolve())


class Schematic:
    """A parsed `.kicad_sch`."""

    def __init__(self, path: Path, tree: sexpr.SExpr, loaded: str | None = None) -> None:
        self.path = path
        self.tree = tree
        self.loaded = loaded  # text_digest of the file as read, for write_checked

    @classmethod
    def load(cls, path: str | Path) -> "Schematic":
        p = Path(path)
        if not p.is_file():
            raise ToolInputError(
                f"Schematic not found: {p}",
                remedy="Pass the full path to a .kicad_sch file.",
            )
        if p.suffix != ".kicad_sch":
            raise ToolInputError(
                f"Not a schematic file: {p.name}",
                remedy="Schematic files have the .kicad_sch extension.",
            )
        text = p.read_text(encoding="utf-8")
        try:
            tree = sexpr.parse(text)
        except SyntaxError as exc:
            raise ToolInputError(
                f"Could not parse {p.name}: {exc}",
                remedy="The file may be corrupt or from an incompatible KiCad version.",
            ) from exc
        return cls(p, tree, text_digest(text))

    # --- header ---------------------------------------------------------

    @property
    def version(self) -> int | None:
        v = sexpr.value(self.tree, "version")
        return int(v) if isinstance(v, (int, float)) else None

    @property
    def uuid(self) -> str:
        return str(sexpr.value(self.tree, "uuid", ""))

    @property
    def paper(self) -> str:
        return str(sexpr.value(self.tree, "paper", ""))

    def title_block(self) -> dict:
        tb = sexpr.child(self.tree, "title_block")
        if tb is None:
            return {}
        out = {}
        for key in ("title", "date", "rev", "company"):
            val = sexpr.value(tb, key)
            if val is not None:
                out[key] = str(val)
        for comment in sexpr.children(tb, "comment"):
            if len(comment) >= 3:
                out[f"comment{comment[1]}"] = comment[2]
        return out

    # --- contents -------------------------------------------------------

    def symbols(self) -> list[SymbolInstance]:
        """Placed symbol instances, excluding power symbols' hidden nature.

        Power symbols are included: they are real instances and matter for
        netlist reasoning, even though they carry no footprint.
        """
        out = [_instance(node) for node in sexpr.children(self.tree, "symbol")]
        out.sort(key=lambda s: s.reference)
        return out

    def labels(self) -> list[dict]:
        out = []
        for kind in LABEL_KINDS:
            for node in sexpr.children(self.tree, kind):
                at = sexpr.values(node, "at")
                out.append(
                    {
                        "kind": kind,
                        "text": node[1] if len(node) > 1 and isinstance(node[1], str) else "",
                        "position": {
                            "x": float(at[0]) if len(at) > 0 else 0.0,
                            "y": float(at[1]) if len(at) > 1 else 0.0,
                        },
                        "rotation": float(at[2]) if len(at) > 2 else 0.0,
                    }
                )
        return out

    def wires(self) -> list[dict]:
        out = []
        for node in sexpr.children(self.tree, "wire"):
            pts = sexpr.child(node, "pts")
            coords = []
            if pts:
                for xy in sexpr.children(pts, "xy"):
                    coords.append({"x": float(xy[1]), "y": float(xy[2])})
            out.append({"points": coords})
        return out

    def notes(self) -> list[dict]:
        """The sheet's notes, in file order, with line breaks as newlines."""
        out = []
        for node in self.tree:
            if sexpr._name_of(node) in NOTE_KINDS and len(node) > 1 and isinstance(node[1], str):
                at = sexpr.values(node, "at")
                out.append({
                    "kind": node[0].name,
                    "text": node[1],
                    "position": {"x": float(at[0]), "y": float(at[1])} if len(at) >= 2 else {},
                })
        return out

    def junctions(self) -> list[dict]:
        out = []
        for node in sexpr.children(self.tree, "junction"):
            at = sexpr.values(node, "at")
            out.append({"x": float(at[0]), "y": float(at[1])} if len(at) >= 2 else {})
        return out

    def sheets(self) -> list[dict]:
        """Child sheets, with the file each one points at.

        This is how hierarchy is traversed: a sheet's `Sheetfile` property names
        a sibling `.kicad_sch` on disk.
        """
        out = []
        for node in sexpr.children(self.tree, "sheet"):
            props = _prop_map(node)
            at = sexpr.values(node, "at")
            filename = props.get("Sheetfile") or props.get("Sheet file", "")
            out.append(
                {
                    "name": props.get("Sheetname") or props.get("Sheet name", ""),
                    "file": filename,
                    "path": str((self.path.parent / filename).resolve()) if filename else "",
                    "position": {
                        "x": float(at[0]) if len(at) > 0 else 0.0,
                        "y": float(at[1]) if len(at) > 1 else 0.0,
                    },
                    "uuid": str(sexpr.value(node, "uuid", "")),
                }
            )
        return out

    def lib_symbol_ids(self) -> list[str]:
        block = sexpr.child(self.tree, "lib_symbols")
        if block is None:
            return []
        return [s[1] for s in sexpr.children(block, "symbol") if len(s) > 1 and isinstance(s[1], str)]

    def summary(self) -> dict:
        syms = self.symbols()
        powers = [s for s in syms if s.lib_id.startswith("power:")]
        notes = self.notes()
        return {
            "path": str(self.path),
            "version": self.version,
            "uuid": self.uuid,
            "paper": self.paper,
            "title_block": self.title_block(),
            "counts": {
                "symbols": len(syms),
                "power_symbols": len(powers),
                "components": len(syms) - len(powers),
                "labels": len(self.labels()),
                "wires": len(self.wires()),
                "junctions": len(self.junctions()),
                "sheets": len(self.sheets()),
                "notes": len(notes),
                "embedded_lib_symbols": len(self.lib_symbol_ids()),
            },
            "sheets": self.sheets(),
            "notes": notes,
        }


def hierarchy_symbols(root: str | Path) -> list[tuple[SymbolInstance, str, str]]:
    """Every placed symbol under `root`, sheet by sheet: (symbol, sheet name path, file).

    A sheet used twice yields its symbols twice, each with the reference of
    that use (from the symbol's `instances` block), as KiCad annotates them.
    Sheets that are missing, unreadable or contain themselves are skipped.
    """
    out: list[tuple[SymbolInstance, str, str]] = []

    def visit(sch: "Schematic", uuid_path: str, names: str, chain: tuple[str, ...]) -> None:
        for node in sexpr.children(sch.tree, "symbol"):
            sym = _instance(node)
            ref = sym.reference
            for path_node in sexpr.find_all(sexpr.child(node, "instances") or [], "path"):
                if len(path_node) > 1 and str(path_node[1]) == uuid_path:
                    ref = str(sexpr.value(path_node, "reference", ref))
                    break
            if ref != sym.reference:
                sym = SymbolInstance(**{**sym.__dict__, "reference": ref})
            out.append((sym, names, str(sch.path)))
        for sheet in sch.sheets():
            child = sheet["path"]
            if not child or child in chain or not Path(child).is_file():
                continue
            try:
                sub = Schematic.load(child)
            except Exception:  # noqa: BLE001 - a broken sheet: KiCad reports it
                continue
            visit(sub, f"{uuid_path}/{sheet['uuid']}", f"{names}{sheet['name']}/", chain + (child,))

    top = Schematic.load(root)
    visit(top, f"/{top.uuid}", "/", (str(top.path.resolve()),))
    return out


def find_project_schematics(project_dir: str | Path) -> list[str]:
    d = Path(project_dir)
    if not d.is_dir():
        raise ToolInputError(
            f"Not a directory: {d}", remedy="Pass a KiCad project folder."
        )
    return sorted(str(p) for p in d.glob("*.kicad_sch"))
