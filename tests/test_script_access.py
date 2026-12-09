import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("setting", [None, "0", "true", "1"])
def test_script_tool_requires_explicit_opt_in(setting):
    env = dict(os.environ)
    env.pop("KICAD_MCP_ENABLE_SCRIPT", None)
    if setting is not None:
        env["KICAD_MCP_ENABLE_SCRIPT"] = setting
    result = subprocess.run(
        [sys.executable, "-c",
         "import asyncio; from kicad_mcp.server import mcp; "
         "print('\\n'.join(t.name for t in asyncio.run(mcp.list_tools())))"],
        env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    names = result.stdout.splitlines()
    assert "list_footprints" in names
    assert ("run_kicad_script" in names) is (setting == "1")
