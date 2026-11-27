"""Turning a footprint on the live board keeps its 3D model.

kipy's FootprintInstance.orientation setter keeps only the item kinds it can
rotate and drops the rest, 3D models included: every footprint that
place_footprints turned on an open board came back without a 3D model.
"""

from __future__ import annotations


def _footprint_with_pad_and_model():
    from kipy.board_types import Footprint3DModel, FootprintInstance, Pad
    from kipy.proto.board import board_types_pb2 as bt

    pad = bt.Pad()
    pad.number = "1"
    pad.position.x_nm, pad.position.y_nm = 1_000_000, 0
    model = bt.Footprint3DModel()
    model.filename = "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.wrl"

    fp = FootprintInstance()
    fp.definition.add_item(Pad(pad))
    fp.definition.add_item(Footprint3DModel(model))
    # round-trip through the proto, as a footprint read from KiCad would be
    return FootprintInstance(fp.proto)


def test_kipy_setter_alone_drops_the_model():
    from kipy.geometry import Angle

    fp = _footprint_with_pad_and_model()
    assert len(fp.definition.models) == 1
    fp.orientation = Angle.from_degrees(90)
    # If kipy ever fixes this, set_orientation's workaround can go.
    assert len(fp.definition.models) == 0


def test_set_orientation_keeps_the_model_and_turns_the_pad():
    from kipy.board_types import FootprintInstance

    from kicad_mcp import pcb_live

    fp = _footprint_with_pad_and_model()
    pcb_live.set_orientation(fp, 90)

    assert round(fp.orientation.degrees) == 90
    (model,) = fp.definition.models
    assert model.filename.endswith("R_0603_1608Metric.wrl")
    (pad,) = fp.definition.pads
    assert (pad.position.x, pad.position.y) == (0, -1_000_000)
    # and it survives being sent back to KiCad
    again = FootprintInstance(fp.proto)
    assert len(again.definition.models) == 1
    assert len(again.definition.pads) == 1


def test_set_orientation_twice_does_not_duplicate_the_model():
    from kicad_mcp import pcb_live

    fp = _footprint_with_pad_and_model()
    pcb_live.set_orientation(fp, 90)
    pcb_live.set_orientation(fp, 180)
    assert len(fp.definition.models) == 1
