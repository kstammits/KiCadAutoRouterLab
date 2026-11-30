"""Ruler guard: radius clip, via-jog counter, arcs-absent handling.

The ruler must not mistake artifacts for swoops:
- near-collinear circumcircles (100mm+ radii) inflate mean_radius_mm,
- kinks across via markers are invisible to the joint counter,
- a route with no scored pieces reports zero sharps (missing info,
  not perfection).
"""

import math
from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.swoop import (
    arc_radius_mm,
    score_pieces_mm,
    score_result_pieces,
)
from kicad_autorouter.routing.sweep import default_score


def _r10_arc():
    # Exact R=10 quarter circle about the origin.
    r = 10.0
    c = r / math.sqrt(2.0)
    return ("arc", r, 0.0, c, c, 0.0, r, 0)


def _giant_arc():
    # Near-collinear triple: circumradius in the thousands.
    return ("arc", 0.0, 0.0, 50.0, 0.5, 100.0, 0.0, 0)


@pytest.mark.unit
def test_radius_clip_excludes_giant_arcs():
    """100mm+ artifact radii leave the clipped mean; raw mean kept."""
    pieces = [_giant_arc(), _r10_arc()]
    s = score_pieces_mm(pieces)
    assert s["n_clipped_radii"] == 1.0
    assert s["mean_radius_mm"] > 100.0  # raw audit mean unchanged
    assert s["mean_radius_clipped_mm"] == pytest.approx(
        arc_radius_mm((10.0, 0.0), (10.0 / math.sqrt(2.0),) * 2, (0.0, 10.0)),
        rel=1e-6,
    )
    assert s["n_arc"] == 2.0


@pytest.mark.unit
def test_radius_clip_empty_when_all_giant():
    """All-clipped pools report a zero clipped mean, not NaN."""
    s = score_pieces_mm([_giant_arc()])
    assert s["n_clipped_radii"] == 1.0
    assert s["mean_radius_clipped_mm"] == 0.0


@pytest.mark.unit
def test_via_jog_counts_layer_change_kinks():
    """A 90-degree turn across a via is one jog; straight is none."""
    jogged = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
              ("via", 10.0, 0.0, 0, 1),
              ("seg", 10.0, 0.0, 10.0, 10.0, 1)]
    s = score_pieces_mm(jogged)
    assert s["via_jogs"] == 1.0
    assert s["max_via_jog_deg"] == pytest.approx(90.0)
    assert s["sharp_joints"] == 0.0  # separate counter, not double-counted
    straight = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
                ("via", 10.0, 0.0, 0, 1),
                ("seg", 10.0, 0.0, 20.0, 0.0, 1)]
    assert score_pieces_mm(straight)["via_jogs"] == 0.0


@pytest.mark.unit
def test_via_jog_ignores_dangling_and_doubles():
    """End-of-branch vias are not jogs; a via run counts once."""
    dangling = [("seg", 0.0, 0.0, 10.0, 0.0, 0), ("via", 10.0, 0.0, 0, 1)]
    assert score_pieces_mm(dangling)["via_jogs"] == 0.0
    doubled = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
               ("via", 10.0, 0.0, 0, 1), ("via", 10.0, 0.0, 1, 0),
               ("seg", 10.0, 0.0, 10.0, 10.0, 0)]
    assert score_pieces_mm(doubled)["via_jogs"] == 1.0


@pytest.mark.unit
def test_result_pieces_aggregates_guard_keys():
    """score_result_pieces pools jogs/clips and flags empty pieces."""
    rr = SimpleNamespace(arc_pieces=[
        [("seg", 0.0, 0.0, 10.0, 0.0, 0),
         ("via", 10.0, 0.0, 0, 1),
         ("seg", 10.0, 0.0, 10.0, 10.0, 1)],
        [_giant_arc()],
    ])
    s = score_result_pieces(rr, 1.0)
    assert s["via_jogs"] == 1.0
    assert s["n_clipped_radii"] == 1.0
    assert s["pieces_absent"] == 0.0
    empty = SimpleNamespace(arc_pieces=[[], []])
    assert score_result_pieces(empty, 1.0)["pieces_absent"] == 1.0


