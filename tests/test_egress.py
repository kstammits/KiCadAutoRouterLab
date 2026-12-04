"""Stage F (route-directed pad exits): exit geometry helpers.

Egress nudges first-interior waypoints toward an exit's relevant angle:
the local route continuation, floored against acute pad-edge wedges.
Broadside remains only a tiebreak when too little same-layer route is
available to establish a direction. These tests pin the pad-axis,
direction, and relevance math. Routing behavior is covered by gallery
scorecards; these tests pin the geometry helpers.
"""

import math

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.egress import (
    _dir_dev_deg,
    _exit_dev_deg,
    _pad_long_axis,
    _relevant_exit_dir,
    _route_exit_dir_mm,
    rank_exits_for_egress,
)
from kicad_autorouter.routing.grid import board_to_grid, create_grid_from_model
from kicad_autorouter.routing.params import RoutingParams


@pytest.mark.unit
def test_pad_long_axis_rect_pads():
    """Rect pads report their long axis; square/round pads have none."""
    assert _pad_long_axis((2.0, 1.0), 0.0) == pytest.approx((1.0, 0.0))
    x, y = _pad_long_axis((1.0, 2.0), 0.0)
    assert (x, y) == pytest.approx((0.0, 1.0))
    # 90-degree rotation swaps the axis. The sign follows the board
    # R(-angle) convention used by pad copper polygons.
    x, y = _pad_long_axis((2.0, 1.0), 90.0)
    assert (x, y) == pytest.approx((0.0, -1.0))
    # Rotation is mirrored, not merely unsigned: +30 and -30 are distinct.
    x, y = _pad_long_axis((2.0, 1.0), 30.0)
    assert (x, y) == pytest.approx(
        (math.cos(math.radians(-30.0)), math.sin(math.radians(-30.0))))
    # Square and round pads exit radially: nothing to align.
    assert _pad_long_axis((1.0, 1.0), 0.0) is None
    assert _pad_long_axis((1.0, 0.9), 30.0) is None


@pytest.mark.unit
def test_exit_dev_deg_broadside_zero_sideways_ninety():
    """Deviation is 0 along the long axis (either sign), 90 across."""
    assert _exit_dev_deg((3.0, 0.0), (1.0, 0.0)) == pytest.approx(0.0)
    assert _exit_dev_deg((-3.0, 0.0), (1.0, 0.0)) == pytest.approx(0.0)
    assert _exit_dev_deg((0.0, 2.0), (1.0, 0.0)) == pytest.approx(90.0)
    assert _exit_dev_deg((1.0, 1.0), (1.0, 0.0)) == pytest.approx(45.0)


@pytest.mark.unit
def test_dir_dev_deg_keeps_route_sign():
    """Relevant-angle deviation is directional, not axis-folded."""
    assert _dir_dev_deg((3.0, 0.0), (1.0, 0.0)) == pytest.approx(0.0)
    assert _dir_dev_deg((-3.0, 0.0), (1.0, 0.0)) == pytest.approx(180.0)
    assert _dir_dev_deg((0.0, 2.0), (1.0, 0.0)) == pytest.approx(90.0)
    assert _dir_dev_deg((1.0, 1.0), (1.0, 0.0)) == pytest.approx(45.0)


@pytest.mark.unit
def test_route_exit_dir_uses_same_layer_lookahead():
    """The relevant angle comes from local same-layer copper."""
    assert _route_exit_dir_mm(
        [(0.0, 0.0), (2.0, 0.0), (2.0, 2.0)], [0, 0, 0], 0) == pytest.approx(
            (1.0, 0.0))
    assert _route_exit_dir_mm(
        [(0.0, 0.0), (2.0, 0.0), (2.0, 2.0)], [0, 0, 0], 2,
        lookahead_mm=1.0) == pytest.approx((0.0, -1.0))
    # A layer break before the lookahead leaves no direction; the caller
    # falls back to broadside rather than guessing across the via.
    assert _route_exit_dir_mm(
        [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)], [0, 0, 1], 0) is None
    # Degenerate same-layer copper is also a broadside-tiebreak case.
    assert _route_exit_dir_mm(
        [(0.0, 0.0), (0.0, 0.0), (1.0, 0.0)], [0, 0, 0], 0) is None


@pytest.mark.unit
def test_relevant_exit_dir_floors_acute_wedges():
    """A route-compatible direction is kept; an acute one rotates minimally."""
    from .helpers import make_smd_pad

    pad = make_smd_pad("1", "N1", size_mm=(2.0, 1.0), shape="rect")
    target, source = _relevant_exit_dir(pad, (1.0, -1.0))
    assert source == "route"
    assert target == pytest.approx(
        (math.sqrt(0.5), -math.sqrt(0.5)))
    # Seventy-six degrees from the long axis still leaves through the
    # short edge nearly perpendicular to it: compatible, not acute.
    target, source = _relevant_exit_dir(pad, (1.0, 4.0))
    assert source == "route"
    # A shallow ray starting just inside the long edge would graze that
    # edge; the nearest 45-degree floor wins.
    target, source = _relevant_exit_dir(pad, (1.0, 0.1), (0.0, 0.49))
    assert source == "floor-rotated"
    assert target == pytest.approx(
        (math.sqrt(0.5), math.sqrt(0.5)))
    assert _relevant_exit_dir(pad, (0.0, 0.0)) == (None, "ambiguous")


