"""Where a net known by name gets its junctions and labels, for importers whose source stores the nets themselves."""

from __future__ import annotations

import math
from collections import defaultdict

from .recognise import seg_dist

P = tuple[float, float]


def pieces(wires, pins, tol: float) -> list[tuple[list, list]]:
    """The connected pieces of one net's drawing: (wires, pins) each."""
    items = [("w", w) for w in wires] + [("p", q) for q in pins]
    up = list(range(len(items)))

    def find(a):
        while up[a] != a:
            a = up[a]
        return a

    def touch(a, b):
        (ka, va), (kb, vb) = a, b
        pa, pb = va if ka == "w" else (va,), vb if kb == "w" else (vb,)
        return any(q in pb or (kb == "w" and seg_dist(q, *vb) < tol) for q in pa) or \
            any(ka == "w" and seg_dist(q, *va) < tol for q in pb)

    for i in range(len(items)):
        for j in range(i):
            if find(i) != find(j) and touch(items[i], items[j]):
                up[find(i)] = find(j)
    out = defaultdict(lambda: ([], []))
    for i, (k, v) in enumerate(items):
        out[find(i)][k == "p"].append(v)
    return list(out.values())


def has(piece, q: P, tol: float) -> bool:
    return q in piece[1] or any(seg_dist(q, *w) < tol for w in piece[0])


def dots(wires, pins, tol: float) -> set[P]:
    """Where KiCad needs a junction for one net's wires and pins to join as drawn."""
    ends = [q for w in wires for q in w]
    return {q for q in {*ends, *pins}
            if any(q not in w and seg_dist(q, *w) < tol for w in wires)
            or ends.count(q) + pins.count(q) > 2 and ends.count(q)}


def free_point(wires, pins, near: P, others, grid: float) -> P:
    """The grid point of the net nearest to `near` that no other net's wire passes: a label there would name both."""
    tol = 0.02 * grid
    spots = set(pins)
    for a, b in wires:
        n = max(1, round(math.dist(a, b) / grid))
        spots |= {(round(a[0] + (b[0] - a[0]) * k / n, 4), round(a[1] + (b[1] - a[1]) * k / n, 4)) for k in range(n + 1)}
    for q in sorted(spots, key=lambda q: (math.dist(q, near), q)):
        if not any(seg_dist(q, *w) < tol for w in others):
            return q
    return min(spots, key=lambda q: math.dist(q, near))


def open_end(wires, pins, near: P, others, tol: float) -> P | None:
    """The end of the net's wires nearest to `near` that meets nothing: a label there closes it for KiCad's ERC."""
    ends = [q for k, w in enumerate(wires) for q in w
            if not any(math.dist(q, p) < tol for p in pins)
            and not any(seg_dist(q, *o) < tol for j, o in enumerate(wires) if j != k)
            and not any(seg_dist(q, *o) < tol for o in others)]
    return min(ends, key=lambda q: (math.dist(q, near), q), default=None)


def outward(at: P, wires) -> int:
    """A label points away from the wire it ends; along a wire it lies over it."""
    ending = [w for w in wires if at in w]
    if len(ending) != 1:
        return 0
    a, b = ending[0]
    q = b if a == at else a
    dx, dy = at[0] - q[0], at[1] - q[1]
    return (0 if dx >= 0 else 180) if abs(dx) >= abs(dy) else (270 if dy > 0 else 90)
