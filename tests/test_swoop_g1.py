"""W2 G1 sweep pairs: unit + seam tests.

Consecutive fillet pairs merge into tangent-continuous biarcs sharing
the middle stub's tangent (S-sweeps from ordinary corners). Tests pin
the contract: G1 continuity at the join, radii strictly grow, per-pair
wire growth capped, every guard (walkability, pins, radius floor, room)
falls back to the two fillets, and off is byte-identical.
"""

import math

import numpy as np
import pytest

from kicad_autorouter.routing.biarc import (
    _forced_tangent_arc,
    fit_branch_arcs_with_sweeps,
    g1_pair_for_corners,
    pieces_wire_cells,
)
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.smooth import resolve_config
from kicad_autorouter.routing.swoop import _arc_tangent, arc_radius_mm
from tests.helpers import zeros_plane as _clear

pytestmark = pytest.mark.unit


def _s_run():
    return [(2, 2, 0), (22, 2, 0), (22, 32, 0), (42, 32, 0)]


def _fit(run, cost=None, **kw):
    kw.setdefault("max_radius_cells", 10.0)
    kw.setdefault("min_leg_cells", 3.0)
    plane = _clear(80) if cost is None else cost
    return fit_branch_arcs_with_sweeps(
        run, plane, None, 100, 1, **kw)


def _arcs(pieces):
    return [p for p in pieces if p[0] == "arc"]


def _radii(pieces):
    return [arc_radius_mm((p[1], p[2]), (p[3], p[4]), (p[5], p[6]))
            for p in _arcs(pieces)]


def _join_dot(pair_pieces):
    arcs = _arcs(pair_pieces)
    assert len(arcs) == 2
    t_end = _arc_tangent((arcs[0][1], arcs[0][2]), (arcs[0][3], arcs[0][4]),
                         (arcs[0][5], arcs[0][6]), False)
    t_start = _arc_tangent((arcs[1][1], arcs[1][2]), (arcs[1][3], arcs[1][4]),
                           (arcs[1][5], arcs[1][6]), True)
    return t_end[0] * t_start[0] + t_end[1] * t_start[1]


class TestForcedTangentArc:
    def test_tangent_points_at_forced_distance(self):
        t1, mid, t2, r = _forced_tangent_arc(
            (10.0, 0.0), (-1.0, 0.0), (0.0, 1.0), 7.0)
        assert t1 == pytest.approx((3.0, 0.0))
        assert t2 == pytest.approx((10.0, 7.0))
        assert r == pytest.approx(7.0)  # 90-degree corner: R = t

    def test_radius_follows_corner_angle(self):
        # 60-degree turn with tangent 10: R = 10 * tan(30).
        t1, mid, t2, r = _forced_tangent_arc(
            (0.0, 0.0), (-1.0, 0.0),
            (math.cos(math.radians(120)), math.sin(math.radians(120))), 10.0)
        assert r == pytest.approx(10.0 * math.tan(math.radians(30)))

    def test_rejects_straight_and_hairpin(self):
        assert _forced_tangent_arc((0, 0), (-1, 0), (1, 0), 5.0) is None
        assert _forced_tangent_arc((0, 0), (-1, 0), (-1, 0), 5.0) is None
        assert _forced_tangent_arc((0, 0), (-1, 0), (0, 1), 0.0) is None


class TestPairFormation:
    def test_s_bend_pairs_with_bigger_radii(self):
        off = _fit(_s_run())
        on = _fit(_s_run(), g1_sweeps=True)
        assert [p[0] for p in off] == ["seg", "arc", "seg", "arc", "seg"]
        assert [p[0] for p in on] == ["seg", "arc", "arc", "seg"]
        assert _radii(on) == pytest.approx([15.0, 15.0])
        assert _radii(off) == pytest.approx([10.0, 10.0])
        # Join is tangent-continuous (shared stub tangent, same travel).
        assert _join_dot(on) == pytest.approx(1.0, abs=1e-9)
        # Middle stub is gone: pair arcs meet end to start.
        arcs = _arcs(on)
        assert (arcs[0][5], arcs[0][6]) == pytest.approx(
            (arcs[1][1], arcs[1][2]))

    def test_c_bend_pairs_too(self):
        # Same-direction double turn also merges (tangent join either way).
        run = [(2, 2, 0), (22, 2, 0), (22, 22, 0), (42, 22, 0)]
        on = _fit(run, g1_sweeps=True)
        assert [p[0] for p in on] == ["seg", "arc", "arc", "seg"]
        assert _join_dot(on) == pytest.approx(1.0, abs=1e-9)
        off = _fit(run)
        assert pieces_wire_cells(on) <= (
            pieces_wire_cells(off) * 1.5 + 1e-9)

    def test_wire_growth_capped(self):
        off = _fit(_s_run())
        on = _fit(_s_run(), g1_sweeps=True)
        assert pieces_wire_cells(on) <= pieces_wire_cells(off) * 1.5 + 1e-9

    def test_three_corners_tile_pair_plus_single(self):
        run = [(2, 2, 0), (22, 2, 0), (22, 32, 0),
               (52, 32, 0), (52, 52, 0)]
        on = _fit(run, g1_sweeps=True)
        kinds = [p[0] for p in on]
        # Pair consumes corners 1-2, corner 3 keeps its fillet.
        assert kinds == ["seg", "arc", "arc", "seg", "arc", "seg"]
        arcs = _arcs(on)
        t_end = _arc_tangent((arcs[0][1], arcs[0][2]),
                             (arcs[0][3], arcs[0][4]),
                             (arcs[0][5], arcs[0][6]), False)
        t_start = _arc_tangent((arcs[1][1], arcs[1][2]),
                               (arcs[1][3], arcs[1][4]),
                               (arcs[1][5], arcs[1][6]), True)
        assert t_end[0] * t_start[0] + t_end[1] * t_start[1] == pytest.approx(
            1.0, abs=1e-9)


