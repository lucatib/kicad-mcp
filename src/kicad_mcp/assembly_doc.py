"""Assembly documents: the placement drawing and the 2D/3D views, as A4 PDFs.

The layout is the one made for esna3.0 and approved for production there:
each page has a title, a subtitle (board, date, "not to scale", which side it
is seen from) and one picture filling the rest.

- `<board>_piazzamento.pdf` (`_placement.pdf` in English): top and bottom
  placement, fab and silkscreen layers in black on white with pad outlines and
  numbers, value texts hidden so only references are left to read.
- `<board>_top_bottom_2D_3D.pdf`: copper and silkscreen of each side on a dark
  background (front copper green, back copper red), then KiCad's 3D render of
  each side.

The bottom views are mirrored, as one sees the board turned over. Pictures
come from kicad-cli (SVG plot, 3D render); SVGs are rasterised with
rsvg-convert where installed, else with wxPython's SVG renderer, which ships
with KiCad's Python on every platform.
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import cli as kcli
from .errors import ToolInputError

DPI = 400
PAGE = (int(8.267 * DPI), int(11.692 * DPI))  # A4
DARK = (0x14, 0x19, 0x22)
THEME = "top_green_bottom_red"
THEME_JSON = {
    "board": {"copper": {"b": "rgb(220, 30, 30)", "f": "rgb(0, 170, 60)"}},
    "meta": {"name": "Top green, bottom red", "version": 5},
}

TEXT = {
    "it": {
        "placement": "piazzamento", "views": "top_bottom_2D_3D",
        "plc_top": "PIAZZAMENTO COMPONENTI - TOP", "plc_bot": "PIAZZAMENTO COMPONENTI - BOTTOM",
        "2d_top": "TOP - 2D (rame e serigrafia)", "2d_bot": "BOTTOM - 2D (rame e serigrafia)",
        "3d_top": "TOP - 3D", "3d_bot": "BOTTOM - 3D",
        "scale": "non in scala", "bottom": "vista dal lato bottom", "date": "%d/%m/%Y",
    },
    "en": {
        "placement": "placement", "views": "top_bottom_2D_3D",
        "plc_top": "COMPONENT PLACEMENT - TOP", "plc_bot": "COMPONENT PLACEMENT - BOTTOM",
        "2d_top": "TOP - 2D (copper and silkscreen)", "2d_bot": "BOTTOM - 2D (copper and silkscreen)",
        "3d_top": "TOP - 3D", "3d_bot": "BOTTOM - 3D",
        "scale": "not to scale", "bottom": "seen from the bottom side", "date": "%Y-%m-%d",
    },
}

_FONTS = {
    True: ["/usr/share/fonts/liberation-fonts/LiberationSans-Bold.ttf",
           "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
           "/usr/share/fonts/TTF/LiberationSans-Bold.ttf",
           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
           "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
           "C:/Windows/Fonts/arialbd.ttf", "/Library/Fonts/Arial Bold.ttf",
           "/System/Library/Fonts/Supplemental/Arial Bold.ttf"],
    False: ["/usr/share/fonts/liberation-fonts/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/TTF/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "C:/Windows/Fonts/arial.ttf", "/Library/Fonts/Arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf"],
}


def _pil():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps  # noqa: PLC0415
    except ImportError as exc:
        raise ToolInputError("Pillow is needed for the assembly PDFs and is not installed.",
                             remedy="Run `pip install -e .` again in the server's venv "
                                    "(Pillow is a dependency), then reconnect the server.") from exc
    return Image, ImageChops, ImageDraw, ImageFont, ImageOps


def _font(bold: bool, size: int):
    _, _, _, ImageFont, _ = _pil()
    for path in _FONTS[bold]:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def kicad_config_dir(major: int) -> Path:
    """KiCad's per-user settings folder for this major version."""
    if os.environ.get("KICAD_CONFIG_HOME"):
        return Path(os.environ["KICAD_CONFIG_HOME"])
    version = f"{major}.0"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "kicad" / version
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "kicad" / version
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kicad" / version


def ensure_theme(install) -> str | None:
    """The 2D views' colour theme, added to KiCad's user themes if missing; None if it cannot be."""
    folder = kicad_config_dir(getattr(install, "major", 10) or 10) / "colors"
    theme = folder / f"{THEME}.json"
    if theme.is_file():
        return THEME
    try:
        folder.mkdir(parents=True, exist_ok=True)
        theme.write_text(json.dumps(THEME_JSON, indent=2), encoding="utf-8")
    except OSError:
        return None
    return THEME


