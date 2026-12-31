"""Convert one foreign board with KiCad's own readers. A program of its own, run by KiCad's Python:

    python board_import_worker.py SOURCE OUT.kicad_pcb RESULT.json

A reader that crashes or hangs on an odd file takes this process down, not the server. It imports nothing of
kicad_mcp, so it also runs where the server's environment has no pcbnew.
"""
import json
import sys

FORMATS = ("EAGLE", "EASYEDA", "EASYEDAPRO", "PADS", "ALLEGRO", "FABMASTER")


def main(source: str, out: str) -> dict:
    import pcbnew

    app = None
    try:                                    # messages to stderr: a box would wait for somebody to click it
        import wx
        wx.Log.SetActiveTarget(wx.LogStderr())
        wx.DisableAsserts()
        if sys.platform == "win32":
            app = wx.App(False)
            app.SetAssertMode(wx.APP_ASSERT_LOG)
            wx.Log.SetActiveTarget(wx.LogStderr())
    except Exception:  # noqa: BLE001 - no wx, or no display
        pass

    io = pcbnew.PCB_IO_MGR
    kind = io.FindPluginTypeFromBoardPath(source)
    # by value: a KiCad older than a reader has no name for it
    names = {getattr(io, n): n for n in dir(io) if n.isupper() and isinstance(getattr(io, n), int)}
    name = names.get(kind, "PCB_FILE_UNKNOWN")
    if name not in FORMATS:
        return {"format": name, "refused": True}
    board = io.Load(kind, source)
    if board is None:
        return {"format": name, "error": "KiCad's reader returned no board."}
    outline = pcbnew.SHAPE_POLY_SET()
    closed = bool(board.GetBoardPolygonOutlines(outline, False)) and outline.OutlineCount() > 0
    box = outline.BBox() if closed else board.GetBoardEdgesBoundingBox()
    vias = sum(t.GetClass() == "PCB_VIA" for t in board.GetTracks())
    result = {
        "format": name,
        "footprints": [{"ref": f.GetReference(), "value": f.GetValue(), "footprint": f.GetFPIDAsString(),
                        "pads": [[p.GetNumber(), p.GetNetname()] for p in f.Pads()]} for f in board.GetFootprints()],
        "copper_layers": board.GetCopperLayerCount(),
        "tracks": len(board.GetTracks()) - vias, "vias": vias, "zones": len(board.Zones()),
        "outline_closed": closed,
        "size_mm": [round(pcbnew.ToMM(box.GetWidth()), 3), round(pcbnew.ToMM(box.GetHeight()), 3)],
    }
    # without the project's settings: for a board loaded this way KiCad 10.0.9 shows a box on saving them, then crashes
    if not pcbnew.SaveBoard(out, board, True):
        return {"format": name, "error": "KiCad could not save the converted board."}
    return result


if __name__ == "__main__":
    try:
        answer = main(sys.argv[1], sys.argv[2])
    except Exception as exc:  # noqa: BLE001 - whatever the reader raised is the answer
        answer = {"error": str(exc) or type(exc).__name__}
    with open(sys.argv[3], "w", encoding="utf-8") as f:
        json.dump(answer, f)
