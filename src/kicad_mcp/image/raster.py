"""A schematic picture as ink on paper: grayscale, upright, dark on light, and which pixels are drawn.

Pictures come from screenshots, scanners and phones: some are white on black,
some a few degrees off, some unevenly lit. Each is turned the right way round,
straightened by its own long lines, and thresholded locally so that shading
across the page does not swallow thin lines.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..errors import ToolInputError
from ._deps import need

DEFAULT_DPI = 300.0
MAX_PIXELS = 60_000_000  # a page larger than this is scaled down first (an A1 sheet at 300 dpi is 70 Mpx)
MAX_SKEW = 10.0          # degrees: more than this is a drawing at an angle, not a tilted scan


@dataclass
class Raster:
    number: int               # page number, from 1
    gray: np.ndarray          # uint8, H x W, dark ink on light paper, straightened
    ink: np.ndarray           # bool, True where something is drawn
    mm_per_px: float
    skew_deg: float = 0.0     # how far the picture was turned counter-clockwise; undone in `gray`


def load_image(path: Path, dpi: float | None = None) -> Raster:
    """A picture file as one page. Its scale comes from `dpi`, else its own DPI, else 300 dpi."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    path = Path(path).expanduser()
    try:
        img = Image.open(path)
        img.load()
    except Image.DecompressionBombError as exc:
        raise ToolInputError(f"{path.name} is too large to read ({exc}).",
                             remedy="Scale the picture down to 300 dpi or so and try again.") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise ToolInputError(f"{path.name} cannot be read as an image: {exc}",
                             remedy="Pass a PNG, JPEG, BMP, TIFF or WebP file.") from exc
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        paper = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(paper, img)
    gray = np.asarray(img.convert("L"), dtype=np.uint8)
    if dpi is None:
        found = img.info.get("dpi")
        dpi = float(found[0]) if found and float(found[0]) >= 50 else DEFAULT_DPI
    mm = 25.4 / dpi
    if gray.size > MAX_PIXELS:
        f = (MAX_PIXELS / gray.size) ** 0.5
        small = Image.fromarray(gray).resize((int(gray.shape[1] * f), int(gray.shape[0] * f)), Image.LANCZOS)
        gray, mm = np.asarray(small, dtype=np.uint8), mm / f
    return prepare(gray, 1, mm)


def render_pdf(path: Path, pages: list[int] | None, dpi: float) -> list[Raster]:
    """Each page of a PDF (or those in `pages`, from 1) rendered at `dpi`."""
    pdfium = need("pypdfium2", "pypdfium2")
    path = Path(path).expanduser()
    try:
        doc = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as exc:
        raise ToolInputError(f"{path.name} cannot be read as a PDF: {exc}",
                             remedy="Pass an unencrypted PDF file.") from exc
    try:
        count = len(doc)
        wrong = [n for n in pages or [] if not 1 <= n <= count]
        if wrong:
            raise ToolInputError(f"{path.name} has {count} page(s); there is no page {wrong[0]}.")
        out = []
        for number in range(1, count + 1):
            if pages and number not in pages:
                continue
            page = doc[number - 1]
            w, h = page.get_size()                                   # points
            use = min(dpi, 0.995 * 72 * (MAX_PIXELS / max(1.0, w * h)) ** 0.5)   # a huge page is rendered smaller
            bitmap = page.render(scale=use / 72, grayscale=True)
            gray = np.asarray(bitmap.to_pil().convert("L"), dtype=np.uint8)
            out.append(prepare(gray, number, 25.4 / use))
        return out
    finally:
        doc.close()


def prepare(gray: np.ndarray, number: int, mm_per_px: float) -> Raster:
    """Dark on light, straightened, thresholded."""
    cv2 = need("cv2", "opencv-python-headless")
    if gray.mean() < 128:
        gray = 255 - gray
    skew = _skew(gray, cv2)
    if 0.1 < abs(skew) <= MAX_SKEW:
        h, w = gray.shape
        m = cv2.getRotationMatrix2D((w / 2, h / 2), -skew, 1.0)
        gray = cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_LINEAR, borderValue=255)
    else:
        skew = 0.0
    return Raster(number, gray, _ink(gray, cv2), mm_per_px, round(skew, 2))


def _ink(gray: np.ndarray, cv2) -> np.ndarray:
    block = max(11, (min(gray.shape) // 40) | 1)
    binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, block, 15)
    return binary > 0


def _skew(gray: np.ndarray, cv2) -> float:
    """The page's tilt, counter-clockwise in degrees, from its long nearly level or upright lines."""
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    short = min(gray.shape)
    lines = cv2.HoughLinesP(binary, 1, math.pi / 1800, threshold=max(50, short // 20),
                            minLineLength=short // 15, maxLineGap=3)
    if lines is None:
        return 0.0
    angles, weights = [], []
    for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4).tolist():
        a = math.degrees(math.atan2(y2 - y1, x2 - x1))
        a = (a + 45) % 90 - 45              # level and upright lines alike
        if abs(a) <= MAX_SKEW:
            angles.append(-a)               # image y runs down: a line rising to the right is turned counter-clockwise
            weights.append(math.hypot(x2 - x1, y2 - y1))
    if not angles:
        return 0.0
    order = np.argsort(angles)
    cum = np.cumsum(np.asarray(weights)[order])
    return float(np.asarray(angles)[order][np.searchsorted(cum, cum[-1] / 2)])
