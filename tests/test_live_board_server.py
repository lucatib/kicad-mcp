import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from kicad_mcp import pcb_live, server
from kicad_mcp.errors import NotConnectedError, ToolInputError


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
    assert limited.version == server.mcp.version
    assert "board" not in tools["place_footprints"].input_schema["required"]
    assert "path" not in tools["list_footprints"].input_schema["properties"]


def test_live_board_server_rejects_other_editor_documents(monkeypatch, board):
    other = board.parent / "other-project" / board.name
    other.parent.mkdir()
    other.touch()
    monkeypatch.setattr(server.SESSION, "board", object)
    monkeypatch.setattr(pcb_live, "file_path", lambda live: str(other))

    def unexpected(*args, **kwargs):
        pytest.fail("placement must use only the configured live board")

    monkeypatch.setattr(pcb_live, "place", unexpected)
    monkeypatch.setattr(server.board_edit, "place_footprints", unexpected)
    limited = server.live_board_server(str(board))

    out = _call(limited, "place_footprints", {"placements": [{"reference": "J1", "x": 10, "y": 15}]})

    assert out["error"] == "ToolInputError"
    assert "configured board" in out["message"]


@pytest.mark.parametrize("project_path", ["", "relative"])
def test_live_board_server_rejects_an_ambiguous_ipc_path(monkeypatch, board, project_path):
    live = SimpleNamespace(name=board.name, get_project=lambda: SimpleNamespace(path=project_path))
    monkeypatch.chdir(board.parent)
    monkeypatch.setattr(server.SESSION, "board", lambda: live)
    limited = server.live_board_server(str(board))

    assert _call(limited, "get_board_summary", {})["error"] == "ToolInputError"


def test_live_board_server_preserves_connection_error(monkeypatch, board):
    def disconnect():
        raise NotConnectedError("KiCad disconnected")

    monkeypatch.setattr(server.SESSION, "board", disconnect)
    limited = server.live_board_server(str(board))

    assert _call(limited, "get_board_summary", {})["error"] == "NotConnectedError"


def test_live_board_server_requires_an_absolute_board_path(monkeypatch, board):
    monkeypatch.chdir(board.parent)
    with pytest.raises(ToolInputError, match="absolute path"):
        server.live_board_server(board.name)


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

    monkeypatch.setattr(pcb_live, "summary", lambda live_board: {"name": board.name})
    summary = _call(limited, "get_board_summary", {})
    out = _call(limited, "place_footprints", {"board": summary["board"], "placements": [placement]})
    omitted = _call(limited, "place_footprints", {"placements": [placement]})

    assert out["placed"] == omitted["placed"] == [placement]
    assert out["live"] and omitted["live"]


@pytest.mark.parametrize("extra", [{"board": "other.kicad_pcb"}, {"drag_tracks": True}])
def test_live_board_server_refuses_conflicting_placement_arguments(monkeypatch, board, extra):
    monkeypatch.setattr(server.SESSION, "board", lambda: board)
    monkeypatch.setattr(pcb_live, "file_path", str)

    def unexpected(*args, **kwargs):
        pytest.fail("placement must be refused")

    monkeypatch.setattr(pcb_live, "place", unexpected)
    limited = server.live_board_server(str(board))
    out = _call(limited, "place_footprints", {
        "placements": [{"reference": "J1", "x": 10, "y": 15}], **extra,
    })
    assert out["error"] == "ToolInputError"


def test_live_board_server_filters_before_sorting_and_limiting(monkeypatch, board):
    monkeypatch.setattr(server.SESSION, "board", lambda: board)
    monkeypatch.setattr(pcb_live, "file_path", str)
    monkeypatch.setattr(pcb_live, "footprints", lambda live: [
        {"reference": "R3", "value": "10k"}, {"reference": "R1", "value": "100"},
        {"reference": "R2", "value": "10k"},
    ])
    monkeypatch.setattr(pcb_live, "nets", lambda live: [{"name": "VDD"}, {"name": "GND"}])
    limited = server.live_board_server(str(board))

    footprints = _call(limited, "list_footprints", {"value": "10k", "limit": 1})
    assert footprints["count"] == 2 and footprints["items"][0]["reference"] == "R2"
    assert _call(limited, "list_nets", {"name": "GN*"})["items"] == [{"name": "GND"}]
    assert _call(limited, "list_nets", {"limit": 1})["items"] == [{"name": "GND"}]


def test_startup_environment_selects_only_the_requested_toolset(board):
    assert server._server_from_env({}) is server.mcp
    configured = server._server_from_env({"KICAD_MCP_LIVE_BOARD": str(board)})
    tools = {tool.name: tool for tool in asyncio.run(configured.list_tools())}
    assert set(tools) == {"get_board_summary", "list_footprints", "list_nets", "place_footprints"}
    assert "board" not in tools["place_footprints"].input_schema["required"]
    with pytest.raises(ToolInputError, match="absolute path"):
        server._server_from_env({"KICAD_MCP_LIVE_BOARD": ""})


def test_live_board_stdio_rejects_unknown_placement_arguments_before_resolving_a_board(board):
    env = {**os.environ, "KICAD_MCP_LIVE_BOARD": str(board)}
    env.pop("KICAD_MCP_PROJECT_DIR", None)

    async def call():
        params = StdioServerParameters(command=sys.executable, args=["-m", "kicad_mcp"], env=env)
        async with stdio_client(params) as (receive, send):
            async with ClientSession(receive, send) as session:
                await session.initialize()
                return await session.call_tool(
                    "place_footprints", {"placements": [], "path": str(board.with_name("other.kicad_pcb"))},
                )

    result = asyncio.run(call())
    assert result.is_error
    assert "Unexpected placement argument" in result.content[0].text
