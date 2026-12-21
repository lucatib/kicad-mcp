"""The README lists every tool once, and its counts are right."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from kicad_mcp.server import mcp

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
SUMMARY = README.split("\n## Tools\n", 1)[1].split("\n## ", 1)[0]
DETAILS = README.split("\n## Tools by category\n", 1)[1].split("\n## ", 1)[0]


def _categories() -> dict[str, dict[str, tuple[int, list[str]]]]:
    found = {}
    for section in DETAILS.split("\n### ")[1:]:
        name, body = section.split("\n", 1)
        count = re.match(r"\s*(\d+) tools\.", body)[1]
        groups = {g: (int(n), re.findall(r"`(\w+)`", tools))
                  for g, n, tools in re.findall(r"^- \*\*(.+?) \((\d+)\):\*\* (.+)$", body, re.M)}
        assert sum(n for n, _ in groups.values()) == int(count), name
        found[name] = groups
    return found


def test_every_tool_is_listed_once():
    listed = [t for groups in _categories().values() for _, tools in groups.values() for t in tools]
    # run_kicad_script is withdrawn by --no-script, so another test may have removed it
    registered = {t.name for t in asyncio.run(mcp.list_tools())} | {"run_kicad_script"}
    assert sorted(listed) == sorted(registered)


def test_counts_match_the_lists():
    categories = _categories()
    for groups in categories.values():
        for name, (count, tools) in groups.items():
            assert count == len(tools), name
    total = sum(n for groups in categories.values() for n, _ in groups.values())
    assert f"**{total} tools in {len(categories)} categories.**" in SUMMARY
    rows = [f"| [{name}](#{name.lower().replace(' ', '-')}) | {sum(n for n, _ in groups.values())} | "
            + ", ".join(f"{g} ({n})" for g, (n, _) in groups.items()) + " |"
            for name, groups in categories.items()]
    assert all(row in SUMMARY for row in rows)
