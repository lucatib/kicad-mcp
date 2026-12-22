"""Searchable snapshots of circuit candidates, with pin-level provenance."""
import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path

from . import access, circuit, explain, project_report
from .errors import KicadMcpError, ToolInputError

FILE = "circuit_catalog.json"
RULES = {
    "ldo": r"\bLDO\b|LOW.DROPOUT|1117|MCP170|\bLP29|AP2112|LD39|LD29",
    "switching": r"BUCK|BOOST|SWITCHING REG|LM259[56]|MC34063|MC33063|L497|MP1584|VIPER\d",
    "mosfet": r"MOSFET|[PN][_-]?MOS|[PN].?FET|\bIR[FL][RUZFS]|\bSTD\d+N",
    "digital_transistor": r"\b(?:DTC|DTA|PDTC|PDTA|BCR)\d|PRE.?BIASED",
    "optotriac": r"MOC30[0-9]|MOC31[0-9]|OPTO.?TRIAC",
    "optocoupler": r"OPTO|PC817|EL817|4N[23]\d|TLP\d|CNY\d",
    "triac": r"\bTRIAC\b|\bBT[AB]\d|\bBT13[6789]",
    "quadrac": r"QUADRAC|\bQ[46]\d{3}L[T4]",
    "transformer": r"TRANSFORMER|TRASFORMATORE|\bTRAFO\b",
    "multiplexer": r"MULTIPLEX|MUX\d|(?:HC|CD|HCT)?40(?:51|52|53)|4351|4067|74HC15[13]",
    "bus": r"RS.?485|RS.?232|I2C|\bCAN\b|MCP25|MAX48[35]|MAX232|UART|SPI\b|MODBUS",
    "zener": r"ZENER|\bBZ[TXV]|\bZMM",
}
KEEP = {"switch", "regulator", "interface", "optocoupler", "amplifier", "transformer", "relay",
        "divider", "filter", "current sense", "rectifier", "crystal", "protection", "motor driver"}
ALIASES = {"alimentatore": "regulator", "trasformatore": "transformer", "multiplexer": "multiplexer",
           "opto": "optocoupler", "autopolarizzato": "digital_transistor", "transistor": "switch",
           "partitore": "divider", "filtro": "filter", "mux": "multiplexer", "ponte": "rectifier"}


def _tags(part):
    text = f"{part.value} {part.lib_id.split(':')[-1]} {part.description}".upper()
    return {key for key, pattern in RULES.items() if re.search(pattern, text)}


