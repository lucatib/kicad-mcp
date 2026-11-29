from kicad_mcp.selection import enrich


def footprint(reference, x, y, uuid=""):
    return {
        "reference": reference,
        "value": reference + " value",
        "library_id": "Test:Part",
        "layer": "F.Cu",
        "rotation": 90,
        "position": {"x": x, "y": y},
        "uuid": uuid,
    }


def test_matches_selection_by_position_and_preserves_raw_data():
    raw = [{"type": "FootprintInstance", "position": {"x": 1.000001, "y": 2.0}}]
    result = enrich(raw, [footprint("R1", 1.0, 2.0)])
    assert result["matched"] == 1
    assert result["unmatched"] == 0
    assert result["items"][0]["reference"] == "R1"
    assert result["items"][0]["value"] == "R1 value"
    assert result["items"][0]["raw"] == raw[0]
    assert result["items"][0]["match_status"] == "matched_by_position"


def test_prefers_uuid_and_reports_unmatched_and_empty():
    fps = [footprint("R1", 1, 1, "a"), footprint("R2", 1, 1, "b")]
    result = enrich([
        {"type": "FootprintInstance", "uuid": "b", "position": {"x": 1, "y": 1}},
        {"type": "Other", "position": {"x": 9, "y": 9}},
    ], fps)
    assert result["items"][0]["reference"] == "R2"
    assert result["items"][0]["match_status"] == "matched_by_uuid"
    assert result["matched"] == 1
    assert result["unmatched"] == 1

    empty = enrich([], fps)
    assert empty["selection_empty"] is True
    assert empty["count"] == 0


def test_ambiguous_position_is_not_guessed():
    result = enrich(
        [{"position": {"x": 1, "y": 1}}],
        [footprint("R1", 1, 1), footprint("R2", 1, 1)],
    )
    assert result["matched"] == 0
    assert result["unmatched"] == 1
    assert result["items"][0]["match_status"] == "unmatched"
