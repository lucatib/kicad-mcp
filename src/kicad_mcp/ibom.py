"""Interactive HTML BOM: one self-contained page for hand assembly.

The board (outline, pads, footprint outlines, front and back) is drawn from the
.kicad_pcb with pcbnew; the BOM lines come from the schematic when there is one
(the same grouping as the manufacturing BOM, DNP parts listed apart), else from
the footprints. Clicking a line lights its parts on the board, clicking a part
selects its line; each line has a "placed" tick kept in the browser.
The page needs nothing else: no script, font or style is fetched.
"""

from __future__ import annotations

import html
import json
from datetime import date
from pathlib import Path

from . import fab, pcb_file
from .errors import ToolInputError

NM = 1e-6
MAX_ERROR = 5000           # nm, pad polygon approximation


def _r(v: float) -> float:
    return round(v * NM, 3)


def _poly(pcbnew, polyset) -> list[list[list[float]]]:
    """SHAPE_POLY_SET -> outlines and holes as [[x, y], ...] in mm."""
    out = []
    for i in range(polyset.OutlineCount()):
        rings = [polyset.Outline(i)] + [polyset.Hole(i, h) for h in range(polyset.HoleCount(i))]
        for ring in rings:
            pts = [[_r(ring.CPoint(k).x), _r(ring.CPoint(k).y)] for k in range(ring.PointCount())]
            if len(pts) >= 3:
                out.append(pts)
    return out


def board_geometry(board: Path) -> dict:
    """Outline, footprints and pads of a board, in mm, y down."""
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        b = pcb_file.load(board)
        outline = pcbnew.SHAPE_POLY_SET()
        b.GetBoardPolygonOutlines(outline, True)
        edges = _poly(pcbnew, outline)
        bbox = b.GetBoardEdgesBoundingBox()
        if bbox.GetWidth() == 0:
            bbox = b.ComputeBoundingBox(False)
        footprints = []
        for fp in b.GetFootprints():
            ref = str(fp.GetReference())
            side = "B" if fp.IsFlipped() else "F"
            crt = fp.GetCourtyard(pcbnew.B_CrtYd if side == "B" else pcbnew.F_CrtYd)
            shape = _poly(pcbnew, crt) if crt.OutlineCount() else []
            fb = fp.GetBoundingBox(False)
            box = [_r(fb.GetX()), _r(fb.GetY()), _r(fb.GetWidth()), _r(fb.GetHeight())]
            pads = []
            for pad in fp.Pads():
                th = pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
                for layer, tag in ((pcbnew.F_Cu, "F"), (pcbnew.B_Cu, "B")):
                    if not pad.IsOnLayer(layer):
                        continue
                    ps = pcbnew.SHAPE_POLY_SET()
                    pad.TransformShapeToPolygon(ps, layer, 0, MAX_ERROR, pcbnew.ERROR_INSIDE)
                    for ring in _poly(pcbnew, ps):
                        pads.append({"s": tag, "p": ring, "n": str(pad.GetNumber()),
                                     "net": str(pad.GetNetname()),
                                     "h": _r(pad.GetDrillSize().x / 2) if th else 0,
                                     "c": [_r(pad.GetPosition().x), _r(pad.GetPosition().y)]})
            footprints.append({"ref": ref, "side": side, "box": box, "crt": shape, "pads": pads,
                               "value": str(fp.GetValue()), "fpid": str(fp.GetFPIDAsString()),
                               "dnp": bool(fp.IsDNP()) if hasattr(fp, "IsDNP") else False})
    return {"edges": edges, "bbox": [_r(bbox.GetX()), _r(bbox.GetY()), _r(bbox.GetWidth()), _r(bbox.GetHeight())],
            "footprints": footprints}


def _lines_from_board(geom: dict) -> tuple[list[dict], list[dict]]:
    groups: dict[tuple, dict] = {}
    left = []
    for fp in geom["footprints"]:
        if not fp["ref"] or fp["ref"].startswith(("#", "REF**")):
            continue
        if fp["dnp"]:
            left.append({"reference": fp["ref"], "why": "dnp"})
            continue
        key = (fp["value"], fp["fpid"])
        groups.setdefault(key, {"value": fp["value"], "footprint": fp["fpid"], "part_number": "",
                                "mpn": "", "manufacturer": "", "description": "", "references": []}
                          )["references"].append(fp["ref"])
    lines = sorted(groups.values(), key=lambda g: fab._ref_key(sorted(g["references"], key=fab._ref_key)[0]))
    for line in lines:
        line["references"].sort(key=fab._ref_key)
        line["quantity"] = len(line["references"])
    return lines, left


