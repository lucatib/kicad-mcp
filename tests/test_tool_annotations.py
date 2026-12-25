"""Every tool says whether it only reads, adds, or changes what is there."""
import asyncio

from kicad_mcp.server import mcp

TOOLS = {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_every_tool_is_annotated():
    missing = [n for n, t in TOOLS.items() if t.annotations is None or t.annotations.read_only_hint is None]
    assert not missing


def test_lookups_are_read_only():
    lookups = [n for n in TOOLS if n.split("_")[0] in ("list", "get", "search", "find", "validate")]
    assert lookups
    assert all(TOOLS[n].annotations.read_only_hint for n in lookups), lookups


def test_removals_and_settings_are_destructive():
    names = [n for n in TOOLS if n.split("_")[0] in ("remove", "set", "rename", "disconnect", "unroute", "edit")]
    assert names
    for n in names:
        a = TOOLS[n].annotations
        assert a.read_only_hint is False and a.destructive_hint is True, n


def test_only_parts_datasheets_downloads_and_scripts_reach_the_internet():
    web = {n for n, t in TOOLS.items() if t.annotations.open_world_hint}
    assert web == {"find_equivalent_parts", "optimize_bom", "search_parts", "get_part_offers", "price_bom", "import_lcsc_part",
                   "assign_lcsc_parts", "check_datasheet_pins", "read_datasheet", "install_freerouting", "run_kicad_script",
                   "install_phone_relay", "start_board_scan"}


def test_the_script_tool_is_flagged_as_destructive():
    a = TOOLS["run_kicad_script"].annotations
    assert a.destructive_hint and not a.read_only_hint
