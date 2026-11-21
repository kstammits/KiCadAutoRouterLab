"""Branch B (spline relax): Laplacian flow on smoothed runs, clearance-gated.

Off-path (spline_pass=False) is byte-identical; opt-in only moves points
through the same corridor gate the string-puller uses, so copper stays
DRC-safe by construction and wire never grows.
"""

import math

import pytest

from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.spline import (
    _edge_walkable,
    polyline_wire,
    relax_run_points,
)

from .helpers import zeros_plane as _clear


def _zigzag():
    """Dense alternating wiggle (the staircase the puller leaves behind)."""
    return [(float(x), 20.0 + (2.0 if x % 4 == 0 else -2.0 if x % 4 == 2 else 0.0))
            for x in range(0, 41, 2)]


def _max_kink_deg(pts):
    m = 0.0
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        v1 = (b[0] - a[0], b[1] - a[1])
        v2 = (c[0] - b[0], c[1] - b[1])
        n1, n2 = math.hypot(*v1), math.hypot(*v2)
        if n1 < 1e-9 or n2 < 1e-9:
            continue
        cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
        m = max(m, math.degrees(math.acos(cos_a)))
    return m


@pytest.mark.unit
def test_straight_run_untouched():
    """Collinear waypoints are already at equilibrium: no movement."""
    pts = [(float(x), 5.0) for x in range(0, 21)]
    assert relax_run_points(pts, set(), _clear(40), None, 100, 1) == pts


@pytest.mark.unit
def test_zigzag_damps_without_growing_wire():
    """Wiggle flows toward straight: kinks collapse, wire only shrinks."""
    pts = _zigzag()
    out = relax_run_points(pts, set(), _clear(60), None, 100, 1,
                           iters=8, step=0.5)
    assert _max_kink_deg(out) < _max_kink_deg(pts) / 4
    assert polyline_wire(out) <= polyline_wire(pts)
    # Endpoints (terminals/vias) frozen.
    assert out[0] == pts[0] and out[-1] == pts[-1]


@pytest.mark.unit
def test_iters_zero_is_identity():
    assert relax_run_points(_zigzag(), set(), _clear(60), None, 100, 1,
                            iters=0) == _zigzag()


@pytest.mark.unit
def test_pinned_and_endpoints_never_move():
    pts = [(0.0, 5.0), (10.0, 5.0), (10.0, 15.0)]
    out = relax_run_points(pts, {(10.0, 5.0)}, _clear(40), None, 100, 1,
                           iters=8, step=0.5)
    assert out[0] == pts[0] and out[-1] == pts[-1]
    assert out[1] == (10.0, 5.0)


@pytest.mark.unit
def test_dense_blockage_freezes_the_run():
    """A wall over every interior point: nothing may move, nothing does."""
    pts = _zigzag()
    blocked = _clear(60)
    blocked[15:26, 0:41] = 100  # whole wiggle band (rows 15..25)
    out = relax_run_points(pts, set(), blocked, None, 100, 1,
                           iters=8, step=0.5)
    assert out == pts


@pytest.mark.unit
def test_relaxed_edges_stay_walkable():
    """Every emitted edge of a relaxed wiggle is gate-clean by construction."""
    pts = _zigzag()
    grid = _clear(60)
    grid[30, 30] = 100  # one obstacle inside the band
    out = relax_run_points(pts, set(), grid, None, 100, 1,
                           iters=8, step=0.5)
    for a, b in zip(out, out[1:]):
        assert _edge_walkable(a, b, grid, None, 100, 1)


@pytest.mark.unit
def test_relax_is_deterministic():
    pts = _zigzag()
    kwargs = dict(blocked_threshold=100, corridor_radius=1)
    first = relax_run_points(pts, set(), _clear(60), None, **kwargs)
    second = relax_run_points(pts, set(), _clear(60), None, **kwargs)
    assert first == second


