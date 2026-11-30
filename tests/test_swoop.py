"""Swoop metrics: curvature/kink scoring is pure geometry, deterministic."""

import math
from pathlib import Path

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.swoop import (
    _arc_tangent,
    _iter_copper_joints,
    _joint_angle_deg,
    _piece_dirs,
    _seg_dir,
    _xy,
    arc_radius_mm,
    score_pieces_mm,
    score_result_pieces,
    score_tracks_arcs,
)


@pytest.mark.unit
def test_arc_radius_known_circle():
    """Quarter of r=5 circle reports ~5."""
    r = arc_radius_mm((5.0, 0.0), (5.0 * math.cos(math.pi / 4), 5.0 * math.sin(math.pi / 4)), (0.0, 5.0))
    assert r == pytest.approx(5.0, abs=1e-6)


@pytest.mark.unit
def test_arc_radius_rejects_collinear():
    assert arc_radius_mm((0.0, 0.0), (1.0, 0.0), (2.0, 0.0)) is None


@pytest.mark.unit
def test_straight_run_has_no_sharp_joints():
    pieces = [("seg", 0.0, 0.0, 10.0, 0.0, 0), ("seg", 10.0, 0.0, 20.0, 0.0, 0)]
    s = score_pieces_mm(pieces)
    assert s["sharp_joints"] == 0
    assert s["n_arc"] == 0
    assert s["wire_mm"] == pytest.approx(20.0)
    assert s["arc_fraction"] == 0.0


@pytest.mark.unit
def test_right_angle_seg_pair_counts_sharp():
    """Two perpendicular stubs with no arc: one sharp joint, 90deg kink."""
    pieces = [("seg", 0.0, 0.0, 10.0, 0.0, 0), ("seg", 10.0, 0.0, 10.0, 10.0, 0)]
    s = score_pieces_mm(pieces)
    assert s["sharp_joints"] == 1
    assert s["max_kink_deg"] == pytest.approx(90.0, abs=1e-6)


@pytest.mark.unit
def test_filleted_corner_has_arc_no_sharp():
    """Tangent fillet: arc counted, joints stay G1 (no sharp)."""
    from kicad_autorouter.routing.biarc import _corner_arc

    t1, mid, t2 = _corner_arc((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), 5.0)
    pieces = [
        ("seg", 0.0, 0.0, t1[0], t1[1], 0),
        ("arc", t1[0], t1[1], mid[0], mid[1], t2[0], t2[1], 0),
        ("seg", t2[0], t2[1], 10.0, 10.0, 0),
    ]
    s = score_pieces_mm(pieces)
    assert s["n_arc"] == 1
    assert s["sharp_joints"] == 0
    assert s["max_arc_kink_deg"] < 1.0
    assert s["min_radius_mm"] > 0
    assert 0.0 < s["arc_fraction"] < 1.0


@pytest.mark.unit
def test_score_result_pieces_scales_cells_to_mm():
    """RouteResult arc_pieces in cells score in mm via res_mm."""

    class R:
        pass

    r = R()
    r.arc_pieces = (
        (("seg", 0.0, 0.0, 10.0, 0.0, 0), ("seg", 10.0, 0.0, 10.0, 10.0, 0)),
    )
    s = score_result_pieces(r, 0.1)
    assert s["sharp_joints"] == 1
    assert s["wire_mm"] == pytest.approx(2.0)
    r2 = R()
    r2.arc_pieces = ()
    assert score_result_pieces(r2, 0.1)["wire_mm"] == 0.0


@pytest.mark.unit
def test_score_result_pieces_skips_via_joints():
    """A via marker breaks joints: no kink scored across a layer change."""

    class R:
        pass

    r = R()
    r.arc_pieces = (
        (("seg", 0.0, 0.0, 10.0, 0.0, 0),
         ("via", 10.0, 0.0, 0, 1),
         ("seg", 10.0, 0.0, 10.0, 10.0, 1)),
    )
    s = score_result_pieces(r, 0.1)
    assert s["n_joints"] == 0
    assert s["sharp_joints"] == 0
    assert s["max_kink_deg"] == 0.0
    assert s["wire_mm"] == pytest.approx(2.0)


