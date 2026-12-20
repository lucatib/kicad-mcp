"""Small public catalog backed by the policy-filtered KiCad MCP server."""
from collections import defaultdict

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations

INSTRUCTIONS = (
    "KiCad 10, mm. Use search_tools with keywords, then with the exact operation name for "
    "its schema. Send operation and arguments to the returned tool. kicad_status diagnoses "
    "connectivity. Relay kicad_reload notices. Live PCB edits require the editor."
)


def channel(tool):
    if tool.name in {"kicad_status", "run_kicad_script", "search_tools"}:
        return tool.name
    a = tool.annotations
    if a is None:
        raise ValueError(f"Missing annotations for {tool.name}")
    if a.read_only_hint:
        action = "read"
    elif a.destructive_hint is False:
        action = "output" if a.idempotent_hint else "add"
    else:
        action = "set" if a.idempotent_hint else "edit"
    return "kicad_" + action + ("_web" if a.open_world_hint is not False else "")


def register_channel(public, full, name, operations, annotations):
    @public.tool(name=name, annotations=annotations, structured_output=False)
    async def dispatch(operation: str, arguments: dict) -> CallToolResult:
        """Run an operation from search_tools with its exact arguments. Use only its listed channel."""
        if operation not in operations:
            raise ToolError("Unknown operation for this channel. Look it up with search_tools.")
        return await full.call_tool(operation, arguments)


async def build(full, status, script):
    public = MCPServer(name=full.name, version=full.version, instructions=INSTRUCTIONS)
    # Share the already registered functions, including prompt argument and resource metadata.
    for prompt in full._prompt_manager.list_prompts():
        public.add_prompt(prompt)
    for resource in full._resource_manager.list_resources():
        public.add_resource(resource)

    tools = {t.name: t for t in await full.list_tools()}
    groups = defaultdict(set)
    direct = {"kicad_status": status, "run_kicad_script": script}
    catalog = {}
    for name, tool in tools.items():
        if name == "search_tools":
            continue
        target = channel(tool)
        if name in direct:
            public.add_tool(direct[name], name=name, annotations=tool.annotations,
                            description="Check KiCad installation and live editor." if name == "kicad_status"
                            else "Execute arbitrary Python with server privileges. Review code before running.")
        else:
            groups[target].add(name)
        catalog[name] = (target, tool)

    for target, names in groups.items():
        hints = tools[sorted(names)[0]].annotations
        if any(tools[n].annotations != hints for n in names):
            raise ValueError(f"Mixed access hints in {target}")
        register_channel(public, full, target, frozenset(names), hints)

    read = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                           idempotent_hint=True, open_world_hint=False)

    @public.tool(annotations=read)
    async def search_tools(query: str = "", offset: int = 0) -> dict:
        """Find KiCad operations by keywords. An exact operation name returns its schema and channel."""
        key = query.strip().lower()
        if key in catalog:
            target, tool = catalog[key]
            return {"operation": key, "channel": target, "description": tool.description,
                    "inputSchema": tool.input_schema, "direct": key == target}
        words = key.split()
        matches = []
        for name, (target, tool) in catalog.items():
            doc = tool.description or ""
            if all(word in name or word in doc.lower() for word in words):
                matches.append((sum(word not in name for word in words), name, target, doc))
        matches.sort()
        start = max(offset, 0)
        return {"count": len(matches), "next_offset": start+10 if start+10 < len(matches) else None,
                "matches": [{"operation": name, "channel": target, "summary": doc[:100]}
                            for _, name, target, doc in matches[start:start+10]]}

    return public
