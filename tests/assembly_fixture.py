"""A small assembled board and pictures of it, drawn by KiCad's 3D renderer, for the assembly inspection."""
from __future__ import annotations

from pathlib import Path

import pytest

pcbnew = pytest.importorskip("pcbnew")

W, H = 40, 28
PARTS = {  # ref: library, footprint, value, x, y, rotation, back
    "R1": ("Resistor_SMD", "R_0805_2012Metric", "10k", 8, 6, 0, False),
    "R2": ("Resistor_SMD", "R_0805_2012Metric", "1k", 8, 10, 0, False),
    "R3": ("Resistor_SMD", "R_0603_1608Metric", "4k7", 8, 14, 90, False),
    "C1": ("Capacitor_SMD", "C_0805_2012Metric", "100n", 14, 6, 0, False),
    "C2": ("Capacitor_SMD", "C_0603_1608Metric", "1u", 14, 10, 0, False),
    "D1": ("LED_SMD", "LED_0805_2012Metric", "red", 14, 14, 0, False),
    "D2": ("Diode_SMD", "D_SOD-123", "1N4148W", 14, 20, 0, False),
    "U1": ("Package_SO", "SOIC-8_3.9x4.9mm_P1.27mm", "NE555", 23, 9, 0, False),
    "U2": ("Package_QFP", "LQFP-48_7x7mm_P0.5mm", "STM32", 31, 19, 0, False),
    "J1": ("Connector_PinHeader_2.54mm", "PinHeader_1x04_P2.54mm_Vertical", "SWD", 35, 4, 0, False),
    "R9": ("Resistor_SMD", "R_0805_2012Metric", "0R", 10, 8, 0, True),
    "C9": ("Capacitor_SMD", "C_0805_2012Metric", "10u", 20, 14, 0, True),
}


def make(path: Path, share: Path, parts: dict = PARTS, bare: set = frozenset(), moved: dict | None = None) -> Path:
    """The board; parts in `bare` have pads and no body, those in `moved` a body {ref: (dx, dy, turn)} off its place."""
    board = pcbnew.CreateEmptyBoard()
    corners = [(0, 0), (W, 0), (W, H), (0, H)]
    for a, b in zip(corners, corners[1:] + corners[:1]):
        s = pcbnew.PCB_SHAPE(board)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetWidth(pcbnew.FromMM(.1))
        s.SetStart(pcbnew.VECTOR2I(*(pcbnew.FromMM(v + 50) for v in a)))
        s.SetEnd(pcbnew.VECTOR2I(*(pcbnew.FromMM(v + 50) for v in b)))
        board.Add(s)
    for ref, (lib, name, value, x, y, turn, back) in parts.items():
        fp = pcbnew.FootprintLoad(str(share / "footprints" / f"{lib}.pretty"), name)
        fp.SetReference(ref)
        fp.SetValue(value)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x + 50), pcbnew.FromMM(y + 50)))
        board.Add(fp)
        fp.SetOrientationDegrees(turn)
        if back:
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        if ref in bare:
            fp.Models().clear()
        if moved and ref in moved:
            dx, dy, spin = moved[ref]
            models = []
            for old in fp.Models():
                m = pcbnew.FP_3DMODEL()
                m.m_Filename, m.m_Scale, m.m_Show = old.m_Filename, old.m_Scale, old.m_Show
                m.m_Offset = pcbnew.VECTOR3D(old.m_Offset.x + dx, old.m_Offset.y - dy, old.m_Offset.z)
                m.m_Rotation = pcbnew.VECTOR3D(old.m_Rotation.x, old.m_Rotation.y, old.m_Rotation.z + spin)
                models.append(m)
            fp.Models().clear()
            for m in models:
                fp.Add3DModel(m)
    pcbnew.SaveBoard(str(path), board)
    return path