def _counts(routed=10, wire=700.0, wall=20.0, arcs=11):
    return {"nets_routed": routed, "total_wire_mm": wire, "wall_s": wall,
            "arcs_added": arcs}


def _shaped(sharps=10.0, jogs=0.0, mean=2.0, clip=2.0, nets=2.0):
    return {"shape_ordered": {"sharp_joints": sharps, "via_jogs": jogs,
                             "n_nets": nets, "mean_radius_mm": mean,
                             "mean_radius_clipped_mm": clip}}


@pytest.mark.unit
def test_arcs_absent_clamps_fake_shape_gains():
    """No scored pieces: shape-count gains zeroed, absence penalized."""
    baseline = {"shape_ordered": {"sharp_joints": 38.0, "via_jogs": 14.0,
                                 "n_nets": 2.0, "mean_radius_mm": 1.43},
                "counts": _counts()}
    candidate = {"shape_ordered": {"sharp_joints": 0.0, "via_jogs": 0.0,
                                  "n_nets": 2.0, "mean_radius_mm": 0.0,
                                  "pieces_absent": 1.0},
                 "counts": _counts(arcs=0)}
    score, parts = default_score(candidate, baseline)
    assert parts["sharps"] == 0.0  # not +380
    assert parts["via_jogs"] == 0.0  # not +140 either
    assert parts["pieces_absent"] == pytest.approx(-5.0)
    assert score < 0.0


@pytest.mark.unit
def test_normal_rows_unaffected_by_absent_guard():
    """Two fully-scored rows never see the pieces_absent part."""
    baseline = {"shape_ordered": {"sharp_joints": 38.0, "n_nets": 2.0,
                                 "mean_radius_mm": 1.43},
                "counts": _counts()}
    candidate = {"shape_ordered": {"sharp_joints": 30.0, "n_nets": 2.0,
                                  "mean_radius_mm": 2.0},
                 "counts": _counts()}
    _, parts = default_score(candidate, baseline)
    assert "pieces_absent" not in parts
    assert parts["sharps"] == pytest.approx(8.0)


@pytest.mark.unit
def test_routed_bounty_pays_per_net():
    """A rescued net earns the fixed bounty on top of shape parts."""
    baseline = {**_shaped(sharps=10.0), "counts": _counts(routed=10)}
    candidate = {**_shaped(sharps=10.0), "counts": _counts(routed=11)}
    score, parts = default_score(candidate, baseline)
    assert parts["routed"] == pytest.approx(50.0)
    assert parts["routed_delta"] == 1
    assert score == pytest.approx(50.0)


@pytest.mark.unit
def test_routed_loss_priced_not_disqualifying():
    """Losing a net costs one bounty per net (softened veto, ratified)."""
    baseline = {**_shaped(sharps=38.0), "counts": _counts(routed=10)}
    candidate = {**_shaped(sharps=0.0), "counts": _counts(routed=9)}
    score, parts = default_score(candidate, baseline)
    assert parts["routed"] == pytest.approx(-50.0)
    assert score == pytest.approx(38.0 * 1.0 - 50.0)


def test_routed_veto_legacy_gate():
    """veto=True restores the legacy hard gate for back-comparison."""
    baseline = {**_shaped(sharps=38.0), "counts": _counts(routed=10)}
    candidate = {**_shaped(sharps=0.0), "counts": _counts(routed=9)}
    score, parts = default_score(candidate, baseline, veto=True)
    assert score == float("-inf")
    assert parts["rejected"] == "routability"


@pytest.mark.unit
def test_arcs_weight_boundary_trade():
    """At 2.0/arcs, +5 arcs overpay -1 sharp (corners only a little bad)."""
    baseline = {**_shaped(sharps=10.0), "counts": _counts(arcs=11)}
    candidate = {**_shaped(sharps=11.0), "counts": _counts(arcs=16)}
    score, parts = default_score(candidate, baseline)
    assert parts["sharps"] == pytest.approx(-1.0)
    assert parts["arcs"] == pytest.approx(10.0)
    assert score == pytest.approx(9.0)


