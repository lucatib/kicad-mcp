"""Copper that is neither pad, track nor zone is in the router's way too: text, graphics, odd pad shapes.

Each board joins two pads of net A along y = 10 with something in between;
kicad-cli's own DRC judges the result.
"""

from __future__ import annotations

import pytest

from kicad_mcp import autoroute, board_edit, cli, server

pytestmark = pytest.mark.requires_kicad

HEAD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user) (37 "F.SilkS" user)
    (38 "B.Mask" user) (39 "F.Mask" user) (44 "Edge.Cuts" user) (46 "B.CrtYd" user) (47 "F.CrtYd" user))
  (net 0 "") (net 1 "A") (net 2 "B")
  (gr_rect (start 0 0) (end 40 20) (stroke (width 0.05) (type default)) (fill no) (layer "Edge.Cuts"))
"""


def footprint(ref, x, y, body, layer="F.Cu"):
    return (f'(footprint "Test:{ref}" (layer "{layer}") (at {x} {y}) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (hide yes)'
            f' (effects (font (size 1 1) (thickness 0.15)))) {body})\n')


def pad(number, net, x=0, y=0):
    return (f'(pad "{number}" thru_hole circle (at {x} {y}) (size 2 2) (drill 1) '
            f'(layers "*.Cu" "*.Mask") (net {net} "{" AB"[net]}"))')


ENDS = footprint("J1", 5, 10, pad(1, 1)) + footprint("J2", 35, 10, pad(1, 1))
FONT = "(effects (font (size 3 3) (thickness 0.6)))"

#: One in the way on each copper layer, so going under it is no way out.
IN_THE_WAY = {
    "board text": "".join(f'(gr_text "HHHH" (at 20 10 0) (layer "{la}") {FONT})' for la in ("F.Cu", "B.Cu")),
    "board line": "".join(f'(gr_line (start 20 6) (end 20 14) (stroke (width 0.5) (type solid)) (layer "{la}"))'
                          for la in ("F.Cu", "B.Cu")),
    "footprint text": footprint("L1", 20, 10, "".join(
        f'(fp_text user "HHHH" (at 0 0 0) (layer "{la}") {FONT})' for la in ("F.Cu", "B.Cu"))),
    "footprint polygon": footprint("L1", 20, 10, "".join(
        f'(fp_poly (pts (xy -2 -3) (xy 2 -3) (xy 2 3) (xy -2 3)) (stroke (width 0.1) (type solid)) (fill yes)'
        f' (layer "{la}"))' for la in ("F.Cu", "B.Cu"))),
    # The pad's own size is its 0.3 mm anchor; the copper reaches 4 mm either side.
    "custom pad": "".join(footprint(f"P{side}", 20, 14, f"""
        (pad "1" smd custom (at 0 0) (size 0.3 0.3) (layers "{side}.Cu" "{side}.Mask") (net 2 "B")
          (options (clearance outline) (anchor circle))
          (primitives (gr_poly (pts (xy -1 -7) (xy 1 -7) (xy 1 1) (xy -1 1)) (width 0.1) (fill yes))))""",
                                    f"{side}.Cu") for side in "FB"),
    # The hole is at y = 4, the copper around y = 10.
    "offset pad": footprint("P1", 20, 4, """
        (pad "1" thru_hole rect (at 0 0) (size 3 4) (drill 1 (offset 0 6)) (layers "*.Cu" "*.Mask") (net 2 "B"))"""),
}


def write(tmp_path, body):
    path = tmp_path / "b.kicad_pcb"
    path.write_text(HEAD + body + ")\n", encoding="utf-8")
    path.with_suffix(".kicad_pro").write_text("{}")
    return path


def drc(path):
    out = cli.pcb_drc(server.install(), path)
    return {t: n for t, n in out["counts_by_type"].items()
            if t in ("shorting_items", "clearance", "tracks_crossing", "items_not_allowed")}


@pytest.mark.parametrize("what", IN_THE_WAY)
def test_goes_around(tmp_path, what):
    path = write(tmp_path, ENDS + IN_THE_WAY[what])
    assert drc(path) == {}  # nothing wrong before: whatever comes after is the router's
    out = board_edit.route(path, nets=["A"], grid=0.5)
    assert out["applied"] and not out["nets_failed"]
    assert out["length_mm"] > 30  # DRC lets a track over a line of no net pass
    assert drc(path) == {}


def test_hidden_footprint_text_is_not_in_the_way(tmp_path):
    hidden = footprint("L1", 20, 10, f'(fp_text user "HHHH" (at 0 0 0) (layer "F.Cu") (hide yes) {FONT})')
    path = write(tmp_path, ENDS + hidden)
    assert board_edit.route(path, nets=["A"], grid=0.5, allow_vias=False)["length_mm"] == 30.0


def test_a_net_leaves_through_the_net_tie_it_belongs_to(tmp_path):
    """The copper joining a net tie's pads belongs to both nets, and no other net's track may touch it."""
    tie = """(footprint "Test:NT1" (layer "F.Cu") (at 20 10)
        (property "Reference" "NT1" (at 0 0) (layer "F.SilkS") (hide yes)
          (effects (font (size 1 1) (thickness 0.15))))
        (attr smd) (net_tie_pad_groups "1, 2")
        (pad "1" smd circle (at -1 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "A"))
        (pad "2" smd circle (at 1 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "B"))
        (fp_poly (pts (xy -1.5 -0.6) (xy 1.5 -0.6) (xy 1.5 0.6) (xy -1.5 0.6))
          (stroke (width 0) (type solid)) (fill yes) (layer "F.Cu")))"""
    ends = footprint("J1", 5, 10, pad(1, 1)) + footprint("J2", 35, 10, pad(1, 2))
    path = write(tmp_path, ends + tie)
    out = board_edit.route(path, grid=0.5, allow_vias=False)
    assert out["applied"] and not out["nets_failed"]
    assert drc(path) == {}


def test_shape_joining_several_nets_stops_only_the_others():
    tie = autoroute.Shape("rect", (10, 5, 1, 5, 0), (0,), None, joins=frozenset({"A"}))

    def ends(net):
        return [autoroute.Pad(net, f"{net}.{i}", x, 5, autoroute.Shape("circle", (x, 5, .5), (0,), net))
                for i, x in enumerate((2, 18))]

    assert not autoroute.route((0, 0, 20, 10), ends("A"), [tie], grid=0.5, layers=1).failed
    assert autoroute.route((0, 0, 20, 10), ends("C"), [tie], grid=0.5, layers=1).failed


def test_cutout(tmp_path):
    hole = '(gr_circle (center 20 10)(end 23 10)(stroke(width 0.05)(type default))(fill no)(layer "Edge.Cuts"))'
    path = write(tmp_path, ENDS + hole)
    out = board_edit.route(path, grid=.5, nets=["A"])
    assert out["applied"] and out["length_mm"] > 30
    assert not cli.pcb_drc(server.install(), path)["counts_by_severity"].get("error")


def test_kept_arcs(tmp_path):
    arcs = "".join(f'(arc(start 15 15)(mid 20 10)(end 25 15)(width 0.3)(layer "{side}.Cu")(net 2))'
                   for side in "FB")
    path = write(tmp_path, ENDS + arcs)
    out = board_edit.route(path, grid=.5, nets=["A"], keep_existing=True)
    assert out["applied"] and out["length_mm"] > 30
    assert not drc(path)


def test_guided_header_pair(tmp_path):
    path = write(tmp_path, "".join(footprint(ref, x, 8, pad(1, 1) + pad(2, 2, 0, 2.54))
                                  for ref, x in [("J1", 5), ("J2", 35)]))
    out = server.route_differential_pair(str(path), "A", "B", .2, .2,
                                         centerline=[[7, 9.27], [20, 5], [33, 9.27]], apply=True)
    assert out["applied"] and out["unconnected"] == 0, out


def test_outline_recess(tmp_path):
    path = write(tmp_path, ENDS)
    outline = ("(gr_poly (pts(xy 0 0)(xy 17 0)(xy 17 13)(xy 23 13)"
               "(xy 23 0)(xy 40 0)(xy 40 20)(xy 0 20))")
    path.write_text(path.read_text().replace("(gr_rect (start 0 0) (end 40 20)", outline))
    result = board_edit.route(path, grid=.5, nets=["A"])
    assert result["applied"] and result["length_mm"] > 30
    report = cli.pcb_drc(server.install(), path)
    assert not report["counts_by_severity"].get("error") and not report["unconnected_count"]
