"""W3 shape reflow: ranking, shape key, params, and route seams."""

from pathlib import Path
from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.reflow import (
    _shape_better,
    rank_nets_for_reflow,
    reflow_routes,
)


def _res(*branches, success=True):
    return SimpleNamespace(success=success, path=[(0, 0, 0), (1, 0, 0)],
                           arc_pieces=list(branches), wire_mm=10.0)


def _elbow():
    # 90-degree seg joint -> exactly one sharp.
    return [[("seg", 0, 0, 10, 0, "F.Cu"), ("seg", 10, 0, 10, 10, "F.Cu")]]


def _straight():
    return [[("seg", 0, 0, 20, 0, "F.Cu")]]


def _gentle():
    # 20-degree joint: a kink but not sharp.
    import math
    x = 10 + 10 * math.cos(math.radians(20))
    y = 10 * math.sin(math.radians(20))
    return [[("seg", 0, 0, 10, 0, "F.Cu"), ("seg", 10, 0, x, y, "F.Cu")]]


class TestRanking:
    def test_worst_first(self):
        all_results = {"clean": _res(*_straight()),
                       "mild": _res(*_gentle()),
                       "bad": _res(*_elbow())}
        assert rank_nets_for_reflow(all_results, 1.0, 8) == ["bad"]

    def test_kink_breaks_ties_then_name(self):
        all_results = {"b": _res(*_elbow()), "a": _res(*_elbow())}
        assert rank_nets_for_reflow(all_results, 1.0, 8) == ["a", "b"]

    def test_clean_failed_and_pathless_excluded(self):
        all_results = {"clean": _res(*_straight()),
                       "failed": _res(*_elbow(), success=False),
                       "empty": SimpleNamespace(success=True, path=None,
                                                arc_pieces=[], wire_mm=1.0)}
        assert rank_nets_for_reflow(all_results, 1.0, 8) == []

    def test_cap_and_empty(self):
        all_results = {"b": _res(*_elbow()), "a": _res(*_elbow())}
        assert rank_nets_for_reflow(all_results, 1.0, 1) == ["a"]
        assert rank_nets_for_reflow({}, 1.0, 8) == []
        assert rank_nets_for_reflow(all_results, 1.0, 0) == []


class TestShapeBetter:
    def test_fewer_sharps_wins(self):
        assert _shape_better((0, 1, 99.0), (1, 1, 50.0)) is True

    def test_more_sharps_loses(self):
        assert _shape_better((2, 1, 99.0), (1, 1, 1.0)) is False

    def test_added_arcs_must_not_shrink_mean(self):
        # Sharp conversions keep the win only when the mean radius
        # survives (the DCCF GND veto: broad arcs for tight ones).
        assert _shape_better((0, 2, 5.0), (1, 1, 5.0)) is True
        assert _shape_better((0, 2, 4.96), (1, 1, 5.0)) is True
        assert _shape_better((0, 2, 3.0), (1, 1, 5.0)) is False
        assert _shape_better((0, 1, 3.0), (1, 2, 5.0)) is False

    def test_perfectly_straight_is_always_a_win(self):
        # No sharps and no arcs left: vanishing copper cannot be tighter.
        assert _shape_better((0, 0, 0.0), (1, 1, 5.0)) is True

    def test_equal_sharps_needs_one_percent(self):
        assert _shape_better((1, 1, 1.02), (1, 1, 1.0)) is True
        assert _shape_better((1, 1, 1.005), (1, 1, 1.0)) is False
        assert _shape_better((1, 1, 1.0), (1, 1, 1.0)) is False

    def test_zero_zero_is_not_better(self):
        assert _shape_better((0, 0, 0.0), (0, 0, 0.0)) is False


class TestParams:
    def test_roundtrip(self):
        p = RoutingParams(reflow_max_nets=8, reflow_wire_tolerance=1.05)
        q = RoutingParams.from_dict(p.to_dict())
        assert (q.reflow_max_nets, q.reflow_wire_tolerance) == (8, 1.05)

    def test_from_dict_drops_unknown(self):
        q = RoutingParams.from_dict({"reflow_max_nets": 3, "nope": 1})
        assert (q.reflow_max_nets, q.reflow_wire_tolerance) == (3, 1.40)

    def test_rejects(self):
        for bad in ({"reflow_max_nets": -1}, {"reflow_max_nets": True},
                    {"reflow_max_nets": 1.5},
                    {"reflow_wire_tolerance": 0.99},
                    {"reflow_wire_tolerance": 2.01},
                    {"reflow_wire_tolerance": "x"}):
            with pytest.raises(ValueError):
                RoutingParams.from_dict(bad)


def _route(net, **kw):
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.pipeline import route_nets
    from kicad_autorouter.sexpr import parse_file
    model = board_model(parse_file(
        Path("tests/fixtures/tube111.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/minimal.kicad_pcb"))
    params = RoutingParams(run_drc=False, grid_resolution_mm=0.5,
                           arc_fillets=True, **kw)
    res, _, _ = route_nets(model, [net], set(), params=params,
                           original_pcb_tree=tree)
    assert res.nets_routed == 1, (net, kw, res.failed_reasons)
    return res


@pytest.mark.unit
def test_off_parity_proves_hook_is_gated():
    """reflow_max_nets=0 routes exactly like the default params."""
    off = _route("C2TubeOut")
    zero = _route("C2TubeOut", reflow_max_nets=0)
    assert (round(zero.total_wire_mm, 6), zero.arcs_added) == \
        (round(off.total_wire_mm, 6), off.arcs_added)
    assert "reflow_s" not in zero.timings


@pytest.mark.unit
def test_on_mode_never_regresses_routability():
    """Reflow on a sharp net: still routed, wire within tolerance,
    never sharper than the incoming copper."""
    from kicad_autorouter.routing.swoop import score_result_pieces
    off = _route("C1OutCVLED", reflow_max_nets=0, viajog_max_nets=0,
                 lift_max_joints=0)
    on = _route("C1OutCVLED", reflow_max_nets=8, viajog_max_nets=0,
                lift_max_joints=0)
    assert on.total_wire_mm <= off.total_wire_mm * 1.10 + 1e-9
    res_mm = 0.5
    after = score_result_pieces(
        on.net_routes["C1OutCVLED"], res_mm)
    incoming = score_result_pieces(
        off.net_routes["C1OutCVLED"], res_mm)
    assert after["sharp_joints"] <= incoming["sharp_joints"]
    rep = on.reflow_report
    assert rep["reflowed"] + rep["kept"] + rep["reverted"] >= 1


@pytest.mark.unit
def test_smoothing_disabled_skips_without_touching_results():
    """smooth_effort=0 + reflow on: everything skipped, results identical."""
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.pipeline import route_nets
    from kicad_autorouter.sexpr import parse_file
    model = board_model(parse_file(
        Path("tests/fixtures/tube111.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/minimal.kicad_pcb"))
    kw = dict(run_drc=False, grid_resolution_mm=0.5, smooth_effort=0)
    params = RoutingParams(**kw)
    res, _, grid = route_nets(model, ["C2TubeOut"], set(), params=params,
                              original_pcb_tree=tree)
    assert res.nets_routed == 1
    stored = dict(res.net_routes)
    copper = board_model(res.pcb_tree)
    _, report = reflow_routes(
        stored, dict(res.width_map), copper, grid,
        RoutingParams(**kw, reflow_max_nets=8), ["C2TubeOut"])
    assert report["skipped"] == 1 and report["reflowed"] == 0
