"""Diagnostics artifact contract.

The dossier is a shipped product outcome: after a run, the sidecar JSON is
what a debugger reads instead of reconstructing in-memory state. The write
test is behavioral (the artifact carries the failure story); the builder
tests are structural (dossier shape and live-object exclusion).
"""

import json

import pytest

from kicad_autorouter.routing.diagnostics import (
    SCHEMA_VERSION, build_diagnostics, write_diagnostics,
)
from kicad_autorouter.routing.result import RoutingResult
from kicad_autorouter.routing.shove_evict import ShoveReport

pytestmark = [pytest.mark.unit]


def _failed_result():
    """A RoutingResult with one failed net carrying a chunk diagnostic."""
    r = RoutingResult(0, 0, 0, 1, False, 0)
    r.failed_reasons["+12V"] = "no corridor after retry ladder"
    r.failed_diagnostics["+12V"] = {"pins": 21, "seed": 3, "windows_tried": 4}
    r.net_stats["+12V"] = {"ok": False, "expansions": 5000, "wall_s": 1.2}
    r.total_wire_mm = 1098.7
    return r


def _info(result):
    """A flow info bundle shaped like run_product_flow's recovery path."""
    return {
        "trial_result": result,
        "refine_result": None,
        "refine_adopted": False,
        "repair_reports": {},
        "shove_reports": {
            "+12V": ShoveReport(net="+12V", routed=False,
                                reason="still failing", evicted=3),
        },
        "signal_shove_reports": {},
        "grid_rebuild": "ok",
        "terminal_graze_report": {"changed": ["GND"], "feeds": 5},
        "straight_merge_report": {"changed": ["GND"], "added_mm": 12.0},
        "connectivity_splits": {},
        "copper_shorts": {},
        "copper_edge": {},
        "copper_dangling": {"GND": 0},
        "drc_edge_violations": [],
        "polish_report": {"changed": []},
        "polish_changed": ["GND"],
        "egress_report": {},
        "stage_trees": {"polished": object()},  # live tree — never serialized
    }


@pytest.mark.structural
def test_failed_net_dossier_is_complete():
    result = _failed_result()
    info = _info(result)
    dossier = build_diagnostics(result, info)
    net = dossier["nets"]["+12V"]
    assert net["status"] == "failed"
    assert net["failed_reason"] == "no corridor after retry ladder"
    assert net["failed_diagnostics"]["pins"] == 21
    fired = [e["stage"] for e in net["ladder_trace"] if e.get("fired")]
    assert "gnd_shove" in fired
    assert "+12V" in dossier["failed_nets"]


@pytest.mark.structural
def test_live_objects_are_dropped():
    """Copper objects (ShoveReport.route, stage trees) never reach the
    artifact — emitted copper is measured from Track/Arc, not in-memory."""
    result = _failed_result()
    info = _info(result)
    info["shove_reports"]["+12V"].route = object()
    info["stage_trees"]["live"] = object()
    parsed = json.loads(json.dumps(build_diagnostics(result, info)))
    for entry in parsed["nets"]["+12V"]["ladder_trace"]:
        assert "route" not in entry
    assert parsed["evidence"]["stage_tree_names"] == ["live", "polished"]


@pytest.mark.behavioral
def test_diagnostics_file_tells_why_a_net_failed(tmp_path):
    """The shipped sidecar is the debug artifact: after a run, read the
    failed net's reason and recovery ladder from the file, not memory."""
    result = _failed_result()
    info = _info(result)
    out = tmp_path / "board_routed.diagnostics.json"
    wrote = write_diagnostics(result, info, out)
    assert wrote == out
    parsed = json.loads(out.read_text())  # raises if not JSON-safe
    assert parsed["schema"] == SCHEMA_VERSION
    assert parsed["failed_nets"] == ["+12V"]
    assert parsed["nets"]["+12V"]["failed_reason"] == "no corridor after retry ladder"
    assert any(e["stage"] == "gnd_shove"
               for e in parsed["nets"]["+12V"]["ladder_trace"])
    assert parsed["summary"]["wire_mm"] == 1098.7