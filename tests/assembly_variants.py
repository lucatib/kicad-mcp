"""Other boards of the Raise RZ-FD10, made from its photo: taken again, and with assembly faults painted in.

The example has one photo of each face. A second photo of the same board differs in light, noise, sharpness
and in how it lies; another board of the same model differs also where it was assembled differently. Both
are made here from the prepared picture, at positions read on it in mm.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import cv2
import numpy as np

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "raise_fd10"
LANDMARKS = {"front": {"h1": [456, 723], "h2": [1597, 733], "h3": [504, 2456], "h4": [1593, 2383],
                       "swd1": [869, 1916], "swd5": [1147, 1905]},
             "back": {"h1": [1090, 578], "h2": [332, 570], "h3": [1073, 1719], "h4": [326, 1717],
                      "swd1": [831, 1365], "swd5": [643, 1365]}}
# parts read on the prepared front, in mm: middle, size with pads, package
PARTS = {
    "U2": ([27.13, 16.9], [5.2, 8.2], "SOIC-8"),
    "D1": ([22.16, 12.28], [1.6, 4.1], "MiniMELF"),
    "C1": ([16.26, 18.15], [2.9, 1.3], "1206"),
    "R10": ([19.55, 17.83], [2.3, 1.1], "0805"),
    "R11": ([19.55, 19.27], [2.3, 1.1], "0805"),
    "R12": ([19.55, 20.7], [2.3, 1.1], "0805"),
    "R13": ([22.4, 19.6], [2.3, 1.1], "0805"),
    "R14": ([22.4, 21.1], [2.3, 1.1], "0805"),
    "R15": ([16.25, 19.48], [2.3, 1.1], "0805"),
    "R16": ([16.25, 20.95], [2.3, 1.1], "0805"),
    "R17": ([19.4, 11.13], [2.5, 1.2], "0805"),
    "R18": ([24.68, 11.25], [2.6, 1.3], "1206"),
    "R19": ([27.63, 11.25], [2.6, 1.3], "1206"),
    "R20": ([19.4, 12.55], [2.5, 1.1], "0805"),
    "Q1": ([22.75, 16.8], [2.9, 3.4], "SOT-23"),
    "Q2": ([19.5, 15.6], [2.9, 3.2], "SOT-23"),
    "Q3": ([16.3, 15.6], [2.9, 3.2], "SOT-23"),
}
EMPTY, EMPTY_SIZE = [31.25, 27.75], [2.9, 1.3]     # a place the design leaves empty
FAULTS = {  # board: {ref: fault}
    "b": {"R10": "missing", "U2": "turned", "U2.1-2": "bridge", "R13": "skewed"},
    "c": {"R12": "tombstone", "D1": "turned"},
}


def prepared(folder: Path) -> Path:
    """The example's photos squared and scaled, as in its README."""
    from kicad_mcp import board_photos
    out, _ = board_photos.prepare([str(EXAMPLE / "front.jpg"), str(EXAMPLE / "back.jpg")], str(folder),
                                  scale_points={"back": [[500, 424], [934, 427]]}, length_mm=18,
                                  landmarks=LANDMARKS, force=True, overwrite=True)
    assert out["saved"], out
    return folder


def _px(info: dict, mm) -> np.ndarray:
    return np.asarray(mm, float) / info["mm_per_px"] + info["origin_px"]


def _box(info, centre, size):
    a = _px(info, [centre[0] - size[0] / 2, centre[1] - size[1] / 2]).astype(int)
    b = _px(info, [centre[0] + size[0] / 2, centre[1] + size[1] / 2]).astype(int)
    return a, b


def _paint(img, info, ref: str, fault: str) -> None:
    if fault == "bridge":           # solder between the first two pins of U2's lower row
        c = _px(info, [25.87, 20.45])
        k = 1 / info["mm_per_px"]
        cv2.ellipse(img, (int(c[0]), int(c[1])), (int(.24 * k), int(.4 * k)), 0, 0, 360, (196, 200, 204), -1,
                    cv2.LINE_AA)
        return
    centre, size, _ = PARTS[ref]
    a, b = _box(info, centre, size)
    if fault in ("missing", "tombstone"):
        # an empty place of the same board (pads tinned, mask between), fitted to this part's
        ea, eb = _box(info, EMPTY, EMPTY_SIZE)
        empty = cv2.resize(img[ea[1]:eb[1], ea[0]:eb[0]], (b[0] - a[0], b[1] - a[1]), interpolation=cv2.INTER_AREA)
        part = img[a[1]:b[1], a[0]:b[0]].copy()
        img[a[1]:b[1], a[0]:b[0]] = empty
        if fault == "tombstone":     # the part stands on its right pad: from above, only its end is seen
            w = (b[0] - a[0]) // 4
            img[a[1]:b[1], b[0] - w:b[0]] = part[:, -w:]
    elif fault == "turned":
        patch = img[a[1]:b[1], a[0]:b[0]].copy()
        img[a[1]:b[1], a[0]:b[0]] = cv2.rotate(patch, cv2.ROTATE_180)
    elif fault == "skewed":
        patch = img[a[1] - 15:b[1] + 15, a[0] - 15:b[0] + 15].copy()
        h, w = patch.shape[:2]
        turned = cv2.warpAffine(patch, cv2.getRotationMatrix2D((w / 2, h / 2), 15, 1), (w, h),
                                borderMode=cv2.BORDER_REFLECT)
        img[a[1] - 15:b[1] + 15, a[0] - 15:b[0] + 15] = turned


def variant(source: Path, folder: Path, seed: int, faults: dict | None = None) -> Path:
    """Another photo of a board like the prepared one: other light, noise, sharpness and lie, and faults."""
    rng = np.random.default_rng(seed)
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(source, folder, ignore=shutil.ignore_patterns("tiles", "*.jpg"))
    report = json.loads((folder / "board_photos.json").read_text(encoding="utf-8"))
    for face in ("front", "back"):
        info = report["faces"][face]
        img = cv2.imread(str(source / f"{face}.png"))
        if face == "front":
            for ref, fault in (faults or {}).items():
                _paint(img, info, ref.split(".")[0], fault)
        h, w = img.shape[:2]
        m = cv2.getRotationMatrix2D((w / 2, h / 2), float(rng.uniform(-.5, .5)), float(rng.uniform(.995, 1.005)))
        m[:, 2] += rng.uniform(-6, 6, 2)
        img = cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        img = img.astype(np.float32) / 255
        img = np.power(img, rng.uniform(.85, 1.15)) * rng.uniform(.85, 1.15) * rng.uniform(.95, 1.05, 3)
        img = cv2.GaussianBlur(img, (0, 0), float(rng.uniform(.3, .9)))
        img = np.clip(img * 255 + rng.normal(0, 3, img.shape), 0, 255).astype(np.uint8)
        img = cv2.imdecode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1], cv2.IMREAD_COLOR)
        cv2.imwrite(str(folder / f"{face}.png"), img)
    return folder


def parts() -> list[dict]:
    return [{"ref": r, "face": "front", "at_mm": c, "size_mm": s, "package": p} for r, (c, s, p) in PARTS.items()]
