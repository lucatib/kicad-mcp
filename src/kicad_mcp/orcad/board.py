"""An OrCAD Layout board (read by layout.py) as a KiCad board and footprint library.

Everything is placed as Layout has it: each part keeps its own copper (pad
shapes, sizes, drills, mask and paste openings come from its padstacks), its
silkscreen, assembly drawing and place outline, and its reference and value
where Layout shows them. Tracks, vias, copper areas and pours, the outline
and the free drawing follow. Pads take their nets from the KiCad schematic
(reference and pin number), so the board and the schematic agree by
construction; tracks, vias and zones take the KiCad net their Layout net
reaches through the pads it is wired to.

The footprints also go into <project>.pretty, one per Layout library
footprint, and the schematic's Footprint fields point at them.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

from .. import sexpr
from ..sexpr import Sym, make
from . import layout as lay
from . import milling
from . import models as fp_models
from .to_kicad import uid

K = lay.MM_PER_UNIT
MARGIN = 25.4                       # mm between the page corner and the board
FORMAT = 20241229                   # KiCad 9's board format; KiCad 10 reads and upgrades it

COPPER_ORDER = ["TOP", "GND", "POWER"] + [f"INNER{i}" for i in range(1, 13)] + ["BOTTOM"]
GRAPHIC_LAYERS = {
    "SSTOP": "F.SilkS", "SSBOT": "B.SilkS", "ASYTOP": "F.Fab", "ASYBOT": "B.Fab",
    "SMTOP": "F.Mask", "SMBOT": "B.Mask", "SPTOP": "F.Paste", "SPBOT": "B.Paste",
    "DRLDWG": "Dwgs.User", "FABDWG": "Dwgs.User", "NOTES": "Cmts.User", "DRILL": "Dwgs.User",
}
# Layout's font against KiCad's (Gerber measurements: cap height 0.667 h, pitch 0.84 h,
# glyphs 0.277 h above the anchor; KiCad's cap height is 1.125 size, pitch 1.0125 size).
TEXT_H, TEXT_W, TEXT_RISE = 0.59, 0.83, 0.242
FP_GRAPHIC = {"SSTOP", "SSBOT", "ASYTOP", "ASYBOT"}

LAYER_TABLE = [
    (9, "F.Adhes", "user", "F.Adhesive"), (11, "B.Adhes", "user", "B.Adhesive"),
    (13, "F.Paste", "user", None), (15, "B.Paste", "user", None),
    (5, "F.SilkS", "user", "F.Silkscreen"), (7, "B.SilkS", "user", "B.Silkscreen"),
    (1, "F.Mask", "user", None), (3, "B.Mask", "user", None),
    (17, "Dwgs.User", "user", "User.Drawings"), (19, "Cmts.User", "user", "User.Comments"),
    (21, "Eco1.User", "user", "User.Eco1"), (23, "Eco2.User", "user", "User.Eco2"),
    (25, "Edge.Cuts", "user", None), (27, "Margin", "user", None),
    (31, "F.CrtYd", "user", "F.Courtyard"), (29, "B.CrtYd", "user", "B.Courtyard"),
    (35, "F.Fab", "user", None), (33, "B.Fab", "user", None),
]


def fp_name(name: str) -> str:
    """A Layout footprint name as a KiCad one: no slashes or other path characters."""
    return re.sub(r"[\\/:*?\"<>|]+", "_", name).strip() or "unnamed"


def r4(v: float) -> float:
    return round(v, 4)


def _arc_mid(a, c, b, cw: bool):
    """The middle of the arc from a to b around c (Layout coordinates, y up)."""
    r = math.hypot(a[0] - c[0], a[1] - c[1])
    sa = math.atan2(a[1] - c[1], a[0] - c[0])
    ea = math.atan2(b[1] - c[1], b[0] - c[0])
    if cw:
        sweep = (sa - ea) % (2 * math.pi) or 2 * math.pi
        m = sa - sweep / 2
    else:
        sweep = (ea - sa) % (2 * math.pi) or 2 * math.pi
        m = sa + sweep / 2
    return c[0] + r * math.cos(m), c[1] + r * math.sin(m)


def segments(points):
    """A Layout polyline as ("line", a, b), ("arc", a, mid, b) and ("circle", c, edge) pieces."""
    out = []
    i = 0
    while i < len(points) - 1:
        a = points[i]
        nxt = points[i + 1]
        if nxt[2] and i + 2 < len(points):
            c, b = nxt, points[i + 2]
            if (a[0], a[1]) == (b[0], b[1]):
                out.append(("circle", (c[0], c[1]), (a[0], a[1])))
            else:
                out.append(("arc", (a[0], a[1]), _arc_mid(a, c, b, nxt[2] == lay.ARC_CW), (b[0], b[1])))
            i += 2
            continue
        if (a[0], a[1]) != (nxt[0], nxt[1]):
            out.append(("line", (a[0], a[1]), (nxt[0], nxt[1])))
        i += 1
    return out


def flatten(points, step_deg: float = 10.0):
    """A closed outline as plain vertices, arcs as short chords."""
    pts = []
    for piece in segments(points):
        if piece[0] == "line":
            pts += [piece[1], piece[2]]
        elif piece[0] == "circle":
            (cx, cy), (ex, ey) = piece[1], piece[2]
            r = math.hypot(ex - cx, ey - cy)
            pts += [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
                    for a in range(0, 360, int(step_deg))]
        else:
            a, m, b = piece[1], piece[2], piece[3]
            cx, cy, r = _circle(a, m, b)
            sa, ma, ea = (math.atan2(p[1] - cy, p[0] - cx) for p in (a, m, b))
            ccw = (ma - sa) % (2 * math.pi) < (ea - sa) % (2 * math.pi)
            sweep = (ea - sa) % (2 * math.pi) if ccw else -((sa - ea) % (2 * math.pi))
            n = max(2, int(abs(math.degrees(sweep)) / step_deg))
            pts += [(cx + r * math.cos(sa + sweep * k / n), cy + r * math.sin(sa + sweep * k / n))
                    for k in range(n + 1)]
    clean = []
    for p in pts:
        if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1:
            clean.append(p)
    if len(clean) > 2 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1:
        clean.pop()
    return clean


def _inside(poly, x, y) -> bool:
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def _circle(a, m, b):
    ax, ay = a
    bx, by = m
    cx, cy = b
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return ax, ay, 0.0
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    return ux, uy, math.hypot(ax - ux, ay - uy)


def _stroke(width_units: int):
    return make("stroke", make("width", r4(max(width_units, 1) * K)), make("type", Sym("solid")))


class BoardWriter:
    def __init__(self, board: lay.Layout, project: str, pin_nets: dict[tuple[str, str], str],
                 schematic_refs: set[str], fields: dict[str, dict[str, str]] | None = None,
                 footprint_root: str | None = None):
        self.L = board
        self.footprint_root = footprint_root    # KiCad's footprint libraries, to borrow 3D models from
        self._models: dict[str, list] = {}
        self._model_pads: dict[str, list] = {}
        self.fields = fields or {}          # reference -> the schematic's Value and OrCAD_Footprint
        self.project = project
        self.pin_nets = pin_nets
        self.sch_refs = schematic_refs
        self.report: dict[str, list] = defaultdict(list)
        self._areas = itertools.count()     # copper areas over pours, each its own priority
        self.via_mask = [False, False]      # Layout opens the mask over vias, front and back
        o = board.outline()
        if o is not None:
            xs = [p[0] for p in o.points]
            ys = [p[1] for p in o.points]
        else:
            xs = [c.x for c in board.components] or [0]
            ys = [c.y for c in board.components] or [0]
        self.x0, self.y1 = min(xs), max(ys)
        self.outline_bounds = (min(xs), min(ys), max(xs), max(ys)) if o is not None else None
        self.copper = self._copper_layers()
        self.net_names = self._net_map()
        names = sorted(set(pin_nets.values()) | set(self.net_names.values()) - {""})
        self.net_index = {n: i + 1 for i, n in enumerate(names)}

    # --- coordinates ------------------------------------------------------
    def X(self, x):
        return r4((x - self.x0) * K + MARGIN)

    def Y(self, y):
        return r4((self.y1 - y) * K + MARGIN)

    # Footprint-local coordinates. Layout mirrors a bottom part's copy in x, KiCad in y:
    # the same pads, half a turn apart, so a bottom part's local frame turns 180 degrees.
    _turn = False

    def lx(self, x):
        return r4((-x if self._turn else x) * K)

    def ly(self, y):
        return r4((y if self._turn else -y) * K)

    # --- layers -----------------------------------------------------------
    def _copper_layers(self) -> dict[str, str]:
        used = {"TOP", "BOTTOM"}
        for t in self.L.tracks:
            used |= {v.layer for v in t.vertices if v.width}
        for o in self.L.obstacles:
            if o.kind in (lay.OB_COPPER_AREA, lay.OB_COPPER_POUR) and o.net:
                used.add(o.layer)
        used |= set(self.L.planes)
        inner = [n for n in COPPER_ORDER if n in used and n not in ("TOP", "BOTTOM")]
        out = {"TOP": "F.Cu", "BOTTOM": "B.Cu"}
        for i, n in enumerate(inner, 1):
            out[n] = f"In{i}.Cu"
        if len(out) % 2:                # KiCad wants an even count: the last inner layer stays empty
            out["(empty)"] = f"In{len(inner) + 1}.Cu"
        return out

    def layer(self, name: str) -> str | None:
        return self.copper.get(name) or GRAPHIC_LAYERS.get(name)

    # --- nets -------------------------------------------------------------
    def pad_world(self, comp: lay.Component):
        f = self.L.footprints[comp.footprint]
        a = math.radians(comp.rotation)
        co, si = math.cos(a), math.sin(a)
        for pin in f.pins:
            yield pin, (comp.x + co * pin.x - si * pin.y, comp.y + si * pin.x + co * pin.y)

    def _net_map(self) -> dict[str, str]:
        """Layout net name -> KiCad net name, by the pads each net's tracks reach."""
        at: dict[tuple[int, int], tuple[str, set[str]]] = {}
        for comp in self.L.components:
            if not 0 <= comp.footprint < len(self.L.footprints):
                continue
            for pin, (x, y) in self.pad_world(comp):
                n = self.pin_nets.get((comp.reference, pin.name))
                if n and 0 <= pin.padstack < len(self.L.padstacks):
                    ps = self.L.padstacks[pin.padstack]
                    at[(round(x), round(y))] = (n, {"*"} if ps.drill else set(ps.layers) & {"TOP", "BOTTOM"},
                                                f"{comp.reference}.{pin.name}")
        votes: dict[str, Counter] = defaultdict(Counter)
        pads: dict[tuple[str, str], set[str]] = defaultdict(set)
        for t in self.L.tracks:
            vs = t.vertices
            for k, v in enumerate(vs):
                # Only copper counts (a ratsnest line, width 0, is a wish), and only on the pad's layer.
                layers = ({v.layer} if v.width > 0 else set()) | \
                         ({vs[k - 1].layer} if k > 0 and vs[k - 1].width > 0 else set())
                hit = at.get((v.x, v.y))
                if hit and t.net and layers and ("*" in hit[1] or v.via or layers & hit[1]):
                    votes[t.net][hit[0]] += 1
                    pads[(t.net, hit[0])].add(hit[2])
        kicad_names = set(self.pin_nets.values())
        out = {}
        for name in self.L.nets:
            if votes.get(name):
                out[name], count = votes[name].most_common(1)[0]
                others = sum(votes[name].values()) - count
                if others:
                    joined = "; ".join(f"{k} ({', '.join(sorted(pads[(name, k)])[:6])})" for k in votes[name])
                    self.report["net_disagreements"].append(
                        f"Layout's copper of {name} joins pads the schematic puts on different nets: {joined}")
            elif name in kicad_names:
                out[name] = name
            elif any(name == k.rsplit("/", 1)[-1] for k in kicad_names):
                out[name] = next(k for k in kicad_names if name == k.rsplit("/", 1)[-1])
            else:
                out[name] = ""
        return out

    def net(self, layout_net: str):
        return make("net", self.net_index.get(self.net_names.get(layout_net, ""), 0))

    # --- footprints -------------------------------------------------------
    def _pad(self, comp: lay.Component, pin: lay.FootprintPin, ref: str, local: bool):
        ps = self.L.padstacks[pin.padstack] if 0 <= pin.padstack < len(self.L.padstacks) else None
        if ps is None:
            self.report["pins_without_padstack"].append(f"{ref}.{pin.name}")
            return None
        bottom = comp.bottom
        side = "BOTTOM" if bottom else "TOP"
        copper = ps.layers.get(side) or ps.layers.get("TOP") or ps.layers.get("BOTTOM")
        mask = ps.layers.get("SMBOT" if bottom else "SMTOP")
        paste = ps.layers.get("SPBOT" if bottom else "SPTOP")
        if ps.drill:
            kind = "thru_hole" if copper else "np_thru_hole"
        else:
            kind = "smd"
        ref_shape = copper or mask
        if ref_shape is None:
            return None
        w, h = 2 * ref_shape.w * K, 2 * ref_shape.h * K
        if ref_shape.shape in (2, 4):
            shape = "rect"
        elif ref_shape.shape == 3 or (ref_shape.shape == 1 and ref_shape.w != ref_shape.h):
            shape = "oval"
        else:
            shape = "circle"
        if kind == "np_thru_hole":
            w = h = max(w, ps.drill * K)
        angle = (ref_shape.rot + (0 if local else comp.rotation)) % 360
        node = make("pad", pin.name, Sym(kind), Sym(shape),
                    make("at", self.lx(pin.x), self.ly(pin.y), r4(angle)), make("size", r4(w), r4(h)))
        if ps.drill:
            node.append(make("drill", r4(ps.drill * K)))
        f, b = ("B", "F") if bottom else ("F", "B")
        if kind == "smd":
            layers = [f"{f}.Cu"] + ([f"{f}.Mask"] if mask else []) + ([f"{f}.Paste"] if paste else [])
        else:
            layers = (["*.Cu"] if kind == "thru_hole" else []) + \
                     (["*.Mask"] if mask or ps.layers.get("SMBOT" if not bottom else "SMTOP") else [])
        node.append(make("layers", *layers))
        if not local and kind != "np_thru_hole":
            n = self.pin_nets.get((ref, pin.name))
            if n:
                node.append(make("net", self.net_index[n], n))
        if mask and copper and abs(mask.w - copper.w) > 1:
            node.append(make("solder_mask_margin", r4((mask.w - copper.w) * K)))
        if paste and copper and kind == "smd" and abs(paste.w - copper.w) > 1:
            node.append(make("solder_paste_margin", r4((paste.w - copper.w) * K)))
        node.append(make("uuid", uid("pad", self.project, ref, pin.name, local)))
        return node

    def _graphic(self, o: lay.Obstacle, layer: str, fp: bool, key: str):
        pre = "fp_" if fp else "gr_"
        tx = (lambda p: (self.lx(p[0]), self.ly(p[1]))) if fp else (lambda p: (self.X(p[0]), self.Y(p[1])))
        nodes = []
        if o.kind == lay.OB_PLACE_OUTLINE and len(o.points) > 2:
            pts = flatten(o.points)
            if len(pts) > 2:
                nodes.append(make(f"{pre}poly", make("pts", *[make("xy", *tx(p)) for p in pts]), _stroke(o.width),
                                  make("fill", Sym("no")), make("layer", layer), make("uuid", uid(key, "poly"))))
            return nodes
        for k, piece in enumerate(segments(o.points)):
            u = make("uuid", uid(key, k))
            if piece[0] == "line":
                nodes.append(make(f"{pre}line", make("start", *tx(piece[1])), make("end", *tx(piece[2])),
                                  _stroke(o.width), make("layer", layer), u))
            elif piece[0] == "circle":
                nodes.append(make(f"{pre}circle", make("center", *tx(piece[1])), make("end", *tx(piece[2])),
                                  _stroke(o.width), make("fill", Sym("no")), make("layer", layer), u))
            else:
                nodes.append(make(f"{pre}arc", make("start", *tx(piece[1])), make("mid", *tx(piece[2])),
                                  make("end", *tx(piece[3])), _stroke(o.width), make("layer", layer), u))
        return nodes

    def _text_effects(self, t: lay.Text, mirror: bool):
        """Layout's stroke font in KiCad's: same cap height and pitch, measured on Layout's Gerbers."""
        h = max(t.height, 150)
        just = [Sym("justify"), Sym("left"), Sym("bottom")] + ([Sym("mirror")] if mirror else [])
        return make("effects", make("font", make("size", r4(TEXT_H * h * K), r4(TEXT_W * h * K)),
                                    make("thickness", r4(max(t.stroke, 30) * K))), just)

    @staticmethod
    def _baseline(t: lay.Text) -> tuple[float, float]:
        """Layout's anchor sits below its glyphs' baseline; KiCad's on it. The offset, in Layout units."""
        a = math.radians(t.rotation)
        up = TEXT_RISE * max(t.height, 150)
        return t.x - math.sin(a) * up, t.y + math.cos(a) * up

    def _local_at(self, t: lay.Text):
        bx, by = self._baseline(t)
        return self.lx(bx), self.ly(by)

    def footprint(self, comp: lay.Component, local: bool = False, lib_name: str | None = None):
        """The KiCad footprint of a part: placed on the board, or (local) as a library footprint."""
        L = self.L
        f = L.footprints[comp.footprint]
        ref = comp.reference
        name = lib_name or self.lib_name(comp)
        bottom = comp.bottom
        self._turn = bottom and not local
        key = ("fp", self.project, ref, local)
        node = make("footprint", f"{self.project}:{name}" if not local else name)
        if local:
            node += [make("version", FORMAT), make("generator", "kicad_mcp"), make("layer", "F.Cu" if not bottom else "B.Cu")]
        else:
            node += [make("layer", "B.Cu" if bottom else "F.Cu"), make("uuid", uid(*key)),
                     make("at", self.X(comp.x), self.Y(comp.y), r4((comp.rotation + 180 * self._turn) % 360))]
        rot = 0 if local else comp.rotation
        texts = L.owned(L.texts, comp)
        ref_t = next((t for t in texts if t.kind == 1 and t.layer in ("SSTOP", "SSBOT")), None) or \
            next((t for t in texts if t.kind == 1), None)
        val_t = next((t for t in texts if t.kind == 7), None)

        def prop(pname, value, t, default_layer):
            if t is None:
                return make("property", pname, value, make("at", 0, 0, 0), make("layer", default_layer),
                            make("hide", Sym("yes")), make("uuid", uid(*key, pname)),
                            make("effects", make("font", make("size", 1, 1), make("thickness", 0.15))))
            layer = self.layer(t.layer) or default_layer
            return make("property", pname, value,
                        make("at", *self._local_at(t), r4((t.rotation + rot) % 360)),
                        make("layer", layer), make("uuid", uid(*key, pname)),
                        self._text_effects(t, layer.startswith("B.")))

        side = "B" if bottom else "F"
        node.append(prop("Reference", ref if not local else "REF**", ref_t, f"{side}.SilkS"))
        sch = self.fields.get(ref, {}) if not local else {}
        value = name if local else sch.get("Value") or comp.value
        node.append(prop("Value", value, val_t, f"{side}.Fab"))
        node.append(make("property", "Footprint", f"{self.project}:{name}", make("at", 0, 0, 0),
                         make("layer", f"{side}.Fab"), make("hide", Sym("yes")), make("uuid", uid(*key, "fpfield")),
                         make("effects", make("font", make("size", 1.27, 1.27)))))
        for fname, fvalue in sch.items():
            if fname in ("Value", "Footprint", "Reference"):
                continue
            node.append(make("property", fname, fvalue, make("at", 0, 0, 0), make("layer", f"{side}.Fab"),
                             make("hide", Sym("yes")), make("uuid", uid(*key, "field", fname)),
                             make("effects", make("font", make("size", 1.27, 1.27)))))
        pads = [p for p in (self._pad(comp, pin, ref, local) for pin in f.pins) if p is not None]
        smd = all(sexpr.as_text(p[2]) == "smd" for p in pads) if pads else False
        attrs = ["smd" if smd else "through_hole"]
        if not local and ref not in self.sch_refs:
            attrs += ["board_only", "exclude_from_pos_files", "exclude_from_bom"]
        node.append(make("attr", *[Sym(a) for a in attrs]))
        for t in texts:
            layer = self.layer(t.layer)
            if not layer or t is ref_t or t is val_t or t.kind in (2, 3) or not t.text:
                continue
            body = "${REFERENCE}" if t.kind == 1 else "${VALUE}" if t.kind == 7 else t.text
            node.append(make("fp_text", Sym("user"), body,
                             make("at", *self._local_at(t), r4((t.rotation + rot) % 360)),
                             make("layer", layer), make("uuid", uid(*key, "text", texts.index(t))),
                             self._text_effects(t, layer.startswith("B."))))
        crtyd_done = False
        for i, o in enumerate(L.owned(L.obstacles, comp)):
            if o.kind == lay.OB_PLACE_OUTLINE:
                if crtyd_done:
                    continue
                crtyd_done = True
                node += self._graphic(o, f"{side}.CrtYd", True, (*key, "ob", i))
            elif o.kind in (lay.OB_DETAIL, lay.OB_FREE) and o.layer in FP_GRAPHIC:
                node += self._graphic(o, GRAPHIC_LAYERS[o.layer], True, (*key, "ob", i))
        node += pads
        self._turn = False
        models = self.models(comp, name, node if local and not bottom else None)
        if models and not local:
            actual = fp_models.pads(sexpr.dumps(node))
            models = fp_models.for_instance(models, self._model_pads[name], actual, bottom=bottom)
            if not models:
                self.report.setdefault("model_pad_mismatches", []).append(ref)
        node += [_model_node(m) for m in models]
        return node

    def models(self, comp: lay.Component, name: str, local_node=None) -> list[dict]:
        """3D models for a library footprint, borrowed from KiCad's library (models.py); [] when none fits."""
        if not self.footprint_root:
            return []
        if name not in self._models:
            if local_node is None:
                lib = self.L.library_footprint(comp)
                base = dataclasses.replace(comp, index=-(10 ** 6), footprint=lib if lib is not None else comp.footprint,
                                           rotation=0.0, bottom=False)
                self._models[name] = []          # no recursion through the call below
                local_node = self.footprint(base, local=True, lib_name=name)
            lib = self.L.library_footprint(comp)
            orcad = self.L.footprints[lib if lib is not None else comp.footprint].name
            self._model_pads[name] = fp_models.pads(sexpr.dumps(local_node))
            hit = fp_models.find(orcad, self._model_pads[name], self.footprint_root, comp.package,
                                 comp.reference)
            self._models[name] = hit[1] if hit else []
            self.report["models_from" if hit else "footprints_without_3d_model"].append(
                f"{name} <- {hit[0]}" if hit else name)
        return self._models[name]

    def lib_name(self, comp: lay.Component) -> str:
        i = self.L.library_footprint(comp)
        name = self.L.footprints[i if i is not None else comp.footprint].name
        return fp_name(name)

    # --- board ------------------------------------------------------------
    def board(self) -> sexpr.SExpr:
        L = self.L
        layers = [make("0", "F.Cu", Sym("signal"))]
        for i, (name, kname) in enumerate(sorted(((n, k) for n, k in self.copper.items()
                                                  if k.startswith("In")), key=lambda nk: nk[1])):
            layers.append(make(str(4 + 2 * i), kname, Sym("signal")))
        layers.append(make("2", "B.Cu", Sym("signal")))
        for num, name, kind, alias in LAYER_TABLE:
            layers.append(make(str(num), name, Sym(kind), *([alias] if alias else [])))
        doc = make("kicad_pcb", make("version", FORMAT), make("generator", "kicad_mcp"),
                   make("generator_version", "10.0"), make("general", make("thickness", 1.6)),
                   make("paper", "A3"),
                   make("title_block", make("title", L.path.stem),
                        make("comment", 1, f"Imported from OrCAD Layout: {L.path.name} ({L.version})")),
                   make("layers", *layers), make("setup", make("pad_to_mask_clearance", 0)))
        doc.append(make("net", 0, ""))
        for name, i in self.net_index.items():
            doc.append(make("net", i, name))
        for comp in L.components:
            if 0 <= comp.footprint < len(L.footprints) and not self.free_via(comp):
                if self.outline_bounds:
                    x0, y0, x1, y1 = self.outline_bounds
                    centres = [xy for _, xy in self.pad_world(comp)]
                    margin = 0.1 / K
                    if centres and (all(x < x0 - margin for x, y in centres)
                                    or all(x > x1 + margin for x, y in centres)
                                    or all(y < y0 - margin for x, y in centres)
                                    or all(y > y1 + margin for x, y in centres)):
                        self.report["pads_outside_board_bounds"].append(comp.reference)
                doc.append(self.footprint(comp))
        # outline, milling and free drawing
        first = L.outline()
        slots, look = milling.find(L, flatten(first.points) if first is not None else [])
        for i, slot in enumerate(slots):
            doc.append(make("gr_poly", make("pts", *[make("xy", self.X(x), self.Y(y)) for x, y in slot]),
                            _stroke(150), make("fill", Sym("no")), make("layer", "Edge.Cuts"),
                            make("uuid", uid("slot", self.project, i))))
            self.report["slots_cut_from_notes"].append(
                f"{self.X(sum(x for x, _ in slot) / len(slot))}, {self.Y(sum(y for _, y in slot) / len(slot))} mm")
        if look:
            self.report["possible_milling"] += look
        again = milling.second_outlines(L)
        for i, o in enumerate(L.obstacles):
            key = ("ob", self.project, i)
            if i in again:
                self.report["outlines_drawn_twice"].append(f"width {r4(o.width * K)} mm")
            elif o.kind == lay.OB_BOARD_OUTLINE:
                o2 = lay.Obstacle(o.kind, o.layer, o.net, o.parent, max(o.width, 150), o.points)
                o2.kind = -1
                doc += self._graphic(o2, "Edge.Cuts", False, key)
            elif o.parent == 0 and o.kind in (lay.OB_DETAIL, lay.OB_FREE) and GRAPHIC_LAYERS.get(o.layer):
                doc += self._graphic(o, GRAPHIC_LAYERS[o.layer], False, key)
            elif o.parent == 0 and o.kind == lay.OB_DETAIL and not o.layer:
                doc += self._graphic(o, "Dwgs.User", False, key)
            elif o.parent == 0 and o.kind == lay.OB_COPPER_AREA and o.layer in ("SMTOP", "SMBOT") and not o.net:
                pts = flatten(o.points)
                doc.append(make("gr_poly", make("pts", *[make("xy", self.X(x), self.Y(y)) for x, y in pts]),
                                _stroke(0), make("fill", Sym("yes")), make("layer", GRAPHIC_LAYERS[o.layer]),
                                make("uuid", uid(*key))))
            elif o.parent == 0 and o.kind in (lay.OB_COPPER_AREA, lay.OB_COPPER_POUR) and o.layer in self.copper:
                doc.append(self.zone(o, key))
            elif o.parent == 0 and o.kind not in (lay.OB_PLACE_OUTLINE,):
                self.report["obstacles_skipped"].append(f"kind {o.kind} on {o.layer or 'all layers'}")
        # plane layers: copper over the whole board on the plane's net, pads joined by thermals
        outline = L.outline()
        for layer, net in L.planes.items():
            if outline is not None and layer in self.copper:
                plane = lay.Obstacle(lay.OB_COPPER_POUR, layer, net, 0, 0, outline.points)
                doc.append(self.zone(plane, ("plane", self.project, layer)))
                self.report["planes"].append(f"{layer}: {self.net_names.get(net, net)}")
        for i, t in enumerate(L.texts):
            if t.parent != 0 or not t.text:
                continue
            layer = self.layer(t.layer)
            if not layer:
                self.report["texts_skipped"].append(t.text)
                continue
            bx, by = self._baseline(t)
            doc.append(make("gr_text", t.text, make("at", self.X(bx), self.Y(by), r4(t.rotation % 360)),
                            make("layer", layer), make("uuid", uid("text", self.project, i)),
                            self._text_effects(t, layer.startswith("B."))))
        # copper
        seen_vias = set()
        for ti, t in enumerate(L.tracks):
            vs = t.vertices
            for k, (a, b) in enumerate(zip(vs, vs[1:])):
                if a.width <= 0 or (a.x, a.y) == (b.x, b.y) or a.layer not in self.copper:
                    continue
                doc.append(make("segment", make("start", self.X(a.x), self.Y(a.y)), make("end", self.X(b.x), self.Y(b.y)),
                                make("width", r4(a.width * K)), make("layer", self.copper[a.layer]),
                                self.net(t.net), make("uuid", uid("seg", self.project, ti, k))))
            for v in vs:
                if v.via and (v.x, v.y) not in seen_vias:
                    seen_vias.add((v.x, v.y))
                    doc.append(self.via(v.x, v.y, v.via - 1, t.net, ("via", self.project, v.x, v.y)))
        # Layout's free vias are parts (~FV1...); their net is that of the copper they sit on.
        on = {}
        for t in L.tracks:
            for v in t.vertices:
                on.setdefault((v.x, v.y), t.net)
        for comp in L.components:
            if not self.free_via(comp):
                continue
            net = on.get((comp.x, comp.y)) or self.zone_net_at(comp.x, comp.y)
            if not net:
                self.report["free_vias_without_net"].append(comp.reference)
            doc.append(self.via(comp.x, comp.y, L.footprints[comp.footprint].pins[0].padstack, net,
                                ("via", self.project, comp.reference)))
        return doc

    def free_via(self, comp: lay.Component) -> bool:
        f = self.L.footprints[comp.footprint] if 0 <= comp.footprint < len(self.L.footprints) else None
        if f is None or len(f.pins) != 1 or not 0 <= f.pins[0].padstack < len(self.L.padstacks):
            return False
        return comp.reference.startswith("~FV") and bool(self.L.padstacks[f.pins[0].padstack].drill)

    def zone_net_at(self, x: int, y: int) -> str:
        for o in self.L.obstacles:
            if o.parent == 0 and o.net and o.kind in (lay.OB_COPPER_AREA, lay.OB_COPPER_POUR) \
                    and _inside(flatten(o.points), x, y):
                return o.net
        return ""

    def via(self, x: int, y: int, padstack: int, net: str, key) -> sexpr.SExpr:
        ps = self.L.padstacks[padstack] if 0 <= padstack < len(self.L.padstacks) else None
        pad = ps and (ps.layers.get("TOP") or ps.layers.get("BOTTOM"))
        if not (ps and pad and ps.drill):
            self.report["vias_with_unknown_padstack"].append(str(padstack + 1))
            size, drill = 750, 360
        else:
            size, drill = 2 * pad.w, ps.drill
            self.via_mask[0] |= "SMTOP" in ps.layers
            self.via_mask[1] |= "SMBOT" in ps.layers
        return make("via", make("at", self.X(x), self.Y(y)), make("size", r4(size * K)), make("drill", r4(drill * K)),
                    make("layers", "F.Cu", "B.Cu"), self.net(net), make("uuid", uid(*key)))

    def zone(self, o: lay.Obstacle, key) -> sexpr.SExpr:
        pour = o.kind == lay.OB_COPPER_POUR
        clearance = r4((o.clearance or 300) * K)
        pts = flatten(o.points)
        node = make("zone", self.net(o.net), make("net_name", self.net_names.get(o.net, "")),
                    make("layer", self.copper[o.layer]), make("uuid", uid(*key)),
                    make("hatch", Sym("edge"), 0.5), make("priority", 1 if pour else 2 + next(self._areas)))
        if pour:
            node.append(make("connect_pads", make("clearance", clearance)))
        else:
            node.append(make("connect_pads", Sym("yes"), make("clearance", clearance)))
        node += [make("min_thickness", 0.2032), make("filled_areas_thickness", Sym("no")),
                 make("fill", Sym("yes"), make("thermal_gap", clearance), make("thermal_bridge_width", 0.508)),
                 make("polygon", make("pts", *[make("xy", self.X(x), self.Y(y)) for x, y in pts]))]
        return node

    # --- library ----------------------------------------------------------
    def library(self, folder: Path) -> list[str]:
        """Write one .kicad_mod per Layout library footprint; their names."""
        folder.mkdir(parents=True, exist_ok=True)
        done: dict[str, lay.Component] = {}
        for comp in self.L.components:
            if not 0 <= comp.footprint < len(self.L.footprints) or self.free_via(comp):
                continue
            name = self.lib_name(comp)
            if name not in done or (done[name].bottom and not comp.bottom):
                done[name] = comp
        for name, comp in done.items():
            lib = self.L.library_footprint(comp)
            if lib is not None:
                # Layout's own library footprint, as it is before any part is placed or flipped
                comp = dataclasses.replace(comp, index=-(10 ** 6), footprint=lib, rotation=0.0, bottom=False)
            node = self.footprint(comp, local=True, lib_name=name)
            (folder / f"{name}.kicad_mod").write_text(sexpr.dumps(node), encoding="utf-8")
        return sorted(done)


