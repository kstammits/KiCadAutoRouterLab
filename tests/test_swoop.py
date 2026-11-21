"""Swoop metrics: curvature/kink scoring is pure geometry, deterministic."""

import math

import pytest

from kicad_autorouter.routing.swoop import (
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
