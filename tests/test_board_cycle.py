"""From photos to schematic, led by the server: parts laid on their pads, tracks joined, questions in order."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from kicad_mcp import board_cycle, board_light, board_model, board_nets, board_pads, board_tracks  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402

from test_board_nets import H, K, M, ONE, W, face, px  # noqa: E402

CHIP = (("1", -.95, 0.0, .8, .9), ("2", .95, 0.0, .8, .9))
SOLDER = (150, 170, 190)


def with_pads(img, chips):
    for x, y in chips:
        for _, dx, dy, w, h in CHIP:
            a, b = px([(x + dx - w / 2, y + dy - h / 2), (x + dx + w / 2, y + dy + h / 2)])
            cv2.rectangle(img, tuple(map(int, a // 16)), tuple(map(int, b // 16)), SOLDER, -1)
    return img


@pytest.fixture
def scene(tmp_path, monkeypatch):
    """Two chips on the front; one via under a pad of each, and a track between them on the back."""
    monkeypatch.setattr(board_pads, "library_pads", lambda index, lib: CHIP)
    info = {"mm_per_px": 1 / K, "origin_px": [M, M], "size_mm": [W, H]}
    cv2.imwrite(str(tmp_path / "front.png"), with_pads(face([], vias=[]), [(18, 4), (6, 12)]))
    cv2.imwrite(str(tmp_path / "back.png"), face([ONE]))
    (tmp_path / "board_photos.json").write_text(json.dumps(
        {"faces": {"front": info, "back": info}, "alignment": {"to_front_mm": [[-1, 0, W], [0, 1, 0]]}}), encoding="utf-8")
    return str(tmp_path), str(tmp_path / "model.json")


PARTS = [{"ref": "R1", "package": "0603", "at": [18.3, 4.2], "marking": "103"}, {"ref": "R2", "package": "0603", "at": [5.8, 12.1]}]


def go(scene, answer=None):
    return board_cycle.advance(None, *scene, answer)


def test_the_server_leads_from_parts_to_the_drawing(scene):
    out, picture = go(scene)
    assert out["step"] == "read" and picture[:2] == b"\xff\xd8" and "package" in out["do"]
    out, _ = go(scene, {"tile": out["tile"], "parts": PARTS})
    assert "check_again" not in out
    pins = {f"{p['ref']}.{p['pin']}": p["position_mm"] for p in board_model._open(scene[1])[1]["pins"]}
    assert pins["R1.1"] == pytest.approx([17.05, 4], abs=.15) and pins["R2.2"] == pytest.approx([6.95, 12], abs=.15)
    while out["step"] == "read":
        out, _ = go(scene, {"tile": out["tile"], "parts": []})
    while out["step"] in ("missed", "closer_photos"):
        out, _ = go(scene, out["answer"])
    assert out["step"] == "vias"
    vias = json.loads(open(scene[1].replace(".json", ".cycle.json")).read())["vias"]
    left = next(v for v, p in vias.items() if np.allclose(p, [W - 4, 4], atol=.2))
    right = next(v for v, p in vias.items() if np.allclose(p, [W - 20, 6], atol=.2))
    with pytest.raises(ToolInputError, match="No such"):
        go(scene, {"joins": {left: "R9.1"}})
    while out["step"] == "vias":
        out, _ = go(scene, {"joins": {v: {left: "R1.2", right: "R2.1"}.get(v) for v in vias}})
    [c] = board_model._open(scene[1])[1]["connections"]
    assert {c["a"], c["b"]} == {"R1.2", "R2.1"} and c["status"] == "hypothesis"
    assert out["step"] == "measure" and out["pairs"][0][:2] == [c["a"], c["b"]]
    assert go(scene)[0]["step"] == "draw"


def test_a_part_that_is_not_there_is_told_back(scene):
    out, _ = go(scene, {"tile": "front-1a", "parts": [{"ref": "R7", "package": "0603", "at": [12, 8]},
                                                      {"ref": "U1", "package": "XYZ-9", "at": [18, 4]}]})
    assert {c["ref"] for c in out["check_again"]} == {"R7", "U1"}


@pytest.mark.parametrize("answer", [{}, {"nonsense": 1}, {"parts": PARTS}, {"tile": "front-1a", "parts": [{"ref": "R1"}]},
                                    {"tile": "front-1a", "parts": [{"ref": "R1", "at": [1, 1], "colour": "red"}]}])
def test_a_wrong_answer_is_refused(scene, answer):
    with pytest.raises(ToolInputError):
        go(scene, answer)


def test_without_photos_the_operator_is_told_how(tmp_path):
    out, _ = board_cycle.advance(None, str(tmp_path), str(tmp_path / "m.json"))
    assert out["step"] == "photos" and out["tell_the_operator"]


def test_a_track_hidden_by_a_part_is_supposed_straight(tmp_path):
    def joins(track):
        img = face([track], vias=[track[0], track[-1]])
        cv2.rectangle(img, *(tuple(int(v) // 16 for v in p) for p in px([(9, 5), (13, 11)])), (22, 22, 22), -1)
        cv2.imwrite(str(tmp_path / "front.png"), img)
        info = {"mm_per_px": 1 / K, "origin_px": [M, M], "size_mm": [W, H]}
        f = board_tracks._Face(tmp_path, {"faces": {"front": info}}, "front")
        return board_nets.follow(f, board_tracks._print(f.img, f.k), [track[0], track[-1]])[1]
    [j] = joins([(4, 8), (20, 8)])
    assert j["presumed"] and j["length"] == pytest.approx(5, abs=1.2)
    assert not joins([(4, 8), (10, 8), (12, 6), (20, 6)])       # comes out elsewhere


def test_names_that_mean_one_net(tmp_path):
    path = str(tmp_path / "m.json")
    board_model.update(path, {"parts": [{"ref": "U1"}, {"ref": "J1"}], "pins": [
        {"ref": "U1", "pin": "8", "name": "VSSA"}, {"ref": "J1", "pin": "1", "name": "GND"}, {"ref": "U1", "pin": "34", "name": "PA13/SWDIO"},
        {"ref": "J1", "pin": "2", "name": "TMS"}, {"ref": "U1", "pin": "9", "name": "VDD"}, {"ref": "J1", "pin": "3", "name": "CAN-H"}]})
    board_cycle._by_name(path)
    assert {p["net"] for p in board_model._open(path)[1]["pins"]} == {"GND", "SWDIO", None}
    assert not board_model._open(path)[1]["connections"]


@pytest.mark.parametrize("look", board_tracks.FILTERS)
def test_every_filter_shows_the_piece(scene, look):
    out, picture = board_tracks.view(scene[0], "back", [2, 2, 12, 8], look)
    assert out["grid_mm"] and cv2.imdecode(np.frombuffer(picture, np.uint8), 1).std() > 3


def test_an_unknown_filter_is_refused(scene):
    with pytest.raises(ToolInputError, match="filter"):
        board_tracks.view(scene[0], "back", [2, 2, 12, 8], "magic")


def test_a_close_up_sharpens_its_piece_of_the_whole(tmp_path):
    from test_board_light import board
    sharp = cv2.resize(board(), None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
    whole = cv2.resize(cv2.GaussianBlur(sharp, (0, 0), 2.5), None, fx=.5, fy=.5)
    cv2.imwrite(str(tmp_path / "whole.png"), whole)
    cv2.imwrite(str(tmp_path / "near.png"), sharp[100:800, 100:1000])
    out, _ = board_light.combine([str(tmp_path / "near.png")], str(tmp_path / "out.png"), onto=str(tmp_path / "whole.png"), detail=2)
    img = cv2.imread(out["path"])
    assert out["used"] == 1 and img.shape == sharp.shape
    piece = (slice(200, 700), slice(200, 900))
    before = np.abs(cv2.resize(whole, None, fx=2, fy=2)[piece].astype(float) - sharp[piece]).mean()
    assert np.abs(img[piece].astype(float) - sharp[piece]).mean() < .6 * before
    with pytest.raises(ToolInputError, match="exists"):
        board_light.combine([str(tmp_path / "near.png")], str(tmp_path / "whole.png"), True, str(tmp_path / "whole.png"))


def test_the_operator_hears_when_the_stream_stops_and_closes(tmp_path, monkeypatch):
    from kicad_mcp import board_scan
    said = []
    monkeypatch.setattr(board_scan.notify, "tell", lambda title, message: said.append(message))
    s = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg")
    s.state, s.connection = "streaming", 1
    with s.lock:
        s._go_stale("The publisher disconnected.")
    s.stop()
    s.stop()                                                   # closed once, said once
    messages = [e["message"] for e in s.status()["events"]]
    assert len(messages) == 2 and "disconnected" in messages[0] and "closed" in messages[1]


def test_the_board_of_a_model_has_its_parts_nets_and_tracks(tmp_path):
    pytest.importorskip("pcbnew")
    from kicad_mcp import model_board, model_schematic, pcb_file, server
    path = str(tmp_path / "m.json")
    board_model.update(path, {
        "board": {"outline_mm": [W, H]},
        "parts": [{"ref": "R1", "package": "0603", "position_mm": [18, 4], "rotation": 90, "side": "front"},
                  {"ref": "J1", "package": "THT", "position_mm": [5, 12]}, {"ref": "X1"}],
        "pins": [{"ref": "R1", "pin": "1", "position_mm": [18, 5]}, {"ref": "R1", "pin": "2", "position_mm": [18, 3]},
                 {"ref": "J1", "pin": "1", "position_mm": [5, 12]}, {"ref": "J1", "pin": "2", "position_mm": [7, 12]}],
        "connections": [{"a": "R1.1", "b": "J1.2", "source": "photo", "confidence": .5}]})
    board_cycle._store(path, {"vias": {"V1": [18, 6]}, "turn": [[-1, 0, W], [0, 1, 0]], "joins": {"V1": "R1.1"},
                              "edges": [{"a": "V1", "b": "J1.2", "face": "back", "confidence": .5, "way": [[6, 6], [6, 12], [17, 12]]}]})
    drawn = model_schematic.generate(server.install(), path, str(tmp_path / "out"), "m")
    out = model_board.generate(server.install(), path, drawn["schematic"])
    assert (out["placed"], out["tracks"], out["vias"], out["without_footprint"]) == (2, 1, 1, ["X1"])
    parts = {f["reference"]: f for f in pcb_file.footprints(out["board"])}
    assert set(parts) == {"R1", "J1"}
    pcb = pcb_file.load(out["board"])
    tracks = list(pcb.GetTracks())
    pads = {f"{f.GetReference()}.{p.GetNumber()}": p for f in pcb.GetFootprints() for p in f.Pads()}
    assert pads["R1.1"].GetNetname() == pads["J1.2"].GetNetname() != ""
    assert {t.GetNetname() for t in tracks} == {pads["R1.1"].GetNetname()}
    assert [pads["J1.2"].GetPosition().x / 1e6, pads["J1.2"].GetPosition().y / 1e6] == pytest.approx([57, 62], abs=.01)
    with pytest.raises(ToolInputError, match="exists"):
        model_board.generate(server.install(), path, drawn["schematic"])


@pytest.mark.parametrize("turn, angle", [(0, 180), (90, 90), (180, 0), (270, 270)])
def test_a_part_on_the_back_is_not_mirrored(turn, angle):
    """Seen from the back a chip there looks as any chip does; the angle is the one KiCad gives a flipped footprint."""
    sot = (("1", -.94, -.95, 1.3, .6), ("2", -.94, .95, 1.3, .6), ("3", .94, 0, 1.3, .6))
    a = np.deg2rad(turn)
    seen = {n: (10 + x * np.cos(a) + y * np.sin(a), 8 - x * np.sin(a) + y * np.cos(a)) for n, x, y, _, _ in sot}
    img = face([], vias=[])
    for x, y in seen.values():
        w, h = (.6, 1.3) if turn % 180 else (1.3, .6)
        p, q = px([(x - w / 2, y - h / 2), (x + w / 2, y + h / 2)])
        cv2.rectangle(img, tuple(map(int, p // 16)), tuple(map(int, q // 16)), SOLDER, -1)
    f = SimpleNamespace(img=img, k=K, origin=[M, M], size=[W, H], name="back", px=lambda p: np.float64(p) * K + M)
    laid, _, kicad, _ = board_pads.Fitter(f, np.zeros(img.shape[:2], bool)).fit(sot, np.array([10., 8.]))
    assert kicad == angle
    assert all(laid[n][0][:2] == pytest.approx(seen[n], abs=.2) for n in seen)
