import asyncio
import json

import pytest

from kicad_mcp import pcb_live, server


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "allowed.kicad_pcb"
    path.touch()
    return path


def _call(server_instance, name, arguments):
    result = asyncio.run(server_instance.call_tool(name, arguments))
    return result.structured_content or json.loads(result.content[0].text)


def test_live_board_server_exposes_only_inspection_and_placement(board):
    limited = server.live_board_server(str(board))
    tools = {tool.name: tool for tool in asyncio.run(limited.list_tools())}

    assert set(tools) == {"get_board_summary", "list_footprints", "list_nets", "place_footprints"}
    assert "board" not in tools["place_footprints"].input_schema["properties"]
    assert "path" not in tools["list_footprints"].input_schema["properties"]


def test_live_board_server_rejects_other_editor_documents(monkeypatch, board):
    monkeypatch.setattr(server.SESSION, "board", object)
    monkeypatch.setattr(pcb_live, "file_path", lambda live: str(board.with_name("other.kicad_pcb")))

    def unexpected(*args, **kwargs):
        pytest.fail("placement must use only the configured live board")

    monkeypatch.setattr(pcb_live, "place", unexpected)
    monkeypatch.setattr(server.board_edit, "place_footprints", unexpected)
    limited = server.live_board_server(str(board))

    out = _call(limited, "place_footprints", {"placements": [{"reference": "J1", "x": 10, "y": 15}]})

    assert out["error"] == "ToolInputError"
    assert "configured board" in out["message"]


def test_live_board_server_places_footprint_on_the_configured_board(monkeypatch, board):
    live = object()
    placement = {"reference": "J1", "x": 10, "y": 15}
    monkeypatch.setattr(server.SESSION, "board", lambda: live)
    monkeypatch.setattr(pcb_live, "file_path", lambda live_board: str(board))

    def place(live_board, placements, drag_tracks):
        assert live_board is live and placements == [placement] and not drag_tracks
        return [placement], 0

    monkeypatch.setattr(pcb_live, "place", place)
    limited = server.live_board_server(str(board))

    out = _call(limited, "place_footprints", {"placements": [placement]})

    assert out["placed"] == [placement]
    assert out["live"]