def interactive_bom(install, board: str | Path, output: str | Path | None = None,
                    variant: str | None = None, fab_name: str = "generic") -> dict:
    src = fab._board(board)
    geom = board_geometry(src)
    sch = fab.root_schematic(src)
    source = "board"
    if sch is not None:
        try:
            lines, left_out = fab.bom_lines(fab.design_parts(install, sch, variant), fab_name)
            source = "schematic"
        except ToolInputError:
            lines, left_out = _lines_from_board(geom)
    else:
        lines, left_out = _lines_from_board(geom)
    mounts = {fp["ref"]: ("THT" if any(p["h"] for p in fp["pads"]) else "SMD") for fp in geom["footprints"]}
    sides = {fp["ref"]: fp["side"] for fp in geom["footprints"]}
    on_board = set(sides)
    for line in lines:
        line["mount"] = "/".join(sorted({mounts.get(r, "?") for r in line["references"]}))
        line["side"] = "/".join(sorted({sides.get(r, "?") for r in line["references"]}))
    missing = sorted({r for line in lines for r in line["references"] if r not in on_board}, key=fab._ref_key)

    rev = fab.board_revision(src, sch)
    data = {"title": src.stem, "revision": rev, "date": date.today().isoformat(), "source": source,
            "lines": lines, "dnp": left_out, "board": geom}
    out = Path(output) if output else fab._fab_dir(src) / "assembly" / f"{src.stem}_ibom.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(data), encoding="utf-8")
    sides_used = sorted({fp["side"] for fp in geom["footprints"]})
    return {"output_file": str(out), "bom_source": source, "lines": len(lines),
            "parts": sum(line["quantity"] for line in lines), "dnp": len(left_out),
            "sides": sides_used, "size_kb": round(out.stat().st_size / 1024, 1),
            **({"not_on_board": missing} if missing else {})}