def footprint_ids(board: lay.Layout, project: str) -> dict[str, str]:
    """reference -> "<project>:<footprint>" for each part the board places (free vias are not parts)."""
    w = BoardWriter.__new__(BoardWriter)
    w.L = board
    return {c.reference: f"{project}:{w.lib_name(c)}" for c in board.components
            if 0 <= c.footprint < len(board.footprints) and not w.free_via(c)}


def _model_node(m: dict) -> sexpr.SExpr:
    return make("model", m["path"], make("offset", make("xyz", *m["offset"])),
                make("scale", make("xyz", *m["scale"])), make("rotate", make("xyz", *m["rotate"])))


def write(board: lay.Layout, out_pcb: Path, project: str, pin_nets: dict[tuple[str, str], str],
          schematic_refs: set[str], fields: dict[str, dict[str, str]] | None = None,
          footprint_root: str | None = None) -> dict:
    """The .kicad_pcb and the <project>.pretty library beside it, 3D models borrowed from footprint_root."""
    w = BoardWriter(board, project, pin_nets, schematic_refs, fields, footprint_root)
    out_pcb.write_text(sexpr.dumps(w.board()), encoding="utf-8")
    w.library(out_pcb.parent / f"{project}.pretty")
    unmatched = sorted(n for n, k in w.net_names.items() if not k)
    return {"writer": w, "vias_open": tuple(w.via_mask),
            "layout_nets_without_kicad_net": unmatched,
            "notes": {k: sorted(set(v))[:40] for k, v in w.report.items()}}