@pytest.mark.unit
def test_score_result_pieces_weights_mean_radius_by_arc_count():
    """Mean radius weights by arcs per branch, not by branch."""

    class R:
        pass

    from kicad_autorouter.routing.biarc import _corner_arc

    t1, mid, t2 = _corner_arc((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), 5.0)
    big = ("arc", t1[0], t1[1], mid[0], mid[1], t2[0], t2[1], 0)
    t1s, mids, t2s = _corner_arc((0.0, 0.0), (4.0, 0.0), (4.0, 4.0), 2.0)
    small = ("arc", t1s[0], t1s[1], mids[0], mids[1], t2s[0], t2s[1], 0)
    r = R()
    # Branch one: a single big arc; branch two: the small arc twice.
    r.arc_pieces = (
        (big,),
        (small, small),
    )
    s = score_result_pieces(r, 1.0)
    rb = arc_radius_mm((t1[0], t1[1]), mid, (t2[0], t2[1]))
    rs = arc_radius_mm((t1s[0], t1s[1]), mids, (t2s[0], t2s[1]))
    assert s["mean_radius_mm"] == pytest.approx((rb + 2 * rs) / 3)


@pytest.mark.unit
def test_score_tracks_arcs_reports_unordered_stats_only():
    """Emitted track/arc lists score counts/wire/radii, never joints."""
    from kicad_autorouter.routing.output import Arc, Track

    tracks = [Track(start=(0.0, 0.0), end=(10.0, 0.0),
                    width_mm=0.25, layer="F.Cu", net_name="S")]
    arcs = [Arc(start=(10.0, 0.0), mid=(10.0, 5.0), end=(5.0, 5.0),
                width_mm=0.25, layer="F.Cu", net_name="S")]
    s = score_tracks_arcs(tracks, arcs)
    assert s["n_seg"] == 1
    assert s["n_arc"] == 1
    assert s["wire_mm"] > 10.0
    assert 0.0 < s["arc_fraction"] < 1.0
    assert "sharp_joints" not in s and "max_kink_deg" not in s


# --- Validity pins (audit 2026-11-22): the ruler's primitives must be
# exact, because every branch's A/B verdict and W3's shape key rest on
# them. Failures here invalidate comparisons, not just one method. ---


@pytest.mark.unit
def test_arc_tangent_known_circle_ccw():
    """Unit circle, counter-clockwise travel: exact axis tangents."""
    from kicad_autorouter.routing.swoop import _arc_tangent as tang

    q = math.sqrt(2.0) / 2.0
    s, m, e = (1.0, 0.0), (q, q), (0.0, 1.0)
    t_start = tang(s, m, e, True)
    t_end = tang(s, m, e, False)
    assert t_start[0] == pytest.approx(0.0, abs=1e-12)
    assert t_start[1] == pytest.approx(1.0, abs=1e-12)
    assert t_end[0] == pytest.approx(-1.0, abs=1e-12)
    assert t_end[1] == pytest.approx(0.0, abs=1e-12)


@pytest.mark.unit
def test_arc_tangent_follows_travel_direction():
    """Clockwise travel flips both tangents (s -> e orientation)."""
    from kicad_autorouter.routing.swoop import _arc_tangent as tang

    q = math.sqrt(2.0) / 2.0
    s, m, e = (0.0, 1.0), (q, q), (1.0, 0.0)
    t_start = tang(s, m, e, True)
    t_end = tang(s, m, e, False)
    assert t_start[0] == pytest.approx(1.0, abs=1e-12)
    assert t_start[1] == pytest.approx(0.0, abs=1e-12)
    assert t_end[0] == pytest.approx(0.0, abs=1e-12)
    assert t_end[1] == pytest.approx(-1.0, abs=1e-12)


@pytest.mark.unit
def test_arc_tangent_rejects_collinear():
    """Collinear points have no circle: tangent is None, not garbage."""
    assert _arc_tangent((0.0, 0.0), (1.0, 0.0), (2.0, 0.0), True) is None
    assert _arc_tangent((0.0, 0.0), (1.0, 0.0), (2.0, 0.0), False) is None


