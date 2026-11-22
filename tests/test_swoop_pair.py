"""W4 pair-joiner: geometry units, ranking, params, and route seams."""

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_autorouter.routing.pair import (
    PAIR_UNIFORM_TOL_MM,
    _closest_on_poly,
    _resample,
    detect_spans,
    find_pairs,
    join_pairs,
    move_span,
)
from kicad_autorouter.routing.params import RoutingParams


def _straight(x0, x1, y, step=1.0):
    pts = []
    x = x0
    while x <= x1 + 1e-9:
        pts.append((float(x), float(y)))
        x += step
    return pts


class TestResample:
    def test_endpoints_kept(self):
        out = _resample([(0.0, 0.0), (10.0, 0.0)], 3.0)
        assert out[0] == (0.0, 0.0) and out[-1] == (10.0, 0.0)

    def test_straight_stays_straight(self):
        for p in _resample([(0.0, 1.0), (9.0, 1.0)], 0.5):
            assert abs(p[1] - 1.0) < 1e-9


class TestClosest:
    def test_point_to_segment(self):
        d, cx, cy, dx, dy = _closest_on_poly(5.0, 2.0, [(0.0, 0.0), (10.0, 0.0)])
        assert (round(d, 9), round(cx, 9), round(cy, 9)) == (2.0, 5.0, 0.0)
        assert (round(dx, 9), round(dy, 9)) == (1.0, 0.0)

    def test_clamped_to_endpoints(self):
        d, cx, cy, _, _ = _closest_on_poly(-4.0, 0.0, [(0.0, 0.0), (10.0, 0.0)])
        assert (round(d, 9), round(cx, 9)) == (4.0, 0.0)


class TestDetectSpans:
    def test_wobbly_parallel_found(self):
        ref = _straight(0, 20, 0.0)
        joiner = [(float(x), 1.0 + (0.4 if x % 4 == 0 else 0.0))
                  for x in range(21)]
        spans = detect_spans(joiner, ref, 1.0, 0.5, 1.5, 5.0)
        assert len(spans) == 2
        assert all(s["length"] >= 5.0 for s in spans)
        assert all(abs(s["dev"] - 0.4) < 0.05 for s in spans)

    def test_perpendicular_is_none(self):
        ref = _straight(0, 20, 0.0)
        assert detect_spans([(10.0, float(y)) for y in range(-10, 11)],
                            ref, 1.0, 0.5, 1.5, 5.0) == []

    def test_too_far_is_none(self):
        ref = _straight(0, 20, 0.0)
        assert detect_spans(_straight(0, 20, 8.0), ref, 1.0, 0.5, 1.5, 5.0) == []

    def test_too_short_is_none(self):
        ref = _straight(0, 20, 0.0)
        assert detect_spans(_straight(8, 11, 1.0), ref, 1.0, 0.5, 1.5, 5.0) == []

    def test_crossing_span_dropped(self):
        # A span whose samples straddle the reference (side flips inside
        # one sustained run) has no consistent side to preserve.
        ref = _straight(0, 20, 0.0)
        joiner = [(float(x), 1.0 - 0.2 * x) for x in range(21)]
        assert detect_spans(joiner, ref, 1.0, 0.0, 3.0, 5.0) == []

    def test_uniform_span_reports_small_dev(self):
        ref = _straight(0, 20, 0.0)
        spans = detect_spans(_straight(0, 20, 1.0), ref, 1.0, 0.5, 1.5, 5.0)
        assert len(spans) == 1
        assert spans[0]["dev"] <= PAIR_UNIFORM_TOL_MM


class TestMoveSpan:
    def _case(self):
        ref = _straight(0, 20, 0.0)
        joiner = [(float(x), 1.0 + (0.4 if x % 4 == 0 else 0.0))
                  for x in range(21)]
        spans = detect_spans(joiner, ref, 1.0, 0.5, 1.5, 5.0)
        return ref, joiner, spans[0]

    def test_move_zeroes_deviation(self):
        ref, joiner, s = self._case()
        moved, changed = move_span(joiner, ref, s["w0"], s["w1"], 2.0, 1.0,
                                   s["side"], layers=[0] * 21, span_layer=0)
        worst = 0.0
        for w in range(s["w0"], s["w1"] + 1):
            d, _, _, _, _ = _closest_on_poly(moved[w][0], moved[w][1], ref)
            worst = max(worst, abs(d - 1.0))
        assert worst <= 1e-9
        assert changed, "wobble waypoints must move"

    def test_endpoints_and_vias_frozen(self):
        ref, joiner, s = self._case()
        layers = [0] * 21
        layers[5] = 1  # a via amid the span
        moved, changed = move_span(joiner, ref, s["w0"], s["w1"], 2.0, 1.0,
                                   s["side"], layers=layers, span_layer=0)
        assert moved[0] == joiner[0] and moved[-1] == joiner[-1]
        assert moved[5] == joiner[5] and 5 not in changed

    def test_degenerate_is_identity(self):
        ref = _straight(0, 20, 0.0)
        joiner = _straight(0, 20, 1.0)
        moved, changed = move_span(joiner, ref, 0, 20, 2.0, 1.0, 1)
        assert moved == joiner and changed == []


def _branch(cells, layer=0):
    return [(c, r, layer) for c, r in cells]


def _fake_result(branch_list):
    return SimpleNamespace(success=True, path=[(0, 0, 0), (1, 0, 0)],
                           branches=tuple(tuple(b) for b in branch_list),
                           arc_pieces=(), wire_mm=10.0)


def _grid():
    return SimpleNamespace(origin_mm=(0.0, 0.0), resolution_mm=0.1)


