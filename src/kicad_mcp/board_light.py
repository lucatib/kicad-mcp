"""One picture of a board from several taken under a moving lamp.

A lamp held low shows the tracks as relief, but only near its reflection, and burns out what lies
under it. So each picture is laid on the sharpest one by the detail they share, and every
part of the board is taken mostly from the pictures where its fine detail stands out best.
"""
from __future__ import annotations

from pathlib import Path

from .board_photos import _cv
from .errors import ToolInputError

MAX_PICTURES = 60
MAX_SIDE = 9000          # pixels of the result
MATCHES = 50             # points a picture must share with the reference
TRIES = 3                # pictures tried as the one the rest are laid on
PREFERRED = 5            # how much better light counts, as a power
SUFFIXES = (".png", ".jpg", ".jpeg")


def _read(path: Path):
    cv2, np = _cv()
    return cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR) if path.is_file() else None


class Fuser:
    """Adds pictures one at a time, so that a hundred of them need the memory of a few."""

    def __init__(self, reference):
        cv2, np = _cv()
        self.shape = reference.shape[:2]
        self.even = cv2.createCLAHE(3, (8, 8))
        self.sift = cv2.SIFT_create(6000)
        self.points, self.marks = self._detail(reference)
        if self.marks is None or len(self.points) < MATCHES:
            raise ToolInputError("The sharpest picture shows too little detail to lay the others on it.")
        self.total = np.zeros((*self.shape, 3), np.float32)
        self.weight = np.zeros(self.shape, np.float32)
        self.used = 0

    def _detail(self, img):
        cv2, _ = _cv()
        return self.sift.detectAndCompute(self.even.apply(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)), None)

    def add(self, img, laid: bool = False) -> bool:
        """False when the picture does not show the same board from about the same place."""
        cv2, np = _cv()
        if laid:
            self._weigh(img, np.ones(self.shape, np.uint8))
            return True
        points, marks = self._detail(img)
        if marks is None or len(points) < MATCHES:
            return False
        pairs = [m[0] for m in cv2.BFMatcher().knnMatch(marks, self.marks, k=2)
                 if len(m) == 2 and m[0].distance < .75 * m[1].distance]
        if len(pairs) < MATCHES:
            return False
        turn, fits = cv2.findHomography(np.float32([points[m.queryIdx].pt for m in pairs]),
                                        np.float32([self.points[m.trainIdx].pt for m in pairs]), cv2.RANSAC, 2.0)
        if turn is None or fits.sum() < MATCHES:
            return False
        h, w = self.shape
        laid = cv2.warpPerspective(img, turn, (w, h), flags=cv2.INTER_CUBIC)
        there = cv2.warpPerspective(np.ones(img.shape[:2], np.uint8), turn, (w, h))
        self._weigh(laid, there)
        return True

    def _weigh(self, laid, there) -> None:
        cv2, np = _cv()
        grey = laid.max(axis=2).astype(np.float32)
        mean = cv2.GaussianBlur(grey, (0, 0), 9)
        fine = np.clip(cv2.GaussianBlur(grey, (0, 0), 1) - mean, -18, 18)
        shown = np.sqrt(cv2.GaussianBlur(fine * fine, (0, 0), 7)) / (mean + 12)
        burnt = cv2.GaussianBlur((grey > 245).astype(np.float32), (0, 0), 4)
        weight = ((shown * np.clip(1 - 3 * burnt, .001, 1)) ** PREFERRED + 1e-9) * there
        self.total += laid * weight[..., None]
        self.weight += weight
        self.used += 1

    def picture(self):
        _, np = _cv()
        return np.clip(self.total / np.maximum(self.weight, 1e-12)[..., None], 0, 255).astype(np.uint8)


def fuse(scores: list[float], load) -> tuple[Fuser | None, int, list[int]]:
    """Combine the pictures `load` gives by number: the result, the one the rest lie on, those left out.

    That is the sharpest most others agree with: the very sharpest may show something else.
    """
    best = (None, -1, list(range(len(scores))))
    for reference in sorted(range(len(scores)), key=lambda i: -scores[i])[:TRIES]:
        try:
            fuser = Fuser(load(reference))
        except ToolInputError:
            continue
        left = [i for i in range(len(scores)) if not fuser.add(load(i))]
        if best[0] is None or fuser.used > best[0].used:
            best = (fuser, reference, left)
        if 2 * fuser.used > len(scores):
            break
    return best


