"""Pad-exit direction: copper must head toward its destination, not away.

Covers the DCCF U3 pin-5 defect class (Net-(RV4-Pad2)): a track whose far
end lies east of the pad arrived heading ~72 deg off the bee-line, and the
hook survived to emission. Two independent guarantees pin this:

- ``tangent_exit_stubs`` (elongated pads): the stub follows the side the
  route continues on (sign path), and a wrong-way hook inside the stub
  span never flips the decision (exit-dir skips sub-span waypoints).
- the string-pull (any pad shape, incl. round): with a walkable shortcut
  the arrival/exit kink is pulled straight instead of cemented.

Artificial setups only (no fixtures, no full-board route).
"""

import math
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from kicad_autorouter.board_model import (
    BoardModel,
    NetConnection,
    Pad,
    Point,
)
from kicad_autorouter.routing.obstacle_costs import BLOCKED
from kicad_autorouter.routing.smooth_pass import smooth_branch_pieces
from kicad_autorouter.routing.tangent import (
    _end_kinked,
    _pad_axis_mm,
    _route_exit_dir,
    _row_dir_mm,
    tangent_exit_stubs,
)
from tests.helpers import make_fp

pytestmark = [pytest.mark.behavioral, pytest.mark.unit]

RES = 0.1


def _pad(x, y, w, h, shape="oval", angle=0.0, net="N", ptype="smd"):
    return Pad(number="1", net_name=net, position=Point(x, y),
               size_mm=(w, h), shape=shape, angle_deg=angle,
               pad_type=ptype, drill_mm=0.0, layers=("F.Cu",))


def _model(pads, net="N", x0=5.0, y0=5.0, extent=30.0):
    fp = replace(make_fp("U1", "uuid-u1", x0, y0, nets=(net,)),
                 pads=tuple(pads), layer="F.Cu")
    cuts = [Point(x0 - extent, y0 - extent), Point(x0 + extent, y0 + extent),
            Point(x0 + extent, y0 + extent), Point(x0 - extent, y0 - extent)]
    ring = tuple((cuts[i], cuts[(i + 1) % 4]) for i in range(4))
    return BoardModel(
        footprints=(fp,),
        keepout_zones=(),
        nets={net: (NetConnection(ref="U1", pad_number="1"),)},
        by_ref={"U1": fp},
        edge_cuts=ring,
        footprint_region={"uuid-u1": 0},
    )


def _grid():
    return SimpleNamespace(resolution_mm=RES, origin_mm=(0.0, 0.0),
                           layers=("F.Cu", "B.Cu"),
                           layer_to_idx={"F.Cu": 0, "B.Cu": 1})


def _free_cost(n=120):
    return np.zeros((2, n, n), dtype=np.int16)


def _cell(x_mm, y_mm):
    return (int(round(x_mm / RES - 0.5)), int(round(y_mm / RES - 0.5)))


def _cos(a, b):
    na, nb = math.hypot(*a) or 1.0, math.hypot(*b) or 1.0
    return (a[0] * b[0] + a[1] * b[1]) / (na * nb)


def _stub_call(model, branches, cost=None, clearance=0.21,
               half=0.125, corridor=1, hard=1, pinned=frozenset()):
    grid = _grid()
    cg = cost if cost is not None else _free_cost()
    res = SimpleNamespace(branches=tuple(branches))
    return tangent_exit_stubs(
        res, model, "N", grid, cg, None, None,
        clearance, half, corridor, hard, set(pinned))


class TestTangentSignPath:
    """Non-perpendicular off-axis exits take the sign branch (dot != 0)."""

    def test_exit_northeast_stubs_east(self):
        pad = _pad(5, 5, 6, 2)  # axis along x, major 3.0
        model = _model([pad])
        pc, pr = _cell(5, 5)
        # Leaves NNE (~72 deg off axis, dot > 0), far end well east.
        branch = [(pc, pr, 0), (pc + 6, pr + 20, 0), (pc + 60, pr + 22, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex > pc and ey == pr

    def test_exit_northwest_stubs_west(self):
        pad = _pad(5, 5, 6, 2)
        model = _model([pad])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc - 6, pr + 20, 0), (pc - 60, pr + 22, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex < pc and ey == pr


class TestHookImmunity:
    """A wrong-way hook inside the stub span must not flip the decision."""

    def test_hook_west_far_east_never_stubs_west(self):
        pad = _pad(5, 5, 6, 2)  # major 3.0 -> span ~32 cells
        model = _model([pad])
        assert _pad_axis_mm(pad) is not None
        pc, pr = _cell(5, 5)
        # 2-cell hook west (inside the span), then the long run far east
        # and north: off-axis enough to fire, continuation clearly east.
        branch = [(pc, pr, 0), (pc - 2, pr, 0),
                  (pc + 20, pr + 30, 0), (pc + 40, pr + 60, 0)]
        # The exit-dir used for the decision skips the sub-span hook.
        route = _route_exit_dir(branch, 0, 16.0)
        assert route is not None and route[0] > 0
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex > pc and ey == pr

    def test_hook_alone_reads_already_tangent(self):
        # Hook west, then straight east along the axis: the effective
        # exit is already tangent, so no repair fires (and in particular
        # no stub ever points into the hook).
        pad = _pad(5, 5, 6, 2)
        model = _model([pad])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc - 2, pr, 0),
                  (pc + 40, pr + 2, 0), (pc + 80, pr + 2, 0)]
        route = _route_exit_dir(branch, 0, 16.0)
        assert route is not None and route[0] > 0
        out, pinned = _stub_call(model, [branch])
        assert out is None and pinned == set()


