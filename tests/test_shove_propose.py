"""Lift-style shove proposals: vetted relief moves, never committed."""

from dataclasses import replace

import math

import pytest

from kicad_autorouter.board_model import ArcTrack, Point, Track, Via
from kicad_autorouter.routing.shove_measure import measure_spark
from kicad_autorouter.routing.shove_propose import (
    _blend_for,
    _candidate_roughness,
    _frozen_vertices,
    _rdp,
    _refit_no_worsen_tol,
    propose_shove,
)
from kicad_autorouter.routing.verify import net_copper_islands, net_shorts

from tests.helpers import make_board, make_fp

pytestmark = [pytest.mark.structural, pytest.mark.unit]


def _board_with_gap(gap_mm: float, third_rail: bool = False):
    """Two (or three) parallel F.Cu tracks ``gap_mm`` apart."""
    # Footprint parked far off the tracks: own pads must not touch the
    # copper under test (moving off a pad would sever contact and veto).
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, gap_mm), end=Point(5.0, gap_mm),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    if third_rail:
        tracks.append(
            Track(start=Point(-5.0, -gap_mm), end=Point(5.0, -gap_mm),
                  width_mm=0.25, layer="F.Cu", net_name="N3"))
    return replace(model, tracks=tuple(tracks))


def test_propose_relieve_tight_pair():
    model = _board_with_gap(0.3)
    before = len(net_copper_islands(model, "N1"))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]
    assert p["force_after"] < p["force_before"]
    assert p["friction_mm2"] > 0.0
    assert p["kink_after_deg"] <= 30.0
    assert p["wire_after_mm"] <= p["wire_before_mm"] * 1.10
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before


def test_propose_clean_net_skipped():
    model = _board_with_gap(1.0)
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False
    assert "pressured" in p["reason"]


def test_propose_sandwich_skipped():
    # N1 squeezed from both sides: no single direction relieves it.
    model = _board_with_gap(0.3, third_rail=True)
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False


