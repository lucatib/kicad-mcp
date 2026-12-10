"""OrCAD Layout footprint names to KiCad library footprints.

OrCAD Layout names encode the package: SM/R_0603, SOG.050/8/WG.244/L.200 (SO,
50 mil pitch, 8 pins, 244 mil wide), AX/.600X.175/.037 (axial, 600 mil
pitch), CPCYL1/D.650/LS.300/.040 (radial can, 650 mil diameter, 300 mil lead
spacing), POLCON.100/.../4 (single-row header, 100 mil pitch, 4 pins), and so
on. Each rule proposes candidates; the first one present in the installed
KiCad libraries wins, and the nearest by size where the family has many. What
no rule knows is left empty and reported, with the OrCAD name kept on the
symbol.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

MIL = 0.0254


@lru_cache(maxsize=4)
def _library(root: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    base = Path(root)
    if base.is_dir():
        for lib in base.glob("*.pretty"):
            out[lib.stem] = sorted(p.stem for p in lib.glob("*.kicad_mod"))
    return out


def _first(libs, candidates: list[str]) -> str | None:
    for c in candidates:
        lib, _, name = c.partition(":")
        if name in libs.get(lib, ()):
            return c
    return None


def _nearest(libs, lib: str, pattern: str, want: dict[str, float]) -> str | None:
    """The footprint of `lib` matching `pattern` whose named groups are nearest to `want`."""
    rx = re.compile(pattern)
    best = None
    for name in libs.get(lib, ()):
        m = rx.fullmatch(name)
        if not m:
            continue
        cost = sum(abs(float(m.group(k)) - v) / max(v, 0.1) for k, v in want.items())
        if best is None or cost < best[0]:
            best = (cost, name)
    return f"{lib}:{best[1]}" if best and best[0] < 0.6 else None


_CHIP = {"0402": "1005", "0603": "1608", "0805": "2012", "1206": "3216", "1210": "3225", "2010": "5025",
         "2512": "6332"}


def map_footprint(name: str, symbol: str = "", root: str = "/usr/share/kicad/footprints") -> tuple[str, str]:
    """(KiCad footprint or "", how it was chosen: exact / nearest / "")."""
    libs = _library(root)
    n = name.strip().upper()
    sym = symbol.upper()
    if not n:
        return "", ""

    m = re.fullmatch(r"SM/([RCL])_(\d{4})", n)
    if m:
        kind, size = m.groups()
        metric = _CHIP.get(size, "")
        lib = {"R": "Resistor_SMD", "C": "Capacitor_SMD", "L": "Inductor_SMD"}[kind]
        fp = _first(libs, [f"{lib}:{kind}_{size}_{metric}Metric"])
        return (fp, "exact") if fp else ("", "")
    m = re.fullmatch(r"SM/D_(\d{4})(?:_\d+)?", n)
    if m:
        size = m.group(1)
        metric = _CHIP.get(size, "")
        cands = [f"LED_SMD:LED_{size}_{metric}Metric"] if "LED" in sym else []
        cands += [f"Diode_SMD:D_{size}_{metric}Metric"]
        fp = _first(libs, cands)
        return (fp, "exact") if fp else ("", "")
    for pat, fp_name in ((r"SM/DO214AC(_\d+)?|DO214AC", "Diode_SMD:D_SMA"),
                         (r"SM/DO214AA(_\d+)?|DO214AA", "Diode_SMD:D_SMB"),
                         (r"SM/DO214AB(_\d+)?|DO214AB", "Diode_SMD:D_SMC"),
                         (r"SM/DO213AA(_\d+)?|SM/SOD80C?(_\d+)?|SOD80", "Diode_SMD:D_MiniMELF"),
                         (r"SM/DO213AB(_\d+)?", "Diode_SMD:D_MELF"),
                         (r"SM/SOD123(_\d+)?", "Diode_SMD:D_SOD-123"),
                         (r"SM/SOT23_123", "Package_TO_SOT_SMD:SOT-23"),
                         (r"SM/SOT223_1234", "Package_TO_SOT_SMD:SOT-223"),
                         (r"SM/SOT89(_\d+)?", "Package_TO_SOT_SMD:SOT-89-3")):
        if re.fullmatch(pat, n):
            fp = _first(libs, [fp_name])
            return (fp, "exact") if fp else ("", "")
    if re.fullmatch(r"SM/SOT23_\d+", n):
        # pads numbered in another order than KiCad's SOT-23: the pins would land on the wrong pads
        return "", ""

    m = re.fullmatch(r"SOG\.050/(\d+)/WG\.(\d+)/L\.(\d+)", n)
    if m:
        pins, wg, length = int(m.group(1)), int(m.group(2)) * MIL, int(m.group(3)) * MIL
        wide = wg > 8.0
        fam = "SOIC" if pins > 4 else "SO"
        pattern = rf"{fam}-{pins}{'W' if wide else ''}_(?P<w>[\d.]+)x(?P<l>[\d.]+)mm_P1\.27mm"
        body_w = 7.5 if wide else 3.9
        fp = _nearest(libs, "Package_SO", pattern, {"w": body_w, "l": length})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"SOG\.100/(\d+)/WG\.(\d+)/L\.(\d+)", n)
    if m:
        pins, length = int(m.group(1)), int(m.group(3)) * MIL
        fp = _nearest(libs, "Package_SO", rf"SO-{pins}_(?P<w>[\d.]+)x(?P<l>[\d.]+)mm_P2\.54mm",
                      {"w": 4.4, "l": length})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"QUAD\.(\d+)M/(\d+)/WG(\d+\.\d+)", n)
    if m:
        pitch, pins, span = int(m.group(1)) / 100, int(m.group(2)), float(m.group(3))
        body = span - 2.0
        fp = _nearest(libs, "Package_QFP", rf"LQFP-{pins}_(?P<b>[\d.]+)x[\d.]+mm_P{pitch:g}mm", {"b": body})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"AX/\.(\d+)X\.(\d+)/\.\d+", n)
    if m:
        pitch = int(m.group(1)) * MIL
        if "D" in sym and "DIODE" in sym:
            fp = _nearest(libs, "Diode_THT", r"D_DO-41_SOD81_P(?P<p>[\d.]+)mm_Horizontal", {"p": pitch})
        else:
            fp = _nearest(libs, "Resistor_THT", r"R_Axial_DIN0\d+_L[\d.]+mm_D[\d.]+mm_P(?P<p>[\d.]+)mm_Horizontal",
                          {"p": pitch})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"CPCYL\d?/D\.(\d+)/LS\.(\d+)/\.\d+", n)
    if m:
        d, ls = int(m.group(1)) * MIL, int(m.group(2)) * MIL
        fp = _nearest(libs, "Capacitor_THT", r"CP_Radial_D(?P<d>[\d.]+)mm_P(?P<p>[\d.]+)mm", {"d": d, "p": ls})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"(?:POLCON|BLKCON)\.(\d+)/[^/]+/[^/]+/W\.\d+/(\d+)(?:/.*)?", n)
    if m:
        pitch, pins = int(m.group(1)) * MIL, int(m.group(2))
        if abs(pitch - 2.54) < 0.05:
            fp = _first(libs, [f"Connector_PinHeader_2.54mm:PinHeader_1x{pins:02d}_P2.54mm_Vertical"])
        else:
            fp = _first(libs, [f"Connector_Molex:Molex_KK-396_A-41791-{pins:04d}_1x{pins:02d}_P3.96mm_Vertical",
                               f"Connector_Molex:Molex_KK-396_5273-{pins:02d}A_1x{pins:02d}_P3.96mm_Vertical"])
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"WALCON\.100/[^/]+/[^/]+/W\.\d+/(\d+)", n)
    if m:
        rows = int(m.group(1)) // 2
        fp = _first(libs, [f"Connector_IDC:IDC-Header_2x{rows:02d}_P2.54mm_Vertical",
                           f"Connector_PinHeader_2.54mm:PinHeader_2x{rows:02d}_P2.54mm_Vertical"])
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"DIPSW\.100/(\d+)/W\.300/L\.\d+", n)
    if m:
        k = int(m.group(1))
        fp = _nearest(libs, "Button_Switch_THT",
                      rf"SW_DIP_SPSTx{k:02d}_Slide_(?P<w>9\.78)x[\d.]+mm_W7\.62mm_P2\.54mm", {"w": 9.78})
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"XTAL/\.(\d+)X\.(\d+)/LS\.(\d+)", n)
    if m:
        fp = _first(libs, ["Crystal:Crystal_HC49-4H_Vertical", "Crystal:Crystal_HC49-U_Vertical"])
        return (fp, "nearest") if fp else ("", "")
    if re.fullmatch(r"XTAL/CYL/LS\.\d+", n):
        fp = _first(libs, ["Crystal:Crystal_C26-LF_D2.1mm_L6.5mm_Vertical"])
        return (fp, "nearest") if fp else ("", "")
    m = re.fullmatch(r"(?:DIP|DIL)\.?100/(\d+)/W\.(\d+).*", n)
    if m:
        pins, w = int(m.group(1)), int(m.group(2)) * MIL
        fp = _first(libs, [f"Package_DIP:DIP-{pins}_W{w:.2f}mm"])
        return (fp, "nearest") if fp else ("", "")
    return "", ""
