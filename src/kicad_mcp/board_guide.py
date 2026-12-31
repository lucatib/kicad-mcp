"""Guided close-ups of a board face, grabbed all the while the phone moves over it.

    frame -> matched (SIFT, homography) on the picture of the whole face -> where the phone looks
          -> close, sharp and showing board not yet covered: saved, without stopping -> which way to go next

Nothing waits for a review: everything is saved as it comes and read afterwards.
The board is split into numbered squares, each of 4x4 cells; a square is done when
close-ups cover it. Without a whole-face picture the guide takes that first. PWA
Camera shows what `state` says; "Take" and "Skip" there cover what matching cannot.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass

from . import board_photos
from .errors import ToolInputError

MIN_FILL = 0.6          # close enough: a square would fill this much of the frame's side
MIN_INLIERS = 18        # fewer, and the frame is not this face
GAIN = 0.9              # this sharp against the whole-face picture, over the same piece of board, at least
HOLD_S = 0.4            # the sharpest frame of this long is the one saved
PATIENCE_S = 2.0        # this long without a crisp one, the best is saved although soft
CELLS = 4               # a square's cells along each side
COVERED = 0.85          # of a square's cells: done
WHOLE_HOLD_S = 1.0
LOST_S = 2.0            # not found this long: a sharp view of the board is saved all the same
LOST_MOST = 30
FRAME_SIDE = 960        # frames are matched at this size
TILE_WIDTH = 480        # sharpness is measured with a square at this width
MAP_SIDE = 320
MAX_GRID = 8


def _cv():
    return board_photos._cv()


def board_quad(img):
    """About where the board is in a picture of a whole face: four corners, or None when it is not all in it."""
    cv2, np = _cv()
    quad = board_photos.find_corners(img)
    if quad is not None:
        return quad
    f = min(1.0, 1600 / max(img.shape[:2]))
    small = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else img
    mask = board_photos._solder_mask(small)
    contour = _largest(mask)
    if contour is None or _touches(contour, mask.shape):
        return None
    quad = board_photos._quad(mask)
    hull = cv2.convexHull(contour)
    if quad is None or cv2.intersectConvexConvex(np.float32(quad), hull)[0] < 0.98 * cv2.contourArea(hull):
        # near enough to lead the phone by; no part of the board may fall outside the grid
        quad = board_photos._ordered(cv2.boxPoints(cv2.minAreaRect(hull)))
    return np.asarray(quad, np.float64) / f


def _largest(mask):
    cv2, _ = _cv()
    if mask is None:
        return None
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    best = max(contours, key=cv2.contourArea)
    return best if cv2.contourArea(best) >= 0.05 * mask.shape[0] * mask.shape[1] else None


def _touches(contour, shape) -> bool:
    cv2, _ = _cv()
    x, y, w, h = cv2.boundingRect(contour)
    return min(x, y) < 2 or x + w > shape[1] - 2 or y + h > shape[0] - 2


def _sharp(gray) -> float:
    cv2, _ = _cv()
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def grid_for(width: float, height: float) -> tuple[int, int]:
    """(columns, rows): four about square squares across the board's short side. A close-up counts when a
    square fills MIN_FILL of the frame, so larger squares let shots from too far cover the whole board."""
    long = min(MAX_GRID, max(4, round(4 * max(width, height) / max(1.0, min(width, height)))))
    return (4, long) if height >= width else (long, 4)


def _features(gray, side: int, count: int):
    cv2, np = _cv()
    f = min(1.0, side / max(gray.shape))
    if f < 1:
        gray = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    points, descriptors = cv2.SIFT_create(count).detectAndCompute(gray, None)
    return np.float32([p.pt for p in points]).reshape(-1, 2) / f, descriptors


def _apply(m, points):
    """Points through a homography, and whether all of them stay in front of the camera."""
    _, np = _cv()
    p = np.c_[points, np.ones(len(points))] @ m.T
    front = bool((p[:, 2] > 1e-9).all())
    return p[:, :2] / np.where(np.abs(p[:, 2:]) < 1e-9, 1e-9, p[:, 2:]), front


class Reference:
    """The picture of the whole face: its features, and the board squared out of it."""

    def __init__(self, img, quad, name: str):
        cv2, np = _cv()
        self.name = name
        self.gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        q = board_photos._ordered(quad)
        self.width = float(np.linalg.norm(q[1] - q[0]) + np.linalg.norm(q[2] - q[3])) / 2
        self.height = float(np.linalg.norm(q[3] - q[0]) + np.linalg.norm(q[2] - q[1])) / 2
        if min(self.width, self.height) < 100:
            raise ToolInputError("The board is too small in the picture of the whole face.",
                                 remedy="Take it closer, filling the frame with the board, or pass corners.")
        flat = np.float32([[0, 0], [self.width, 0], [self.width, self.height], [0, self.height]])
        self.to_board = cv2.getPerspectiveTransform(q.astype(np.float32), flat)
        self.points, self.descriptors = _features(self.gray, 1920, 6000)
        if self.descriptors is None or len(self.points) < MIN_INLIERS:
            raise ToolInputError("The picture of the whole face has too little detail to find the phone by.",
                                 remedy="Take it again, sharp and well lit.")
        cv2.setRNGSeed(0)
        self.matcher = cv2.FlannBasedMatcher({"algorithm": 1, "trees": 5}, {"checks": 50})
        self.matcher.add([self.descriptors])
        self.matcher.train()
        side = 960 / max(self.width, self.height)
        flat_img = cv2.warpPerspective(img, np.diag([side, side, 1.0]) @ self.to_board,
                                       (round(self.width * side), round(self.height * side)))
        self.flat = flat_img

    def locate(self, gray):
        """The homography from the frame to this picture, or None."""
        cv2, np = _cv()
        points, descriptors = _features(gray, FRAME_SIDE, 3000)
        if descriptors is None or len(points) < MIN_INLIERS:
            return None
        pairs = self.matcher.knnMatch(descriptors, k=2)
        good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < 0.75 * p[1].distance]
        if len(good) < MIN_INLIERS:
            return None
        cv2.setRNGSeed(0)
        m, inliers = cv2.findHomography(points[[g.queryIdx for g in good]], self.points[[g.trainIdx for g in good]],
                                        cv2.USAC_MAGSAC, 4.0)
        if m is None or int(inliers.sum()) < MIN_INLIERS:
            return None
        h, w = gray.shape
        quad, front = _apply(m, [[0, 0], [w, 0], [w, h], [0, h]])
        quad = quad.astype(np.float32)
        area = cv2.contourArea(quad, oriented=True) / (self.width * self.height)
        if not front or not cv2.isContourConvex(quad) or not 0.005 < area < 30:  # mirrored or folded
            return None
        return m


@dataclass
class _Best:
    sharp: float
    frame: object
    m: object
    ratio: float = 0.0      # to the whole-face picture, over the same piece of board
    cells: object = None    # the cells of the board it shows


class Guide:
    """What to do next with the phone, from the frames it sends. `observe` is called by one thread only."""

    def __init__(self, face: str, save_whole, save_tile, reference: Reference | None = None,
                 columns: int | None = None, rows: int | None = None, tiles: list[int] | None = None):
        for value in (columns, rows):
            if value is not None and not 1 <= value <= MAX_GRID:
                raise ToolInputError(f"columns and rows must be from 1 to {MAX_GRID}.")
        self.face, self.save_whole, self.save_tile = face, save_whole, save_tile
        self.asked = (columns, rows, tiles)
        self.lock = threading.Lock()
        self.reference = None
        self.columns = self.rows = 0
        self.order: list[int] = []
        self.done: list[int] = []
        self.skipped: list[int] = []
        self.shots: list[dict] = []
        self.target: int | None = None
        self.say = "whole"
        self.arrow: int | None = None
        self.quad: list | None = None
        self.size = (0, 0)
        self.taken = 0
        self.version = 0
        self.finished = False
        self.error: str | None = None
        self._map = b""
        self._cells = self._owner = self._covered = None
        self._lost_since = None
        self._lost_seen: list = []
        self._asked_for: str | None = None   # "shoot" or "skip", from the phone
        self._since = None
        self._last = None
        self._frames = 0
        self._best: _Best | None = None
        self._seen_at = 0.0
        if reference is not None:
            self._set_reference(reference)

    # the grid ---------------------------------------------------------------
    def _set_reference(self, reference: Reference) -> None:
        cv2, _ = _cv()
        columns, rows, tiles = self.asked
        auto = grid_for(reference.width, reference.height)
        self.columns, self.rows = columns or auto[0], rows or auto[1]
        count = self.columns * self.rows
        if tiles is not None and (not tiles or not all(1 <= t <= count for t in tiles)):
            raise ToolInputError(f"tiles must be numbers from 1 to {count}.")
        snake = [r * self.columns + c + 1 for r in range(self.rows)
                 for c in (range(self.columns) if r % 2 == 0 else reversed(range(self.columns)))]
        self.order = [t for t in snake if tiles is None or t in tiles]
        self.target = self.order[0]
        self.reference = reference
        w, h = reference.width / (self.columns * CELLS), reference.height / (self.rows * CELLS)
        _, np = _cv()
        x, y = np.meshgrid(np.arange(self.columns * CELLS), np.arange(self.rows * CELLS))
        self._cells = np.c_[(x.ravel() + 0.5) * w, (y.ravel() + 0.5) * h]
        self._owner = (y.ravel() // CELLS) * self.columns + x.ravel() // CELLS + 1
        self._covered = ~np.isin(self._owner, self.order)   # squares not asked for count as covered
        self._draw_map()

    def _draw_map(self) -> None:
        cv2, _ = _cv()
        flat = self._shaded()
        f = MAP_SIDE / max(flat.shape[:2])
        small = cv2.resize(flat, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        data = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
        with self.lock:
            self._map = data
            self.version += 1

    def _shaded(self):
        """The squared board, what the close-ups cover tinted green."""
        _, np = _cv()
        img = self.reference.flat.copy()
        h, w = img.shape[:2]
        across, down = self.columns * CELLS, self.rows * CELLS
        for i in np.flatnonzero(self._covered & np.isin(self._owner, self.order)):
            row, column = divmod(int(i), across)
            patch = img[row * h // down:(row + 1) * h // down, column * w // across:(column + 1) * w // across]
            patch[:] = (patch * 0.55 + (0, 110, 0)).astype(patch.dtype)
        return img

    def _rect(self, tile: int):
        """The square's corners on the board, clockwise from its top left."""
        _, np = _cv()
        row, column = divmod(tile - 1, self.columns)
        w, h = self.reference.width / self.columns, self.reference.height / self.rows
        x, y = column * w, row * h
        return np.array([[x, y], [x + w, y], [x + w, y + h], [x, y + h]])

    def map_jpeg(self) -> bytes:
        return self._map

    def picture(self) -> bytes:
        """The board with its numbered squares, what is covered in green."""
        cv2, _ = _cv()
        img = self._shaded()
        h, w = img.shape[:2]
        for tile in range(1, self.columns * self.rows + 1):
            row, column = divmod(tile - 1, self.columns)
            a = (round(column * w / self.columns), round(row * h / self.rows))
            b = (round((column + 1) * w / self.columns) - 1, round((row + 1) * h / self.rows) - 1)
            cv2.rectangle(img, a, b, (0, 255, 255), 2)
            for colour, thick in (((0, 0, 0), 6), ((255, 255, 255), 2)):
                cv2.putText(img, str(tile), (a[0] + 8, a[1] + 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, colour, thick)
        return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()

    # what the phone asks ----------------------------------------------------
    def ask(self, action: str) -> bool:
        if action not in ("shoot", "skip"):
            return False
        with self.lock:
            self._asked_for = action
        return True

    def remaining(self) -> list[int]:
        return [t for t in self.order if t not in self.done and t not in self.skipped]

    def state(self) -> dict:
        with self.lock:
            return {"active": True, "face": self.face,
                    "step": "finished" if self.finished else "whole" if self.reference is None else "tiles",
                    "say": self.say, "arrow": self.arrow, "quad": self.quad, "frame": list(self.size),
                    "target": self.target, "columns": self.columns, "rows": self.rows,
                    "done": list(self.done), "skipped": list(self.skipped), "total": len(self.order),
                    "shots": len(self.shots), "taken": self.taken, "map": self.version}

    # frames -----------------------------------------------------------------
    def _reset_hold(self) -> None:
        self._since = self._last = self._best = self._lost_since = None
        self._frames = 0

    def _show(self, say: str, arrow=None, quad=None) -> None:
        with self.lock:
            self.say, self.arrow, self.quad = say, arrow, quad

    def observe(self, frame, now: float) -> None:
        """One frame from the phone: say where to go, and take what is ready."""
        if self.finished:
            return
        cv2, _ = _cv()
        self.size = (int(frame.shape[1]), int(frame.shape[0]))
        if now - self._seen_at > 2.0:   # the stream paused: what was aligned before does not count
            self._reset_hold()
        self._seen_at = now
        with self.lock:
            action, self._asked_for = self._asked_for, None
        if self.reference is None:
            self._whole(frame, now, action)
        else:
            self._tiles(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), frame, now, action)

    def _whole(self, frame, now: float, action: str | None) -> None:
        """The picture of the whole face, when there is none yet."""
        cv2, np = _cv()
        f = min(1.0, 640 / max(frame.shape[:2]))
        small = cv2.resize(frame, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        mask = board_photos._solder_mask(small)
        contour = _largest(mask)
        say = "whole"
        if contour is not None:
            x, y, w, h = cv2.boundingRect(contour)
            if _touches(contour, mask.shape):
                say = "farther"
            elif max(w / mask.shape[1], h / mask.shape[0]) < 0.5:
                say = "closer"
            else:
                say = "hold"
                box = np.array([x, y, w, h], float)
                if self._last is None or np.abs(box - self._last).max() > 0.03 * max(mask.shape):
                    self._reset_hold()
                    self._since = now
                self._last = box
                self._frames += 1
                sharp = _sharp(cv2.cvtColor(small[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY))
                if self._best is None or sharp > self._best.sharp:
                    self._best = _Best(sharp, frame, None)
        if say != "hold":
            self._reset_hold()
        self._show(say)
        ready = self._since is not None and now - self._since >= WHOLE_HOLD_S and self._frames >= 3
        if action != "shoot" and not ready:
            return
        picture = self._best.frame if self._best is not None and action != "shoot" else frame
        quad = board_quad(picture)
        if quad is None:
            if action != "shoot":
                return
            h, w = picture.shape[:2]
            quad = [[0, 0], [w, 0], [w, h], [0, h]]   # the operator says this is the board
        try:
            reference = Reference(picture, quad, "")
        except ToolInputError:
            self._reset_hold()
            return
        reference.name = self.save_whole(picture)
        self._set_reference(reference)
        self._reset_hold()
        self.taken += 1
        self._show("move")

    def _tiles(self, gray, frame, now: float, action: str | None) -> None:
        if action == "skip":
            with self.lock:
                self.skipped.append(self.target)
            self._advance()
            return
        m = self.reference.locate(gray)
        if m is None:
            self._since = self._best = None
            self._show("lost")
            if action == "shoot":
                self._save(_Best(0.0, frame, None), soft=False)
                with self.lock:    # the operator says this is the square asked for
                    self._covered |= self._owner == self.target
                self._update()
            else:
                self._unplaced(gray, frame, now)
            return
        self._lost_since = None
        _, np = _cv()
        seen = self.reference.to_board @ m   # frame -> board
        h, w = gray.shape
        view = _apply(seen, [[0.02 * w, 0.02 * h], [0.98 * w, 0.02 * h], [0.98 * w, 0.98 * h], [0.02 * w, 0.98 * h]])[0]
        cells = self._inside(view)
        scale = math.sqrt(0.9216 * w * h / max(self._area(view), 1.0))   # frame pixels for each of the whole picture
        square = sorted((self.reference.width / self.columns, self.reference.height / self.rows))
        need = MIN_FILL * min(min(w, h) / square[0], max(w, h) / square[1])
        if action == "shoot":
            self._take(_Best(0.0, frame, m, cells=cells), soft=False)
            return
        blurred = False
        new = int((cells & ~self._covered).sum())
        left = (self._owner == self.target) & ~self._covered
        ends = bool(left.any() and cells[left].all())   # all that the square asked for still lacks, however little
        if scale >= 0.95 * need and (ends or new >= max(1, min(4, round(int(cells.sum()) / 4)))):
            sharp, ratio = self._detail(gray, seen, view)
            if self._since is None:
                self._since = now
            if self._best is None or (ratio >= GAIN, sharp) > (self._best.ratio >= GAIN, self._best.sharp):
                self._best = _Best(sharp, frame, m, ratio, cells)
            blurred = self._best.ratio < GAIN
            if now - self._since >= (PATIENCE_S if blurred else HOLD_S):
                self._take(self._best, soft=blurred)
                if self.finished:
                    return
                blurred = False
        else:
            self._since = self._best = None
        self._guide(seen, gray.shape, scale < 0.95 * need, blurred)

    def _inside(self, quad):
        """Which cells of the board lie within `quad`."""
        cv2, np = _cv()
        q = quad.astype(np.float32)
        return np.array([cv2.pointPolygonTest(q, (float(x), float(y)), False) >= 0 for x, y in self._cells])

    def _area(self, quad) -> float:
        cv2, np = _cv()
        return float(cv2.contourArea(quad.astype(np.float32)))

    def _guide(self, seen, shape, far: bool, blurred: bool) -> None:
        """Say where to go: to what is left of the square asked for."""
        _, np = _cv()
        h, w = shape
        centre = _apply(seen, [[w / 2, h / 2]])[0][0]
        left = (self._owner == self.target) & ~self._covered
        aim = self._cells[left].mean(axis=0) if left.any() else self._rect(self.target).mean(axis=0)
        # near the frame's centre the board is all but flat in the picture: no extrapolating a tilted view
        back = np.linalg.inv(seen)
        local = _apply(back, [centre, centre + [1, 0], centre + [0, 1]])[0]
        offset = np.column_stack([local[1] - local[0], local[2] - local[0]]) @ (aim - centre)
        arrow = round(math.degrees(math.atan2(offset[1], offset[0]))) % 360
        corners, front = _apply(back, self._rect(self.target))
        quad = [[round(float(x / w), 4), round(float(y / h), 4)] for x, y in corners] if front else None
        if blurred:
            say = "hold"
        elif far and max(abs(offset[0]) / w, abs(offset[1]) / h) <= 0.25:
            say = "closer"
        else:
            say = "move"
        self._show(say, arrow if say == "move" else None, quad)

    def _detail(self, gray, seen, view) -> tuple[float, float]:
        """Sharpness over the board the frame shows, and its ratio to the whole-face picture there."""
        cv2, np = _cv()
        low = np.maximum(view.min(axis=0), 0)
        high = np.minimum(view.max(axis=0), [self.reference.width, self.reference.height])
        scale = TILE_WIDTH / (self.reference.width / self.columns)
        size = tuple(int(v) for v in np.clip((high - low) * scale, 16, 4 * TILE_WIDTH))
        to_patch = np.array([[scale, 0, -low[0] * scale], [0, scale, -low[1] * scale], [0, 0, 1.0]])
        mask = cv2.warpPerspective(np.full(gray.shape, 255, np.uint8), to_patch @ seen, size)
        mask &= cv2.warpPerspective(np.full(self.reference.gray.shape, 255, np.uint8),
                                    to_patch @ self.reference.to_board, size)
        mask = cv2.erode(mask, np.ones((5, 5), np.uint8), borderValue=0) == 255
        if mask.sum() < 400:
            return 0.0, 0.0

        def detail(image, m):
            return float(cv2.Laplacian(cv2.warpPerspective(image, m, size), cv2.CV_64F)[mask].var())

        sharp = detail(gray, to_patch @ seen)
        return sharp, sharp / max(detail(self.reference.gray, to_patch @ self.reference.to_board), 1e-6)

    def _unplaced(self, gray, frame, now: float) -> None:
        """A view matching cannot place is kept all the same, when it is a new, sharp one of the board."""
        cv2, np = _cv()
        if self._lost_since is None:
            self._lost_since, self._best = now, None
        sharp = _sharp(gray)
        if self._best is None or sharp > self._best.sharp:
            self._best = _Best(sharp, frame, None)
        if now - self._lost_since < LOST_S or len(self._lost_seen) >= LOST_MOST:
            return
        best, self._best, self._lost_since = self._best, None, now
        small = cv2.resize(best.frame, (90, 90), interpolation=cv2.INTER_AREA)
        mask = board_photos._solder_mask(small)
        thumb = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.int16)
        if mask is None or mask.mean() < 0.6 or any(np.abs(thumb - other).mean() < 18 for other in self._lost_seen):
            return
        self._lost_seen.append(thumb)
        self._save(best, soft=False)

    def _save(self, best: _Best, soft: bool) -> bool:
        info = {"shot": len(self.shots) + 1, "reference": self.reference.name,
                "located": best.m is not None, "soft": soft}
        if best.m is not None:
            h, w = best.frame.shape[:2]
            quad = _apply(best.m, [[0, 0], [w, 0], [w, h], [0, h]])[0]
            info["frame_in_reference"] = [[round(float(x), 1), round(float(y), 1)] for x, y in quad]
            info["tiles"] = sorted({int(t) for t in self._owner[best.cells]})
        try:
            row = self.save_tile(best.frame, info)
        except OSError as exc:
            self.error = f"A close-up could not be saved: {exc}."
            return False
        with self.lock:
            self.shots.append(row)
            self.taken += 1
        return True

    def _take(self, best: _Best, soft: bool) -> None:
        saved = self._save(best, soft)
        self._since = self._best = None
        if saved:
            with self.lock:
                self._covered |= best.cells
            self._update()

    def _update(self) -> None:
        """Which squares the close-ups now cover, the map, and the square to ask for."""
        with self.lock:
            for tile in self.order:
                if tile not in self.done and tile not in self.skipped:
                    if self._covered[self._owner == tile].mean() >= COVERED:
                        self.done.append(tile)
        self._draw_map()
        if self.target in self.done:
            self._advance()

    def _advance(self) -> None:
        self._since = self._best = None
        left = self.remaining()
        with self.lock:
            if not left:
                self.finished, self.target, self.say = True, None, "finished"
                self.arrow = self.quad = None
            else:  # the next one along the way walked so far
                after = self.order[self.order.index(self.target) + 1:]
                self.target = next((t for t in after if t in left), left[0])