class TestPairGuards:
    def test_blocked_middle_keeps_fillets(self):
        cost = _clear()
        # On the pair's added span (old trim (12,2) -> T1a (7,2) corridor),
        # outside both fillet bands: pair arcs trip, fillets survive.
        cost[2, 9] = 100
        on = _fit(_s_run(), cost=cost, g1_sweeps=True)
        off = _fit(_s_run(), cost=cost)
        assert [p[0] for p in on] == [p[0] for p in off] == [
            "seg", "arc", "seg", "arc", "seg"]

    def test_pinned_apex_breaks_run(self):
        on = _fit(_s_run(), g1_sweeps=True, pinned={(22, 2)})
        assert len(_arcs(on)) == 1  # only the free corner fillets

    def test_pin_on_extension_span_rejects(self):
        # (9,2) sits on arc1's added span (7,2)->(12,2): no pair.
        on = _fit(_s_run(), g1_sweeps=True, pinned={(9.0, 2.0)})
        assert [p[0] for p in on] == ["seg", "arc", "seg", "arc", "seg"]

    def test_radius_floor_rejects(self):
        on = _fit(_s_run(), g1_sweeps=True, broad_min_radius_cells=20.0)
        assert [p[0] for p in on] == ["seg", "arc", "seg", "arc", "seg"]

    def test_short_middle_equals_fillets(self):
        # Trims already consume the stub: pair == fillets, output identical.
        run = [(2, 2, 0), (22, 2, 0), (22, 12, 0), (42, 12, 0)]
        assert _fit(run, g1_sweeps=True) == _fit(run)

    def test_off_is_byte_identical(self):
        run = _s_run()
        assert _fit(run, g1_sweeps=False) == _fit(run)


class TestPairUnit:
    def test_direct_call_returns_join_on_stub(self):
        from kicad_autorouter.routing.biarc import _corner_arc, _corner_params
        pts = [(2.0, 2.0), (22.0, 2.0), (22.0, 32.0), (42.0, 32.0)]
        fillets, fillet_t = {}, {}
        for i in (1, 2):
            t1, mid, t2 = _corner_arc(pts[i - 1], pts[i], pts[i + 1], 10.0)
            fillets[i] = (t1, mid, t2)
            fillet_t[i] = _corner_params(pts[i - 1], pts[i], pts[i + 1],
                                         10.0)[0]
        pair = g1_pair_for_corners(pts, fillet_t, fillets, 1,
                                   _clear(80), None, 100, 1,
                                   None, None, 0.5, 0.0, set())
        assert pair is not None
        t1a, m1, jpt, m2, t2b = pair
        assert jpt == pytest.approx((22.0, 17.0))
        # Join lies on the middle stub between the old trims.
        assert 12.0 <= jpt[1] <= 22.0


class TestParams:
    def test_roundtrip(self):
        p = RoutingParams(g1_sweeps=True)
        q = RoutingParams.from_dict(p.to_dict())
        assert q.g1_sweeps is True

    def test_from_dict_drops_unknown(self):
        q = RoutingParams.from_dict({"g1_sweeps": True, "nope": 1})
        assert q.g1_sweeps is True

    def test_non_bool_rejected(self):
        with pytest.raises(ValueError):
            RoutingParams.from_dict({"g1_sweeps": 1})

    def test_resolve_config_threads_flag(self):
        assert resolve_config(2.0, RoutingParams(g1_sweeps=True))[
            "g1_sweeps"] is True
        assert resolve_config(2.0, RoutingParams())[
            "g1_sweeps"] is False


@pytest.mark.unit
def test_board_identity_proves_no_regression():
    """On real boards the pair precondition never holds, so g1 output is
    identical to legacy: same wire, same arcs. Guards the threading."""
    from pathlib import Path

    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.pipeline import RoutingParams, route_nets
    from kicad_autorouter.sexpr import parse_file
    model = board_model(parse_file(
        Path("tests/fixtures/tube111.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/minimal.kicad_pcb"))
    got = {}
    for name, kw in (("off", {}), ("g1", {"g1_sweeps": True})):
        params = RoutingParams(run_drc=False, grid_resolution_mm=0.5,
                               arc_fillets=True, **kw)
        res, _, _ = route_nets(model, ["C2TubeOut"], set(), params=params,
                               original_pcb_tree=tree)
        assert res.nets_routed == 1, (name, res.failed_reasons)
        got[name] = (res.nets_routed, res.arcs_added,
                     round(res.total_wire_mm, 6))
    assert got["g1"] == got["off"]
