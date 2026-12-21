"""A board on which the photos settled nothing gets no score, not 100."""
from __future__ import annotations

import json

from kicad_mcp import assembly_quality as aq


def test_nothing_checked_is_not_judged():
    s = aq.score([])
    assert s["score"] is None and s["judged"] is False and "nothing" in s["why"]


def test_something_checked_is_judged():
    s = aq.score([{"status": "pass", "kind": "missing", "confidence": 1.0}])
    assert s["score"] == 100 and s["judged"] is True


def _report(tmp_path, name, summary):
    f = tmp_path / f"{name}.json"
    f.write_text(json.dumps({"board": name, "findings": [], "summary": summary}), encoding="utf-8")
    return str(f)


def test_a_batch_leaves_out_boards_not_judged(tmp_path):
    judged = {**aq.score([{"status": "defect", "kind": "missing", "confidence": 1.0}]), "seen": 1.0}
    files = [_report(tmp_path, "a", judged), _report(tmp_path, "b", aq.score([]))]
    out = aq.batch(files, "s")["suppliers"]["s"]
    assert out["boards"] == 2 and out["boards_judged"] == 1 and out["score"] == judged["score"]
    assert out["not_judged"] == ["b"] and out["boards_scored"]["b"] is None


def test_a_batch_with_no_board_judged_has_no_score(tmp_path):
    out = aq.batch([_report(tmp_path, "b", aq.score([]))], "s")["suppliers"]["s"]
    assert out["score"] is None and out["worst"] is None and out["boards_without_defects"] is None and "nothing" in out["note"]
