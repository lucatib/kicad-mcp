"""A Markdown resume of KiCad projects: what each circuit is, its board in 3D and a link to open it.

One file holds every project found under a folder, a section each. A section sits
between two HTML comments that name the project and carry a stamp of its files, so
a later run replaces the sections whose project changed, keeps the others and never
touches text written outside them. The words come from explain.explain, the picture
from cli.render_pcb, or without a board from the schematic's fullest page.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import tempfile
import threading
from collections import defaultdict
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, unquote

from . import access, circuit, explain
from . import cli as kcli
from .circuit import natural_key
from .errors import KicadMcpError, ToolInputError

ISOMETRIC = "-45,0,45"
IMAGES = "report_images"
_FORMAT = 5  # raise it when the text or the picture changes, so old sections are redone
_WORKERS = 3
_PDFIUM = threading.Lock()  # pdfium reads one file at a time
_SECTION = re.compile(r"<!-- kicad-project (?P<key>\S+) (?P<stamp>\w+) -->\n.*?<!-- /kicad-project -->", re.S)
_DRAWN = re.compile(r'\(footprint\s|\(layer\s+"?Edge\.Cuts"?\s*\)')

_IC_KINDS = {"regulator", "interface", "sensor", "amplifier", "converter", "memory", "driver", "battery management",
             "real-time clock", "logic", "valve", "integrated circuit", "part"}
# explain.py leaves an IC without a telling description as "integrated circuit"; imported designs have
# none at all. Its value then says what it is.
_BY_VALUE = [(kind, re.compile(pattern, re.I)) for kind, pattern in (
    ("connector", r"HEADER|STRIP|\bMODU|LATCH|\bMORS|\bCONN|SOCKET|\bMOLEX|^MLSS|^L3951|^\d+P-(?:FIS|ESTR)"),
    ("microcontroller", r"^STM8|^STR[79]\d|^ST(?:62|72|7)F?\d|^H8[_/]|^HD64|(?:MC)?68HC(?:7?05|08|9?11)|"
                        r"^(?:AT|P|T)?8[079][CL](?:PC)?[5-7]\d|^PIC\d"),
    ("regulator", r"^(?:LM|L|UA|MC|KA)?7[89][LM]?\d\d|^MC3[34]06[37]|^MC3416[67]|^PQ1R|^KF\d\dB|^L49[37]\d|^L597\d|"
                  r"^LMR\d|^LM25\d|^AP63\d|^TK112|^LK112|^TOP2\d\d|^UCC287"),
    ("memory", r"^(?:24|25|93)(?:A?A|L?C)\d|^M24|^27C\d|^X28C|^M29F|^PCF8582"),
    ("driver", r"^ULN2|^TPIC6|^L6219|^MBI50"),
    ("interface", r"^MAX2\d\d|^ST2\d\d|^PCF857\d|^FT2\d\d|^SP7\d\d"),
    ("amplifier", r"^OP0?7\b|^CA3140|^TDA7[02]\d|^TDA1308|^LM3[59][38]\b|^ZXCM"),
    ("sensor", r"^LM35\b|^LM35/|^OPB7"),
    ("real-time clock", r"^PCF8593|^DS1307"),
    ("logic", r"^CD40\d\d|^40\d\d$|^74|^PALCE|^16[LV]8|^TIBPAL"),
    ("timer", r"^(?:LM|NE|TLC)555"),
    ("radio", r"^SIM\d{3}|^CC\d{4}|^TDA52|^RX-AM|^TR-AM|^T7024"),
    ("optocoupler", r"^TLP\d|^EL3\d{3}|^MOC3|^MCT6|^4N\d\d"),
    ("supervisor", r"^MAX809|^DS1232|^MC34064"),
    ("valve", r"^ECC\d|^E[LF]\d\d\b|^KT\d\d|^6L6|^12A[TUX]7"),
    ("switch", r"^BC[W8]\d|^IRF|^MJD|^DTC1"),
)]
_COPPER = re.compile(r'^\s*\(\d+\s+"?[^\s"]+\.Cu"?\s', re.M)  # a row of the board's (layers ...) table
# Names of the nets on a connector that say which way a signal goes; supplies (VIN, VOUT) are left out.
_INPUT = re.compile(r"^(?:[A-Z]{1,3}_)?(?:[AD]?IN|INPUT|INGR?|AIN)(?:[_-]?\d+)?(?:[_-]?[A-Z+-]{1,3})?$", re.I)
_OUTPUT = re.compile(r"^(?:[A-Z]{1,3}_)?(?:[AD]?OUT|OUTPUT|USC|REL|RL|LAMP|MOT)(?:[_-]?\d+)?(?:[_-]?[A-Z+-]{1,3})?$", re.I)
_SUPPLY = re.compile(r"^(?:V|GND|PWR)|[_-]?COM\d*$", re.I)  # VCC_IN_P feeds the board, REL_COM is shared
_MOTOR = re.compile(r"MOTOR.{0,12}DRIVER|DRIVER.{0,12}MOTOR|STEPPER|\bL6219|\bL29[378]|\bDRV8|\bBD6[23]\d|\bA4988|\bTMC\d", re.I)
_MOTOR_NET = re.compile(r"^(?:.*_)?MOT(?:OR|ORE)?\d*(?:[_+-].*)?$", re.I)
_GSM = re.compile(r"\bSIM[389]\d{2}|\bG60N|\bM95\b|\bGSM\b", re.I)
_AUDIO = re.compile(r"\bTDA7[02]\d\d|\bTDA1308|\bLM386|\bLM3886|\bTDA20[35]0", re.I)
_ISOLATED = re.compile(r"ISOLATOR|OPTOCOUPLER|OPTO.?ISOLAT|\bADUM\d|\bSI86\d", re.I)
_CLOCK = re.compile(r"\d\s*[MK]HZ\b|CRYSTAL|RESONATOR|OSCILLATOR", re.I)
# Parts with more than two pins count as ICs in explain.py; these references say otherwise.
_BY_PREFIX = {"CONN": "connector", "CON": "connector", "CN": "connector", "REL": "relay", "RL": "relay",
              "RLY": "relay", "MORS": "connector"}


def _values(refs: list[str], c: circuit.Circuit) -> str:
    """The different values of some parts, for the brackets after a "yes": 'PIC16F887, 24LC64'."""
    values = list(dict.fromkeys(c.parts[r].value for r in sorted(refs, key=natural_key) if c.parts[r].value))
    more = f" +{len(values) - 2}" if len(values) > 2 else ""
    return ", ".join(values[:2]) + more


def _kinds(c: circuit.Circuit, blocks: list[dict]) -> dict[str, list[str]]:
    """The parts of the circuit by kind, each named once by the block it leads."""
    kinds: dict[str, list[str]] = defaultdict(list)
    for block in blocks:
        ref = block["parts"][0]
        kind = block["kind"]
        if kind in _IC_KINDS:
            known = _BY_PREFIX.get(re.match(r"[A-Za-z]*", ref)[0].upper()) or next(
                (k for k, pattern in _BY_VALUE if pattern.search(c.parts[ref].value)), None)
            # a guess from the wiring or a loose word gives way only to what is certainly not that
            if known and (kind in ("integrated circuit", "part") or known in ("connector", "relay", "optocoupler")):
                kind = known
        if ref not in kinds[kind]:
            kinds[kind].append(ref)
    return kinds


def _purpose(c: circuit.Circuit, kinds: dict[str, list[str]], text: dict[str, str], motor: bool,
             isolated: bool, buses: list[str]) -> str:
    """What the circuit is for, in a few words, from its most telling parts."""
    def has(pattern: re.Pattern) -> bool:
        return any(pattern.search(s) for s in text.values())

    mcu, relays = bool(kinds["microcontroller"]), bool(kinds["relay"])
    leds, parts = len(kinds["led"]), len(c.parts)
    active = mcu or any(kinds[k] for k in ("amplifier", "logic", "switch", "driver", "interface", "radio", "valve"))
    if has(_GSM):
        what = "GSM communication"
    elif motor:
        what = "Motor control"
    elif kinds["valve"]:
        return "Valve amplifier"
    elif has(_AUDIO):
        what = "Audio amplifier"
    elif kinds["radio"]:
        what = "Radio control" if mcu else "Radio module"
    elif leds >= 8 and leds * 4 >= parts:
        what = "LED display or lighting"
    elif mcu:
        what = "Microprocessor control"
    elif len(kinds["button"]) >= 3 and len(kinds["button"]) * 4 >= parts:
        return "Keypad"
    elif kinds["regulator"] and not any(kinds[k] for k in ("logic", "driver", "interface", "radio")):
        what = "Power supply"
    elif kinds["driver"]:
        what = "Output driver"
    elif kinds["interface"]:
        what = "Signal interface"
    elif kinds["sensor"]:
        what = "Sensor"
    elif kinds["amplifier"]:
        what = "Analog signal conditioning"
    elif kinds["logic"]:
        what = "Logic"
    elif relays:
        return "Relay output board"
    elif kinds["switch"]:
        what = "Transistor switching"
    elif not active and kinds["connector"]:
        return "Interconnection board"
    else:
        return ""
    extras = [name for name, there in (("relay outputs", relays), ("isolated I/O", isolated),
                                       ("RS-485", "RS-485" in buses), ("CAN", "CAN" in buses)) if there]
    return what + (" with " + (", ".join(extras[:-1]) + " and " if len(extras) > 1 else "") + extras[-1] if extras else "")


def _connector_io(c: circuit.Circuit, ports: set[str], connectors: set[str]) -> dict[str, int]:
    """Count distinct external nets. A board-side receiver indicates an input."""
    counts = {"Inputs": 0, "Outputs": 0, "Bidirectional": 0, "Direction unknown": 0}
    for path in ports:
        name = path.rsplit("/", 1)[-1].upper()
        if not name or _SUPPLY.search(name) or re.match(
                r"^(?:[+-]?\d+(?:[.]\d+)?V\d*|[ADP]?GND\d*|EARTH|NC|UNCONNECTED-.*)$", name):
            continue
        net = c.nets.get(path)
        types = {node.type.split("+")[0].lower() for node in net.nodes
                 if node.reference not in connectors} if net else set()
        if types & {"power_in", "power_out"}:
            continue
        if _INPUT.match(name) or re.match(r"^(?:INPUT|INGRESSO|[AD]?IN)[_-].+|^.+[_-]IN\d*$", name):
            key = "Inputs"
        elif _OUTPUT.match(name) or re.match(r"^(?:OUTPUT|USCITA|[AD]?OUT)[_-].+|^.+[_-]OUT\d*$", name):
            key = "Outputs"
        elif types & {"output", "open_collector", "open_emitter"}:
            key = "Outputs"
        elif "bidirectional" in types:
            key = "Bidirectional"
        elif "input" in types and not types & {"tri_state", "unspecified"}:
            key = "Inputs"
        else:
            key = "Direction unknown"
        counts[key] += 1
    return {key: count for key, count in counts.items() if count}


def summarize(c: circuit.Circuit) -> tuple[str, dict[str, object]]:
    """What the circuit is for ("" if unknown), and what it has as short entries: counts, and yes or no.

    An entry is "?" where the names do not tell. No entries for a schematic without components."""
    if not c.parts:
        return "", {}
    out = explain.explain(c)
    kinds = _kinds(c, out["blocks"])
    text = {ref: f"{p.value} {p.lib_id} {p.description}" for ref, p in c.parts.items()}

    ports = {n for ref in kinds["connector"] for n in c.pin_nets.get(ref, {}).values()}
    names = [n.rsplit("/", 1)[-1] for n in ports]
    io = _connector_io(c, ports, set(kinds["connector"]))
    motor = [r for r, s in text.items() if _MOTOR.search(s) and r not in kinds["connector"]]
    isolated = kinds["optocoupler"] + [r for r, s in text.items() if _ISOLATED.search(s)]
    clock = (kinds["crystal"] + kinds["real-time clock"]
             + [r for r, s in text.items() if _CLOCK.search(s) and r not in kinds["microcontroller"]])

    def yes(refs: list[str]) -> str:
        found = _values(list(dict.fromkeys(refs)), c)
        return f"yes ({found})" if found else "yes" if refs else "no"

    entries = [
        ("Power supplies", len(kinds["regulator"])),
        ("Amplifiers", len(kinds["amplifier"])),
        *io.items(),
        ("Relays", len(kinds["relay"])),
        ("Transistors", len(kinds["switch"])),
        ("Opto-isolated", yes(isolated)),
        ("Motor driver", yes(motor) if motor or not any(_MOTOR_NET.match(n) for n in names) else "yes"),
        ("Microprocessor", yes(kinds["microcontroller"])),
        ("Memory", yes(kinds["memory"])),
        ("Clock", yes(clock)),
        ("Sensors", yes(kinds["sensor"])),
        ("Radio", yes(kinds["radio"])),
        ("Buses", ", ".join(out["summary"]["buses"]) or "no"),
        ("Connectors", len(kinds["connector"])),
        ("Components", len(c.parts)),
    ]
    has_motor = bool(motor) or any(_MOTOR_NET.match(n) for n in names)
    return _purpose(c, kinds, text, has_motor, bool(isolated), out["summary"]["buses"]), dict(entries)


def describe(c: circuit.Circuit) -> tuple[str, str]:
    """`summarize` as Markdown: the purpose and one line of entries."""
    purpose, entries = summarize(c)
    if not entries:
        return purpose, "The schematic has no components."
    return purpose, " · ".join(f"**{name}:** {_escape(str(value))}" for name, value in entries.items())


def _escape(text: str) -> str:
    """Names and values as plain Markdown text: `~{RST}`, `A_B*` or `<x>` must show as written."""
    return re.sub(r"([\\`*_\[\]<>~|])", r"\\\1", " ".join(text.split()))


def find_projects(folder: Path) -> list[Path]:
    """Every .kicad_pro under `folder`, without hidden folders and KiCad's own backups."""
    found = []
    for base, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not d.endswith("-backups")]
        if Path(base).name == "panel":  # export_manufacturing's panel board, not a project of its own
            files = [f for f in files if not f.endswith("_panel.kicad_pro")]
        found += [Path(base) / f for f in files if f.endswith(".kicad_pro") and not f.startswith((".", "_autosave-"))]
    return sorted((p for p in found if access.inside_roots(p)),
                  key=lambda p: natural_key(p.relative_to(folder).as_posix().lower()))


