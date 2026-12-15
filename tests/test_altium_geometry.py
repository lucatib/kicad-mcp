import struct
import zlib
from io import BytesIO
from types import SimpleNamespace

import pytest

from kicad_mcp.altium import geometry as g
from kicad_mcp.altium.records import Record
from kicad_mcp.server import import_policy


def frame(owner, fields, points):
    props = fields.encode("ascii") + b"\0"
    header = bytearray(22)
    struct.pack_into("<H", header, 7, owner)
    struct.pack_into("<I", header, 18, len(props))
    raw = header + props + struct.pack("<I", len(points))
    raw += b"".join(struct.pack("<dd", *p) for p in points)
    return struct.pack("<BI", 12, len(raw)) + raw


def test_frame_and_placement():
    data = frame(3, "|MODEL.MODELTYPE=0|STANDOFFHEIGHT=1mm|OVERALLHEIGHT=3mm",
                 [(0, 0), (1000000, 0), (1000000, 1000000), (0, 0)])
    (idx, row, xy), = g.bodies(data)
    assert idx == 3 and xy[2] == pytest.approx((2.54, 2.54))
    part = SimpleNamespace(x_mm=2.54, y_mm=0)
    assert g.local(*xy[0], part, 90, False) == pytest.approx((0, 2.54))
    assert g.local(*xy[0], part, 90, True) == pytest.approx((0, -2.54))
    result = g.shape(row, xy, part, 90, False)
    assert "0.39370079" in result and "1.1811024" in result
    with pytest.raises(ValueError):
        list(g.bodies(data[:-1]))


def test_cylinder_center_and_height():
    row = Record.from_text("|MODEL.MODELTYPE=2|MODEL.CYLINDER.RADIUS=2.54mm"
                           "|MODEL.CYLINDER.HEIGHT=5.08mm|MODEL.2D.X=12mm|MODEL.2D.Y=8mm")
    result = g.shape(row, [], SimpleNamespace(x_mm=12, y_mm=8), 0, False)
    assert "1 0 0," in result and "1 0 2," in result


def test_independent_step(tmp_path):
    step = b"ISO-10303-21;"
    rec = b"|ID=box|NAME=box.step"
    streams = {"Models/Data": struct.pack("<I", len(rec)) + rec, "Models/0": zlib.compress(step)}
    ole = SimpleNamespace(openstream=lambda key: BytesIO(streams[key]))
    row = Record.from_text("|MODELID=box|MODEL.2D.X=20mm|MODEL.2D.Y=5mm|MODEL.3D.DZ=-3mm")
    block, info = g.independent(ole, row, tmp_path, 1, (10, 50))
    assert (tmp_path / info["file"]).read_bytes() == step
    assert info["xy_mm"] == [30, 45] and info["dz_mm"] == -3
    assert "board_only" in block


@pytest.mark.parametrize("mode", ["internal", "public"])
def test_missing_geometry(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("KICAD_MCP_IMPORT_MODE", mode)
    data = frame(4, "|MODEL.MODELTYPE=0", [])
    ole = SimpleNamespace(openstream=lambda key: BytesIO(data), exists=lambda key: False)
    summary = {"losses": [], "independent": []}
    g._recover(ole, "", [], tmp_path, "sample", summary)
    assert summary["losses"][0]["owner"] == 4
    result = import_policy({"geometry_3d": summary})["import_policy"]
    assert result["blocked"] == (mode == "internal")
    assert result["gaps"] == ["geometry_3d.losses"]



def test_token_paths_and_overwrite(tmp_path):
    import json
    from kicad_mcp.altium import board, importer

    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "out"
    token = out / "token"
    token.mkdir(parents=True)
    (token / "user.wrl").write_text("keep")
    stale = token / "Altium_body_5.wrl"
    stale.write_text("stale")
    (out / stale.name).write_text("unrelated")
    (out / "import_report.json").write_text(json.dumps({"files": [str(stale)]}))
    data = frame(3, "|MODEL.MODELTYPE=0|OVERALLHEIGHT=1mm",
                 [(0, 0), (1000000, 0), (0, 1000000)])
    ole = SimpleNamespace(openstream=lambda key: BytesIO(data), exists=lambda key: False)
    summary = {"losses": [], "independent": []}
    text = '(kicad_pcb\n\t(footprint "A"\n\t\t(layer "F.Cu")\n\t\t(at 0 0)\n\t)\n\t(net "GND")\n)'
    part = SimpleNamespace(index=3, x_mm=0, y_mm=0)
    result = g._recover(ole, text, [(board.footprints(text)[0], part)], work, "sample", summary)
    assert not summary["losses"]
    assert '${KIPRJMOD}/token/Altium_body_3.wrl' in result
    importer._publish(work, out)
    assert (token / "Altium_body_3.wrl").is_file()
    assert not stale.exists()
    assert (out / stale.name).read_text() == "unrelated"
    assert (token / "user.wrl").read_text() == "keep"