def rasterise(svg: Path, png: Path, width_px: int = 3200):
    """An SVG as a PIL image (RGBA): rsvg-convert where it exists, else wxPython's nanosvg."""
    Image = _pil()[0]
    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        subprocess.run([rsvg, "-w", str(width_px), "-o", str(png), str(svg)], check=True,
                       capture_output=True, stdin=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return Image.open(png).convert("RGBA")
    from . import pcb_file  # noqa: PLC0415
    pcb_file.ensure_wx_app()
    try:
        import wx  # noqa: PLC0415
        import wx.svg  # noqa: PLC0415
    except ImportError as exc:
        raise ToolInputError("No SVG renderer: neither rsvg-convert nor wxPython is available.",
                             remedy="Run the server with KiCad's own Python (it has wxPython), "
                                    "or install rsvg-convert (librsvg).") from exc
    doc = wx.svg.SVGimage.CreateFromFile(str(svg))
    scale = width_px / max(doc.width, 1)
    bmp = doc.ConvertToScaledBitmap(wx.Size(int(doc.width * scale), int(doc.height * scale)))
    img = bmp.ConvertToImage()
    size = (img.GetWidth(), img.GetHeight())
    out = Image.frombytes("RGB", size, bytes(img.GetData())).convert("RGBA")
    if img.HasAlpha():
        out.putalpha(Image.frombytes("L", size, bytes(img.GetAlpha())))
    return out


class _Pages:
    def __init__(self, install, board: Path, tmp: Path, variant: str | None):
        self.install, self.board, self.tmp, self.variant = install, board, tmp, variant

    def svg(self, name: str, board: Path, layers: str, mirror=False, bw=False, theme=None, sketch=False):
        out = self.tmp / f"{name}.svg"
        args = ["pcb", "export", "svg", "--mode-single", "-o", str(out), "-l", layers,
                "--exclude-drawing-sheet", "--page-size-mode", "2", "--drill-shape-opt", "2",
                *kcli._variant_args(self.board, self.variant)]
        if mirror:
            args.append("--mirror")
        if bw:
            args.append("--black-and-white")
        if theme:
            args += ["--theme", theme]
        if sketch:
            args.append("--sp")
        result = kcli.run_cli(self.install, [*args, str(board)])
        if not out.is_file():
            raise ToolInputError(f"kicad-cli could not plot {layers}: {result['stderr'][:300]}")
        return rasterise(out, self.tmp / f"{name}.png")

    def frame(self) -> tuple[int, int]:
        """Render size with the board's own proportions, 3600 px on the long side."""
        from . import pcb_file  # noqa: PLC0415
        with pcb_file._LOCK:
            box = pcb_file.load(self.board).GetBoardEdgesBoundingBox()
            w, h = max(box.GetWidth(), 1), max(box.GetHeight(), 1)
        # KiCad frames the board with a margin; a little slack keeps it whole.
        if w >= h:
            return 3600, max(600, int(3600 * h / w * 1.15))
        return max(600, int(3600 * w / h * 1.15)), 3600

    def render(self, name: str, side: str):
        Image = _pil()[0]
        out = self.tmp / f"{name}.png"
        width, height = self.frame()
        result = kcli.run_cli(self.install, [
            "pcb", "render", "-o", str(out), "--side", side, "--width", str(width), "--height", str(height),
            "--quality", "high", "--background", "opaque", "--zoom", "1.0",
            *kcli._variant_args(self.board, self.variant), str(self.board)], timeout=600)
        if not out.is_file():
            raise ToolInputError(f"kicad-cli could not render the {side}: {result['stderr'][:300]}")
        return Image.open(out).convert("RGB")


def _page(title: str, sub: str, img, bg=None):
    Image, _, ImageDraw, _, _ = _pil()
    w, h = PAGE
    page = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(page)
    m = int(0.25 * DPI)
    draw.text((m, m), title, font=_font(True, 110), fill="black")
    draw.text((m, m + 170), sub, font=_font(True, 60), fill=(60, 60, 60))
    top = m + 330
    box_w, box_h = w - 2 * m, h - top - m
    if bg is not None:
        base = Image.new("RGBA", img.size, bg + (255,))
        base.alpha_composite(img)
        img = base
    img = img.convert("RGB")
    s = min(box_w / img.width, box_h / img.height)
    img = img.resize((max(1, int(img.width * s)), max(1, int(img.height * s))), Image.LANCZOS)
    page.paste(img, (m + (box_w - img.width) // 2, top))
    return page


def _white(img):
    Image = _pil()[0]
    base = Image.new("RGBA", img.size, (255, 255, 255, 255))
    base.alpha_composite(img)
    return base


def _trim(img):
    Image, ImageChops, _, _, _ = _pil()
    bg = Image.new("RGB", img.size, img.getpixel((0, 0)))
    box = ImageChops.difference(img.convert("RGB"), bg).getbbox()
    return img.crop(box) if box else img


def _values_hidden(board: Path, dest: Path) -> Path:
    """A copy of `board` with every value text hidden, for the placement pages."""
    from . import pcb_file  # noqa: PLC0415
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        copy = pcbnew.LoadBoard(str(board))
        for fp in copy.GetFootprints():
            fp.Value().SetVisible(False)
            for item in fp.GraphicalItems():
                if isinstance(item, pcbnew.PCB_TEXT) and "${VALUE}" in item.GetText():
                    item.SetVisible(False)
        if not pcbnew.SaveBoard(str(dest), copy):
            raise ToolInputError("Could not write the placement copy of the board.")
    # Keep the project beside the copy, so text variables and rules resolve as for the board.
    for pro in board.parent.glob(f"{board.stem}.kicad_pro"):
        shutil.copy(pro, dest.with_suffix(".kicad_pro"))
    return dest


def _save(pages: list, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pages[0].save(path, "PDF", resolution=DPI, save_all=True, append_images=pages[1:],
                  title=path.stem, quality=85)
    return path


def make(install, board: str | Path, out_dir: str | Path, language: str = "it",
         variant: str | None = None, placement: bool = True, views: bool = True,
         date: datetime.date | None = None) -> dict:
    """Write the placement PDF and the 2D/3D views PDF for `board` into `out_dir`."""
    if language not in TEXT:
        raise ToolInputError(f"No texts for language {language!r}.", remedy="Use 'it' or 'en'.")
    t = TEXT[language]
    src = Path(board).resolve()
    out = Path(out_dir)
    when = (date or datetime.date.today()).strftime(t["date"])
    sub = f"{src.stem} - {when} - {t['scale']}"
    sub_b = f"{sub} - {t['bottom']}"
    files: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-asm-") as tmp_name:
        tmp = Path(tmp_name)
        pages = _Pages(install, src, tmp, variant)
        if placement:
            plc_board = _values_hidden(src, tmp / f"{src.stem}.kicad_pcb")
            top = pages.svg("plc_top", plc_board, "F.Fab,F.Silkscreen,Edge.Cuts", bw=True, sketch=True)
            bot = pages.svg("plc_bot", plc_board, "B.Fab,B.Silkscreen,Edge.Cuts", mirror=True, bw=True, sketch=True)
            path = _save([_page(t["plc_top"], sub, _white(top)), _page(t["plc_bot"], sub_b, _white(bot))],
                         out / f"{src.stem}_{t['placement']}.pdf")
            files["placement_pdf"] = str(path)
        if views:
            ImageOps = _pil()[4]
            theme = ensure_theme(install)
            t2 = pages.svg("2d_top", src, "F.Cu,F.Silkscreen,Edge.Cuts", theme=theme)
            b2 = pages.svg("2d_bot", src, "B.Cu,B.Silkscreen,Edge.Cuts", mirror=True, theme=theme)
            t3 = _trim(pages.render("3d_top", "top"))
            b3 = _trim(pages.render("3d_bot", "bottom"))

            def pad(im):
                return ImageOps.expand(im, 120, fill=DARK + (255,))

            path = _save([_page(t["2d_top"], sub, pad(t2), bg=DARK),
                          _page(t["2d_bot"], sub_b, pad(b2), bg=DARK),
                          _page(t["3d_top"], sub, t3.convert("RGBA")),
                          _page(t["3d_bot"], sub_b, b3.convert("RGBA"))],
                         out / f"{src.stem}_{t['views']}.pdf")
            files["views_pdf"] = str(path)
            if theme is None:
                files["note"] = ("The 2D views use KiCad's default colours: the "
                                 f"{THEME} theme could not be added to KiCad's settings.")
    return files