@pytest.mark.unit
def test_joint_angle_known_values():
    assert _joint_angle_deg((1.0, 0.0), (1.0, 0.0)) == pytest.approx(0.0)
    assert _joint_angle_deg((1.0, 0.0), (0.0, 1.0)) == pytest.approx(90.0)
    assert _joint_angle_deg((1.0, 0.0), (-1.0, 0.0)) == pytest.approx(180.0)
    assert _joint_angle_deg(None, (1.0, 0.0)) is None
    assert _joint_angle_deg((1.0, 0.0), None) is None


@pytest.mark.unit
def test_seg_dir_rejects_zero_length():
    assert _seg_dir((3.0, 4.0), (3.0, 4.0)) is None
    d = _seg_dir((0.0, 0.0), (3.0, 4.0))
    assert d[0] == pytest.approx(0.6) and d[1] == pytest.approx(0.8)


@pytest.mark.unit
def test_arc_joint_kink_reported_not_sharp():
    """A 90-degree seg<->arc joint: kink stats fire, sharp count does
    not. sharp_joints counts unfilleted seg->seg joints only; arc kinks
    surface via max_arc_kink_deg. Pinned so W3-style shape keys cannot
    silently arbitrage seg sharps into arc kinks."""
    q = 5.0 * math.sqrt(2.0) / 2.0
    pieces = [
        ("arc", 5.0, 0.0, q, q, 0.0, 5.0, 0),
        ("seg", 0.0, 5.0, 0.0, 15.0, 0),
    ]
    s = score_pieces_mm(pieces)
    assert s["sharp_joints"] == 0
    assert s["max_kink_deg"] == pytest.approx(90.0, abs=1e-6)
    assert s["max_arc_kink_deg"] == pytest.approx(90.0, abs=1e-6)
    assert s["n_joints"] == 1


@pytest.mark.unit
def test_sharp_threshold_boundary():
    """30 degrees is sharp (>=); 29 is not. Exactly-30.0 sits on float
    fuzz (acos lands a ulp below), so the boundary is pinned just off
    it and the angle itself is pinned exact."""
    import math as _m

    def joint(deg):
        t = _m.radians(deg)
        return [("seg", 0.0, 0.0, 10.0, 0.0, 0),
                ("seg", 10.0, 0.0, 10.0 + 10.0 * _m.cos(t),
                 10.0 * _m.sin(t), 0)]

    assert score_pieces_mm(joint(29.0))["sharp_joints"] == 0
    assert score_pieces_mm(joint(29.9999999))["sharp_joints"] == 0
    assert score_pieces_mm(joint(30.0000001))["sharp_joints"] == 1
    assert score_pieces_mm(joint(31.0))["sharp_joints"] == 1
    assert score_pieces_mm(joint(30.0))["max_kink_deg"] == pytest.approx(30.0)


@pytest.mark.unit
def test_arc_radius_shallow_arc_is_finite():
    """A shallow (large-R) arc reports its radius, not None.

    R = ((c/2)^2 + h^2) / (2h) for chord c=10, sagitta h=0.5 -> 25.25.
    The collinearity guard must not swallow hand-scale broad arcs."""
    r = arc_radius_mm((0.0, 0.0), (5.0, 0.5), (10.0, 0.0))
    assert r == pytest.approx(25.25, rel=1e-9)


@pytest.mark.unit
def test_arc_radius_rejects_coincident_points():
    assert arc_radius_mm((0.0, 0.0), (0.0, 0.0), (1.0, 0.0)) is None
    assert arc_radius_mm((0.0, 0.0), (1.0, 0.0), (1.0, 0.0)) is None
    assert arc_radius_mm((0.0, 0.0), (0.0, 0.0), (0.0, 0.0)) is None