def extract(c, source):
    blocks = explain.explain(c)["blocks"]
    tags = {r: _tags(p) for r, p in c.parts.items()}
    mcus = {b["parts"][0] for b in blocks if b["kind"] == "microcontroller"}
    for block in blocks:
        ref = block["parts"][0]
        if ref not in c.parts or ref in mcus:
            continue
        kinds = set(tags[ref])
        kind = block["kind"]
        if kind in KEEP:
            kinds.add(kind)
        nets = set(c.pin_nets.get(ref, {}).values())
        signals = {n for n in nets if not _rail(n)}
        for n in signals if len(nets) <= 16 else ():
            if re.search(r"(?:^|[/_-])ADC\d*", n, re.I):
                kinds.add("adc")
            if re.search(r"(?:^|[/_-])PWM\d*", n, re.I):
                kinds.add("pwm")
        if not kinds or not nets or "?" in ref or ref.startswith("="):
            continue
        values = block.get("values", {})
        if kinds & {"switching", "ldo"}:
            kinds.add("regulator")
        if kind == "regulator" and values.get("type") == "switching":
            kinds.add("switching")
        if "interface" in kinds:
            kinds.add("bus")
        refs = set(block["parts"]) & c.parts.keys()
        # Follow local bias networks, never walk a common rail into other loads.
        for n in nets:
            nodes = c.nets[n].nodes
            if _ground(n) or len(nodes) > 10 or (_rail(n) and "regulator" not in kinds):
                continue
            for nd in nodes:
                r = nd.reference
                if r not in c.parts or c.parts[r].sheet != c.parts[ref].sheet:
                    continue
                ends = list(c.pin_nets.get(r, {}).values())
                if len(ends) == 2 and re.fullmatch(r"(?:R|C|D|L|DZ|ZD)\d+", r, re.I):
                    if not _rail(n) or (r.startswith("C") and any(_ground(x) for x in ends)):
                        refs.add(r)
        if "adc" in kinds and any("zener" in tags[r] and any(
                re.search(r"(?:^|[/_-])ADC", n, re.I) for n in c.pin_nets[r].values()) for r in refs):
            kinds.add("adc_zener")
        parts, ports, firmware = [], set(), []
        for r in [ref, *sorted(refs - {ref}, key=circuit.natural_key)]:
            p = c.parts[r]
            pins = []
            for pin, n in sorted(c.pin_nets.get(r, {}).items()):
                pins.append(dict(number=pin, name=p.pins.get(pin, ("", ""))[0], net=n))
                if _rail(n) or any(t.reference not in refs for t in c.nets[n].nodes):
                    ports.add(n)
            parts.append(dict(ref=r, value=p.value, footprint=p.footprint, symbol=p.lib_id, pins=pins))
        for net in sorted(ports):
            if not _rail(net):
                firmware.extend(dict(net=net, mcu=t.reference, pin=t.pin, function=t.function, type=t.type)
                                for t in c.nets[net].nodes if t.reference in mcus)
        voltage = None
        if "regulator" in kinds:
            outputs = {p["net"] for p in parts[0]["pins"]
                       if p["name"].upper() in {"OUT", "VO", "VOUT", "OUTPUT", "VOUT1"}}
            if values.get("output"):
                outputs.add(values["output"])
            if len(outputs) == 1:
                voltage = explain.volts(next(iter(outputs)))
        yield dict(id=f"{source}#{ref}:{kind}", source=source, sheet=c.parts[ref].sheet,
                   tags=sorted(kinds), description=block["text"], output_v=voltage,
                   ports=sorted(ports), parts=parts, firmware=firmware, status="candidate")


def _ground(net):
    return bool(re.match(r"^(?:[ADP]?GND(?:\d*|REF|[_-].+)|0V|VSS)$", net.split("/")[-1], re.I))


def _rail(net):
    return _ground(net) or explain.volts(net) is not None or bool(
        re.match(r"^(?:VCC|VDD|VBAT|VIN|VSS)", net.split("/")[-1], re.I))



MARKDOWN = "CATALOG.md"
# Put the more specific function first, so each candidate appears once.
GROUPS = {
    "adc_zener": "Ingressi ADC con Zener", "optotriac": "Optotriac", "quadrac": "Quadrac",
    "triac": "Triac", "ldo": "Regolatori LDO", "switching": "Alimentatori switching",
    "regulator": "Altri regolatori", "transformer": "Trasformatori", "mosfet": "MOSFET",
    "digital_transistor": "Transistor prepolarizzati", "optocoupler": "Fotoaccoppiatori",
    "multiplexer": "Multiplexer", "pwm": "Segnali PWM", "adc": "Ingressi ADC",
    "bus": "Bus e interfacce", "motor driver": "Driver per motori", "relay": "Relè",
    "amplifier": "Amplificatori", "current sense": "Misura di corrente", "rectifier": "Raddrizzatori",
    "switch": "Altri stadi di commutazione", "zener": "Diodi Zener", "protection": "Altre protezioni",
    "filter": "Filtri", "divider": "Partitori", "crystal": "Oscillatori",
}