def finish(pcb: Path, vias_open: tuple[bool, bool] = (False, False), fill: bool = True) -> dict:
    """Load the written board in pcbnew: via tenting as Layout had it, zones filled, saved as KiCad writes it."""
    from .. import pcb_file  # noqa: PLC0415

    pcbnew = pcb_file._pcbnew()
    b = pcbnew.LoadBoard(str(pcb))
    if b is None:
        raise RuntimeError(f"pcbnew could not load {pcb.name}")
    ds = b.GetDesignSettings()
    ds.m_TentViasFront = not vias_open[0]
    ds.m_TentViasBack = not vias_open[1]
    zones = [z for z in b.Zones() if not z.GetIsRuleArea()]
    if fill and zones:
        pcbnew.ZONE_FILLER(b).Fill(zones)
    b.BuildConnectivity()
    if not pcbnew.SaveBoard(str(pcb), b):
        raise RuntimeError(f"pcbnew could not write {pcb.name}")
    vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
    return {"footprints": len(b.GetFootprints()), "pads": sum(len(f.Pads()) for f in b.GetFootprints()),
            "tracks": len(b.GetTracks()) - len(vias), "vias": len(vias), "zones": len(zones),
            "nets": b.GetNetCount() - 1,
            "unrouted": b.GetConnectivity().GetUnconnectedCount(False)}