def _link(target: Path, base: Path) -> str:
    """`target` as a Markdown link from a file in `base`: relative, or a file URI on another drive."""
    try:
        return quote(Path(os.path.relpath(target, base)).as_posix())
    except ValueError:
        return target.as_uri()


def _variables(pro: Path) -> dict[str, str]:
    """The project's text variables (Board Setup > Text Variables), names upper-cased."""
    try:
        found = json.loads(pro.read_text(encoding="utf-8-sig")).get("text_variables") or {}
        return {str(k).upper(): str(v).strip() for k, v in found.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _status(pro: Path) -> str:
    """Panel and production entries. A panel is told by its board file, or by the PANEL text variable;
    nothing in a design says it is in production, so only the PRODUCTION text variable does."""
    declared = _variables(pro)
    panels = [p for pattern in (f"{pro.stem}*panel*.kicad_pcb", f"panel/{pro.stem}*.kicad_pcb",
                                f"*/panel/{pro.stem}_panel.kicad_pcb") for p in pro.parent.glob(pattern)
              if p.stem.lower() != pro.stem.lower() or p.parent != pro.parent]
    panel = declared.get("PANEL") or ("yes" if panels else "no")
    return f"**Panel:** {_escape(panel)} · **In production:** {_escape(declared.get('PRODUCTION') or '?')}"


def _stamp(pro: Path) -> str:
    """Changes when the project's schematic (any sheet), board, panel or production state does."""
    sch, pcb = pro.with_suffix(".kicad_sch"), pro.with_suffix(".kicad_pcb")
    st = pcb.stat() if pcb.is_file() else None
    state = (_FORMAT + int((pro.parent / "pdf_sources.json").is_file()), circuit._stamp(sch.resolve()), st and (st.st_mtime_ns, st.st_size), _status(pro))
    if _board(pcb)[1]:
        state += ("schematic picture",)
    return hashlib.sha1(repr(state).encode()).hexdigest()[:12]


def _board(pcb: Path) -> tuple[str | None, str]:
    """The board file's text, and what to say when there is no board to show."""
    if not pcb.is_file():
        return None, "No board file."
    board = pcb.read_text(encoding="utf-8", errors="replace")
    return board, "" if _DRAWN.search(board) else "The board is empty."


def _schematic_picture(install, sch: Path, image: Path, long_side: int = 1600) -> bool:
    """Draw the page of the schematic with the most on it, cut to its drawing. False when there is nothing to
    show, or no pypdfium2 (the image extra) to draw it with."""
    try:
        import pypdfium2
    except ImportError:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "s.pdf"
        result = kcli.run_cli(install, ["sch", "export", "pdf", "--exclude-drawing-sheet", "--no-background-color",
                                        "-o", str(pdf), str(sch)])
        if not pdf.is_file():
            raise KicadMcpError((result.get("stderr") or result.get("stdout") or "no picture").strip()[-300:])
        with _PDFIUM:
            doc = pypdfium2.PdfDocument(pdf)
            try:
                boxes = [[o.get_bounds() for o in page.get_objects(max_depth=5)] for page in doc]
                fullest = max(range(len(boxes)), key=lambda k: len(boxes[k]), default=None)
                if fullest is None or not boxes[fullest]:
                    return False
                page, own = doc[fullest], boxes[fullest]
                w, h = page.get_size()
                x0, y0 = max(min(b[0] for b in own) - 8, 0), max(min(b[1] for b in own) - 8, 0)
                x1, y1 = min(max(b[2] for b in own) + 8, w), min(max(b[3] for b in own) + 8, h)
                if x1 - x0 < 1 or y1 - y0 < 1:
                    return False
                picture = page.render(scale=long_side / max(x1 - x0, y1 - y0),
                                      crop=(x0, y0, w - x1, h - y1)).to_pil()
            finally:
                doc.close()
    image.parent.mkdir(parents=True, exist_ok=True)
    picture.convert("RGB").quantize(64).save(image)
    return True


def _preview_board(board: str) -> tuple[str, list[str]]:
    """Omit parked footprints only in the render copy of a rectangular PCB."""
    edges = [g for g in re.findall(r"(?ms)^\t\(gr_\w+.*?^\t\)", board) if '(layer "Edge.Cuts")' in g]
    if len(edges) != 4 or any(not g.startswith("\t(gr_line") for g in edges):
        return board, []
    points = [tuple(map(float, xy)) for g in edges
              for xy in re.findall(r"\((?:start|end) ([-.\d]+) ([-.\d]+)\)", g)]
    if len(points) != 8 or len(set(points)) != 4 or any(points.count(p) != 2 for p in points):
        return board, []
    xs, ys = map(set, zip(*points))
    if len(xs) != 2 or len(ys) != 2 or any(a[0] != b[0] and a[1] != b[1]
                                           for a, b in zip(points[::2], points[1::2])):
        return board, []
    outside = []

    def keep(match):
        fp = match[0]
        ref = re.search(r'\(property "Reference" "([^"]+)"', fp)
        at = re.search(r'^\t\t\(at ([^)]*)\)', fp, re.M)
        pads = re.findall(r'\(pad "[^"]*" \w+ \w+\s+\(at ([-.\d]+) ([-.\d]+)', fp)
        if not ref or not at or not pads or len(pads) != fp.count("\n\t\t(pad "):
            return fp
        x, y, *angle = map(float, at[1].split())
        th = math.radians(angle[0] if angle else 0)
        co, si = math.cos(th), math.sin(th)
        centres = [(x + u*co + v*si, y - u*si + v*co) for u, v in
                   (map(float, pair) for pair in pads)]
        for axis, bounds in enumerate((xs, ys)):
            coords = [pt[axis] for pt in centres]
            if min(coords) > max(bounds) + 0.1 or max(coords) < min(bounds) - 0.1:
                outside.append(ref[1])
                return ""
        return fp

    preview = re.sub(r"(?ms)^\t\(footprint .*?^\t\)", keep, board)
    return preview, sorted(outside, key=natural_key)


def _section(install, pro: Path, key: str, stamp: str, image: Path, base: Path) -> tuple[str, dict]:
    """One project's Markdown, and what could not be done for it."""
    sch, pcb = pro.with_suffix(".kicad_sch"), pro.with_suffix(".kicad_pcb")
    problems = {}
    purpose = ""
    board, missing = _board(pcb)
    if missing:
        picture = f"*{missing}*"
        if sch.is_file():
            try:
                if _schematic_picture(install, sch, image):
                    link = _link(image, base)
                    picture = (f'[<img src="{link}" alt="{html.escape(pro.stem)} schematic" width="480">]({link})'
                               f"\n\n{picture}")
            except (KicadMcpError, OSError) as exc:
                problems["image"] = str(exc)
    else:
        preview, outside = _preview_board(board)
        try:
            with (tempfile.TemporaryDirectory() if outside else nullcontext()) as tmp:
                source = pcb
                if outside:
                    source = Path(tmp) / pcb.name
                    source.write_text(preview.replace("${KIPRJMOD}", pcb.parent.as_posix()), encoding="utf-8")
                result = kcli.render_pcb(install, source, output=image, rotate=ISOMETRIC, width=1200, height=900)
            if not result.get("output_file"):
                problems["image"] = (result.get("stderr") or result.get("stdout") or "no image").strip()[-300:]
        except (KicadMcpError, OSError) as exc:
            problems["image"] = str(exc)
        picture = ("*The 3D view could not be rendered.*" if "image" in problems
                   else f"![{_escape(pro.stem)} isometric 3D view]({_link(image, base)})")
        if outside:
            picture += "\n\n**Outside board (omitted from preview):** " + _escape(", ".join(outside))
    if _variables(pro).get("PDF_REFERENCE") == "1":
        purpose = "PDF reference"
        text = "Reference drawing only. No electrical connectivity was extracted."
    elif not sch.is_file():
        text = "No schematic file."
    else:
        try:
            purpose, text = describe(circuit.load(install, sch))
        except (KicadMcpError, OSError) as exc:
            problems["description"] = str(exc)
            text = "The schematic could not be read."
    if (pro.parent / "pdf_sources.json").is_file() and (pro.parent / "source.pdf").is_file():
        picture += f"\n\n[Original PDF]({_link(pro.parent / 'source.pdf', base)})"
        if purpose != "PDF reference":
            text = "Reconstructed from PDF. Verify connections against the original. " + text
    text += f" · **Layers:** {len(_COPPER.findall(board)) or '?' if board is not None else 'no board'} · {_status(pro)}"
    if problems:
        stamp = "failed"  # never up to date: the next run tries again
    lines = [f"<!-- kicad-project {key} {stamp} -->", f"## {_escape(pro.stem)}{f' — {purpose}' if purpose else ''}", "",
             f"[Open in KiCad]({_link(pro, base)})", "", picture, "", text, "<!-- /kicad-project -->"]
    return "\n".join(lines), problems


def _write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.stem, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def report(install, directory: str, output: str | None = None, limit: int = 20, refresh: bool = False) -> dict:
    folder = Path(directory).expanduser().resolve()
    if folder.suffix == ".kicad_pro" and folder.is_file():
        projects, folder = [folder], folder.parent
    elif folder.is_dir():
        projects = find_projects(folder)
    else:
        raise ToolInputError(f"Not a directory: {directory}",
                             remedy="Pass a folder with KiCad projects, or one .kicad_pro file.")
    if not projects:
        raise ToolInputError(f"No .kicad_pro file under {folder}.",
                             remedy="Pass the folder of a KiCad project, or one that holds several.")
    if limit < 1:
        raise ToolInputError("limit must be at least 1.")
    out = Path(output).expanduser().resolve() if output else folder / "REPORT.md"
    if out.suffix.lower() != ".md":
        raise ToolInputError(f"Cannot write the report to {out.name}.", remedy="Use a .md output file.")
    out.parent.mkdir(parents=True, exist_ok=True)
    base = out.parent
    text = out.read_text(encoding="utf-8-sig") if out.is_file() else ("# KiCad projects\n\n"
        "*Functions and entries are inferred from part values, net names and wiring: \"no\" and 0 mean none was recognised, "
        "\"?\" that they cannot be told; \"In production\" comes from the PRODUCTION text variable.*\n")

    old = {m["key"]: m["stamp"] for m in _SECTION.finditer(text)}
    todo, current = [], 0
    for pro in projects:
        key = _link(pro, base)
        stamp = _stamp(pro)
        tag = hashlib.sha1(key.lower().encode()).hexdigest()[:6]  # two projects may share a name
        image = base / IMAGES / f"{pro.stem}-{tag}.png"
        shown = f"]({_link(image, base)})" in text
        if not refresh and old.get(key) == stamp and (not shown or image.is_file()):
            current += 1
        else:
            todo.append((pro, key, stamp, image))
    batch = todo[:limit]
    with ThreadPoolExecutor(_WORKERS) as pool:
        made = list(pool.map(lambda job: _section(install, *job, base), batch))

    new = {job[1]: section for job, (section, _) in zip(batch, made)}
    removed = []

    def replace(m: re.Match) -> str:
        key = m["key"]
        if key in new:
            return new.pop(key)
        if not key.startswith("file:") and not (base / unquote(key)).is_file():
            removed.append(unquote(key))
            return ""
        return m[0]

    updated = [k for k in new if k in old]
    added = [k for k in new if k not in old]
    text = _SECTION.sub(replace, text)
    for section in new.values():
        text = text.rstrip() + "\n\n" + section + "\n"
    _write(out, text)

    result = {"report": str(out), "projects": len(projects), "added": len(added), "updated": len(updated),
              "up_to_date": current, "remaining": len(todo) - len(batch)}
    if removed:
        result["removed"] = removed
    if problems := {unquote(job[1]): p for job, (_, p) in zip(batch, made) if p}:
        result["problems"] = problems
    if result["remaining"]:
        result["next"] = "Call catalog_projects again with the same arguments (refresh=false) to add the remaining projects."
    return result