def _board_sandwich_plus_secondary():
    """Unfixable sandwich (worst) plus a fixable secondary with room."""
    # N1 run with two separate squeezes: a both-sides sandwich over
    # x in [-5, -3] (worst, no direction relieves it) and a one-sided
    # squeeze over x in [3, 5] with open room to the south. The shove
    # must not let the unfixable worst starve the fixable secondary.
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-6.0, 0.0), end=Point(6.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, 0.28), end=Point(-3.0, 0.28),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
        Track(start=Point(-5.0, -0.28), end=Point(-3.0, -0.28),
              width_mm=0.25, layer="F.Cu", net_name="N3"),
        Track(start=Point(3.0, 0.30), end=Point(5.0, 0.30),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    return replace(model, tracks=tuple(tracks))


def test_propose_falls_back_to_fixable_secondary():
    model = _board_sandwich_plus_secondary()
    before = len(net_copper_islands(model, "N1"))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["runs_combined"] == 1
    assert p["runs_attempted"] == 2
    assert p["margin_after_mm"] > p["margin_before_mm"]
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before
    # The unfixable worst is untouched: sub-0.1mm pressure persists
    # over the sandwich span while the secondary was relieved.
    after = measure_spark(cand, "N1", clearance_mm=0.5)
    worst = [s for s in after["samples"]
             if -5.0 <= s.x_mm <= -3.0 and abs(s.y_mm) <= 0.5]
    assert min(s.margin_mm for s in worst) < 0.10
    fixed = [s for s in after["samples"]
             if 3.0 <= s.x_mm <= 5.0 and abs(s.y_mm) <= 0.5]
    assert min(s.margin_mm for s in fixed) > 0.05


def _board_two_independent_squeezes():
    """Two fixable squeezes on disjoint chains of one net."""
    # N1 as two unconnected tracks far apart, each with its own
    # one-sided N2 squeeze and open room behind it. One call must
    # relieve both — the sites are independent chains.
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-6.0, 0.0), end=Point(-2.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-6.0, 0.30), end=Point(-2.0, 0.30),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
        Track(start=Point(2.0, 5.0), end=Point(6.0, 5.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(2.0, 5.30), end=Point(6.0, 5.30),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    return replace(model, tracks=tuple(tracks))


def test_propose_relieves_two_independent_sites_in_one_call():
    model = _board_two_independent_squeezes()
    before = len(net_copper_islands(model, "N1"))
    assert before == 3  # two tracks plus the parked footprint pad
    filed = measure_spark(model, "N1", clearance_mm=0.5)
    west_before = min(s.margin_mm for s in filed["samples"]
                      if s.x_mm < 0.0)
    east_before = min(s.margin_mm for s in filed["samples"]
                      if s.x_mm > 0.0)
    assert west_before < 0.10 and east_before < 0.10
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["runs_combined"] == 2
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before
    after = measure_spark(cand, "N1", clearance_mm=0.5)
    west_after = min(s.margin_mm for s in after["samples"]
                     if s.x_mm < 0.0)
    east_after = min(s.margin_mm for s in after["samples"]
                     if s.x_mm > 0.0)
    assert west_after > west_before
    assert east_after > east_before


def test_propose_picks_measured_step_over_biggest_rung():
    # One-sided squeeze facing a far wall: the ladder's biggest rung
    # would leapfrog to a fresh squeeze on the far side, while the
    # measured step stops near center. Measurement picks 0.75 (near
    # the 0.86 center); ladder order alone would ship 1.0.
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, 0.28), end=Point(5.0, 0.28),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
        Track(start=Point(-5.0, -2.0), end=Point(5.0, -2.0),
              width_mm=0.25, layer="F.Cu", net_name="N3"),
    ]
    model = replace(model, tracks=tuple(tracks))
    before = len(net_copper_islands(model, "N1"))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["step_mm"] == 0.75
    assert p["runs_combined"] == 1
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before
    # Balanced, not leapfrogged: the far side stays clean.
    assert p["section_after_mm"] >= 0.75
    assert p["margin_after_mm"] > p["margin_before_mm"]


def test_propose_net_without_tracks_skipped():
    model = make_board([make_fp("U1", "uuid-u1", 0.0, nets=("N1",))])
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False