def _source_note(pro):
    report = pro.parent / "import_report.json"
    if (pro.parent / "pdf_sources.json").is_file():
        return "PDF"
    if report.is_file() and access.inside_roots(report):
        try:
            status = json.loads(report.read_text("utf-8-sig")).get("aligned")
        except (OSError, ValueError, AttributeError):
            return "controllo assente"
        if status is False:
            return "verificare importazione"
        if status is None:
            return "controllo assente"
    return ""


def _markdown(root, projects, entries, errors, base, remaining):
    escape = project_report._escape
    link = project_report._link
    notes = {p.with_suffix(".kicad_sch").relative_to(root).as_posix(): _source_note(p) for p in projects}
    grouped = {tag: [] for tag in GROUPS}
    grouped["other"] = []
    for entry in entries:
        group = next((t for t in GROUPS if t in entry["tags"]), "other")
        grouped[group].append(entry)
    used = len({e["source"] for e in entries})
    lines = ["# Catalogo dei circuiti", "",
             f"**{len(entries)} blocchi** da **{used} progetti** su {len(projects)} presenti nella cartella. "
             f"Per {sum(bool(e['firmware']) for e in entries)} blocchi sono indicati i pin del microcontrollore.", ""]
    if remaining:
        lines += [f"**Catalogo parziale** · {remaining} progetti da elaborare.", ""]
    if (root / "REPORT.md").is_file():
        lines += [f"[Report dei progetti]({link(root / 'REPORT.md', base)}) · "
                  f"[Dati per KiCad MCP]({link(root / FILE, base)})", ""]
    lines += ["Ogni blocco compare una volta, nella categoria più specifica. "
              "La tensione deriva dal nome della rete di uscita. "
              "Il trattino indica un dato non identificato.", "",
              "**Prima del riuso** controlla sullo schema originale valori, polarità, connessioni, "
              "limiti elettrici e isolamento. I blocchi sono candidati estratti automaticamente. "
              "Per gli schemi da PDF verifica anche il disegno originale. "
              "I pin MCU indicano collegamenti diretti e non attestano la configurazione firmware.", "",
              "| Funzione | Blocchi | Progetti |", "|---|---:|---:|"]
    for tag, items in grouped.items():
        if items:
            title = GROUPS.get(tag, "Altri circuiti")
            lines.append(f"| [{title}](#cat-{tag.replace(' ', '-')}) | {len(items)} | "
                         f"{len({e['source'] for e in items})} |")
    for tag, items in grouped.items():
        if not items:
            continue
        lines += ["", f"""<a id="cat-{tag.replace(' ', '-')}"></a>""", "",
                  "## " + GROUPS.get(tag, "Altri circuiti"), "",
                  "| Progetto e schema | Componenti e valori | Uscita | Reti esterne | Pin MCU |",
                  "|---|---|---|---|---|"]
        for e in sorted(items, key=lambda x: (x["output_v"] is None, x["output_v"] or 0, x["id"])):
            sch = root / e["source"]
            pro = sch.with_suffix(".kicad_pro")
            origin = f"[{escape(pro.stem)}]({link(pro, base)}) · [schema]({link(sch, base)})"
            if notes.get(e["source"]):
                origin += " · **" + notes[e["source"]] + "**"
            if e["sheet"] != "/":
                origin += "<br>" + escape(e["sheet"])
            parts = [escape(p["ref"] + " " + p["value"]) for p in e["parts"]]
            parts[0] = "**" + parts[0] + "**"
            ports = ", ".join(map(escape, e["ports"])) or "—"
            pins = "<br>".join(escape(f"{t['net']} → {t['mcu']}.{t['pin']} {t['function']}")
                               for t in e["firmware"]) or "—"
            v = f"{e['output_v']:g} V" if e["output_v"] is not None else "—"
            lines.append(f"| {origin} | {', '.join(parts)} | {v} | {ports} | {pins} |")
        lines += ["", "[Torna all’indice](#catalogo-dei-circuiti)"]
    if errors:
        lines += ["", "## Schemi non letti", ""]
        lines.extend(f"- {escape(name)} — {escape(msg)}" for name, msg in errors.items())
    return "\n".join(lines) + "\n"