def render(data: dict) -> str:
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    title = html.escape(f"{data['title']} rev {data['revision']} — interactive BOM")
    return PAGE.replace("__TITLE__", title).replace("__DATA__", payload)


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#f6f5f2;--fg:#1d1d1b;--mute:#6b6a66;--line:#d8d6d0;--panel:#fff;--board:#2f5d3a;--edge:#c9b458;
--pad:#c8a24a;--padb:#8a8f99;--crt:#ffffff55;--hi:#e4572e;--hibg:#fde3d9;--done:#9bbf8a;--sel:#fff3c4}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--mute:#9b9a95;--line:#34332f;--panel:#1f1f1d;
--board:#1f3d27;--pad:#b8913a;--crt:#ffffff33;--hibg:#4a2418;--done:#3c5a33;--sel:#4a4220}}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--fg);
font:14px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;gap:16px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:16px;margin:0;font-weight:600}header .meta{color:var(--mute)}
header input[type=search]{flex:1;min-width:180px;max-width:340px;padding:6px 10px;border:1px solid var(--line);
border-radius:6px;background:var(--panel);color:var(--fg)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.seg button{border:0;background:var(--panel);color:var(--fg);padding:6px 10px;cursor:pointer}
.seg button.on{background:var(--fg);color:var(--bg)}
main{display:grid;grid-template-columns:minmax(380px,44%) 1fr;height:calc(100% - 52px)}
@media (max-width:900px){main{grid-template-columns:1fr;grid-template-rows:50% 50%}}
#list{overflow:auto;border-right:1px solid var(--line)}
table{border-collapse:collapse;width:100%}th,td{padding:5px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{position:sticky;top:0;background:var(--bg);font-weight:600;font-size:12px;color:var(--mute);z-index:1}
td.q{text-align:right;font-variant-numeric:tabular-nums}td.refs{font-family:ui-monospace,monospace;font-size:12px;width:45%}
td.fp{max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--mute);font-size:12px}
table.nopart .pn{display:none}
tr{cursor:pointer}tr:hover td{background:var(--sel)}tr.sel td{background:var(--hibg)}tr.done td{color:var(--mute)}
tr.done td.refs,tr.done td.v{text-decoration:line-through}
.dnp{margin:12px 8px;color:var(--mute);font-size:12px}
#views{display:grid;grid-template-rows:1fr 1fr;min-height:0}#views.one{grid-template-rows:1fr}
#views.tall{grid-template-rows:1fr;grid-template-columns:1fr 1fr}#views.tall.one{grid-template-columns:1fr}
#views.tall .view{border-bottom:0;border-right:1px solid var(--line)}
.view{position:relative;min-height:0;border-bottom:1px solid var(--line)}
.view .lab{position:absolute;left:10px;top:8px;color:var(--mute);font-size:12px;pointer-events:none}
svg{width:100%;height:100%;display:block}
.edge{fill:var(--board);stroke:var(--edge);stroke-width:.15;fill-rule:evenodd}
.pad{fill:var(--pad)}.pad.other{fill:var(--padb);opacity:.55}.hole{fill:var(--bg)}
.crt{fill:none;stroke:var(--crt);stroke-width:.08}
.fp.hi .pad{fill:var(--hi)}.fp.hi .crt{stroke:var(--hi);stroke-width:.25;fill:#e4572e33}
.fp.done .pad{fill:var(--done)}.fp{cursor:pointer}
.tip{position:fixed;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:6px;
padding:4px 8px;font-size:12px;display:none;z-index:5}
.progress{color:var(--mute)}
</style></head><body>
<header><h1 id="t"></h1><span class="meta" id="m"></span>
<input type="search" id="q" placeholder="Filter: reference, value, footprint, part number">
<span class="seg" id="side"><button data-v="FB" class="on">Both</button><button data-v="F">Front</button><button data-v="B">Back</button></span>
<span class="progress" id="p"></span></header>
<main><div id="list"><table><thead><tr><th>✓</th><th>Qty</th><th>Value</th><th>Footprint</th><th>References</th><th class="pn">Part</th></tr></thead>
<tbody id="rows"></tbody></table><div class="dnp" id="dnp"></div></div>
<div id="views"><div class="view" id="vF"><span class="lab">Front</span></div><div class="view" id="vB"><span class="lab">Back (seen from below)</span></div></div></main>
<div class="tip" id="tip"></div>
<script>
const D=__DATA__;const B=D.board;const NS="http://www.w3.org/2000/svg";
const key="ibom:"+D.title+":"+D.revision;let placed=JSON.parse(localStorage.getItem(key)||"{}");
const $=s=>document.querySelector(s);let selected=-1;const refLine={};
D.lines.forEach((l,i)=>l.references.forEach(r=>refLine[r]=i));
$("#t").textContent=D.title;$("#m").textContent="rev "+D.revision+" · "+D.date+" · BOM from "+D.source;
function el(n,a,p){const e=document.createElementNS(NS,n);for(const k in a)e.setAttribute(k,a[k]);if(p)p.appendChild(e);return e}
function path(rings){return rings.map(r=>"M"+r.map(p=>p[0]+" "+p[1]).join("L")+"Z").join("")}
const fpEls={F:{},B:{}};
function draw(side){
 const host=$("#v"+side),[x,y,w,h]=B.bbox,m=Math.max(w,h)*.04;
 const svg=el("svg",{viewBox:(x-m)+" "+(y-m)+" "+(w+2*m)+" "+(h+2*m),preserveAspectRatio:"xMidYMid meet"},host);
 const g=el("g",side=="B"?{transform:"translate("+(2*x+w)+" 0) scale(-1 1)"}:{},svg);
 el("path",{d:path(B.edges),class:"edge"},g);
 for(const fp of B.footprints){
  const mine=fp.side==side,f=el("g",{class:"fp"},g);
  for(const p of fp.pads){if(p.s!=side)continue;
   el("path",{d:path([p.p]),class:"pad"+(mine?"":" other")},f);
   if(p.h)el("circle",{cx:p.c[0],cy:p.c[1],r:p.h,class:"hole"},f)}
  if(mine){if(fp.crt.length)el("path",{d:path(fp.crt),class:"crt"},f);
   else el("rect",{x:fp.box[0],y:fp.box[1],width:fp.box[2],height:fp.box[3],class:"crt"},f);
   fpEls[side][fp.ref]=f;
   f.addEventListener("click",()=>{if(fp.ref in refLine)select(refLine[fp.ref],true)});
   f.addEventListener("mousemove",e=>tip(e,fp));f.addEventListener("mouseleave",()=>$("#tip").style.display="none")}
 }}
function tip(e,fp){const t=$("#tip");t.style.display="block";t.style.left=(e.clientX+12)+"px";t.style.top=(e.clientY+12)+"px";
 t.textContent=fp.ref+"  "+fp.value}
function rows(){const q=$("#q").value.trim().toLowerCase(),tb=$("#rows");tb.innerHTML="";
 D.lines.forEach((l,i)=>{const txt=(l.references.join(" ")+" "+l.value+" "+l.footprint+" "+l.part_number+" "+l.mpn).toLowerCase();
  if(q&&!q.split(/\s+/).every(w=>txt.includes(w)))return;
  const tr=document.createElement("tr");tr.dataset.i=i;if(placed[i])tr.classList.add("done");if(i==selected)tr.classList.add("sel");
  const cb=document.createElement("input");cb.type="checkbox";cb.checked=!!placed[i];
  cb.addEventListener("click",e=>{e.stopPropagation();placed[i]=cb.checked;if(!cb.checked)delete placed[i];
   localStorage.setItem(key,JSON.stringify(placed));rows();paint()});
  const td0=document.createElement("td");td0.appendChild(cb);tr.appendChild(td0);
  for(const [c,v] of [["q",l.quantity],["v",l.value],["fp",l.footprint.split(":").pop()],["refs",l.references.join(", ")],["pn",l.part_number||l.mpn]]){
   const td=document.createElement("td");td.className=c;td.textContent=v;if(c=="fp")td.title=l.footprint;tr.appendChild(td)}
  tr.addEventListener("click",()=>select(i,false));tb.appendChild(tr)});
 const n=Object.keys(placed).length;$("#p").textContent=n+" / "+D.lines.length+" lines placed"}
function paint(){for(const s of "FB")for(const r in fpEls[s]){const e=fpEls[s][r],i=refLine[r];
 e.classList.toggle("hi",i===selected);e.classList.toggle("done",i!==undefined&&!!placed[i]&&i!==selected)}}
function select(i,scroll){selected=selected===i&&!scroll?-1:i;rows();paint();
 if(scroll){const tr=document.querySelector('tr[data-i="'+i+'"]');if(tr)tr.scrollIntoView({block:"center"})}}
document.addEventListener("keydown",e=>{if(e.target.tagName=="INPUT"&&e.target.type=="search")return;
 const vis=[...document.querySelectorAll("#rows tr")].map(t=>+t.dataset.i);if(!vis.length)return;
 let k=vis.indexOf(selected);
 if(e.key=="ArrowDown"){select(vis[Math.min(vis.length-1,k+1)],true);e.preventDefault()}
 else if(e.key=="ArrowUp"){select(vis[Math.max(0,k-1)],true);e.preventDefault()}
 else if(e.key==" "&&selected>=0){placed[selected]=!placed[selected];if(!placed[selected])delete placed[selected];
  localStorage.setItem(key,JSON.stringify(placed));rows();paint();e.preventDefault()}});
document.querySelectorAll("#side button").forEach(b=>b.addEventListener("click",()=>{
 document.querySelectorAll("#side button").forEach(x=>x.classList.toggle("on",x==b));const v=b.dataset.v;
 $("#vF").style.display=v.includes("F")?"":"none";$("#vB").style.display=v.includes("B")?"":"none";
 $("#views").classList.toggle("one",v.length==1)}));
$("#q").addEventListener("input",rows);
if(D.dnp.length)$("#dnp").textContent="Not fitted: "+D.dnp.map(d=>d.reference).join(", ");
const sides=new Set(B.footprints.map(f=>f.side));
if(!D.lines.some(l=>l.part_number||l.mpn))document.querySelector("table").classList.add("nopart");
if(B.bbox[3]>B.bbox[2]*1.2)$("#views").classList.add("tall");
draw("F");draw("B");if(!sides.has("B")){document.querySelector('#side button[data-v="F"]').click()}
rows();paint();
</script></body></html>
"""
