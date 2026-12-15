from io import BytesIO

import pytest

from kicad_mcp.altium import importer, records
from kicad_mcp.server import import_policy


def frame(body):
    return len(body).to_bytes(4, "little") + body


@pytest.mark.parametrize("mode", ["public", "internal"])
def test_panel_is_informational(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("KICAD_MCP_IMPORT_MODE", mode)
    base = tmp_path / "panel.PcbDoc"
    panel = tmp_path / "other.PcbDoc"
    for path in (base, panel):
        path.write_bytes(records._OLE_MAGIC)

    class Ole:
        def __init__(self, path):
            self.path = path

        def exists(self, key):
            return True

        def openstream(self, key):
            if key == "Board6/Data":
                return BytesIO(frame(b"|VX0=0mil|VY0=0mil|VX1=1000mil|VY1=20mm"))
            if self.path == base:
                return BytesIO(b"")
            return BytesIO(frame(b"|DOCUMENTPATH=panel.PcbDoc|ROWCOUNT=3|COLCOUNT=1"
                                 b"|ROTATION=9E1|ROWSPACING=3346.4567mil|MIRROR=FALSE"))

        def close(self):
            pass

    monkeypatch.setattr(records, "_ole", Ole)
    inputs = importer.check_inputs(tmp_path)
    assert inputs.board_file == base
    info, = inputs.production_panels
    assert info["copies"] == 3 and info["vertex_span_mm"] == [25.4, 20]
    array, = info["arrays"]
    assert array["rotation_deg"] == 90 and array["row_pitch_mm"] == pytest.approx(85)
    assert array["board"] == base.name and not array["mirrored"]
    result = importer.import_altium(None, panel)
    assert result["project"] is None and result["production_panels"] == [info]
    assert not import_policy(result)["import_policy"]["blocked"]
    assert set(tmp_path.iterdir()) == {base, panel}