@pytest.mark.unit
def test_result_aggregation_across_branches():
    """Sums pool wire/counts; kink takes the worst, radii pool by arcs."""

    class R:
        pass

    from kicad_autorouter.routing.biarc import _corner_arc

    t1, mid, t2 = _corner_arc((0.0, 0.0), (10.0, 0.0), (10.0, 10.0), 5.0)
    arc = ("arc", t1[0], t1[1], mid[0], mid[1], t2[0], t2[1], 0)
    r = R()
    r.arc_pieces = (
        (("seg", 0.0, 0.0, 10.0, 0.0, 0),
         ("seg", 10.0, 0.0, 10.0, 10.0, 0)),  # one 90-deg sharp
        (("seg", 0.0, 0.0, t1[0], t1[1], 0), arc,
         ("seg", t2[0], t2[1], 10.0, 10.0, 0)),  # G1 fillet, no sharp
    )
    s = score_result_pieces(r, 1.0)
    assert s["sharp_joints"] == 1
    assert s["n_joints"] == 1 + 2
    assert s["max_kink_deg"] == pytest.approx(90.0)
    assert s["max_arc_kink_deg"] < 1.0
    rb = arc_radius_mm((t1[0], t1[1]), mid, (t2[0], t2[1]))
    assert s["min_radius_mm"] == pytest.approx(rb)
    assert s["mean_radius_mm"] == pytest.approx(rb)
    # Pooled arc fraction: arc wire over the whole two-branch wire.
    assert 0.0 < s["arc_fraction"] < 1.0
    assert s["wire_mm"] == pytest.approx(
        20.0 + (10.0 - t1[0]) + (10.0 - t2[1])
        + s["arc_fraction"] * s["wire_mm"], rel=1e-9)


@pytest.mark.unit
def test_tracks_arcs_empty_and_zero_length():
    """Empty input scores zeros (no division by zero); zero-length
    segs are dropped before scoring."""
    s = score_tracks_arcs([], [])
    assert s["wire_mm"] == 0.0
    assert s["arc_fraction"] == 0.0
    assert s["n_seg"] == 0 and s["n_arc"] == 0
    assert s["min_radius_mm"] == 0.0 and s["mean_radius_mm"] == 0.0
    from kicad_autorouter.routing.output import Track

    tracks = [Track(start=(1.0, 1.0), end=(1.0, 1.0),
                    width_mm=0.25, layer="F.Cu", net_name="S"),
              Track(start=(0.0, 0.0), end=(10.0, 0.0),
                    width_mm=0.25, layer="F.Cu", net_name="S")]
    s = score_tracks_arcs(tracks, [])
    assert s["n_seg"] == 1
    assert s["wire_mm"] == pytest.approx(10.0)


@pytest.mark.unit
def test_xy_accepts_point_tuple_and_list():
    from types import SimpleNamespace

    pt = SimpleNamespace(x_mm=1.5, y_mm=2.5)
    assert _xy(pt) == (1.5, 2.5)
    assert _xy((1.5, 2.5)) == (1.5, 2.5)
    assert _xy([1.5, 2.5]) == (1.5, 2.5)


@pytest.mark.unit
def test_arc_wire_matches_sampler_not_true_length():
    """Scorer wire uses the same 12-chord sampler as copper queries, so
    cross-branch wire comparisons are apples-to-apples (chords read a
    hair short of R*theta — pinned here, not fixed)."""
    r = 5.0
    q = r * math.sqrt(2.0) / 2.0
    pieces = [("arc", r, 0.0, q, q, 0.0, r, 0)]
    s = score_pieces_mm(pieces)
    true_len = r * math.pi / 2.0
    assert s["wire_mm"] < true_len
    assert s["wire_mm"] == pytest.approx(true_len, rel=0.01)


@pytest.mark.unit
def test_degenerate_seg_breaks_joints():
    """A zero-length seg contributes no direction: adjacent joints are
    skipped, not scored."""
    pieces = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
              ("seg", 10.0, 0.0, 10.0, 0.0, 0),
              ("seg", 10.0, 0.0, 20.0, 0.0, 0)]
    s = score_pieces_mm(pieces)
    assert s["n_joints"] == 0
    assert s["sharp_joints"] == 0
    assert s["wire_mm"] == pytest.approx(20.0)


@pytest.mark.unit
def test_via_breaks_arc_joint():
    """No kink is scored across a layer change, even into an arc."""
    q = 5.0 * math.sqrt(2.0) / 2.0
    pieces = [("seg", 0.0, 0.0, 5.0, 0.0, 0),
              ("via", 5.0, 0.0, 0, 1),
              ("arc", 5.0, 0.0, q, q, 0.0, 5.0, 1)]
    s = score_pieces_mm(pieces)
    assert s["n_joints"] == 0
    assert s["max_kink_deg"] == 0.0


