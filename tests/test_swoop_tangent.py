"""W1 tangent stubs + octilinear snap: unit + seam tests (all post-processing).

- ``tangent_exit_stubs`` inserts along-axis stubs only at branch ends
  leaving elongated pads off-axis; crowded-sibling, round-pad, aligned,
  and blocked-leg cases keep legacy behavior.
- ``snap_run_octilinear`` snaps near-45-degree headings exact, rejects
  whole on drift / wire growth / blocked edges, and no-ops on exact
  input (callers keep the original ints).
- Seam: flags off is byte-identical; flags on keeps a real route
  gate-clean within the wire budget.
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
from kicad_autorouter.routing.smooth import resolve_config
from kicad_autorouter.routing.smooth_pass import smooth_branch_pieces
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.tangent import (
    _pad_axis_mm,
    polyline_wire,
    seg_walkable,
    snap_run_cells,
    snap_run_octilinear,
    tangent_exit_stubs,
)
from tests.helpers import make_fp

pytestmark = pytest.mark.unit

RES = 0.1


def _pad(x, y, w, h, shape="oval", angle=0.0, net="N", ptype="smd"):
    return Pad(number="1", net_name=net, position=Point(x, y),
               size_mm=(w, h), shape=shape, angle_deg=angle,
               pad_type=ptype, drill_mm=0.0, layers=("F.Cu",))


def _model(pads, net="N", x0=5.0, y0=5.0, extent=30.0):
    fp = replace(make_fp("U1", "uuid-u1", x0, y0, nets=(net,)),
                 pads=tuple(pads), layer="F.Cu")
    cuts = [Point(x0 - extent, y0 - extent), Point(x0 + extent, y0 - extent),
            Point(x0 + extent, y0 + extent), Point(x0 - extent, y0 + extent)]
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


class TestPadAxis:
    def test_oval_horizontal(self):
        assert _pad_axis_mm(_pad(0, 0, 6, 2)) == pytest.approx((1.0, 0.0, 3.0))

    def test_oval_vertical(self):
        ax, ay, major = _pad_axis_mm(_pad(0, 0, 2, 6))
        assert (ax, ay) == pytest.approx((0.0, 1.0))
        assert major == pytest.approx(3.0)

    def test_oval_rotated_90(self):
        # angle 90 swaps the long axis to vertical (R(-90) convention).
        ax, ay, _ = _pad_axis_mm(_pad(0, 0, 6, 2, angle=90.0))
        assert (ax, ay) == pytest.approx((0.0, -1.0), abs=1e-9)

    def test_rect_aspect_axis(self):
        ax, ay, major = _pad_axis_mm(
            _pad(0, 0, 1.0, 3.0, shape="rect"))
        assert (ax, ay) == pytest.approx((0.0, 1.0))
        assert major == pytest.approx(1.5)

    def test_round_none(self):
        assert _pad_axis_mm(_pad(0, 0, 2, 2)) is None

    def test_square_rect_none(self):
        assert _pad_axis_mm(_pad(0, 0, 2, 2, shape="rect")) is None

    def test_near_round_oval_none(self):
        assert _pad_axis_mm(_pad(0, 0, 2.0, 1.8)) is None

    def test_unknown_shape_none(self):
        assert _pad_axis_mm(_pad(0, 0, 6, 2, shape="trapezoidx")) is None


class TestSnap:
    def test_exact_input_noop(self):
        lay = _free_cost()
        run = [(2, 2, 0), (12, 2, 0), (12, 12, 0)]
        assert snap_run_octilinear(run, lay[0], None, 100, 0) is None

    def test_near_multiple_snaps_exact(self):
        lay = _free_cost()
        run = [(2, 2, 0), (12, 3, 0), (20, 11, 0)]
        out = snap_run_octilinear(run, lay[0], None, 100, 0)
        assert out is not None
        (ax, ay), (bx, by), (cx, cy) = [(p[0], p[1]) for p in out]
        assert (bx, by) == pytest.approx((11.0, 2.0))
        assert (cx, cy) == pytest.approx((20.0, 11.0))
        h0 = math.degrees(math.atan2(by - ay, bx - ax)) % 360
        h1 = math.degrees(math.atan2(cy - by, cx - bx)) % 360
        assert h0 == pytest.approx(0.0)
        assert h1 == pytest.approx(45.0)
        assert all(p[2] == 0 for p in out)  # layer preserved
        assert (out[0][0], out[0][1]) == (2.0, 2.0)  # ends fixed
        assert (out[-1][0], out[-1][1]) == (20.0, 11.0)

    def test_far_edge_untouched(self):
        lay = _free_cost()
        run = [(2, 2, 0), (12, int(2 + 10 * math.tan(math.radians(30))), 0)]
        assert snap_run_octilinear(run, lay[0], None, 100, 0) is None

    def test_blocked_snapped_edge_rejects(self):
        lay = _free_cost()
        lay[0, 2, 6] = 100
        run = [(2, 2, 0), (12, 3, 0), (20, 11, 0)]
        assert snap_run_octilinear(run, lay[0], None, 100, 0) is None

    def test_wire_growth_rejects(self):
        # Snapping this zigzag would lengthen the run ~2.7%: rejected.
        lay = _free_cost()
        run = [(2, 2, 0), (3, 3, 0), (20, 4, 0), (21, 20, 0)]
        assert snap_run_octilinear(run, lay[0], None, 100, 0) is None

    def test_parallel_same_multiple_noop(self):
        lay = _free_cost()
        run = [(2, 20, 0), (12, 20, 0), (22, 29, 0)]
        assert snap_run_octilinear(run, lay[0], None, 100, 0) is None


class TestSnapCells:
    def test_int_contract(self):
        # Downstream (bresenham raster, board-escape mask) requires int
        # cells: float vertices must round back, never leak through.
        lay = _free_cost()
        run = [(2, 2, 0), (12, 3, 0), (20, 11, 0)]
        out = snap_run_cells(run, lay[0], None, 100, 0)
        assert out == [(2, 2, 0), (11, 2, 0), (20, 11, 0)]
        assert all(type(p[0]) is int and type(p[1]) is int for p in out)

    def test_cells_noop_on_exact(self):
        lay = _free_cost()
        run = [(2, 2, 0), (12, 2, 0), (12, 12, 0)]
        assert snap_run_cells(run, lay[0], None, 100, 0) is None

    def test_cells_output_contract_seeded(self):
        # Whatever snap returns must satisfy the downstream int contract:
        # int cells, walkability-clean edges, wire within budget.
        import random
        from kicad_autorouter.routing.smooth_core import _line_walkable
        rng = random.Random(7)
        runs = [
            [(2, 2, 0), (12, 3, 0), (20, 11, 0), (30, 21, 0)],
            [(2, 30, 0), (14, 29, 0), (26, 20, 0)],
            [(5, 5, 0), (15, 6, 0), (25, 16, 0), (35, 16, 0), (45, 26, 0)],
        ]
        for trial in range(10):
            lay = _free_cost(60)
            for _ in range(12):
                lay[0, rng.randrange(60), rng.randrange(60)] = 100
            for run in runs:
                out = snap_run_cells(run, lay[0], None, 100, 1)
                if out is None:
                    continue
                assert all(type(p[0]) is int and type(p[1]) is int
                           for p in out)
                assert (out[0][0], out[0][1]) == (run[0][0], run[0][1])
                assert (out[-1][0], out[-1][1]) == (run[-1][0], run[-1][1])
                assert polyline_wire(
                    [(float(c), float(r)) for c, r, _ in out]) <= (
                    polyline_wire(
                        [(float(c), float(r)) for c, r, _ in run]) * 1.02
                    + 1e-9)
                for (ax, ay, _), (bx, by, _) in zip(out, out[1:]):
                    assert _line_walkable(
                        ax, ay, bx, by, lay[0], None, 100, 1, None, None)


class TestSegWalkable:
    def test_zero_length_free(self):
        lay = _free_cost()
        assert seg_walkable(5.0, 5.0, 5.0, 5.0, lay[0], None, 100, 0)

    def test_zero_length_blocked(self):
        lay = _free_cost()
        lay[0, 5, 5] = 1  # blocked_layer hit (boolean mask semantics)
        assert not seg_walkable(5.0, 5.0, 5.0, 5.0, lay[0], None, 100, 0,
                                blocked_layer=lay[0].astype(bool))


class TestTangentStubs:
    def _call(self, model, branches, cost=None, clearance=0.21,
              half=0.125, corridor=1, hard=1, pinned=frozenset()):
        grid = _grid()
        cg = cost if cost is not None else _free_cost()
        res = SimpleNamespace(branches=tuple(branches))
        return tangent_exit_stubs(
            res, model, "N", grid, cg, None, None,
            clearance, half, corridor, hard, set(pinned))

    def test_off_axis_oval_gets_stub(self):
        pad = _pad(5, 5, 6, 2)  # axis along x
        model = _model([pad])
        pc, pr = _cell(5, 5)
        # Route leaves upward, ~72 deg off the x axis.
        branch = [(pc, pr, 0), (pc, pr + 20, 0), (pc + 10, pr + 20, 0)]
        out, pinned = self._call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        # Stub runs along +x (the side the route continues on).
        assert ex > pc and ey == pr
        assert out[0][0] == (pc, pr, 0)
        assert out[0][1] == (ex, ey, 0)

    def test_aligned_exit_noop(self):
        pad = _pad(5, 5, 6, 2)  # axis along x
        model = _model([pad])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc + 10, pr, 0), (pc + 20, pr + 1, 0)]
        out, pinned = self._call(model, [branch])
        assert out is None and pinned == set()

    def test_round_pad_noop(self):
        model = _model([_pad(5, 5, 2, 2)])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc, pr + 20, 0), (pc + 10, pr + 20, 0)]
        out, pinned = self._call(model, [branch])
        assert out is None and pinned == set()

    def test_crowded_sibling_legacy_stub(self):
        own = _pad(5, 5, 2, 2)
        sib = _pad(5, 5.5, 2, 2, net="OTHER")
        model = _model([own, sib])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc, pr + 10, 0), (pc + 10, pr + 10, 0)]
        out, pinned = self._call(model, [branch])
        assert out is not None and pinned
        ex, ey = next(iter(pinned))
        # Straight out, away from the crowding sibling (downward).
        assert ex == pc and ey < pr

    def test_blocked_leg_vetoes(self):
        pad = _pad(5, 5, 6, 2)
        model = _model([pad])
        pc, pr = _cell(5, 5)
        branch = [(pc, pr, 0), (pc, pr + 20, 0), (pc + 10, pr + 20, 0)]
        cost = _free_cost()
        leg_cells = int(round((3.0 + RES) / RES))
        cost[0, pr:pr + 1, pc:pc + leg_cells + 1] = 100
        out, pinned = self._call(model, [branch], cost=cost)
        assert out is None and pinned == set()

    def test_both_ends_stubbed(self):
        pad_a = _pad(5, 5, 6, 2)
        pad_b = replace(_pad(5, 5, 6, 2), position=Point(25, 5))
        model = _model([pad_a, pad_b])
        ac, ar = _cell(5, 5)
        bc, br = _cell(25, 5)
        branch = [(ac, ar, 0), (ac, ar + 70, 0),
                  (bc, br + 70, 0), (bc, br, 0)]
        out, pinned = self._call(model, [branch], cost=_free_cost(320))
        assert out is not None and len(pinned) == 2
        # Perpendicular exits break the tie toward the far end: A goes
        # +x, B goes -x, no backtrack across the branch interior.
        assert all(ey == ar for _, ey in pinned)
        xs = sorted(ex for ex, _ in pinned)
        assert ac < xs[0] < xs[1] < bc

    def test_conflicting_stubs_single_winner(self):
        # Close pads, U-branch: the second stub would land inside the
        # first stub's span (pinned backtrack), so only one fires.
        pad_a = _pad(5, 5, 6, 2)
        pad_b = replace(_pad(5, 5, 6, 2), position=Point(10, 5))
        model = _model([pad_a, pad_b])
        ac, ar = _cell(5, 5)
        bc, br = _cell(10, 5)
        branch = [(ac, ar, 0), (ac, ar + 30, 0),
                  (bc, br + 30, 0), (bc, br, 0)]
        out, pinned = self._call(model, [branch], cost=_free_cost(220))
        assert out is not None and len(pinned) == 1


class TestParams:
    def test_roundtrip(self):
        p = RoutingParams(octilinear_snap=True)
        q = RoutingParams.from_dict(p.to_dict())
        assert q.octilinear_snap is True

    def test_from_dict_drops_unknown(self):
        q = RoutingParams.from_dict({"octilinear_snap": True, "nope": 1})
        assert q.octilinear_snap is True

    def test_non_bool_rejected(self):
        with pytest.raises(ValueError):
            RoutingParams.from_dict({"octilinear_snap": 1})
        with pytest.raises(ValueError):
            RoutingParams.from_dict({"octilinear_snap": "yes"})

    def test_resolve_config_threads_snap(self):
        cfg = resolve_config(2.0, RoutingParams(octilinear_snap=True))
        assert cfg["octilinear_snap"] is True
        cfg0 = resolve_config(2.0, RoutingParams())
        assert cfg0["octilinear_snap"] is False


@pytest.mark.unit
def test_snap_off_is_byte_identical():
    """snap=False skips the pass: same objects as the legacy call."""
    cost = np.zeros((1, 40, 40), dtype=np.int16)
    path = [(5, 5, 0), (10, 12, 0), (20, 12, 0), (25, 5, 0)]
    a = smooth_branch_pieces(path, cost, octilinear_snap=False)
    b = smooth_branch_pieces(path, cost)
    assert a == b


@pytest.mark.unit
def test_snap_noop_on_exact_branch():
    """Exact octilinear geometry through the real seam is untouched."""
    cost = np.zeros((1, 40, 40), dtype=np.int16)
    path = [(5, 5, 0), (15, 15, 0), (25, 5, 0)]
    on, _ = smooth_branch_pieces(path, cost, octilinear_snap=True)
    off, _ = smooth_branch_pieces(path, cost, octilinear_snap=False)
    assert on == off


@pytest.mark.unit
def test_snap_damps_near_miss_branch():
    """A near-miss bend through the real seam snaps to exact multiples."""
    cost = np.zeros((1, 60, 60), dtype=np.int16)
    path = [(2, 2, 0), (20, 4, 0), (40, 24, 0)]
    on, _ = smooth_branch_pieces(path, cost, octilinear_snap=True)
    heads = set()
    for (ax, ay, _), (bx, by, _) in zip(on, on[1:]):
        h = round(math.degrees(math.atan2(by - ay, bx - ax)) % 360 / 45) * 45 % 360
        heads.add(h)
    assert heads <= {0, 45, 90, 135, 180, 225, 270, 315}
    assert polyline_wire([(float(c), float(r)) for c, r, _ in on]) <= (
        polyline_wire([(float(c), float(r)) for c, r, _ in path]) * 1.02 + 1e-9)