def build(install, directory, output=None, limit=20, refresh=False):
    """Update at most limit projects. Another call continues a full refresh."""
    root = Path(directory).expanduser().resolve()
    if not root.is_dir() or not access.inside_roots(root):
        raise ToolInputError("Choose an existing folder inside configured roots.")
    out = Path(output).expanduser().resolve() if output else root / MARKDOWN
    path = root / FILE
    if limit < 1 or out.suffix.lower() != ".md" or out.name.lower() == "report.md":
        raise ToolInputError("Use a positive limit and a separate Markdown catalog path.")
    if not access.inside_roots(path) or not access.inside_roots(out):
        raise ToolInputError("Catalog is outside configured roots.")
    if out.exists() and not out.read_text("utf-8-sig").startswith("# Catalogo dei circuiti\n"):
        raise ToolInputError("Choose a new Markdown file or a generated circuit catalog.")
    projects = project_report.find_projects(root)
    if not projects:
        raise ToolInputError("No KiCad projects found.")
    files = {p.with_suffix(".kicad_sch").relative_to(root).as_posix(): p for p in projects}
    old = json.loads(path.read_text("utf8")) if path.is_file() else {}
    if old and old.get("version") not in (1, 2):
        raise ToolInputError("Unrecognised circuit catalog format.")
    stamps = {name: project_report._stamp(p) for name, p in files.items()}
    saved = {} if refresh else old.get("stamps", {})
    current = {name for name in files if stamps[name] == saved.get(name)}
    errors = {k: v for k, v in old.get("errors", {}).items() if k in current}
    todo = [name for name in files if name not in current]
    # Finish unvisited designs before retrying files that failed in a prior batch.
    retry = [] if todo or refresh else list(errors)
    todo += retry
    batch = todo[:limit]
    kept = current - set(batch)
    entries = [e for e in old.get("entries", []) if e["source"] in kept]
    done = {name: stamps[name] for name in kept}

    def collect(name):
        pro = files[name]
        if project_report._variables(pro).get("PDF_REFERENCE") == "1":
            return [], None
        sch = pro.with_suffix(".kicad_sch")
        try:
            if not access.inside_roots(sch):
                raise ToolInputError("Schematic outside configured roots.")
            return list(extract(circuit.load(install, sch), name)), None
        except (OSError, ValueError, RuntimeError, KicadMcpError) as exc:
            return [], str(exc)

    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, (items, error) in zip(batch, pool.map(collect, batch)):
            done[name] = stamps[name]
            errors.pop(name, None)
            if error:
                errors[name] = error
            entries.extend(items)
    entries.sort(key=lambda e: e["id"])
    errors = dict(sorted(errors.items()))
    counts = Counter(k for e in entries for k in e["tags"])
    remaining = len(files) - len(done)
    data = dict(version=2, stamps=done, entries=entries, errors=errors)
    out.parent.mkdir(parents=True, exist_ok=True)
    if batch or len(saved) != len(done):
        project_report._write(path, json.dumps(data, ensure_ascii=False))
    text = _markdown(root, projects, entries, errors, out.parent, remaining)
    if not out.is_file() or out.read_text("utf-8-sig") != text:
        project_report._write(out, text)
    result = dict(path=str(path), catalog=str(out), projects=len(projects), updated=len(batch),
                  up_to_date=len(kept), remaining=remaining, candidates=len(entries),
                  tags=dict(counts), problems=errors)
    if remaining:
        result["next"] = "Call catalog_circuits again with refresh=false."
    return result