@pytest.mark.unit
def test_params_round_trip_spline():
    """New params survive to_dict/from_dict; out-of-range rejected."""
    p = RoutingParams(spline_pass=True, spline_iters=12, spline_step=0.75)
    q = RoutingParams.from_dict(p.to_dict())
    assert (q.spline_pass, q.spline_iters, q.spline_step) == (True, 12, 0.75)
    d = RoutingParams()
    assert (d.spline_pass, d.spline_iters, d.spline_step) == (False, 8, 0.5)
    for bad in ({"spline_iters": 65}, {"spline_iters": -1},
                {"spline_step": 0.0}, {"spline_step": 1.5},
                {"spline_pass": "yes"}):
        with pytest.raises(ValueError):
            RoutingParams.from_dict(bad)


@pytest.mark.unit
def test_off_path_is_byte_identical():
    """spline_pass=False never reaches the relaxer (legacy path exact)."""
    from kicad_autorouter.routing.grid import RoutingGrid
    from kicad_autorouter.routing.pipeline import _smooth_result
    from kicad_autorouter.routing.router import RouteResult
    import numpy as np

    grid = RoutingGrid(resolution_mm=0.1, layers=("F.Cu", "B.Cu"),
                       origin_mm=(0.0, 0.0), width_cells=40, height_cells=40)
    cost = np.zeros((2, 40, 40), dtype=np.int16)
    cost[0, 10, 10] = 100
    branch = [(5, 5, 0), (15, 5, 0), (15, 15, 0)]
    res = RouteResult(path=list(branch), wire_mm=0.0, via_count=0,
                      cost=0.0, success=True, branches=(tuple(branch),))
    kwargs = dict(cost_grid=cost, routing_grid=grid, corridor=2,
                  pinned={(5, 5), (15, 15)}, fit_arcs=True,
                  max_radius_mm=1.0, min_leg_mm=0.3)
    out = _smooth_result(res, **kwargs)
    assert out.arc_pieces  # sanity: the seam actually filleted
    again = _smooth_result(res, spline_pass=False, **kwargs)
    assert list(again.branches[0]) == list(out.branches[0])
    assert again.arc_pieces == out.arc_pieces
    assert again.wire_mm == out.wire_mm


@pytest.mark.unit
def test_seam_spline_damps_blocked_detour():
    """End-to-end seam: spline engages, wire never grows, sharps never grow.

    A solid block forces the puller to keep a dense detour; spline damps
    the residual wiggles through the same gate and the fitter still emits
    fitted copper. ``smooth_spline_s`` in timings proves the pass engaged.
    """
    from kicad_autorouter.routing.grid import RoutingGrid
    from kicad_autorouter.routing.pipeline import _smooth_result
    from kicad_autorouter.routing.router import RouteResult
    from kicad_autorouter.routing.swoop import score_result_pieces
    import numpy as np

    run = [(5, 25, 0), (10, 25, 0), (14, 25, 0), (15, 24, 0), (15, 20, 0),
           (15, 16, 0), (16, 15, 0), (20, 15, 0), (28, 15, 0), (32, 17, 0),
           (34, 21, 0), (34, 25, 0)]
    grid = RoutingGrid(resolution_mm=0.1, layers=("F.Cu", "B.Cu"),
                       origin_mm=(0.0, 0.0), width_cells=60, height_cells=60)
    cost = np.zeros((2, 60, 60), dtype=np.int16)
    cost[0, 20:31, 20:31] = 100  # solid block: the straight chord is dead
    res = RouteResult(path=list(run), wire_mm=0.0, via_count=0,
                      cost=0.0, success=True, branches=(tuple(run),))
    base = dict(cost_grid=cost, routing_grid=grid, corridor=2,
                pinned={(run[0][0], run[0][1]), (run[-1][0], run[-1][1])},
                fit_arcs=True, max_radius_mm=1.0, min_leg_mm=0.3)
    off = _smooth_result(res, **base)
    timings: dict = {}
    on = _smooth_result(res, spline_pass=True, spline_iters=8,
                        spline_step=0.5, timings=timings, **base)
    assert timings.get("smooth_spline_s", 0.0) > 0.0
    assert on.wire_mm <= off.wire_mm
    s_off = score_result_pieces(off, 0.1)
    s_on = score_result_pieces(on, 0.1)
    assert s_on["sharp_joints"] <= s_off["sharp_joints"]
    assert s_on["wire_mm"] <= s_off["wire_mm"]
    assert on.arc_pieces  # still emits fitted copper
