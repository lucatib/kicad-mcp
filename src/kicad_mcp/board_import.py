"""import_board: an Eagle, EasyEDA, PADS or Allegro board to KiCad, through KiCad's own readers.

KiCad recognises the file by its contents and converts it (board_import_worker). Its readers can leave things out
without a word, so where the source is text we read which pads each net joins from it ourselves, and compare.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import cli
from .errors import CliError, ToolInputError
from .pdf.project import out_dir
from .project import template_root

WORKER = Path(__file__).with_name("board_import_worker.py")
PROGRAMS = {"EAGLE": "Eagle", "EASYEDA": "EasyEDA Standard", "EASYEDAPRO": "EasyEDA Pro", "PADS": "PADS",
            "ALLEGRO": "Allegro", "FABMASTER": "Allegro (Fabmaster export)"}
ACCEPTED = ("Pass an Eagle .brd, an EasyEDA board (.json, or .epro / .zip of the Pro edition), a PADS ASCII .asc, "
            "or an Allegro .brd.")
OTHER_TOOL = {"ALTIUM_DESIGNER": "Use import_altium.", "ALTIUM_CIRCUIT_MAKER": "Use import_altium.",
              "ALTIUM_CIRCUIT_STUDIO": "Use import_altium.", "KICAD_SEXP": "It is a KiCad board already.",
              "LEGACY": "Open it in KiCad and save it."}
LISTED = 30
EASYEDA_FIELDS = 30               # KiCad 10.0.9 needs 19

Netlist = dict[str, set[tuple[str, str]]]


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, timeout: int = 600) -> dict:
    src = Path(source).expanduser()
    if not src.is_file():
        raise ToolInputError(f"No board at {src}.", remedy=ACCEPTED)
    src = src.resolve()
    name, out = out_dir(src, output_dir, project_name, overwrite)
    report, _ = convert_board(install, src, out, name, timeout=timeout)
    project = out / f"{name}.kicad_pro"
    template = template_root(install) / "kicad.kicad_pro"
    data = json.loads(template.read_text(encoding="utf-8")) if template.is_file() else {}
    data.setdefault("meta", {}).update(filename=project.name)
    project.write_text(json.dumps(data, indent=2), encoding="utf-8")
    report["project"] = str(project)
    report["drc"] = drc(install, Path(report["board"]))
    report["limits"].insert(0, "Only the board is converted: there is no schematic, so KiCad's schematic parity cannot be checked.")
    report["report"] = str(out / "import_report.json")
    Path(report["report"]).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report


def drc(install, board: Path) -> dict:
    found = cli.pcb_drc(install, board, output=board.with_suffix(".drc.json"), limit=0)
    return {k: found[k] for k in ("violation_count", "counts_by_type", "unconnected_count", "report_file", "note") if k in found}


def convert_board(install, src: Path, out: Path, name: str, library: bool = False, timeout: int = 600) -> tuple[dict, dict]:
    """`src` as <name>.kicad_pcb in `out`, compared with the nets of the source: the report on it, and what KiCad read.

    With `library`, its footprints are also saved in <name>.pretty there."""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-", ignore_cleanup_errors=True) as tmp:
        made = Path(tmp) / f"{name}.kicad_pcb"
        read = _run(install, _whole_rows(src, Path(tmp) / "source"), made, Path(tmp) / "result.json", timeout,
                    out / f"{name}.pretty" if library else None)
        out.mkdir(parents=True, exist_ok=True)
        board = out / made.name
        shutil.copyfile(made, board)

    program = PROGRAMS[read["format"]]
    parts = read["footprints"]
    found: Netlist = {}
    for part in parts:
        for pad, net in part["pads"]:
            if net:
                found.setdefault(net, set()).add((part["ref"], pad))
    report = {
        "source": str(src), "source_format": program, "board": str(board),
        "components": len(parts), "nets": len(found),
        **{k: read[k] for k in ("copper_layers", "tracks", "vias", "zones", "outline_closed", "size_mm")},
    }
    report.update(_compare(source_netlist(src, read["format"]), found, program))

    issues = []
    if not parts:
        issues.append("No components came through.")
    if bare := [p["ref"] or p["footprint"] for p in parts if not p["pads"]]:
        issues.append(f"{len(bare)} footprints have no pads (mounting marks and logos have none, parts must): "
                      + ", ".join(bare[:LISTED]))
    if parts and not found:
        issues.append("No pad has a net.")
    if not read["outline_closed"]:
        issues.append("The board outline is missing or not closed.")
    report["issues"] = issues
    report["limits"] = ["Design rules and net classes are KiCad's defaults, not the source's: set them before trusting the DRC.",
                        "Copper fills may be out of date: run fill_zones, then run_drc."]
    if read["format"] in ("ALLEGRO", "FABMASTER", "EASYEDAPRO"):
        report["limits"].append(f"kicad-mcp's own tests have no {program} board: look the result over with more care, "
                                "and report what is wrong.")
    return report, read


def _whole_rows(src: Path, folder: Path) -> Path:
    """The file for KiCad to read: for EasyEDA Standard, a copy whose short rows are filled with empty fields.

    KiCad's reader takes fields by number without looking at how many a row has: past the end it reads whatever
    is in memory, and now and then crashes.
    """
    if src.suffix.lower() != ".json":
        return src
    try:
        data = json.loads(src.read_bytes())
        rows = data["shape"]
        data["shape"] = ["#@$".join(piece + "~" * (EASYEDA_FIELDS - 1 - piece.count("~")) for piece in row.split("#@$"))
                         for row in rows]
    except (ValueError, KeyError, TypeError, AttributeError):
        return src
    folder.mkdir()
    copy = folder / src.name
    copy.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return copy


def _run(install, src: Path, made: Path, answer: Path, timeout: int, library: Path | None = None) -> dict:
    try:
        proc = subprocess.run([str(install.python_path), "-I", str(WORKER), str(src), str(made), str(answer),
                               *([str(library)] if library else [])],
                              capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
                              stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise CliError(f"KiCad did not finish reading {src.name} in {timeout} s.",
                       remedy="The file may be damaged. Try File > Import Non-KiCad Project in KiCad.") from exc
    except OSError as exc:
        raise CliError(f"KiCad's Python could not be started: {exc}") from exc
    if not answer.is_file():
        raise CliError(f"KiCad's reader stopped on {src.name} (exit code {proc.returncode}): {proc.stderr.strip()[-600:]}",
                       remedy="The file may be damaged, or of a version KiCad does not read.")
    read = json.loads(answer.read_text(encoding="utf-8"))
    if read.get("refused"):
        raise ToolInputError(f"{src.name} is not a board import_board reads (KiCad says: {read['format']}).",
                             remedy=OTHER_TOOL.get(read["format"], ACCEPTED))
    if read.get("error") or not made.is_file():
        raise CliError(f"KiCad could not convert {src.name}: {read.get('error', 'no board was written')}",
                       remedy="Check that the file opens in the program it comes from; saving it again there, in a "
                              "recent version, often helps.")
    return read


# what the source itself says -------------------------------------------------
def source_netlist(src: Path, kind: str) -> Netlist | None:
    """net -> {(designator, pad)} read from the file without KiCad, or None where we cannot."""
    reader = {"EAGLE": _eagle, "EASYEDA": _easyeda, "PADS": _pads}.get(kind)
    if reader is None:
        return None
    try:
        return reader(src.read_bytes())
    except (ET.ParseError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None                          # the binary Eagle of before version 6, or a variant we do not know


def eagle_designator(name: str) -> str:
    """What KiCad's reader calls an Eagle part: LED becomes LED0, 5 becomes UNK5 and 1A UNK1A0."""
    if name[:1].isdigit():
        name = "UNK" + name
    return name if name[-1:].isdigit() else name + "0"