def _files(sources, least: int = 2) -> list[Path]:
    if not isinstance(sources, list) or not sources or not all(isinstance(s, str) for s in sources):
        raise ToolInputError("'sources' must list pictures, or one folder of them.")
    paths = [Path(s).expanduser().resolve() for s in sources]
    if len(paths) == 1 and paths[0].is_dir():
        paths = sorted(p for p in paths[0].iterdir() if p.suffix.lower() in SUFFIXES)
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise ToolInputError(f"Not found: {', '.join(missing[:3])}.")
    if len(paths) < least:
        raise ToolInputError("At least two pictures are needed.")
    return paths


def _onto(paths: list[Path], onto: str, detail: int):
    """Close-ups and tilted pictures laid on a picture of the whole face, enlarged to hold their detail."""
    cv2, _ = _cv()
    whole = _read(Path(onto).expanduser().resolve())
    if whole is None:
        raise ToolInputError(f"{onto} cannot be read as a picture.")
    if isinstance(detail, bool) or detail not in (1, 2, 3, 4) or max(whole.shape[:2]) * detail > MAX_SIDE:
        raise ToolInputError(f"'detail' must be 1 to 4, and the result at most {MAX_SIDE} pixels a side.")
    whole = cv2.resize(whole, None, fx=detail, fy=detail, interpolation=cv2.INTER_CUBIC)
    fuser = Fuser(whole)
    fuser.add(whole, laid=True)
    left = [p.name for p in paths if (img := _read(p)) is None or not fuser.add(img)]
    return fuser, left


def combine(sources: list[str], output: str, overwrite: bool = False, onto: str | None = None,
            detail: int = 1) -> tuple[dict, bytes]:
    from . import board_scan  # noqa: PLC0415
    cv2, _ = _cv()
    paths, out = _files(sources, 1 if onto else 2), Path(output).expanduser().resolve()
    if out.suffix.lower() != ".png":
        raise ToolInputError("'output' must be a .png file.")
    if out.exists() and not overwrite or out in paths:
        raise ToolInputError(f"{out} exists already.", remedy="Name another file, or pass overwrite; a source is "
                                                             "never overwritten.")
    if len(paths) > MAX_PICTURES:                             # spread over the whole sweep
        paths = [paths[round(i * (len(paths) - 1) / (MAX_PICTURES - 1))] for i in range(MAX_PICTURES)]
    if onto is not None:
        if out == Path(onto).expanduser().resolve():
            raise ToolInputError(f"{out} exists already.", remedy="Name another file: the picture of the whole face is kept.")
        fuser, left = _onto(paths, onto, detail)
        if fuser.used < 2:
            raise ToolInputError("None of the pictures shows a piece of that face, sharp.",
                                 remedy="Come nearer, square or tilted by 30 degrees at most, a quarter of the board at a time.")
        img = fuser.picture()
        out.parent.mkdir(parents=True, exist_ok=True)
        board_scan._write_atomic(out, cv2.imencode(".png", img)[1].tobytes())
        return {"saved": True, "path": str(out), "used": fuser.used - 1, "left_out": left,
                "dimensions": [int(img.shape[1]), int(img.shape[0])],
                "next": "Pass it to prepare_board_photos as this face's picture."}, board_scan._jpeg(img)[0]
    scores, readable = [], []
    for p in paths:
        img = _read(p)
        if img is not None:
            readable.append(p)
            scores.append(board_scan.sharpness(img))
    fuser, reference, left = fuse(scores, lambda i: _read(readable[i]))
    if fuser is None or fuser.used < 2:
        raise ToolInputError("Fewer than two of the pictures show the same board, sharp, from about the same place.",
                             remedy="Keep the phone and the board still and move only the lamp.")
    img = fuser.picture()
    out.parent.mkdir(parents=True, exist_ok=True)
    board_scan._write_atomic(out, cv2.imencode(".png", img)[1].tobytes())
    return {"saved": True, "path": str(out), "used": fuser.used, "reference": readable[reference].name,
            "left_out": [readable[i].name for i in left] + [p.name for p in paths if p not in readable],
            "dimensions": [int(img.shape[1]), int(img.shape[0])],
            "next": "Pass it to prepare_board_photos as this face's picture."}, board_scan._jpeg(img)[0]
