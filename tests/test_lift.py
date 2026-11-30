"""Stage L (corner-lift): piece-level detection, lift math, ranking.

Off-path is byte-identical (lift_max_joints=0 never triggers the
scan); opt-in joints lift outward along the exterior bisector and
adopt through the corner-gone + gate-clean + wire-cap rule. Routing
behavior is covered by the sweep mini-grid; these tests pin the
geometry helpers.
"""

from types import SimpleNamespace

import math

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.lift import (
    _branch_kink_max,
    _lift_window,
    _piece_joint_angles,
    _pieces_grew,
    _sharps_near,
    _span_exterior,
    _span_tent,
    _subsharp_near,
    _wiggle_waypoints,
    rank_joints_for_lift,
    rank_spans_for_lift,
)
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.swoop import score_result_pieces


def _grid():
    return SimpleNamespace(origin_mm=(0.0, 0.0), resolution_mm=0.1)


def _l_branch():
    # 90-degree elbow at index 3, same layer, long enough for tents.
    return [(0, 0, 0), (1, 0, 0), (2, 0, 0), (3, 0, 0),
            (3, 1, 0), (3, 2, 0), (3, 3, 0)]


def _l_pieces_sharp():
    # Two segs meeting at 90 deg at cell (3, 0) — pieces are
    # cell-space, like emitted copper.
    return [("seg", 0.0, 0.0, 3.0, 0.0, 0),
            ("seg", 3.0, 0.0, 3.0, 3.0, 0)]


def _joint_loc():
    return (3.0, 0.0)


def _res(branch, pieces):
    return SimpleNamespace(success=True, path=[(0, 0, 0)],
                           branches=[branch], arc_pieces=[pieces])


@pytest.mark.unit
def test_piece_joint_angles_find_sharp():
    """A 90-degree piece joint reports its angle and location."""
    joints = _piece_joint_angles(_l_pieces_sharp())
    assert len(joints) == 1
    assert joints[0]["angle_deg"] == pytest.approx(90.0)
    jx, jy = _joint_loc()
    assert joints[0]["loc"] == (pytest.approx(jx), pytest.approx(jy))


@pytest.mark.unit
def test_piece_joint_angles_skip_straights_vias():
    """Straight runs and via-separated pieces yield no joints."""
    straight = [("seg", 0.0, 0.0, 1.0, 0.0, 0),
                ("seg", 1.0, 0.0, 2.0, 0.0, 0)]
    assert _piece_joint_angles(straight) == []
    split = [("seg", 0.0, 0.0, 1.0, 0.0, 0),
             ("via", 1.0, 0.0, 0, 1),
             ("seg", 1.0, 0.0, 1.0, 1.0, 1)]
    assert _piece_joint_angles(split) == []


@pytest.mark.unit
def test_sharps_near_counts_local_joints():
    """Local sharp count respects the radius around the corner."""
    pieces = _l_pieces_sharp()
    jx, jy = _joint_loc()
    assert _sharps_near(pieces, (jx, jy), 2.0) == 1
    assert _sharps_near(pieces, (5.0, 5.0), 2.0) == 0
    assert _sharps_near([], (jx, jy), 2.0) == 0


@pytest.mark.unit
def test_lift_window_peaks_at_apex():
    """Lift peaks at the apex, tapers out, never moves endpoints."""
    mm = [(float(x), 0.0) for x in range(6)] + [(5.0, float(y)) for y in (1, 2, 3, 4, 5)]
    w = 5
    moved, changed = _lift_window(mm, w, (1.0, -1.0), 2.0,
                                  frozen={0, len(mm) - 1})
    assert 0 not in changed and len(mm) - 1 not in changed
    assert w in changed
    # Apex moves the full distance along the bisector.
    assert moved[w][0] == pytest.approx(mm[w][0] + 2.0)
    assert moved[w][1] == pytest.approx(mm[w][1] - 2.0)
    # Tent: neighbours move strictly less, far cells not at all.
    def _disp(i):
        return math.hypot(moved[i][0] - mm[i][0],
                          moved[i][1] - mm[i][1])
    assert 0.0 < _disp(w - 1) < _disp(w)
    assert _disp(1) == pytest.approx(0.0)


@pytest.mark.unit
def test_lift_window_zero_dist_is_noop():
    """Zero distance changes nothing (no-op seam)."""
    mm = [(float(x), 0.0) for x in range(7)]
    _, changed = _lift_window(mm, 3, (1.0, 0.0), 0.0)
    assert changed == []


