"""The image importers' optional packages, imported only when a picture is read."""

from __future__ import annotations

import importlib

from ..errors import ToolInputError


def need(module: str, package: str, purpose: str = "read schematic images"):
    """`module`, imported; a ToolInputError saying how to install `package` when it is missing."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise ToolInputError(f"{package} is needed to {purpose} ({exc}).",
                             remedy='Install the image extra: pip install "kicad-mcp[image]" '
                                    f"(or {package} alone); it needs Python 3.12 or older.") from exc