def design_rules(board: lay.Layout, w: BoardWriter) -> dict:
    """Layout's spacing rule and the sizes the board really uses, as the project's design rules.

    KiCad's defaults (0.2 mm clearance, 0.8 mm text) would flag a board built
    to Layout's 6 mil rules as wrong everywhere; these are the rules it was
    actually designed to.
    """
    mm = lambda u: r4(u * K)  # noqa: E731
    spacing = min((board.spacing[n] for n in w.copper if n in board.spacing), default=0) or 240
    widths = [v.width for t in board.tracks for v in t.vertices if v.width > 0]
    typical = Counter(widths).most_common(1)[0][0] if widths else 300
    vias = [board.padstacks[v.via - 1] for t in board.tracks for v in t.vertices
            if v.via and 0 < v.via <= len(board.padstacks)]
    vias = [ps for ps in vias if ps.drill and (ps.layers.get("TOP") or ps.layers.get("BOTTOM"))]
    via = Counter(ps.name for ps in vias).most_common(1)[0][0] if vias else None
    via_ps = next((ps for ps in vias if ps.name == via), None)
    texts = [t for t in board.texts if t.text and t.layer in GRAPHIC_LAYERS]
    rules = {"min_clearance": mm(spacing)}
    if widths:
        rules["min_track_width"] = mm(min(widths))
    if texts:
        rules["min_text_height"] = r4(min(TEXT_H * max(t.height, 150) for t in texts) * K * 0.99)
        # KiCad draws a stroke no wider than a quarter of the glyph size.
        rules["min_text_thickness"] = r4(min(min(max(t.stroke, 30), 0.25 * TEXT_H * max(t.height, 150))
                                             for t in texts) * K * 0.99)
    default = {"name": "Default", "clearance": mm(spacing), "track_width": mm(typical)}
    if vias:
        pad = via_ps.layers.get("TOP") or via_ps.layers.get("BOTTOM")
        rules["min_via_diameter"] = mm(min(2 * (p.layers.get("TOP") or p.layers.get("BOTTOM")).w for p in vias))
        rules["min_through_hole_diameter"] = mm(min(p.drill for p in vias))
        default.update(via_diameter=mm(2 * pad.w), via_drill=mm(via_ps.drill))
    return {"board": {"design_settings": {"rules": rules}}, "net_settings": {"classes": [default]}}