@pytest.mark.unit
def test_rank_joints_maps_piece_sharp_to_waypoint():
    """A piece-sharp maps to its nearest branch waypoint with room."""
    results = {"na": _res(_l_branch(), _l_pieces_sharp())}
    ranked = rank_joints_for_lift(results, 8)
    assert len(ranked) == 1
    r = ranked[0]
    assert r["net"] == "na" and r["branch"] == 0
    assert r["angle_deg"] == pytest.approx(90.0)
    # Mapped waypoint sits at the elbow with an outward bisector.
    assert r["w"] == 3
    assert r["ext"][0] > 0 and r["ext"][1] < 0


@pytest.mark.unit
def test_rank_joints_skips_smooth_and_capped():
    """Smooth pieces yield nothing; ranking caps at max_joints."""
    smooth = [("seg", 0.0, 0.0, 1.0, 0.0, 0),
              ("seg", 1.0, 0.0, 2.0, 0.0, 0)]
    results = {"na": _res(_l_branch(), smooth)}
    assert rank_joints_for_lift(results, 8) == []
    two = {"na": _res(_l_branch(), _l_pieces_sharp()),
           "nb": _res(_l_branch(), _l_pieces_sharp())}
    assert len(rank_joints_for_lift(two, 64)) == 2
    assert len(rank_joints_for_lift(two, 1)) == 1
    assert rank_joints_for_lift(two, 0) == []


@pytest.mark.unit
def test_lift_params_round_trip_and_caps():
    """Lift knobs ride to_dict/from_dict; budgets are capped."""
    p = RoutingParams(lift_max_joints=8, lift_dist_mm=4.0,
                      lift_wire_tolerance=1.5)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.lift_max_joints == 8
    assert q.lift_dist_mm == 4.0
    assert q.lift_wire_tolerance == 1.5
    assert RoutingParams().lift_max_joints == 32  # standard flow
    assert RoutingParams().lift_wire_tolerance == 1.50
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"lift_max_joints": 65}, strict=True)


def _stair_branch():
    # Gentle zigzag: every interior joint turns ~26.6 deg (sub-sharp),
    # same layer — the class the joint ranker cannot see.
    return [(0, 0, 0), (4, 0, 0), (6, 1, 0), (10, 1, 0),
            (12, 2, 0), (16, 2, 0), (18, 3, 0)]


def _stair_pieces():
    # Copper matching _stair_branch: every interior joint ~26.6 deg.
    return [("seg", 0.0, 0.0, 4.0, 0.0, 0),
            ("seg", 4.0, 0.0, 6.0, 1.0, 0),
            ("seg", 6.0, 1.0, 10.0, 1.0, 0),
            ("seg", 10.0, 1.0, 12.0, 2.0, 0),
            ("seg", 12.0, 2.0, 16.0, 2.0, 0),
            ("seg", 16.0, 2.0, 18.0, 3.0, 0)]


def _straight_branch():
    return [(x, 0, 0) for x in range(8)]


@pytest.mark.unit
def test_rank_spans_finds_staircase_not_elbow():
    """A sub-sharp staircase ranks; a lone 90-degree elbow does not."""
    results = {"st": _res(_stair_branch(), _stair_pieces())}
    assert _wiggle_waypoints(_stair_pieces(), _stair_branch()) == {1, 2, 3, 4, 5}
    ranked = rank_spans_for_lift(results, 8)
    assert len(ranked) == 1
    r = ranked[0]
    assert r["net"] == "st" and r["branch"] == 0
    assert r["edges"] >= 3
    assert r["small_deg"] == pytest.approx(5 * 26.565, abs=0.5)
    assert r["dens"] == pytest.approx(r["edges"] / r["chord_cells"])
    elbow = {"el": _res(_l_branch(), _l_pieces_sharp())}
    assert rank_spans_for_lift(elbow, 8) == []
    assert rank_spans_for_lift({"none": _res(_straight_branch(), [])}, 8) == []