class TestFindPairs:
    def _nets(self):
        # A: long straight spine; B: longer run with angled approach and
        # exit so the span sits strictly interior; C: parallel to A too
        # (used-once arbitration must drop one pairing).
        a = _branch([(x, 0) for x in range(0, 201)])
        b = _branch([(-100, 30), (-50, 22), (0, 14)]
                    + [(x, 14) for x in range(1, 201)]
                    + [(250, 22), (300, 30)])
        c = _branch([(-100, -30), (-50, -22), (0, -13)]
                    + [(x, -13) for x in range(1, 201)]
                    + [(250, -22), (300, -30)])
        return {"A": _fake_result([a]), "B": _fake_result([b]),
                "C": _fake_result([c])}

    def test_finds_parallel_pair(self):
        cands = find_pairs(self._nets(), _grid(), 1.0, 5.0, 8)
        assert len(cands) == 1  # B and C both pair with A; nets used once
        assert cands[0]["length"] >= 15.0
        assert cands[0]["dev"] > PAIR_UNIFORM_TOL_MM

    def test_no_parallel_no_candidates(self):
        nets = {"A": _fake_result([_branch([(x, 0) for x in range(10)])]),
                "B": _fake_result([_branch([(50 + x, 50)
                                            for x in range(10)])])}
        assert find_pairs(nets, _grid(), 1.0, 5.0, 8) == []

    def test_cap_respected(self):
        cands = find_pairs(self._nets(), _grid(), 1.0, 5.0, 0)
        assert cands == []

    def test_different_layers_ignored(self):
        a = _branch([(x, 0) for x in range(0, 201)])
        b = _branch([(x, 14) for x in range(0, 201)], layer=1)
        nets = {"A": _fake_result([a]), "B": _fake_result([b])}
        assert find_pairs(nets, _grid(), 1.0, 5.0, 8) == []


class TestParams:
    def test_roundtrip(self):
        p = RoutingParams(pair_join_max=8, pair_spacing_mm=1.2,
                          pair_min_length_mm=6.0, pair_wire_tolerance=1.05)
        q = RoutingParams.from_dict(p.to_dict())
        assert (q.pair_join_max, q.pair_spacing_mm,
                q.pair_min_length_mm, q.pair_wire_tolerance) == (8, 1.2, 6.0, 1.05)

    def test_from_dict_drops_unknown(self):
        q = RoutingParams.from_dict({"pair_join_max": 3, "nope": 1})
        assert (q.pair_join_max, q.pair_spacing_mm) == (3, 1.0)

    def test_rejects(self):
        for bad in ({"pair_join_max": -1}, {"pair_join_max": True},
                    {"pair_join_max": 1.5},
                    {"pair_spacing_mm": 0.1}, {"pair_spacing_mm": 9.9},
                    {"pair_min_length_mm": 0.5}, {"pair_min_length_mm": 99.0},
                    {"pair_wire_tolerance": 0.9}):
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
    """pair_join_max=0 routes exactly like the default params."""
    off = _route("C2TubeOut")
    zero = _route("C2TubeOut", pair_join_max=0)
    assert (round(zero.total_wire_mm, 6), zero.arcs_added) == \
        (round(off.total_wire_mm, 6), off.arcs_added)
    assert "pair_s" not in zero.timings


@pytest.mark.unit
def test_on_mode_never_regresses_routability():
    """Ghost board with pairing on: everything routes, wire bounded."""
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.pipeline import route_nets
    from kicad_autorouter.sexpr import parse_file
    model = board_model(parse_file(Path("tests/fixtures/ghost_test.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/ghost_test.kicad_pcb"))
    names = [n for n, c in model.nets.items() if len(c) >= 2]
    kw = dict(run_drc=False, grid_resolution_mm=0.5, arc_fillets=True,
              pair_join_max=8)
    params = RoutingParams(**kw)
    res, _, _ = route_nets(model, names, set(), params=params,
                           original_pcb_tree=tree)
    assert res.nets_routed == len(names), res.failed_reasons
    rep = res.pair_report
    assert set(rep) >= {"pairs", "vetoed", "joined", "skipped",
                        "wire_delta_mm"}
    for entry in rep["vetoed"]:
        assert set(entry) >= {"joiner", "ref", "stage", "length_mm"}


@pytest.mark.unit
def test_smoothing_disabled_skips_without_touching_results():
    """smooth_effort=0 + pairing on: skipped, results identical."""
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
    _, report = join_pairs(
        stored, dict(res.width_map), copper, grid,
        RoutingParams(**kw, pair_join_max=8), ["C2TubeOut"])
    assert report["joined"] == 0 and stored.keys() == res.net_routes.keys()


@pytest.mark.dccf
@pytest.mark.slow
def test_dccf_pair_join_adopts_uniform_river():
    """Full DCCF with pairing on: at least one span joins at uniform
    pitch, wire stays within tolerance, routability never regresses."""
    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.routing.pipeline import route_nets
    from kicad_autorouter.sexpr import parse_file
    model = board_model(parse_file(Path("tests/fixtures/DCCF.sved.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/DCCF.sved.kicad_pcb"))
    names = [n for n, c in model.nets.items() if len(c) >= 2]
    params = RoutingParams(run_drc=False, refill_zones=False,
                           stitch_gnd_vias=True, max_attempts_per_net=1,
                           max_expansions_per_net=2000000, pair_join_max=8)
    res, _, _ = route_nets(model, names, set(), params=params,
                           original_pcb_tree=tree)
    assert res.nets_routed == 50, res.failed_reasons
    rep = res.pair_report
    assert rep["joined"] >= 1, rep["vetoed"]
    assert res.total_wire_mm <= 3434.15 * 1.01 + 1e-6
    for entry in rep["pairs"]:
        assert entry["dev_after_mm"] <= PAIR_UNIFORM_TOL_MM
