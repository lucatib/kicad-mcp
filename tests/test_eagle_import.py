"""import_eagle on a binary file built here record by record: two resistors and a two-gate part."""
import struct

import pytest

from kicad_mcp.eagle import binary, importer
from kicad_mcp.errors import ToolInputError

LONG = 0x00A01000


def rec(kind: int, *fields) -> bytes:
    """One 24-byte record; `fields` are (offset, struct format, values...) or (offset, text)."""
    r = bytearray(24)
    r[0] = kind
    for at, what, *values in fields:
        if values:
            struct.pack_into("<" + what, r, at, *values)
        else:
            r[at:at + len(what)] = what.encode()
    return bytes(r)


def xy(mm_x: float, mm_y: float) -> tuple[int, int]:
    return round(mm_x * 10000), round(mm_y * 10000)


def pin(name, x, y, turn=0):
    return rec(0x2C, (2, "B", 0xC0), (3, "B", 94), (4, "ii", *xy(x, y)), (12, "B", 6 | 1 << 4 | turn << 6), (14, name))


def wire(a, b, layer=91):
    return rec(0x22, (3, "B", layer), (4, "ii", *xy(*a)), (12, "ii", *xy(*b)))


def pinref(part, gate, number):
    return rec(0x3D, (4, "HHH", part, gate, number))


def net(name: bytes | str, *items):
    head = bytearray(rec(0x1F, (2, "H", len(items) + 1)))
    head[16:16 + len(name)] = name if isinstance(name, bytes) else name.encode()
    return [bytes(head), rec(0x20, (2, "H", len(items))), *items]


def design(cut: int = 0) -> bytes:
    box = [wire((-2.54, 1.27), (2.54, 1.27), 94), wire((2.54, 1.27), (2.54, -1.27), 94),
           wire((2.54, -1.27), (-2.54, -1.27), 94), wire((-2.54, -1.27), (-2.54, 1.27), 94)]

    def device(name, prefix, package, pads, gates):
        return [rec(0x37, (2, "H", gates), (4, "H", 2), (8, prefix), (18, name)),
                rec(0x36, (2, "H", 1), (4, "H", package)), rec(0x3C, (2, f"{len(pads)}B", *pads)),
                *(rec(0x2D, (14, "H", 1), (16, "AB"[g])) for g in range(gates))]

    devices = [*device("R", "R", 1, (0x11, 0x12), 1), *device("DUAL", "IC", 2, (0x12, 0x11, 0x21, 0x22), 2)]
    symbol = [rec(0x1D, (2, "H", 6), (16, "BOX")), *box, pin("1", -7.62, 0), pin("2", 7.62, 0, 2)]
    packages = [rec(0x1E, (2, "H", 2), (18, "0603")), rec(0x2A, (19, "1")), rec(0x2A, (19, "2")),
                rec(0x1E, (2, "H", 4), (18, "DIL4")), *(rec(0x2A, (19, n)) for n in "1234")]
    library = [rec(0x15, (4, "III", len(devices) + 1, len(symbol) + 1, len(packages) + 1), (16, "LIB")),
               rec(0x16), *devices, rec(0x1C), *symbol, rec(0x19), *packages]

    def part(name, value, dev, *places):
        return [rec(0x38, (2, "H", len(places)), (4, "HH", 1, dev), (8, "B", 1), (11, name), (16, value)),
                *(rec(0x30, (4, "ii", *xy(x, y)), (14, "H", g)) for g, x, y in places)]

    parts = [*part("R1", "10K", 1, (1, 25.4, 25.4)), *part("R2", "22K", 1, (1, 50.8, 25.4)),
             *part("IC1", "DUAL", 2, (1, 76.2, 25.4), (2, 76.2, 50.8))]
    nets = [*net(b"\x7f" + struct.pack("<I", LONG), pinref(1, 1, 2), pinref(2, 1, 1), wire((33.02, 25.4), (43.18, 25.4))),
            *net("MID", pinref(2, 1, 2), pinref(3, 1, 1), wire((58.42, 25.4), (68.58, 25.4))),
            *net("IN", pinref(3, 2, 1), wire((60.96, 50.8), (68.58, 50.8))),
            *net("OUT", pinref(3, 1, 2), pinref(3, 2, 2), wire((83.82, 25.4), (83.82, 50.8)))]
    sheet = [rec(0x1A, (12, "III", len(parts), 0, len(nets))), *parts, *nets]
    records = [rec(0x10, (8, "BB", 4, 16)), rec(0x11), rec(0x14, (4, "I", len(library) + 1), (12, "I", 1)), *library, *sheet]
    names = b"A_LONG_NET_NAME\0"
    return b"".join(records)[:len(records) * 24 - cut] + binary.STRINGS + struct.pack("<I", len(names)) + names


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


def saved(tmp_path, data=None):
    f = tmp_path / "old.sch"
    f.write_bytes(design() if data is None else data)
    return f


def test_the_tree_is_read(tmp_path):
    d = binary.read(saved(tmp_path))
    assert d.version == "4.16" and not d.warnings
    assert [(p.name, p.value, len(p.instances)) for p in d.parts] == [("R1", "10K", 1), ("R2", "22K", 1), ("IC1", "DUAL", 2)]
    assert [n.name for n in d.sheets[0].nets] == ["A_LONG_NET_NAME", "MID", "IN", "OUT"]


def test_pins_become_the_pads_of_the_package(tmp_path):
    _, nets = importer.to_circuits(binary.read(saved(tmp_path)))
    named = {k: {(r, p) for r, p in v} for k, v in nets.items()}
    assert named["A_LONG_NET_NAME"] == {("R1", "2"), ("R2", "1")}
    assert {p for _, p in named["OUT"]} == {"1", "4"}           # the pins' pads, not the pins' own numbers
    assert {p for _, p in named["MID"] if _ != "R2"} == {"2"}


def test_a_file_cut_inside_its_records_is_refused(tmp_path):
    with pytest.raises(ToolInputError):
        binary.read(saved(tmp_path, design(cut=24 * 6)))


def test_other_sch_files_are_sent_elsewhere(tmp_path):
    with pytest.raises(ToolInputError) as e:
        importer.convert(None, saved(tmp_path, b'<?xml version="1.0"?><!DOCTYPE eagle><eagle version="6.4">'), mode="new")
    assert "KiCad" in e.value.remedy
    with pytest.raises(ToolInputError, match="not an Eagle"):
        importer.convert(None, saved(tmp_path, b"EESchema Schematic File Version 4\n" * 4), mode="new")


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_the_written_project_has_eagles_nets(install, tmp_path):
    r = importer.convert(install, saved(tmp_path), output_dir=tmp_path / "out", mode="new")
    assert r["aligned"], r["netlist_check"]
    assert r["components"] == 3 and r["eagle_version"] == "4.16"
