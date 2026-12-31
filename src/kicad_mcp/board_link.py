"""A schematic read from Eagle or EasyEDA and its board, linked: one KiCad project with both.

KiCad's reader converts the board (board_import) and leaves its footprints without a word on the symbols they belong
to. Those programs keep the two files' designators alike, so those join them; the nets are then compared by the pads they
join, and the board takes the schematic's names.
"""

from __future__ import annotations

import json
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import board_import, cli
from .altium import board as bd
from .altium import verify
from .errors import KicadMcpError, ToolInputError
from .pdf.project import out_dir, write_project
from .pdf.recognise import Circuit
from .pdf.to_kicad import designators, kicad_ref

CAP = 50


def asked_for(board: str | Path | bool | None, adding: bool) -> Path | None:
    """The board the caller names; it needs a project of its own."""
    if not isinstance(board, (str, Path)):
        return None
    path = Path(board).expanduser()
    if not path.is_file():
        raise ToolInputError(f"No board at {path}.", remedy="Pass the board's file, or board=False.")
    if adding:
        raise ToolInputError("A board comes with a project of its own, not into an existing one.",
                             remedy="Pass mode='new', or board=False.")
    return path


def final_designators(circuits: list[Circuit], given: dict[str, str]) -> dict[str, str]:
    """The source's designator -> the one the written schematic has; `given` are those its parts were made with."""
    refs = designators(circuits)[0]
    final: dict[str, set[str]] = {}
    for part in (p for c in circuits for p in c.parts):
        final.setdefault(kicad_ref(part.ref)[0], set()).add(kicad_ref(refs[id(part)])[0])
    # a designator several parts share (U?) tells nothing about which is which
    return {name: min(final[base]) for name, ref in given.items() if len(final.get(base := kicad_ref(ref)[0], ())) == 1}


def write(install, circuits: list[Circuit], board: Path, asked: bool, on_board: dict[str, str], padless: set[str], *,
          source: Path, output_dir, project_name: str | None, overwrite: bool, extra: dict, no_footprints: str, **words) -> dict:
    """The project of `circuits` with `board` linked to it: write_project's report, with the board's under "board".

    `on_board`: the converted board's designators -> the schematic's. A board that was only found beside the
    schematic (not `asked`) and cannot be converted is reported, and the schematic is written without it."""
    name, out = out_dir(source, output_dir, project_name, overwrite)
    words = dict(source=source, out=out, name=name, overwrite=overwrite, extra=extra, **words)
    out.mkdir(parents=True, exist_ok=True)
    try:
        made = convert(install, board, out, name)
    except KicadMcpError as exc:
        if asked:
            raise
        extra["limits"].insert(0, no_footprints)
        extra["board"] = {"source": str(board), "error": str(exc), "aligned": False}
        return write_project(install, circuits, **words)
    footprints = {on_board.get(ref, ref): fp for ref, fp in made.pop("footprint_of").items()}
    refs = designators(circuits)[0]
    for part in (p for c in circuits for p in c.parts):
        part.footprint = footprints.get(kicad_ref(refs[id(part)])[0], "")
    report = write_project(install, circuits, **words)
    pcb = Path(made["board"])
    linked = link(install, pcb, Path(report["schematic"]), on_board, padless)
    source_check = {k: made.pop(k) for k in ("aligned", "check", "net_differences") if k in made}
    report["board"] = {**made, "aligned": linked.pop("aligned") and source_check["aligned"] is not False,
                       "source_check": source_check, "schematic_check": linked, "drc": board_import.drc(install, pcb)}
    report["schematic_aligned"] = report["aligned"]
    report["aligned"] = report["aligned"] and report["board"]["aligned"]
    Path(report["report_file"]).write_text(json.dumps({k: v for k, v in report.items() if k != "report_file"}, indent=2,
                                                      ensure_ascii=False), encoding="utf-8")
    return report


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

    `refs`: the designators on the converted board -> the schematic's; `padless` the parts the source has no package for.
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
