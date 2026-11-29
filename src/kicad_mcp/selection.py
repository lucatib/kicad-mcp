"""Join live KiCad selection objects to their board footprints."""

from __future__ import annotations


def enrich(raw_items: list[dict], footprints: list[dict], tolerance_mm: float = 0.02) -> dict:
    """Match selected objects by UUID first, then by an unambiguous position."""
    items = []
    unmatched = 0
    for raw in raw_items:
        row = {"raw": raw, "match_status": "unmatched"}
        fp_id = raw.get("uuid")
        match = next((fp for fp in footprints if fp_id and fp.get("uuid") == fp_id), None)
        if match is None and "position" in raw:
            p = raw["position"]
            candidates = []
            for fp in footprints:
                q = fp["position"]
                dx, dy = p["x"] - q["x"], p["y"] - q["y"]
                distance = (dx * dx + dy * dy) ** 0.5
                if distance <= tolerance_mm:
                    candidates.append((distance, fp))
            candidates.sort(key=lambda pair: pair[0])
            if candidates and (len(candidates) == 1 or candidates[0][0] < candidates[1][0]):
                match = candidates[0][1]
        if match is not None:
            row.update({key: match.get(key) for key in
                        ("reference", "value", "library_id", "layer", "rotation", "position", "uuid")})
            row["match_status"] = (
                "matched_by_uuid" if fp_id and match.get("uuid") == fp_id else "matched_by_position"
            )
        else:
            unmatched += 1
        items.append(row)

    return {
        "count": len(items),
        "shown": len(items),
        "items": items,
        "selected": len(items),
        "matched": len(items) - unmatched,
        "unmatched": unmatched,
        "selection_empty": not items,
        "match_tolerance_mm": tolerance_mm,
    }