@pytest.mark.unit
def test_rank_exits_ignores_route_aligned_sideways_exit():
    """A branch leaving sideways along its own route is already relevant."""
    from dataclasses import replace
    from types import SimpleNamespace

    from .helpers import make_board, make_fp

    fa = make_fp("A1", "uuid-a1", 0.0, 0.0, ("N1",),
                 footprint_id="T:R_0805", pad_shape="rect")
    fa = replace(fa, pads=tuple(
        replace(p, size_mm=(2.0, 1.0)) for p in fa.pads))
    model = make_board([fa], edge=30.0)
    grid = create_grid_from_model(model, resolution_mm=0.5)
    pc = board_to_grid(grid, 0.0, 0.0)
    p0 = (pc[0], pc[1], 0)
    # Immediate and local-continuation exits both point sideways: no work.
    sideways = SimpleNamespace(
        success=True, path=[(0, 0, 0)],
        branches=[[p0, (pc[0], pc[1] - 4, 0), (pc[0] + 6, pc[1] - 4, 0)]],
        arc_pieces=[()])
    assert rank_exits_for_egress({"N1": sideways}, model, grid, 8) == []
    # A diagonal local continuation is relevant even though it is not on
    # the pad axis; the immediate horizontal exit needs correction.
    diagonal = SimpleNamespace(
        success=True, path=[(0, 0, 0)],
        branches=[[p0, (pc[0] + 2, pc[1], 0),
                   (pc[0] + 4, pc[1] - 4, 0)]],
        arc_pieces=[()])
    ranked = rank_exits_for_egress({"N1": diagonal}, model, grid, 8)
    assert len(ranked) == 1
    assert ranked[0]["target_source"] == "route"
    assert ranked[0]["dev_deg"] == pytest.approx(45.0)
    # Too little same-layer route to establish a direction keeps the old
    # broadside tiebreak instead of guessing.
    short = SimpleNamespace(
        success=True, path=[(0, 0, 0)],
        branches=[[p0, (pc[0], pc[1] - 1, 0), (pc[0], pc[1] - 2, 0)]],
        arc_pieces=[()])
    ranked = rank_exits_for_egress({"N1": short}, model, grid, 8)
    assert len(ranked) == 1
    assert ranked[0]["target_source"] == "broadside-tiebreak"
    assert ranked[0]["dev_deg"] == pytest.approx(90.0)


@pytest.mark.unit
def test_rank_exits_matches_tht_wildcard_layers():
    """Through-hole pads (``*.Cu`` layers) match exits on any copper layer."""
    from dataclasses import replace
    from types import SimpleNamespace

    from .helpers import make_board, make_fp

    fa = make_fp("A1", "uuid-a1", 0.0, 0.0, ("N1",),
                 footprint_id="T:R_0805", pad_shape="rect")
    fa = replace(fa, pads=tuple(
        replace(p, size_mm=(2.0, 1.0),
                pad_type="thru_hole", drill_mm=0.8,
                layers=("*.Cu", "*.Mask")) for p in fa.pads))
    model = make_board([fa], edge=30.0)
    grid = create_grid_from_model(model, resolution_mm=0.5)
    pc = board_to_grid(grid, 0.0, 0.0)
    p0 = (pc[0], pc[1], 1)  # B.Cu exit on a wildcard pad
    diagonal = SimpleNamespace(
        success=True, path=[(0, 0, 0)],
        branches=[[p0, (pc[0] + 2, pc[1], 1), (pc[0] + 4, pc[1] - 4, 1)]],
        arc_pieces=[()])
    ranked = rank_exits_for_egress({"N1": diagonal}, model, grid, 8)
    assert len(ranked) == 1
    assert ranked[0]["target_source"] == "route"
    assert ranked[0]["dev_deg"] == pytest.approx(45.0)


@pytest.mark.unit
def test_egress_params_round_trip_and_caps():
    """Egress knobs ride to_dict/from_dict; budgets are capped."""
    p = RoutingParams(egress_max_exits=8, egress_dist_mm=1.5,
                      egress_wire_tolerance=1.2)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.egress_max_exits == 8
    assert q.egress_dist_mm == 1.5
    assert q.egress_wire_tolerance == 1.2
    assert RoutingParams().lift_max_joints == 0  # late lift off
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"egress_max_exits": 65}, strict=True)
