"""Bend-fit sweeps (A1, opt-in): span shallow-wiggle windows with one arc.

Off-path is byte-identical (splfit_span_edges=0 never scans); opt-in
flags fit a window-scale tangent fillet (exact G1 by construction) or,
for parallel outer legs, a circumcircle with the joint gate — both
through the same clearance gate plus per-window wire caps. Complements
the noisy pass (needs a jagged step) and the chain pass (circumcircle
only): the tangent construction is different copper that can pass
where a circumcircle fails.
"""

import math

import pytest

from kicad_autorouter.routing.biarc import (
    _arc_end_tangents,
    collapse_bend_windows,
    fit_branch_arcs_with_sweeps,
)
from kicad_autorouter.routing.params import RoutingParams

from .helpers import zeros_plane as _clear


def _wiggle_run():
    # Gentle teeth the noisy pass claims first (jagged step present).
    return [(0, 5, 0), (10, 8, 0), (20, 7, 0), (30, 9, 0), (40, 12, 0)]


def _bend_pts():
    # Overall-turning window with neighbor stubs on both sides: outer
    # legs meet at (20.1, 10), so the tangent construction fires where
    # the circumcircle fallback kinks against the stubs. y-offset keeps
    # arcs off the grid edge; x needs a 100-wide plane.
    return [(-8.0, 10.0), (0.0, 10.0), (8.0, 10.0), (13.5, 12.3),
            (17.8, 16.6), (20.1, 22.1), (20.1, 30.1)]


def _arcs(pieces):
    return [p for p in pieces if p[0] == "arc"]


@pytest.mark.unit
def test_splfit_off_matches_legacy_on_wiggle():
    """splfit_span_edges=0 never triggers the bend scan."""
    run = _wiggle_run()
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=0.6)
    assert (
        fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1, **kwargs)
        == fit_branch_arcs_with_sweeps(
            run, _clear(60), None, 100, 1, splfit_span_edges=0, **kwargs
        )
    )


@pytest.mark.unit
def test_splfit_never_spans_single_corner():
    """A lone elbow keeps its tangent fillet: 2-edge windows never span."""
    run = [(0, 5, 0), (10, 5, 0), (10, 15, 0)]
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=0.6)
    bent = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                      splfit_span_edges=8, **kwargs)
    plain = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                        **kwargs)
    assert bent == plain
    assert any(p[0] == "arc" for p in bent)  # tangent fillet owns it


@pytest.mark.unit
def test_splfit_idempotent_where_noisy_claims():
    """No double-span: windows the noisy pass collapses stay collapsed."""
    run = _wiggle_run()
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=0.6)
    bent = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                      splfit_span_edges=8, **kwargs)
    plain = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                        **kwargs)
    assert bent == plain


@pytest.mark.unit
def test_splfit_tangent_spans_turning_window():
    """Tangent-first: one exact-G1 arc for the overall-turning window."""
    pts = _bend_pts()
    collapsed, bend_mid = collapse_bend_windows(
        list(pts), set(), _clear(100), None, 100, 1,
        max_radius_cells=25.0, bend_span_edges=8, max_joint_deg=10.0)
    assert len(bend_mid) == 1
    (t1, t2), mid = next(iter(bend_mid.items()))
    # Tangent points sit on the outer-leg segments (here: flush with
    # the window endpoints, the broadest feasible span).
    assert t1 != t2
    # Exact tangency: arc end tangents parallel to the outer legs.
    tans = _arc_end_tangents(t1, mid, t2)
    assert tans is not None
    assert abs(tans[0][0]) > math.cos(math.radians(1.0))  # (1, 0) leg
    assert abs(tans[1][1]) > math.cos(math.radians(1.0))  # (0, 1) leg
    # Splice keeps the incoming stub and the outgoing stub ends.
    assert collapsed[0] == pts[0] and collapsed[-1] == pts[-1]
    assert len(collapsed) == 4


@pytest.mark.unit
def test_splfit_parallel_legs_fall_back_to_sweep():
    """Parallel outer legs use the circumcircle + joint gate."""
    pts = [(0.0, 10.0), (8.0, 10.0), (13.5, 12.0), (18.0, 12.0),
           (26.0, 12.0)]
    collapsed, bend_mid = collapse_bend_windows(
        list(pts), set(), _clear(60), None, 100, 1,
        bend_span_edges=8, max_joint_deg=45.0)
    assert len(bend_mid) == 1
    (a, b), _ = next(iter(bend_mid.items()))
    # Fallback spans existing endpoints (no invented waypoints).
    assert a == pts[0] and b == pts[4]


@pytest.mark.unit
def test_splfit_skips_window_with_sharp_elbow():
    """A >30-degree interior turn keeps the window out of candidacy."""
    pts = [(0.0, 10.0), (8.0, 10.0), (13.5, 12.3), (13.5, 22.0),
           (20.0, 24.0)]
    _, bend_mid = collapse_bend_windows(
        list(pts), set(), _clear(60), None, 100, 1,
        bend_span_edges=8, max_joint_deg=45.0)
    assert bend_mid == {}


@pytest.mark.unit
def test_splfit_respects_pins_and_straights():
    """Pinned interiors are never spanned; straights admit no arc."""
    pts = _bend_pts()
    all_inside = {(0.0, 10.0), (8.0, 10.0), (13.5, 12.3), (17.8, 16.6),
                  (20.1, 22.1)}
    _, pinned_mid = collapse_bend_windows(
        list(pts), all_inside, _clear(100), None, 100, 1,
        max_radius_cells=25.0, bend_span_edges=8, max_joint_deg=10.0)
    assert pinned_mid == {}
    straight = [(0.0, 10.0), (10.0, 10.0), (20.0, 10.0), (30.0, 10.0)]
    _, straight_mid = collapse_bend_windows(
        list(straight), set(), _clear(60), None, 100, 1,
        bend_span_edges=8, max_joint_deg=10.0)
    assert straight_mid == {}


@pytest.mark.unit
def test_splfit_joint_gate_refuses_kink():
    """A spanning arc that kinks against its neighbor stub is refused."""
    pts = [(0.0, 10.0), (8.0, 10.0), (13.5, 12.0), (18.0, 12.0),
           (26.0, 12.0), (26.0, 30.0)]  # hard exit kink
    _, bend_mid = collapse_bend_windows(
        list(pts), set(), _clear(60), None, 100, 1,
        bend_span_edges=8, max_joint_deg=10.0)
    for (a, b) in bend_mid:
        assert b != (26.0, 12.0) or a != (0.0, 10.0)


@pytest.mark.unit
def test_splfit_params_round_trip_and_validation():
    """New knobs serialize and validate like the other revival params."""
    p = RoutingParams(splfit_span_edges=8, splfit_max_deg=25.0,
                      splfit_max_wire_factor=2.0,
                      splfit_max_wire_extra_cells=120.0)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.splfit_span_edges == 8
    assert q.splfit_max_deg == 25.0
    assert q.splfit_max_wire_factor == 2.0
    assert q.splfit_max_wire_extra_cells == 120.0
    for bad in (dict(splfit_span_edges=129),
                dict(splfit_max_deg=0.5),
                dict(splfit_max_wire_factor=3.5),
                dict(splfit_max_wire_extra_cells=600.0)):
        with pytest.raises(ValueError):
            RoutingParams.from_dict(bad)
