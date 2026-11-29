"""The router's numpy obstacle marking and its parallel windows.

The numpy path must mark exactly the nodes the plain loop marks, and a
parallel pass must not depend on the number of processes, nor leave two
nets' copper closer than their clearance.
"""

from __future__ import annotations

import math

import pytest

from kicad_mcp import autoroute

S = autoroute.Shape

np = pytest.importorskip("numpy")

SHAPES = [
    # off the lattice: an exact tie at `reach` may round either way in the last bit
    S("circle", (3.113, 2.207, 0.7), (0,)),
    S("capsule", (1.0, 1.0, 7.3, 4.9, 0.2), (0,)),
    S("capsule", (4.0, 4.0, 4.0, 4.0, 0.3), (0,)),
    S("rect", (5.0, 3.0, 1.2, 0.4, 30.0), (0,)),
    S("rect", (2.0, 5.0, 0.5, 0.5, 0.0), (0,)),
    # an L-shaped zone with a square hole
    S("polygon", (((0.5, 0.5), (8.0, 0.5), (8.0, 3.0), (3.0, 3.0), (3.0, 6.5), (0.5, 6.5)),
                  ((1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0))), (0,)),
]


@pytest.mark.parametrize("shape", SHAPES, ids=lambda s: s.kind)
@pytest.mark.parametrize("reach", [0.05, 0.31, 0.8])
def test_numpy_marks_the_same_nodes_as_the_loop(monkeypatch, shape, reach):
    lattice = autoroute._Lattice((0, 0, 9, 7), 0.1, 1)
    fast = bytearray(lattice.nx * lattice.ny)
    lattice.block(fast, shape, reach)
    monkeypatch.setattr(autoroute, "np", None)
    slow = bytearray(lattice.nx * lattice.ny)
    lattice.block(slow, shape, reach)
    assert fast == slow
    assert any(fast)


def _board(nets: int = 10):
    """Pairs of pads in rows, every net crossing the same middle band."""
    pads = []
    for i in range(nets):
        y = 1.0 + i * 0.8
        for name, x in (("A", 1.0), ("B", 19.0)):
            pads.append(autoroute.Pad(f"N{i}", f"{name}{i}.1", x, y,
                                      S("circle", (x, y, 0.3), (0, 1), f"N{i}")))
    # a wall with one gap: the nets compete for it
    wall = [S("rect", (10.0, 2.0, 0.3, 2.0, 0.0), (0, 1)), S("rect", (10.0, 7.5, 0.3, 2.0, 0.0), (0, 1))]
    return (0, 0, 20, 1.0 + nets * 0.8 + 1.0), pads, wall


def _route(monkeypatch, workers):
    monkeypatch.setattr(autoroute, "PARALLEL_MIN_WORK", 0)
    monkeypatch.setattr(autoroute, "WINDOW", 4)
    bounds, pads, wall = _board()
    return autoroute.route(bounds, pads, wall, grid=0.25, rules={}, default_rule=autoroute.Rule(0.2, 0.2),
                           workers=workers, passes=2)


def _gaps_ok(result, clearance: float, width: float) -> bool:
    copper = [(net, S("capsule", (x1, y1, x2, y2, width / 2), (layer,), net))
              for net, layer, x1, y1, x2, y2 in result.tracks]
    copper += [(net, S("circle", (x, y, 0.4), (0, 1), net)) for net, x, y in result.vias]
    for i, (net_a, a) in enumerate(copper):
        for net_b, b in copper[i + 1:]:
            if net_a != net_b and set(a.layers) & set(b.layers):
                if autoroute._shape_gap(a, b) < clearance - 1e-6:
                    return False
    return True


def test_parallel_result_does_not_depend_on_the_process_count(monkeypatch):
    two = _route(monkeypatch, 2)
    three = _route(monkeypatch, 3)
    assert two.tracks == three.tracks
    assert two.vias == three.vias
    assert two.failed == three.failed
    assert two.tracks


def test_without_a_pool_the_same_windows_give_the_same_result(monkeypatch):
    pooled = _route(monkeypatch, 2)
    monkeypatch.setattr(autoroute, "_pool", lambda *args: None)
    local = _route(monkeypatch, 2)
    assert (pooled.tracks, pooled.vias, pooled.failed) == (local.tracks, local.vias, local.failed)


def test_parallel_windows_keep_clearance_between_nets(monkeypatch):
    result = _route(monkeypatch, 3)
    assert _gaps_ok(result, 0.2, 0.2)


def test_shape_gap_between_crossing_and_apart_tracks():
    a = S("capsule", (0, 0, 2, 2, 0.1), (0,))
    b = S("capsule", (0, 2, 2, 0, 0.1), (0,))
    c = S("capsule", (0, 1, 2, 1 + 0.0, 0.1), (0,))
    far = S("capsule", (5, 0, 5, 2, 0.1), (0,))
    assert autoroute._shape_gap(a, b) == pytest.approx(-0.2)
    assert autoroute._shape_gap(a, c) < 0
    assert autoroute._shape_gap(a, far) == pytest.approx(3 - 0.2)
    via = S("circle", (1, 3, 0.4), (0, 1))
    assert autoroute._shape_gap(far, via) == pytest.approx(math.hypot(4, 1) - 0.5)