@pytest.mark.unit
def test_rank_spans_skips_layer_changes_and_caps():
    """Windows never span a via; ranking caps and suppresses overlap."""
    via = [(0, 0, 0), (4, 0, 0), (6, 1, 0), (10, 1, 1),
           (12, 2, 1), (16, 2, 1), (18, 3, 1)]
    via_pieces = [("seg", 10.0, 1.0, 14.0, 1.0, 1),
                  ("seg", 14.0, 1.0, 16.0, 2.0, 1)]
    ranked = rank_spans_for_lift({"v": _res(via, via_pieces)}, 8)
    assert len(ranked) == 1
    assert ranked[0]["i"] >= 3  # layer-1 run only
    assert rank_spans_for_lift({"st": _res(_stair_branch(), _stair_pieces())}, 8) != []
    one = rank_spans_for_lift({"st": _res(_stair_branch(), _stair_pieces())}, 1)
    assert len(one) == 1
    assert rank_spans_for_lift({"st": _res(_stair_branch(), _stair_pieces())}, 0) == []
    # Overlapping windows collapse to one repair per copper.
    long = [(0, 0, 0)] + [(x, (x // 4) % 2, 0) for x in range(2, 22, 2)]
    long_pieces = [("seg", float(long[k][0]), float(long[k][1]),
                    float(long[k + 1][0]), float(long[k + 1][1]), 0)
                   for k in range(len(long) - 1)]
    many = rank_spans_for_lift({"lg": _res(long, long_pieces)}, 64)
    assert len(many) >= 1
    seen = set()
    for r in many:
        span = set(range(r["i"], r["j"] + 1))
        assert not span & seen
        seen |= span


@pytest.mark.unit
def test_span_exterior_direction_and_degenerate():
    """Mean exterior points away from the zigzag; straight is None."""
    res = _res(_stair_branch(), [])
    ext = _span_exterior(res, 0, 0, 6)
    assert ext is not None
    assert math.hypot(*ext) == pytest.approx(1.0)
    assert _span_exterior(_res(_straight_branch(), []), 0, 0, 7) is None


@pytest.mark.unit
def test_span_params_round_trip_and_cap():
    """Span knob rides to_dict/from_dict and is capped like joints."""
    p = RoutingParams(lift_max_spans=8)
    assert RoutingParams.from_dict(p.to_dict()).lift_max_spans == 8
    assert RoutingParams().lift_max_spans == 0  # span mode is opt-in
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"lift_max_spans": 65}, strict=True)


def _wiggle_pieces():
    # seg joints: 0 deg (straight), ~14 deg (sub-sharp), 90 deg (sharp).
    return [("seg", 0.0, 0.0, 4.0, 0.0, 0),
            ("seg", 4.0, 0.0, 8.0, 1.0, 0),
            ("seg", 8.0, 1.0, 8.0, 5.0, 0)]


@pytest.mark.unit
def test_span_tent_peaks_midspan():
    """Span tent peaks at mid-span, feathers out, never moves frozen."""
    mm = [(float(x), 0.0) for x in range(11)]
    moved, changed = _span_tent(mm, 3, 7, (0.0, 1.0), 2.0,
                                frozen={0, len(mm) - 1})
    assert 0 not in changed and len(mm) - 1 not in changed
    def _disp(k):
        return math.hypot(moved[k][0] - mm[k][0],
                          moved[k][1] - mm[k][1])
    mid = 5
    assert moved[mid][1] == pytest.approx(2.0)
    assert 0.0 < _disp(3) < _disp(mid)
    assert _disp(0) == pytest.approx(0.0)
    assert _disp(10) == pytest.approx(0.0)
    _, none = _span_tent(mm, 3, 7, (0.0, 1.0), 0.0)
    assert none == []
    _, bad = _span_tent(mm, 7, 3, (0.0, 1.0), 1.0)
    assert bad == []


@pytest.mark.unit
def test_subsharp_near_counts_only_wiggles():
    """Only 1-30 deg joints near center count; straights/sharps don't."""
    assert _subsharp_near(_wiggle_pieces(), (6.0, 0.5), 5.0) == 1
    assert _subsharp_near(_wiggle_pieces(), (0.0, 0.0), 1.0) == 0
    assert _subsharp_near(_wiggle_pieces(), (8.0, 3.0), 1.0) == 0
    assert _subsharp_near([], (0.0, 0.0), 5.0) == 0


@pytest.mark.unit
def test_rank_spans_skips_copper_smooth_branch():
    """Waypoint zigzag with already-straight copper ranks nothing."""
    branch = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (2, 1, 0),
              (2, 2, 0), (3, 2, 0), (3, 3, 0)]
    straight = [("seg", 0.0, 0.0, 3.0, 3.0, 0)]
    assert rank_spans_for_lift({"s": _res(branch, straight)}, 8) == []


@pytest.mark.unit
def test_pieces_grew_flags_multiplication():
    """Span refit must not leave more pieces than it found."""
    assert _pieces_grew([1, 2], [1, 2, 3]) is True
    assert _pieces_grew([1, 2], [1, 2]) is False
    assert _pieces_grew([1, 2], [1]) is False
    assert _pieces_grew([], []) is False


