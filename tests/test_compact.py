import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters, stdio_client

from kicad_mcp import compact, server, transport


def test_compact_catalog():
    async def check():
        full = server.mcp
        small = await compact.build(full, server.kicad_status, server.run_kicad_script)
        tools = await full.list_tools()
        visible = {t.name: t for t in await small.list_tools()}

        def size(rows):
            return sum(len(t.model_dump_json(by_alias=True, exclude_none=True)) for t in rows)

        assert size(visible.values()) < size(tools) / 10
        assert await small.list_prompts() == await full.list_prompts()
        assert await small.list_resources() == await full.list_resources()
        for tool in tools:
            assert visible[compact.channel(tool)].annotations == tool.annotations
        assert transport.parse(["--compact"], env={}).compact
        assert not transport.parse([], env={}).compact

    asyncio.run(check())


def test_compact_stdio(tmp_path):
    async def check():
        params = StdioServerParameters(command=sys.executable, args=[
            "-m", "kicad_mcp", "--compact", "--root", str(tmp_path)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                names = {t.name for t in (await client.list_tools()).tools}
                assert "run_kicad_script" not in names and "kicad_read" in names

                async def query(text):
                    result = await client.call_tool("search_tools", {"query": text})
                    return json.loads(result.content[0].text)

                assert len((await query(""))["matches"]) == 10
                spec = await query("calculate_component_values")
                assert spec["channel"] == "kicad_read" and "values" in spec["inputSchema"]["properties"]
                result = await client.call_tool(spec["channel"], {"operation": spec["operation"],
                    "arguments": {"kind": "divider", "values": {"vin": 6, "vout": 3, "r_bottom": 100}}})
                assert json.loads(result.content[0].text)["r_top_ohm"] == 100
                for name in ("run_kicad_script", "restore_checkpoint", "search_parts"):
                    blocked = await client.call_tool("kicad_read", {"operation": name, "arguments": {}})
                    assert blocked.is_error and 'search_tools' in blocked.content[0].text
                result = await client.call_tool("kicad_read", {"operation": "list_checkpoints",
                    "arguments": {"path": str(tmp_path.parent / "other.kicad_pcb")}})
                assert "PathOutsideRootsError" in result.content[0].text

    asyncio.run(check())