class TestSmootherArrivalDirection:
    """Round pads (no tangent axis): the pull must not cement a hook.

    Reproduces the Net-(RV4-Pad2) arrival shape — approach from the
    north-east, dive south into the pad — with the direct shortcut
    walkable. The pull straightens it to the bee-line.
    """

    def test_walkable_shortcut_pulls_hook_straight(self):
        # Round pad: no long axis, tangent stubs never fire here.
        pad = _pad(5, 5, 1.6, 1.6)
        assert _pad_axis_mm(pad) is None
        # Hooked arrival (cell units): in east-north, dive south into pad.
        branch = [(15, 14, 0), (13, 12, 0), (13, 11, 0)]
        n = 40
        cost = np.zeros((2, n, n), dtype=np.int16)
        soft = np.zeros((2, n, n), dtype=np.int16)
        pinned = {(15, 14), (13, 11)}
        smoothed, pieces = smooth_branch_pieces(
            branch, cost, blocked_threshold=int(BLOCKED), corridor_radius=1,
            pinned=pinned, soft_mask=soft, blocked_mask=None, hard_radius=1,
            rank_radius_cells=100.0, max_radius_cells=100.0,
            min_leg_cells=3.0, sample_spacing_cells=1.0,
            keep_min_radius_cells=0.0, timings=None, end_leg_scale=1.0,
        )
        smoothed = list(smoothed)
        assert len(smoothed) >= 2
        p0, p1, pn = smoothed[0], smoothed[1], smoothed[-1]
        d_first = (p1[0] - p0[0], p1[1] - p0[1])
        d_all = (pn[0] - p0[0], pn[1] - p0[1])
        d_last = (pn[0] - smoothed[-2][0], pn[1] - smoothed[-2][1])
        # Arrival heads along the bee-line (was ~72 deg off pre-pull).
        assert _cos(d_last, d_all) > 0.99
        assert _cos(d_first, d_all) > 0.99
        # And the fitter saw copper (no silent empty pieces).
        assert any(p[0] in ("seg", "arc") for p in pieces)


def _row_model():
    """Three round pads in an x-row: middle is own net N, outers OTHER."""
    from dataclasses import replace as _replace
    mid = _pad(5, 5, 1.6, 1.6, net="N")
    west = _replace(_pad(5 - 2.54, 5, 1.6, 1.6, net="OTHER"), number="2")
    east = _replace(_pad(5 + 2.54, 5, 1.6, 1.6, net="OTHER"), number="3")
    return _model([west, mid, east])


class TestRowDir:
    def test_no_mates_none(self):
        pad = _pad(5, 5, 1.6, 1.6)
        assert _row_dir_mm(pad, ()) is None
        assert _row_dir_mm(pad, [pad]) is None

    def test_single_mate_points_along_pair(self):
        pad = _pad(5, 5, 1.6, 1.6)
        mate = _pad(9, 5, 1.6, 1.6, net="OTHER")
        rx, ry = _row_dir_mm(pad, [pad, mate])
        assert abs(abs(rx) - 1.0) < 1e-9 and abs(ry) < 1e-9

    def test_row_through_nearest_mates(self):
        from dataclasses import replace as _replace
        mid = _pad(5, 5, 1.6, 1.6, net="N")
        mates = [mid,
                 _replace(_pad(5 - 2.54, 5, 1.6, 1.6, net="OTHER"), number="2"),
                 _replace(_pad(5 + 2.54, 5, 1.6, 1.6, net="OTHER"), number="3")]
        rx, ry = _row_dir_mm(mid, mates)
        assert abs(abs(rx) - 1.0) < 1e-9 and abs(ry) < 1e-9


class TestEndKinked:
    def test_straight_end_clean(self):
        branch = [(0, 0, 0), (0, 10, 0), (0, 20, 0)]
        assert not _end_kinked(branch, 0)
        assert not _end_kinked(branch, -1)

    def test_hook_at_end_fires(self):
        # RV4 arrival shape: offset approach, last-step jog into the pad.
        branch = [(15, 14, 0), (13, 12, 0), (13, 11, 0)]
        assert _end_kinked(branch, -1)

    def test_distant_kink_ignored(self):
        branch = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (10, 30, 0)]
        assert not _end_kinked(branch, -1)


