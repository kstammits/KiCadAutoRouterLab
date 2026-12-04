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
    _sharps_near,
    rank_joints_for_lift,
)
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.swoop import score_result_pieces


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
    assert RoutingParams().lift_max_joints == 0  # standard flow: late lift off (egress owns exits)
    assert RoutingParams().lift_wire_tolerance == 1.50
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"lift_max_joints": 65}, strict=True)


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