def _eagle(data: bytes) -> Netlist:
    signals = ET.fromstring(data).findall("./drawing/board/signals/signal")
    return {s.get("name"): {(eagle_designator(c.get("element")), c.get("pad")) for c in s.findall("contactref")} for s in signals}


def _pads(data: bytes) -> Netlist:
    nets: Netlist = {}
    net = None
    for line in data.decode("latin-1").splitlines():
        words = line.split()
        if line.startswith("*"):
            net = nets.setdefault(words[1], set()) if words[0] == "*SIGNAL*" and len(words) > 1 else None
        elif net is not None and words and re.match(r"[A-Za-z]", words[0]):
            # "R1.2 R2.1": the two pins a connection joins; its corners start with a number
            net.update(tuple(w.rsplit(".", 1)) for w in words[:2] if re.fullmatch(r"[^.\s]+\.[^.\s]+", w))
    return nets


def easyeda_designators(board: dict) -> set[str]:
    return {r[10] for shape in board["shape"] if shape.startswith("LIB~")
            for r in (piece.split("~") for piece in shape.split("#@$")) if r[0] == "TEXT" and r[1] == "P"}


def _easyeda(data: bytes) -> Netlist:
    nets: Netlist = {}
    for shape in json.loads(data)["shape"]:
        if not shape.startswith("LIB~"):
            continue
        rows = [piece.split("~") for piece in shape.split("#@$")[1:]]
        ref = next(r[10] for r in rows if r[0] == "TEXT" and r[1] == "P")
        for r in rows:
            if r[0] == "PAD" and r[7]:
                nets.setdefault(r[7], set()).add((ref, r[8]))
    return nets


def _compare(expected: Netlist | None, found: Netlist, program: str) -> dict:
    """Are the same pads joined? Net names may change on the way, so they are not compared."""
    if not expected or not any(expected.values()):
        return {"aligned": None, "check": f"The nets were not compared with the source: kicad-mcp cannot read them from this "
                                          f"{program} file by itself."}
    net_of = {pin: net for net, pins in found.items() for pin in pins}
    wrong = []
    for net, pins in expected.items():
        if not pins:
            continue
        there = {net_of.get(p) for p in pins}
        missing = sorted(".".join(p) for p in pins if p not in net_of)
        extra = sorted(".".join(p) for n in there - {None} for p in found[n] - pins)
        if missing or extra or len(there) > 1:
            wrong.append({"net": net, "without_a_net": missing[:LISTED], "joined_to": extra[:LISTED],
                          "split": len(there - {None}) > 1})
    out = {"aligned": not wrong, "check": f"The pads each net joins in KiCad's board, against those in the {program} file.",
           "nets_compared": sum(bool(p) for p in expected.values())}
    if wrong:
        out["net_differences"] = {"count": len(wrong), "first": wrong[:LISTED]}
    return out