def find(directory, query="", output_v=None, limit=10, block_id=None):
    path = Path(directory).resolve() / FILE
    if not access.inside_roots(path) or not path.is_file():
        raise ToolInputError("Build the circuit catalog in this directory first.")
    entries = json.loads(path.read_text("utf8"))["entries"]
    words = query.lower().split()
    terms = []
    for word in words:
        if re.fullmatch(r"[+-]?[0-9]+(?:[.,][0-9]+)?v", word):
            requested = float(word[:-1].replace(",", "."))
            if output_v is not None and requested != output_v:
                raise ToolInputError("Conflicting output voltages.")
            output_v = requested
        elif word not in {"un", "una", "da", "a", "per", "con", "di", "in", "uscita", "ingresso"}:
            terms.append(ALIASES.get(word, word))
    hits = []
    for e in entries:
        if block_id:
            if e["id"] == block_id:
                return e
            continue
        if output_v is not None and e["output_v"] != output_v:
            continue
        text = " ".join([e["id"], e["description"], *e["tags"], e["parts"][0]["value"]]).lower()
        if all(w in e["tags"] if w in RULES or w in KEEP else w in text for w in terms):
            hits.append({k: v for k, v in e.items() if k != "parts"} | {"components": len(e["parts"])})
    if block_id:
        raise ToolInputError("Unknown block ID.")
    hits.sort(key=lambda e: (not bool(e["firmware"]), -e["components"], e["id"]))
    return {"matches": len(hits), "results": hits[:max(1, min(50, limit))]}


def reuse(install, directory, block_id, output_dir, net_map=None, *, project=None):
    """Make an isolated schematic, checking the source again before writing."""
    from .image import reading
    from .pdf.project import place

    root = Path(directory).resolve()
    entry = find(root, block_id=block_id)
    src = (root / entry["source"]).resolve()
    if not src.is_relative_to(root) or not access.inside_roots(src):
        raise ToolInputError("Invalid source schematic.")
    current = next((e for e in extract(circuit.load(install, src), entry["source"]) if e["id"] == block_id), None)
    if entry != current:
        raise ToolInputError("Source changed. Rebuild the catalog.")
    mapping = net_map or {}
    if set(mapping) - set(entry["ports"]):
        raise ToolInputError("Only boundary nets can be renamed.")
    nets = sorted({pin["net"] for p in entry["parts"] for pin in p["pins"]})
    prefix = "CB_" + uuid.uuid4().hex[:12] + "_" if project else ""
    labels = {n: mapping.get(n, f"{prefix}N{i+1}") for i, n in enumerate(nets)}
    if len(set(labels.values())) != len(nets) or not all(
            re.fullmatch(r"[a-zA-Z0-9_+.-]+", label) for label in labels.values()):
        raise ToolInputError("Use distinct simple net names, without spaces.")
    pages = reading.parse({"pages": [{"parts": entry["parts"]}]})
    for part in pages[1]:
        for pin in part["pins"]:
            pin["net"] = labels[pin["net"]]
    if project:
        if output_dir or not access.inside_roots(project):
            raise ToolInputError("Provide one existing project inside configured roots.")
        result = place(install, [reading.to_circuit(1, pages[1])], source=src, mode="add", project=project,
                       output_dir=None, project_name=None, overwrite=False, net_scope="global", skipped=[],
                       expected=reading.expected_nets(pages), extra={"candidate": entry, "net_map": labels})
        return result
    name = Path(output_dir).resolve().name
    if not re.fullmatch(r"[a-z0-9_-]+", name):
        raise ToolInputError("Use a new lowercase output folder.")
    result = place(install, [reading.to_circuit(1, pages[1])], source=src, mode="new", project=None,
                   output_dir=output_dir, project_name=name, overwrite=False, net_scope="global", skipped=[],
                   expected=reading.expected_nets(pages), extra={"candidate": entry, "net_map": labels})
    return {"project": result.get("project"), "aligned": result.get("aligned"), "net_map": labels,
            "firmware": entry["firmware"], "status": "Draft with generic symbols. Review footprints and ratings."}