@pytest.mark.unit
def test_time_reported_but_not_summed():
    """Wall-time excess shows in parts yet leaves the total alone."""
    baseline = {**_shaped(), "counts": _counts(wall=20.0)}
    candidate = {**_shaped(), "counts": _counts(wall=60.0)}
    score, parts = default_score(candidate, baseline)
    assert parts["time"] < 0.0  # reported cost ...
    assert score == pytest.approx(0.0)  # ... but not summed


@pytest.mark.unit
def test_score_prefers_clipped_radius_when_present():
    """Clipped means drive the radius term; legacy rows still score."""
    baseline = {"shape_ordered": {"sharp_joints": 10.0, "n_nets": 1.0,
                                 "mean_radius_mm": 170.0,
                                 "mean_radius_clipped_mm": 8.0},
                "counts": _counts()}
    candidate = {"shape_ordered": {"sharp_joints": 10.0, "n_nets": 1.0,
                                  "mean_radius_mm": 165.0,
                                  "mean_radius_clipped_mm": 12.0},
                 "counts": _counts()}
    _, parts = default_score(candidate, baseline)
    assert parts["radius"] == pytest.approx(2.0 * (12.0 - 8.0))
    legacy = {"shape_ordered": {"sharp_joints": 10.0, "n_nets": 1.0,
                               "mean_radius_mm": 170.0},
              "counts": _counts()}
    _, legacy_parts = default_score(candidate, legacy)
    assert legacy_parts["radius"] == pytest.approx(2.0 * (165.0 - 170.0))


@pytest.mark.unit
def test_trap_joints_count_acute_subset():
    """A 120-deg fold is trap + sharp; 45-deg is sharp only; 20-deg neither."""
    import math as _m
    fold = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
            ("seg", 10.0, 0.0, 10.0 + 10.0 * _m.cos(_m.radians(120.0)),
             10.0 * _m.sin(_m.radians(120.0)), 0)]
    s = score_pieces_mm(fold)
    assert s["sharp_joints"] == 1.0
    assert s["trap_joints"] == 1.0
    elbow = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
             ("seg", 10.0, 0.0, 10.0 + 10.0 * _m.cos(_m.radians(45.0)),
              10.0 * _m.sin(_m.radians(45.0)), 0)]
    s = score_pieces_mm(elbow)
    assert s["sharp_joints"] == 1.0
    assert s["trap_joints"] == 0.0
    gentle = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
              ("seg", 10.0, 0.0, 10.0 + 10.0 * _m.cos(_m.radians(20.0)),
               10.0 * _m.sin(_m.radians(20.0)), 0)]
    s = score_pieces_mm(gentle)
    assert s["sharp_joints"] == 0.0
    assert s["trap_joints"] == 0.0


@pytest.mark.unit
def test_trap_joints_aggregate_and_never_exceed_sharps():
    """trap_joints pools across branches and stays a subset of sharps."""
    rr = SimpleNamespace(arc_pieces=[
        [("seg", 0.0, 0.0, 10.0, 0.0, 0),
         ("seg", 10.0, 0.0, 5.0, 8.66, 0)],
        [("seg", 0.0, 0.0, 10.0, 0.0, 0),
         ("seg", 10.0, 0.0, 17.07, 7.07, 0)],
    ])
    s = score_result_pieces(rr, 1.0)
    assert s["trap_joints"] == 1.0
    assert s["sharp_joints"] == 2.0


@pytest.mark.unit
def test_chain_joints_ok_tangent_vs_kinked():
    """Tangent sweep ends pass; sharp re-entries fail the joint gate."""
    from kicad_autorouter.routing.biarc import _chain_joints_ok
    pts = [(-1.0, 0.0), (0.0, 0.0), (1.0, 0.05), (2.0, 0.0), (3.0, 0.0)]
    assert _chain_joints_ok(pts, 1, 3, (1.0, 0.05)) is True
    sharp = [(-1.0, 0.0), (0.0, 0.0), (0.5, 0.5), (1.0, 0.0), (2.0, 0.0)]
    assert _chain_joints_ok(sharp, 1, 3, (0.5, 0.5)) is False
    assert _chain_joints_ok(pts, 0, 2, (0.0, 0.0)) is True  # no prev check
