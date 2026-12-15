from kicad_mcp.server import import_policy
from kicad_mcp.altium.verify import kicad_net_name


def test_import_modes(monkeypatch):
    report = {"aligned": True, "not_converted": {"count": 1}}
    monkeypatch.delenv("KICAD_MCP_IMPORT_MODE", raising=False)
    assert not import_policy(report)["import_policy"]["blocked"]
    monkeypatch.setenv("KICAD_MCP_IMPORT_MODE", "internal")
    assert import_policy(report)["import_policy"]["blocked"]
    assert import_policy({"aligned": False})["import_policy"]["blocked"]
    assert not import_policy({"aligned": True, "issues": {"count": 0}})["import_policy"]["blocked"]


def test_slash():
    assert kicad_net_name("SDO/LEDRX") == "SDO{slash}LEDRX"
    assert kicad_net_name("/sheet/net") == "/sheet/net"