class TestRowFanout:
    """Round pads in a row fan out orthogonal to the row — either side,
    the footprint interior between rows is legal copper."""

    def test_diagonal_exit_fans_out_raw_side(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        # Raw side is north (+y): stub runs the row normal through the pad.
        assert ex == pc and ey > pr
        assert out[0][0] == (pc, pr, 0)
        assert out[0][1][:2] == (ex, ey)

    def test_diagonal_exit_south_stubs_south(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr - 15, 0), (pc + 40, pr - 40, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex == pc and ey < pr

    def test_blocked_raw_side_falls_back(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        cost = _free_cost()
        cost[0, pr + 1:pr + 12, pc - 1:pc + 2] = 100
        out, pinned = _stub_call(model, [branch], cost=cost)
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex == pc and ey < pr

    def test_both_sides_blocked_silent(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        cost = _free_cost()
        cost[0, pr - 12:pr - 1, pc - 1:pc + 2] = 100
        cost[0, pr + 1:pr + 12, pc - 1:pc + 2] = 100
        out, pinned = _stub_call(model, [branch], cost=cost)
        assert out is None and pinned == set()

    def test_isolated_round_pad_silent(self):
        model = _model([_pad(5, 5, 1.6, 1.6)])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is None and pinned == set()

    def test_clean_row_exit_untouched(self):
        # Straight along the row (the O4 pin6->pin7 shape): no repair.
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 20, pr + 2, 0), (pc + 60, pr + 4, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is None and pinned == set()

    def test_clean_normal_exit_untouched(self):
        # Straight out along the normal with no kink: already fanned out.
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc, pr + 10, 0), (pc + 2, pr + 60, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is None and pinned == set()

    def test_hooked_arrival_rebuilt_on_ray(self):
        # RV4 shape: offset approach ray with a last-step jog into the
        # pad. The stub extends the row normal so the pull starts clean.
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc + 40, pr + 30, 0), (pc + 6, pr + 9, 0),
                  (pc + 2, pr + 2, 0), (pc, pr, 0)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex == pc and ey > pr
        # Kinked waypoints inside the span are gone; the ray remains.
        assert out[-1][-2][:2] == (ex, ey)
        assert out[-1][-1][:2] == (pc, pr)


class TestFanoutLenientGate:
    """Double-counted clearance must not veto a legal stub: a neighbor
    track already stamped with its own corridor trips the full
    corridor disc, but the copper-vs-copper check passes and the adopt
    gate re-verifies real clearance."""

    def test_nearby_track_corridor_falls_back(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        cost = _free_cost()
        # BLOCKED wall 4 cells east of the leg: inside the strict
        # corridor-5 disc, outside copper-vs-copper.
        cost[0, pr:pr + 12, pc + 4:pc + 5] = 100
        out, pinned = _stub_call(model, [branch], cost=cost,
                                 corridor=5, hard=1)
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        assert ex == pc and ey > pr

    def test_adjacent_copper_still_silent(self):
        model = _row_model()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 15, pr + 15, 0), (pc + 40, pr + 40, 0)]
        cost = _free_cost()
        # Copper one cell off the leg: real clearance violation, no stub.
        cost[0, pr:pr + 12, pc + 1:pc + 2] = 100
        out, pinned = _stub_call(model, [branch], cost=cost,
                                 corridor=5, hard=1)
        assert out is None and pinned == set()


class TestStubPreservesVias:
    """The span strip must not eat layer transitions.

    Pruning one side of a same-cell via fuses copper across layers and
    emission then drops a midpoint via with gaps on both sides (dangling
    copper on the finished board).
    """

    def _row_model_thru(self):
        from dataclasses import replace as _replace
        mid = _replace(_pad(5, 5, 1.6, 1.6, net="N"), pad_type="thru_hole")
        west = _replace(_pad(5 - 2.54, 5, 1.6, 1.6, net="OTHER"),
                        number="2", pad_type="thru_hole")
        east = _replace(_pad(5 + 2.54, 5, 1.6, 1.6, net="OTHER"),
                        number="3", pad_type="thru_hole")
        return _model([west, mid, east])

    def test_same_cell_via_survives_stub(self):
        model = self._row_model_thru()
        pc, pr = _cell(5, 5)
        # Diagonal exit with a same-cell via hop inside the stub span
        # (Manhattan 10) but clear of the pad: the strip must keep
        # both layers, and the stubbed exit leaves for good.
        branch = [(pc, pr, 0), (pc + 5, pr + 5, 0), (pc + 5, pr + 5, 1),
                  (pc + 15, pr + 15, 1), (pc + 40, pr + 40, 1)]
        out, pinned = _stub_call(model, [branch])
        assert out is not None and pinned
        layers_at_via = [w[2] for w in out[0]
                         if (w[0], w[1]) == (pc + 5, pr + 5)]
        assert sorted(layers_at_via) == [0, 1]

    def test_doubling_back_stub_skipped(self):
        # O3 left-pad class: the span strip's via-keep preserves a hop
        # a few cells from the pad, so the stubbed exit returns onto
        # its own pad (pad->stub->pad hairpin the pull would freeze
        # in). No stub: the legacy exit stands.
        model = self._row_model_thru()
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 2, pr + 2, 0), (pc + 2, pr + 2, 1),
                  (pc + 15, pr + 15, 1), (pc + 40, pr + 40, 1)]
        out, pinned = _stub_call(model, [branch])
        assert out is None and pinned == set()