def test_propose_moves_track_runs_with_quiet_arcs():
    # Mixed net: a far-away arc must not veto a track-chain relief.
    model = _board_with_gap(0.3)
    arc = ArcTrack(start=Point(-50.0, 0.0), mid=Point(-45.0, 0.5),
                   end=Point(-40.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    model = replace(model, arcs=(arc,))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]


def test_propose_skips_secondary_site_when_worst_is_pinned():
    # Worst squeeze sits on via-pinned vertices; the movable secondary
    # elsewhere must not stand in for it — skip instead.
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    via = Via(position=Point(0.0, 0.0), size_mm=0.8, drill_mm=0.4,
              layers=("F.Cu", "B.Cu"), net_name="N1")
    near = Track(start=Point(-0.4, 0.28), end=Point(0.4, 0.28),
                 width_mm=0.25, layer="F.Cu", net_name="N2")
    far_l = Track(start=Point(-5.0, 0.35), end=Point(-0.4, 0.35),
                  width_mm=0.25, layer="F.Cu", net_name="N2")
    far_r = Track(start=Point(0.4, 0.35), end=Point(5.0, 0.35),
                  width_mm=0.25, layer="F.Cu", net_name="N2")
    model = replace(model, tracks=(t1, near, far_l, far_r), vias=(via,))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is False
    assert "worst pressure outside relief window" in p["reason"]


def test_propose_chops_moved_arcs_preserves_quiet_ones():
    # Pressure on arc copper: the moved span chops to tracks while a
    # quiet arc on the same net re-emits untouched.
    #
    # The relief is now taken to the measured room (ADR-0022), so a
    # shallow arc with room ships a real jog that clears the squeeze
    # rather than the old timid 0.05mm nudge that left it under the
    # rule. Kink is reported, never vetoed — post-shove polish owns
    # the shape (see test_ships_measured_room_not_tiny_nudge).
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    arc = ArcTrack(start=Point(-5.0, 0.0), mid=Point(0.0, 0.5),
                   end=Point(5.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    foreign = Track(start=Point(-5.0, 0.8), end=Point(5.0, 0.8),
                    width_mm=0.25, layer="F.Cu", net_name="N2")
    quiet = ArcTrack(start=Point(20.0, 0.0), mid=Point(25.0, 0.5),
                     end=Point(30.0, 0.0), width_mm=0.25,
                     layer="F.Cu", net_name="N1")
    model = replace(model, tracks=(foreign,), arcs=(arc, quiet))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]
    # The squeeze is actually relieved (past the old 0.1mm dead-end).
    assert p["margin_after_mm"] >= 0.5
    # The moved native arc no longer exists as an arc (chopped/merged).
    kept = [a for a in p["candidate_model"].arcs if a.net_name == "N1"]
    assert len(kept) == 1
    assert (kept[0].start.x_mm, kept[0].mid.x_mm,
            kept[0].end.x_mm) == (20.0, 25.0, 30.0)


def test_frozen_vertices_pin_vias_not_dead_ends():
    # Dead ends in free copper ride the move; anchors freeze.
    model = _board_with_gap(0.3)
    from kicad_autorouter.routing.shove_propose import _chain_tracks
    chains, _, nodekinds = _chain_tracks(model, "N1")
    assert len(chains) == 1
    assert len(chains[0]["points"]) == 2
    assert _frozen_vertices(model, "N1", chains, nodekinds) == [set()]
    # ...but an end sitting on its own pad stays pinned.
    model = make_board([make_fp("U1", "uuid-u1", -5.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    model = replace(model, tracks=(t1,))
    chains, _, nodekinds = _chain_tracks(model, "N1")
    frozen = _frozen_vertices(model, "N1", chains, nodekinds)
    assert frozen[0] == {0}


def test_blend_scales_with_step():
    # Big steps get broader shoulders (constant kink angle), small
    # steps keep the tight floor, and the cap stops window sprawl.
    assert _blend_for(1.0) == 4.0
    assert _blend_for(0.75) == 3.0
    assert _blend_for(0.5) == 2.0
    assert _blend_for(0.05) == 2.0
    assert _blend_for(2.0) == 6.0


def test_ladder_top_rung_adopts_in_open_space():
    # Nothing to hit: the full 1.0mm step clears the squeeze rigidly.
    p = propose_shove(_board_with_gap(0.3), "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["step_mm"] == 1.0
    assert p["kink_after_deg"] == 0.0
    assert p["margin_after_mm"] > 0.5


def test_ships_measured_room_not_tiny_nudge():
    # A squeeze in the middle of a long straight run with real room:
    # the old cede-to-smallest ladder shipped a ~0.05mm nudge that left
    # the net far under the rule; measure-then-vet ships the relief
    # that clears it, and the untouched straight tails collapse to a
    # few long tracks instead of a 0.2mm chord fan.
    model = make_board([make_fp("U1", "uuid-u1", 60.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-10.0, 0.0), end=Point(10.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-0.5, 0.28), end=Point(0.5, 0.28),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    model = replace(model, tracks=tuple(tracks))
    before = len(net_copper_islands(model, "N1"))
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]
    cand = p["candidate_model"]
    assert net_shorts(cand, "N1") == []
    assert len(net_copper_islands(cand, "N1")) == before
    # Long flat tails merged: at least one shipped track spans > 1mm.
    spans = [math.hypot(float(t.end.x_mm) - float(t.start.x_mm),
                        float(t.end.y_mm) - float(t.start.y_mm))
             for t in cand.tracks if t.net_name == "N1"]
    assert max(spans) > 1.0


def test_refit_adopts_arc_when_clear_and_legal():
    # With params supplied (product path), a one-sided squeeze with
    # room refits the tent shoulder into a native arc, holds the relief,
    # and keeps the net legal (no new shorts, island count unchanged).
    from kicad_autorouter.routing.pipeline import RoutingParams
    model = _board_long_squeeze_room()
    base_islands = len(net_copper_islands(model, "N1"))
    chord = propose_shove(model, "N1", clearance_mm=0.5)
    p = propose_shove(model, "N1", clearance_mm=0.5, params=RoutingParams())
    assert p["adopted"] is True
    assert p.get("refit") is True
    cand = p["candidate_model"]
    assert any(a.net_name == "N1" for a in cand.arcs), "refit shipped no arc"
    assert not net_shorts(cand, "N1")
    assert len(net_copper_islands(cand, "N1")) == base_islands
    # Relief preserved (>= the chord candidate) and shape not sharper.
    assert (p["margin_after_mm"]
            >= chord["margin_after_mm"] - 0.05)
    assert p["kink_after_deg"] <= chord["kink_after_deg"] + 1.0


def test_refit_declines_when_nothing_to_smooth():
    # A relief that already ships near-straight (kink ~0) yields no
    # arc and the vetted chords stand unchanged.
    from kicad_autorouter.routing.pipeline import RoutingParams
    model = _board_wide_pair()
    p = propose_shove(model, "N1", clearance_mm=0.5, params=RoutingParams())
    assert p["adopted"] is True
    if not p.get("refit"):
        assert not any(a.net_name == "N1" for a in p["candidate_model"].arcs)
    else:
        assert p["kink_after_deg"] <= 5.0


def _board_long_squeeze_room():
    # N1 straight; N2 rail tight above the middle only, room below.
    # Footprint parked far (own pads never touch the run under test).
    model = make_board([make_fp("U1", "uuid-u1", 60.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-10.0, 0.0), end=Point(10.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-0.7, 0.28), end=Point(0.7, 0.28),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    return replace(model, tracks=tuple(tracks))


def _board_wide_pair():
    model = make_board([make_fp("U1", "uuid-u1", 60.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-10.0, 0.0), end=Point(10.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-0.6, 0.30), end=Point(0.6, 0.30),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
    ]
    return replace(model, tracks=tuple(tracks))


def test_rdp_collapses_smooth_arc_endpoints_kept():
    # A densely resampled gentle arc: RDP within a small sagitta drops
    # the redundant interior points yet keeps both endpoints and stays
    # within tolerance of the curve (this is what smooths the relief
    # tent's chord fan on the way to the biarc fit).
    pts = [(x / 20.0, math.sin(x / 20.0) * 0.4) for x in range(41)]
    first, last = pts[0], pts[-1]
    out = _rdp(pts, 0.05)
    assert out[0] == first and out[-1] == last
    assert len(out) < len(pts)
    # every dropped point stays within the sagitta of the kept polyline
    def dev(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy) or 1e-9
        return abs((p[0] - a[0]) * dy - (p[1] - a[1]) * dx) / L
    for p in pts:
        if any(abs(p[0] - k[0]) < 1e-12 for k in out):
            continue
        near = min((dev(p, out[i], out[i + 1])
                    for i in range(len(out) - 1)
                    if min(out[i][0], out[i + 1][0]) - 1e-9
                    <= p[0] <= max(out[i][0], out[i + 1][0]) + 1e-9),
                   default=0.0)
        assert near <= 0.05 + 1e-9


def test_refit_reduces_total_roughness_and_holds_relief():
    # The adoption gate is total-joint-turn, not the single max: a refit
    # must measurably smooth the fan while staying legal and clear.
    from kicad_autorouter.routing.pipeline import RoutingParams
    model = _board_long_squeeze_room()
    base_islands = len(net_copper_islands(model, "N1"))
    chord = propose_shove(model, "N1", clearance_mm=0.5)  # no refit
    p = propose_shove(model, "N1", clearance_mm=0.5, params=RoutingParams())
    assert p["adopted"] is True and p.get("refit") is True
    cand = p["candidate_model"]
    chord_c = chord["candidate_model"]
    assert _candidate_roughness(cand, "N1") < _candidate_roughness(
        chord_c, "N1") - 1e-9
    assert not net_shorts(cand, "N1")
    assert len(net_copper_islands(cand, "N1")) == base_islands
    # Relief held at/above the rule (the gate must not re-pressurise).
    assert measure_spark(cand, "N1", clearance_mm=0.5)["min_margin_mm"] >= 0.5 - 1e-9


def test_refit_declines_when_it_would_unrelieve():
    # A refit that would pull a net the chords cleared above the rule back
    # under it is vetoed; the vetted chords (clear) stand instead.
    from kicad_autorouter.routing.pipeline import RoutingParams
    import kicad_autorouter.routing.shove_propose as sp
    model = _board_long_squeeze_room()
    chord = propose_shove(model, "N1", clearance_mm=0.5)
    chord_clear = (measure_spark(
        chord["candidate_model"], "N1", clearance_mm=0.5)["min_margin_mm"]
        >= 0.5 - 1e-9)
    # Force the un-relieve veto by demanding a large rounding dip: nothing
    # smooths at a 5 mm sagitta without going illegal, so refit declines.
    sp._SHOVE_REFIT_SAGITTA_MM = 5.0
    sp._SHOVE_REFIT_MAX_R_MM = 5.0
    try:
        p = propose_shove(model, "N1", clearance_mm=0.5, params=RoutingParams())
    finally:
        sp._SHOVE_REFIT_SAGITTA_MM = 0.12
        sp._SHOVE_REFIT_MAX_R_MM = 4.0
    cand = p["candidate_model"]
    if chord_clear:
        # Whatever shipped must still be at/above rule (no re-pressurise).
        assert measure_spark(
            cand, "N1", clearance_mm=0.5)["min_margin_mm"] >= 0.5 - 1e-9


def test_refit_no_worsen_tol_sees_concentration():
    # tube111 s32 C1InCVLED: the relief refit folds a 69-joint 0.2 mm chord
    # fan into 3 joints. The copper is strictly smoother (roughness 74.6 vs
    # chord 148) but the single worst joint reads 2.8 deg sharper (53.4 vs
    # 50.6) — the bend the chords spread out, concentrated into one joint.
    # The no-worsen tolerance must open with the roughness gain the refit
    # earned, or this cleanup is vetoed (it was, before the allowance).
    _adopt_tol = _refit_no_worsen_tol(148.0, 74.6)
    assert 50.6 + _adopt_tol >= 53.4
    # A small-gain refit that sharpens a joint is NOT excused: 2 deg of gain
    # opens only ~1.25 deg, so a 4 deg-sharper joint is still vetoed.
    _veto_tol = _refit_no_worsen_tol(100.0, 98.0)
    assert 50.0 + _veto_tol < 54.0
    # No roughness gain: the base cell-rounding window, no concentration slack.
    assert _refit_no_worsen_tol(90.0, 90.0) == 1.0
    assert _refit_no_worsen_tol(90.0, 120.0) == 1.0


def _board_asymmetric_rails():
    """N1 at 0, N2 tight above (+0.3), N3 below at hop range (-0.6)."""
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    tracks = [
        Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
              width_mm=0.25, layer="F.Cu", net_name="N1"),
        Track(start=Point(-5.0, 0.3), end=Point(5.0, 0.3),
              width_mm=0.25, layer="F.Cu", net_name="N2"),
        Track(start=Point(-5.0, -0.6), end=Point(5.0, -0.6),
              width_mm=0.25, layer="F.Cu", net_name="N3"),
    ]
    return replace(model, tracks=tuple(tracks))


def test_hop_over_rail_skipped():
    # With only the 1.0mm rung available the move would hop N3 (its
    # endpoints vet clean) — the swept-path guard skips it instead.
    import kicad_autorouter.routing.shove_propose as sp
    model = _board_asymmetric_rails()
    old = sp._SHOVE_STEPS
    sp._SHOVE_STEPS = (1.0,)
    try:
        p = propose_shove(model, "N1", clearance_mm=0.5)
    finally:
        sp._SHOVE_STEPS = old
    assert p["adopted"] is False


def test_asymmetric_rails_relieve_small():
    # Full ladder: hop rungs fail the swept path, a small rung
    # relieves the real squeeze instead.
    p = propose_shove(_board_asymmetric_rails(), "N1",
                      clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["step_mm"] < 0.5
    assert p["margin_after_mm"] > p["margin_before_mm"]


def _board_vbend():
    """Bent track with pressure near the joint (free copper to grab)."""
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(0.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(0.0, 0.0), end=Point(5.0, 1.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    f2 = Track(start=Point(-1.0, 0.35), end=Point(3.0, 1.1),
               width_mm=0.25, layer="F.Cu", net_name="N2")
    return replace(model, tracks=(t1, t2, f2))


def test_growth_smooths_free_kink():
    # The base tent kinks a free-copper joint past the growth
    # tolerance, so the rung widens instead of shrinking: the full
    # 1.0mm step ships with the joint held, and kink maxima are
    # reported, never vetoed.
    p = propose_shove(_board_vbend(), "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["step_mm"] == 1.0
    assert p["growths"] >= 1
    assert p["blend_used_mm"] > 4.0
    assert p["kink_after_deg"] <= p["kink_before_deg"] + 1.0
    assert (p["section_after_mm"]
            >= p["section_before_mm"] - 0.01)


def _board_tail_rider():
    """Middle squeeze plus an unpressured tail rider near N3."""
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(-1.0, 0.3), end=Point(1.0, 0.3),
               width_mm=0.25, layer="F.Cu", net_name="N2")
    t3 = Track(start=Point(3.5, -0.8), end=Point(3.7, -0.8),
               width_mm=0.25, layer="F.Cu", net_name="N3")
    return replace(model, tracks=(t1, t2, t3))


def test_tail_rider_shrinks_step():
    # The 1.0mm rung drags unpressured tail riders toward N3 — the
    # section view (every sample riding the window, not just the
    # peak) sees the dragged site worsen past the bar and the rung
    # does not ship. Mid rungs (0.5/0.3/0.15) clear the section-minimum
    # bar — the section minimum still improves — but newly pressure
    # N3 from the other side (0.55->~0.33), which the both-sides vet
    # (moved net full-copper plus each neighbor re-measured on the
    # candidate) rejects; the 0.1mm rung relieves the squeeze instead.
    # (SHOVE_DEBUG trace during development: the 1.0 rung fails on
    # `FAIL section`, mid rungs on `FAIL both-sides N3`.)
    import kicad_autorouter.routing.shove_propose as sp
    model = _board_tail_rider()
    old = sp._SHOVE_STEPS
    sp._SHOVE_STEPS = (1.0,)
    try:
        assert propose_shove(model, "N1",
                             clearance_mm=0.5)["adopted"] is False
    finally:
        sp._SHOVE_STEPS = old
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["step_mm"] == 0.1
    assert (p["section_after_mm"]
            >= p["section_before_mm"] - 0.01)
    # Both sides hold: N3 stays clean from its own side too (no
    # newly-pressured neighbor; clean-side drift within the rule is
    # allowed, fresh pressure is not).
    both = p.get("both_sides", {}).get("N3")
    assert both is not None and both[1] >= 0.5 - 0.01


def test_section_bar_holds_on_adoption():
    # Every shipped move scores the whole grabbed section: the
    # section minimum never regresses past tolerance.
    boards = [_board_with_gap(0.3), _board_asymmetric_rails(),
              _board_vbend()]
    for model in boards:
        p = propose_shove(model, "N1", clearance_mm=0.5)
        assert p["adopted"] is True
        assert "section_before_mm" in p and "section_after_mm" in p
        assert (p["section_after_mm"]
                >= p["section_before_mm"] - 0.01)


def test_frozen_vertices_pin_via_midpoints():
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(0.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(0.0, 0.0), end=Point(5.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    via = Via(position=Point(0.0, 0.0), size_mm=0.8, drill_mm=0.4,
              layers=("F.Cu", "B.Cu"), net_name="N1")
    model = replace(model, tracks=(t1, t2), vias=(via,))
    from kicad_autorouter.routing.shove_propose import _chain_tracks
    chains, _, nodekinds = _chain_tracks(model, "N1")
    assert len(chains) == 1
    assert len(chains[0]["points"]) == 3
    frozen = _frozen_vertices(model, "N1", chains, nodekinds)
    assert frozen[0] == {1}


def test_shove_keeps_every_joint_whole_on_one_small_board():
    # One small board proving the joint machinery end to end: a
    # track/arc joint (J1), a width-change twin joint shared by two
    # chains (J2), and a dead-end landing mid-span on another run (J3),
    # all under one squeeze that the adopted move relieves. Every
    # pre-existing joint must stay exactly coincident — shared moved
    # points for in-chain joints, one fall for twin copies, and pinned
    # landing zones. Island counts cannot see these tears (the copper
    # still overlaps), so coincidence is the load-bearing bar; the
    # s1 galleries are the product-level proof for window-edge cases
    # this board's rigid move does not reach.
    import math
    model = make_board([make_fp("U1", "uuid-u1", 50.0, nets=("N1",))])
    t1 = Track(start=Point(-5.0, 0.0), end=Point(0.0, 0.0),
               width_mm=0.25, layer="F.Cu", net_name="N1")
    arc = ArcTrack(start=Point(0.0, 0.0), mid=Point(3.0, 0.35),
                   end=Point(6.0, 0.0), width_mm=0.25,
                   layer="F.Cu", net_name="N1")
    t2 = Track(start=Point(6.0, 0.0), end=Point(11.0, 0.0),
               width_mm=0.30, layer="F.Cu", net_name="N1")
    stub = Track(start=Point(2.0, 2.5), end=Point(2.0, 0.30),
                 width_mm=0.25, layer="F.Cu", net_name="N1")
    n2a = Track(start=Point(-5.0, 0.70), end=Point(1.0, 0.70),
                width_mm=0.25, layer="F.Cu", net_name="N2")
    n2b = Track(start=Point(3.0, 0.70), end=Point(7.0, 0.70),
                width_mm=0.25, layer="F.Cu", net_name="N2")
    model = replace(model, tracks=(t1, stub, t2, n2a, n2b), arcs=(arc,))
    from kicad_autorouter.routing.verify import net_copper_islands
    base_islands = len(net_copper_islands(model, "N1"))

    def _segments(m):
        """N1 copper as segments: tracks plus flattened arcs (the
        engine's own flattening, so filed and rebuilt copper compare
        identically)."""
        from kicad_autorouter.routing.shove_measure import _arc_points
        segs = []
        for t in getattr(m, "tracks", ()):
            if getattr(t, "net_name", None) != "N1":
                continue
            segs.append(((float(t.start.x_mm), float(t.start.y_mm)),
                         (float(t.end.x_mm), float(t.end.y_mm))))
        for a in getattr(m, "arcs", ()):
            if getattr(a, "net_name", None) != "N1":
                continue
            pts = _arc_points(a.start, a.mid, a.end)
            segs.extend(zip(pts, pts[1:]))
        return segs

    def _gap(m):
        """Closest approach of other-net copper to the landing point."""
        best = 1e9
        for a, b in _segments(m):
            if (math.hypot(a[0] - 2.0, a[1] - 0.30) <= 1e-9
                    or math.hypot(b[0] - 2.0, b[1] - 0.30) <= 1e-9):
                continue  # the stub's own span always touches its end
            dx, dy = b[0] - a[0], b[1] - a[1]
            dd = dx * dx + dy * dy
            if dd <= 1e-18:
                d = math.hypot(2.0 - a[0], 0.30 - a[1])
            else:
                tt = max(0.0, min(1.0, ((2.0 - a[0]) * dx
                                        + (0.30 - a[1]) * dy) / dd))
                d = math.hypot(2.0 - (a[0] + tt * dx),
                               0.30 - (a[1] + tt * dy))
            best = min(best, d)
        return best

    filed_gap = _gap(model)
    p = propose_shove(model, "N1", clearance_mm=0.5)
    assert p["adopted"] is True
    assert p["margin_after_mm"] > p["margin_before_mm"]
    cand = p["candidate_model"]
    assert len(net_copper_islands(cand, "N1")) == base_islands
    # (endpoint, segment id) for every track end and arc start/end.
    ends = []
    for t in cand.tracks:
        if getattr(t, "net_name", None) != "N1":
            continue
        tag = id(t)
        ends.append(((float(t.start.x_mm), float(t.start.y_mm)), tag))
        ends.append(((float(t.end.x_mm), float(t.end.y_mm)), tag))
    for a in cand.arcs:
        if getattr(a, "net_name", None) != "N1":
            continue
        tag = id(a)
        ends.append(((float(a.start.x_mm), float(a.start.y_mm)), tag))
        ends.append(((float(a.end.x_mm), float(a.end.y_mm)), tag))

    def _coincident_near(jx, jy, radius=0.5):
        """A shared point near (jx, jy): ends from distinct
        segments at the same coordinates (1e-9 — resample noise
        is ~1e-15, real tears start at 1e-2)."""
        near = [(pt, tag) for pt, tag in ends
                if math.hypot(pt[0] - jx, pt[1] - jy) <= radius]
        for i, (pt, tag) in enumerate(near):
            for pt2, tag2 in near[i + 1:]:
                if tag2 != tag and math.hypot(
                        pt[0] - pt2[0], pt[1] - pt2[1]) <= 1e-9:
                    return True
        return False

    assert _coincident_near(0.0, 0.0), "track/arc joint J1 parted"
    assert _coincident_near(6.0, 0.0), "twin joint J2 parted"
    # The landing still sits on span copper: the stub end never left
    # its filed spot, and other chains' copper still runs under it
    # (no worse than filed — the stub's own span is excluded, it
    # always touches its own end).
    assert any(math.hypot(x - 2.0, y - 0.30) <= 1e-9
               for (x, y), _ in ends), "landing end moved"
    span_ok = float("inf")
    for a, b in _segments(cand):
        if (math.hypot(a[0] - 2.0, a[1] - 0.30) <= 1e-9
                or math.hypot(b[0] - 2.0, b[1] - 0.30) <= 1e-9):
            continue  # the stub's own span
        dx, dy = b[0] - a[0], b[1] - a[1]
        dd = dx * dx + dy * dy
        if dd <= 1e-18:
            d = math.hypot(2.0 - a[0], 0.30 - a[1])
        else:
            tt = max(0.0, min(1.0, ((2.0 - a[0]) * dx
                                    + (0.30 - a[1]) * dy) / dd))
            d = math.hypot(2.0 - (a[0] + tt * dx),
                           0.30 - (a[1] + tt * dy))
        span_ok = min(span_ok, d)
    assert span_ok <= filed_gap + 1e-9, "span slid out from under the landing"