@pytest.mark.unit
def test_trap_count_gate_catches_wedge_under_arc_max():
    """A fresh 90-degree stub joint must veto under a worse arc break.

    The kink-maximum gate compares any-copper maxima, so a new counted
    trap (seg->seg >= 90 deg) hides under a pre-existing arc joint
    (O1 b1 joint_span grew a trap this way). The adoption rule gates
    the trap count itself: traps_after > traps_before vetoes even when
    kink_after <= max(kink_before, 90).
    """
    arc_heavy = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
                 ("arc", 10.0, 0.0, 16.0, 2.0, 12.0, 8.0, 0),
                 ("seg", 12.0, 8.0, 12.0, 18.0, 0)]
    seg_trap = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
                ("seg", 10.0, 0.0, 10.0, 10.0, 0)]
    before = score_result_pieces(_res([], arc_heavy), 1.0)
    after = score_result_pieces(_res([], seg_trap), 1.0)
    assert before["trap_joints"] == 0.0
    assert after["trap_joints"] == 1.0
    # The kink gate alone passes this regression (90 < max(150.7, 90)).
    assert _branch_kink_max(seg_trap) <= max(
        _branch_kink_max(arc_heavy), 90.0)
    # So the count gate must fire: traps_after > traps_before.
    assert after["trap_joints"] > before["trap_joints"]


@pytest.mark.unit
def test_rank_joints_skips_ground_by_default():
    """Ground nets never rank for lift: pours carry GND, traces buy nothing."""
    results = {"GND": _res(_l_branch(), _l_pieces_sharp()),
               "na": _res(_l_branch(), _l_pieces_sharp())}
    assert [r["net"] for r in rank_joints_for_lift(results, 64)] == ["na"]
    assert len(rank_joints_for_lift(results, 64, include_ground=True)) == 2


@pytest.mark.unit
def test_rank_spans_skips_ground_by_default():
    """Ground nets never rank for spans either (same pour rationale)."""
    results = {"GND": _res(_stair_branch(), _stair_pieces()),
               "st": _res(_stair_branch(), _stair_pieces())}
    assert [r["net"] for r in rank_spans_for_lift(results, 8)] == ["st"]
    assert len(rank_spans_for_lift(results, 8, include_ground=True)) == 2


@pytest.mark.unit
def test_rank_spans_orders_by_total_turning():
    """Mixed staircases (sharp + sub-sharp) outrank pure wiggles with
    more sub-sharp sum: the old sub-only currency buried them below
    the pool cap (s2 VIN b1 ranked 7th, never attempted).

    Pure net: five 20-degree joints (sub = total = 100).
    Mixed net: one 90-degree elbow flanked by two 20-degree wiggles
    (sub = 40, total = 130). Sub-only ordering puts pure first;
    total ordering puts the mixed staircase first.
    """
    import math as _math
    pure_xy = [(0.0, 0.0)]
    for k in range(6):
        h = _math.radians(20.0 * k)
        pure_xy.append((pure_xy[-1][0] + 4.0 * _math.cos(h),
                        pure_xy[-1][1] + 4.0 * _math.sin(h)))
    pure_branch = [(c, r, 0) for c, r in pure_xy]
    pure_pieces = [("seg", pure_xy[k][0], pure_xy[k][1],
                    pure_xy[k + 1][0], pure_xy[k + 1][1], 0)
                   for k in range(len(pure_xy) - 1)]
    h70 = _math.radians(70.0)
    h50 = _math.radians(50.0)
    mix_xy = [(0.0, 0.0), (10.0, 0.0), (10.0, 2.0),
              (10.0 + 4.0 * _math.cos(h70), 2.0 + 4.0 * _math.sin(h70))]
    p3 = mix_xy[3]
    mix_xy += [(p3[0] + 4.0 * _math.cos(h50), p3[1] + 4.0 * _math.sin(h50))]
    p4 = mix_xy[4]
    mix_xy += [(p4[0] + 4.0 * _math.cos(h50), p4[1] + 4.0 * _math.sin(h50)),
               (p4[0] + 8.0 * _math.cos(h50), p4[1] + 8.0 * _math.sin(h50))]
    mix_branch = [(c, r, 0) for c, r in mix_xy]
    mix_pieces = [("seg", mix_xy[k][0], mix_xy[k][1],
                   mix_xy[k + 1][0], mix_xy[k + 1][1], 0)
                  for k in range(len(mix_xy) - 1)]
    results = {"pure": _res(pure_branch, pure_pieces),
               "mix": _res(mix_branch, mix_pieces)}
    ranked = rank_spans_for_lift(results, 8)
    assert ranked, "expected ranked windows"
    assert ranked[0]["net"] == "mix"
