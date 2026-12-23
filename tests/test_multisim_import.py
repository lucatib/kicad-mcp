"""import_multisim on a design written here: a source, a divider and a ground."""
import struct

import pytest

from kicad_mcp.errors import ToolInputError
from kicad_mcp.multisim import explode, importer


def implode(data: bytes) -> bytes:
    """The simplest valid stream: every byte a literal, then the end mark (length 519)."""
    n, code = next(k for k, v in explode._LENGTH.items() if v == 15)
    bits = [b for c in data for b in (0, *((c >> i) & 1 for i in range(8)))]
    bits += [1, *(1 - (code >> i & 1) for i in reversed(range(n))), *[1] * 8]
    bits += [0] * (-len(bits) % 8)
    return b"\0\x04" + bytes(sum(b << i for i, b in enumerate(bits[k:k + 8])) for k in range(0, len(bits), 8))


def packed(xml: str, block: int = 4000) -> bytes:
    raw = xml.encode("cp1252")
    out = importer.MAGIC + struct.pack("<Q", len(raw))
    for k in range(0, len(raw), block):
        z = implode(raw[k:k + block])
        out += struct.pack("<II", len(raw[k:k + block]), len(z)) + z
    return out


def symbol(ref, value, x, y, ports):
    """A box 36 wide with pins on its left and right (or one on top, for a ground) at (x, y)."""
    pins = ""
    for number, port, (px, py), (qx, qy) in ports:
        pins += (f'<Item><CIITPinSymbolComp PinName="&amp;ASC{number}" PinNumber="&amp;ASC{number}" PortID="{port}"><Objects>'
                 f'<Item><CIITPinConnectorComp ptCenterX="{px}" ptCenterY="{py}"/></Item>'
                 f'<Item><CODLineComp pt0X="{qx}" pt0Y="{qy}" pt1X="{px}" pt1Y="{py}"/></Item></Objects></CIITPinSymbolComp></Item>')
    return (f'<Item><CIITSymbolComp CiComponent="c{ref}" Transformer-M20="{x}" Transformer-M21="{y}"><Objects>'
            f'<Item><CIITSymTextCompName Output="&amp;ASC{ref}" Transformer-M21="-20"/></Item>'
            f'<Item><CIITSymTextCompValue Output="{value}" Transformer-M21="-10"/></Item>'
            f'<Item><CODRectComp pt0X="9" pt0Y="-5" pt1X="27" pt1Y="5"/></Item>{pins}</Objects></CIITSymbolComp></Item>')


def two(ref, value, x, y):
    return symbol(ref, value, x, y, [("1", f"{ref}1", (0, 0), (9, 0)), ("2", f"{ref}2", (36, 0), (27, 0))])


def link(node, *pts):
    return f'<Item><CIITLinkComp Node="{node}"><Points>' + "".join(f'<Item X="{x}" Y="{y}"/>' for x, y in pts) + \
        "</Points></CIITLinkComp></Item>"


def design() -> str:
    nets = {"n1": ("1", ["V11", "R11"]), "n2": ("OUT", ["R12", "R21"]), "n0": ("GND", ["V12", "R22", "GND1"])}
    circuit = "".join(f'<Item CiID="{k}"><CiNode LocalName="&amp;ASC{name}"/></Item>' for k, (name, _) in nets.items())
    circuit += "".join(f'<Item CiID="{p}"><CiPort><Nodes><Item CiID="{k}"/></Nodes></CiPort></Item>'
                       for k, (_, ports) in nets.items() for p in ports)
    circuit += "".join(f'<Item CiID="c{r}"><CiComponent LocalName="&amp;ASC{r}"/></Item>' for r in ("V1", "R1", "R2", "GND"))
    drawn = two("V1", "&amp;ASC12 V", 0, 90) + two("R1", "&amp;UNI1k_uc103a9", 90, 0) + two("R2", "&amp;ASC2k", 180, 0)
    drawn += symbol("GND", "", 252, 90, [("1", "GND1", (0, 0), (0, 9))])
    drawn += link("n1", (0, 90), (0, 0), (90, 0)) + link("n2", (126, 0), (180, 0))
    drawn += link("n0", (36, 90), (252, 90)) + link("n0", (216, 0), (252, 0), (252, 90))
    return f'<?xml version="1.0" encoding="ASCII"?><MSM><CIITHierDoc><Circuit>{circuit}</Circuit>{drawn}</CIITHierDoc></MSM>'


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


def saved(tmp_path, xml, name="amp.ms11"):
    f = tmp_path / name
    f.write_bytes(packed(xml))
    return f


def test_a_known_imploded_stream():
    # the example published with the first open description of the format
    assert explode.explode(bytes.fromhex("00048224258f80 7f".replace(" ", "")))[0] == b"AIAIAIAIAIAIA"
    with pytest.raises(ValueError):
        explode.explode(bytes.fromhex("0004822425"))


def test_text_encodings():
    assert importer.text_of("&ASCR1") == "R1"
    assert importer.text_of("&UNI330k_uc103a9") == "330k\u03a9"


def test_the_circuit_is_read(tmp_path):
    circuits, nets = importer.to_circuits(importer._tree(saved(tmp_path, design())))
    assert {(p.ref, p.value) for p in circuits[0].parts} == {("V1", "12 V"), ("R1", "1k\u03a9"), ("R2", "2k")}
    assert {frozenset(v) for v in nets.values()} == {
        frozenset({("V1", "1"), ("R1", "1")}), frozenset({("R1", "2"), ("R2", "1")}), frozenset({("V1", "2"), ("R2", "2")})}


def test_files_that_cannot_be_read_say_why(tmp_path):
    with pytest.raises(ToolInputError, match="Multisim 10") as e:
        importer._tree(saved(tmp_path, "<MSM><SubSheet Document='AAAA'/></MSM>", "old.ms10"))
    assert "import_pdf" in e.value.remedy
    whole = packed(design())
    for bad in (b"PK\3\4 something else", whole[:len(whole) // 2]):
        with pytest.raises(ToolInputError):
            importer.unpack(bad)
    with pytest.raises(ToolInputError, match="entities"):
        importer._tree(saved(tmp_path, '<!DOCTYPE a [<!ENTITY x "y">]><MSM/>'))


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_the_written_project_has_multisims_nodes(install, tmp_path):
    r = importer.convert(install, saved(tmp_path, design()), output_dir=tmp_path / "out", mode="new")
    assert r["aligned"], r["netlist_check"]
    assert r["components"] == 3
