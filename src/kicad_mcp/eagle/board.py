"""The Eagle board of a schematic, linked to it: one KiCad project with both.

KiCad's reader converts the board (board_import) and leaves its footprints without a word on the symbols they belong
to. Eagle keeps the two files' designators alike, so those join them; the nets are then compared by the pads they
join, and the board takes the schematic's names.
"""

from __future__ import annotations

import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import board_import, cli
from ..altium import board as bd
from ..altium import verify

CAP = 50


def beside(schematic: Path) -> Path | None:
    """The board Eagle keeps with a schematic: the same name, ending in .brd."""
    return next((f for f in sorted(schematic.parent.iterdir())
                 if f.is_file() and f.suffix.lower() == ".brd" and f.stem.lower() == schematic.stem.lower()), None)


def components(install, root_sch: Path) -> dict[str, dict]:
    """designator -> what KiCad says of its symbol: the path that links a footprint to it, its value and its fields."""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        file = Path(tmp) / "net.xml"
        result = cli.export_netlist(install, root_sch, file)
        if result["returncode"] != 0 or not file.is_file():
            raise cli.CliError(f"kicad-cli could not netlist {root_sch.name}: {result['stderr']}")
        root = ET.parse(file).getroot()
    out = {}
    for c in root.iterfind("./components/comp"):
        sheet = c.find("sheetpath")
        props = {p.get("name"): p.get("value", "") for p in c.findall("property")}
        fields = {f.get("name"): f.text or "" for f in c.findall("./fields/field")}
        fields.pop("Footprint", None)
        out[c.get("ref")] = {
            "path": sheet.get("tstamps") + (c.findtext("tstamps") or "").split()[0],
            "sheetname": sheet.get("names"), "sheetfile": props.get("Sheetfile", root_sch.name),
            "value": c.findtext("value") or "", "fields": fields}
    return out


def _property(block: str, name: str, value: str) -> str:
    return re.sub(rf'^(\t\t\(property "{name}" )"(?:[^"\\]|\\.)*"', lambda m: f'{m[1]}"{bd._escape(value)}"', block,
                  count=1, flags=re.M)


def link_footprints(text: str, refs: dict[str, str], symbols: dict[str, dict]) -> tuple[str, list[dict]]:
    """Each footprint renamed as its symbol, with its value and the path to it; and the values that were different."""
    changed = []
    for fp in reversed(bd.footprints(text)):
        ref = refs.get(fp.ref, fp.ref)
        symbol = symbols.get(ref)
        if symbol is None:
            continue
        block = _property(text[fp.start:fp.end], "Reference", ref)
        if fp.value != symbol["value"]:
            if fp.value:
                changed.append({"ref": ref, "board": fp.value, "schematic": symbol["value"]})
            block = _property(block, "Value", symbol["value"])
        block = re.sub(r'^\t\t\((?:path|sheetname|sheetfile) "(?:[^"\\]|\\.)*"\)\n', "", block, flags=re.M)
        end = block.rindex("\n\t)")
        links = "".join(f'\n\t\t({k} "{bd._escape(symbol[k])}")' for k in ("path", "sheetname", "sheetfile"))
        text = text[:fp.start] + block[:end] + links + block[end:] + text[fp.end:]
    return text, changed[::-1]


def link(install, pcb: Path, root_sch: Path, refs: dict[str, str], padless: set[str]) -> dict:
    """Join the converted board `pcb` to the schematic, in place, and check the two against each other.

    `refs`: the designators on the converted board -> the schematic's; `padless` the parts Eagle has no package for.
    """
    symbols = components(install, root_sch)
    text, values = link_footprints(pcb.read_text(encoding="utf-8"), refs, symbols)
    text = bd.add_fields(text, {ref: s["fields"] for ref, s in symbols.items()})
    placed = {fp.ref for fp in bd.footprints(text)}
    board_only, missing = sorted(placed - symbols.keys()), sorted(symbols.keys() - placed)
    apart = set(board_only) | set(missing)
    nets = verify.schematic_pin_nets(install, root_sch)
    unlike = [d for d in verify.pad_pin_differences(bd.pad_numbers(text), nets, set(symbols)) if d["ref"] not in apart]
    check = verify.compare_nets(bd.board_pad_nets(text), nets, apart,
                                exclude_pins={(d["ref"], n) for d in unlike for n in d.get("pads", []) + d.get("pins", [])})
    renames = {b: s for b, s in check["matched"].items() if b != s}
    text = bd.rename_nets(text, renames)
    text = bd.assign_pad_nets(text, verify.lone_pins(nets, apart))
    pcb.write_text(text, encoding="utf-8")
    parity = verify.parity(install, pcb, apart, output=pcb.with_name("parity.json"), pad_refs={d["ref"] for d in unlike},
                           padless={ref for ref, pads in bd.pad_numbers(text).items() if not pads})
    lost = [r for r in missing if r not in padless]
    differences = check["topology_differences"]
    return {
        "aligned": not (differences or lost or parity.get("error") or parity["unexplained"]),
        "check": "The pads each net joins on the board against the schematic's, and KiCad's schematic parity.",
        "linked": len(placed & symbols.keys()),
        "net_differences": {"count": len(differences), "first": differences[:CAP]},
        "nets_renamed": len(renames),
        "board_only_parts": board_only[:CAP],
        "schematic_parts_not_on_board": lost[:CAP],
        "schematic_parts_without_a_package": [r for r in missing if r in padless][:CAP],
        "pads_and_pins_that_differ": unlike[:CAP],
        "values_taken_from_the_schematic": values[:CAP],
        "parity": {**parity, "unexplained": parity["unexplained"][:CAP]},
    }


def convert(install, brd: Path, out: Path, name: str) -> dict:
    """The board as KiCad reads it, in `out` with its footprints in <name>.pretty: board_import's report and `footprint_of`."""
    report, read = board_import.convert_board(install, brd, out, name, library=True)
    (out / "fp-lib-table").write_text(
        f'(fp_lib_table\n\t(version 7)\n\t(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.pretty") '
        f'(options "") (descr "Footprints read from {brd.name}"))\n)\n', encoding="utf-8")
    return {**report, "footprint_library": str(out / f"{name}.pretty"),
            "footprint_of": {p["ref"]: p["footprint"] for p in read["footprints"]}}
