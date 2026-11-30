"""Tangent exit stubs: unit tests (post-processing repair only).

``tangent_exit_stubs`` inserts along-axis stubs only at branch ends
leaving elongated pads off-axis; crowded-sibling, round-pad, aligned,
and blocked-leg cases keep legacy behavior. (Octilinear snap lives on
its own parked branch.)
"""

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
from kicad_autorouter.routing.tangent import (
    _pad_axis_mm,
    _stub_doubles_back,
    tangent_exit_stubs,
)
from tests.helpers import make_fp

pytestmark = [pytest.mark.structural, pytest.mark.unit]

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

    def test_stub_doubling_back_geometry(self):
        # O3 numbers (cells): 9-cell stub, return through a kept
        # waypoint 4 from the pad, closest approach 3.5 < 4.5.
        assert _stub_doubles_back((1664, 960), (1663, 951), (1668, 960))
        # Clean orthogonal exit: return starts 9 out and leaves.
        assert not _stub_doubles_back((0, 0), (0, 9), (20, 9))
        # Degenerate legs never veto.
        assert not _stub_doubles_back((0, 0), (0, 0), (5, 5))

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