@pytest.mark.unit
def test_benchmark_shape_scores_filters_to_routed_nets():
    """Board A/B verdict scores routed nets' copper only (fixtures carry
    hand copper that would otherwise drown the autorouter). Pins: empty
    selection and missing trees score empty; subsets score subsets."""
    import importlib.util
    from types import SimpleNamespace

    from kicad_autorouter.sexpr import parse_file

    spec = importlib.util.spec_from_file_location(
        "bench_routing",
        Path("scripts/benchmark_routing.py").resolve())
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)

    tree = parse_file(Path("tests/fixtures/tube111.kicad_pcb"))
    res = SimpleNamespace(pcb_tree=tree)
    assert bench.shape_scores(res, []) == {}
    assert bench.shape_scores(res, ["NoSuchNet"]) == {}
    assert bench.shape_scores(SimpleNamespace(pcb_tree=None), ["GND"]) == {}

    from kicad_autorouter.board_model import board_model
    back = board_model(tree)
    routed = sorted({t.net_name for t in back.tracks} |
                    {a.net_name for a in back.arcs} - {None})
    full = bench.shape_scores(res, routed)
    assert full["wire_mm"] > 0
    gnd = bench.shape_scores(res, ["GND"])
    assert 0 < gnd["wire_mm"] <= full["wire_mm"]
    assert gnd["n_seg"] + gnd["n_arc"] <= full["n_seg"] + full["n_arc"]
    # Deterministic: the ruler never wobbles on the same copper.
    assert bench.shape_scores(res, ["GND"]) == gnd


@pytest.mark.unit
def test_degenerate_arc_scores_chord_without_radii():
    """A collinear 'arc' falls back to chord length and contributes no
    radius (the sampler's chord fallback, not a crash)."""
    pieces = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
              ("arc", 10.0, 0.0, 15.0, 0.0, 20.0, 0.0, 0)]
    s = score_pieces_mm(pieces)
    assert s["n_arc"] == 1
    assert s["wire_mm"] == pytest.approx(20.0)
    assert s["min_radius_mm"] == 0.0 and s["mean_radius_mm"] == 0.0
    assert s["arc_fraction"] == pytest.approx(0.5)


@pytest.mark.unit
def test_iter_copper_joints_skips_vias_and_degenerates():
    """Consecutive copper pairs only; via gaps skipped, degenerate None."""
    pieces = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
              ("seg", 10.0, 0.0, 10.0, 10.0, 0),
              ("via", 10.0, 10.0, 0, 1),
              ("seg", 10.0, 10.0, 20.0, 10.0, 1),
              ("seg", 30.0, 30.0, 30.0, 30.0, 1)]
    got = list(_iter_copper_joints(pieces))
    assert [(a, b) for a, b, _ in got] == [(0, 1), (3, 4)]
    assert got[0][2] == pytest.approx(90.0)
    assert got[1][2] is None  # zero-length seg: degenerate, not a joint


@pytest.mark.unit
def test_iter_copper_joints_matches_inline_loop():
    """The generator yields exactly what the old inline loop computed."""
    rng = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
           ("arc", 10.0, 0.0, 15.0, 1.0, 20.0, 0.0, 0),
           ("seg", 20.0, 0.0, 20.0, 10.0, 0),
           ("via", 20.0, 10.0, 0, 1),
           ("seg", 20.0, 10.0, 28.0, 16.0, 1)]
    dirs_in, dirs_out = _piece_dirs(rng)
    copper = [m for m, p in enumerate(rng) if p[0] != "via"]
    expected = []
    for a, b in zip(copper, copper[1:]):
        if b != a + 1:
            continue
        expected.append((a, b, _joint_angle_deg(dirs_out[a], dirs_in[b])))
    got = list(_iter_copper_joints(rng))
    assert len(got) == len(expected)
    for (a, b, ang), (ea, eb, eang) in zip(got, expected):
        assert (a, b) == (ea, eb)
        assert (ang is None and eang is None) or ang == pytest.approx(eang)
