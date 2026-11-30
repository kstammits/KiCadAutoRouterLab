"""Stage H (via-jog elimination): spot detection, window math, ranking.

Off-path is byte-identical (viajog_max_nets=0 never triggers the scan);
opt-in flags splice touchbacks outright or re-pull a 5mm window around
the via, all through the same clearance gate. Routing behavior is
covered by the sweep mini-grid; these tests pin the geometry helpers.
"""

from types import SimpleNamespace

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.viajog import (
    _branch_jogs,
    _dedup_consecutive,
    _find_transition,
    _jog_spots,
    _touchback_splice,
    _window_around,
    _window_transitions,
    rank_nets_for_viajog,
)


def _jogged_pieces():
    return [("seg", 0.0, 0.0, 10.0, 0.0, 0),
            ("via", 10.0, 0.0, 0, 1),
            ("seg", 10.0, 0.0, 10.0, 10.0, 1)]


def _straight_pieces():
    return [("seg", 0.0, 0.0, 10.0, 0.0, 0),
            ("via", 10.0, 0.0, 0, 1),
            ("seg", 10.0, 0.0, 20.0, 0.0, 1)]


@pytest.mark.unit
def test_jog_spots_find_layer_change_kinks():
    """A 90-degree turn across a via is one spot with its cell."""
    spots = _jog_spots(_jogged_pieces())
    assert len(spots) == 1
    assert spots[0]["angle_deg"] == pytest.approx(90.0)
    assert spots[0]["via_cell"] == (10.0, 0.0)
    assert _jog_spots(_straight_pieces()) == []


@pytest.mark.unit
def test_jog_spots_dedup_consecutive_vias_and_filter():
    """A via run counts once; min_deg filters shallow breaks."""
    doubled = [("seg", 0.0, 0.0, 10.0, 0.0, 0),
               ("via", 10.0, 0.0, 0, 1), ("via", 10.0, 0.0, 1, 0),
               ("seg", 10.0, 0.0, 10.0, 10.0, 0)]
    assert len(_jog_spots(doubled)) == 1
    assert _jog_spots(_jogged_pieces(), min_deg=100.0) == []
    assert len(_jog_spots(_jogged_pieces(), min_deg=89.0)) == 1


@pytest.mark.unit
def test_find_transition_maps_via_cell_to_nearest_waypoint():
    """Via cell resolves to the nearest waypoint index (within 2 cells)."""
    branch = [(0, 0, 0), (5, 0, 0), (5, 3, 0), (5, 3, 1), (5, 6, 1)]
    assert _find_transition(branch, (5.0, 0.0)) == 1
    assert _find_transition(branch, (99.0, 99.0)) is None
    # Same-layer splits are mappable too (no layer change required).
    flat = [(0, 0, 0), (5, 0, 0), (5, 5, 0)]
    assert _find_transition(flat, (5.0, 0.0)) == 1


@pytest.mark.unit
def test_window_around_covers_look_distance_both_sides():
    """Window spans the transition with 5mm of copper each way."""
    branch = [(i, 0, 0) for i in range(6)] + [(5, i, 1) for i in range(1, 6)]
    # Transition at index 5 (layer 0->1 at cell (5,0)).
    assert _find_transition(branch, (5.0, 0.0)) == 5
    ws, we = _window_around(branch, 5, 5.0)
    assert ws < 5 < we  # transition strictly inside
    # Window reaches at least 5 cells back and forward here (1 cell/mm).
    assert ws == 0 and we == 10
    tiny = _window_around(branch, 5, 0.5)
    assert tiny is not None
    assert tiny[0] <= 5 <= tiny[1] - 1


@pytest.mark.unit
def test_window_transitions_counts_layer_changes():
    """Transition scan finds real layer jumps, ignores flat runs."""
    branch = [(0, 0, 0), (5, 0, 0), (5, 0, 1), (5, 5, 1)]
    assert _window_transitions(branch, 0, 3) == [1]
    flat = [(0, 0, 0), (5, 0, 0), (5, 5, 0)]
    assert _window_transitions(flat, 0, 2) == []


@pytest.mark.unit
def test_touchback_splice_keeps_surviving_transition():
    """Splice drops the excursion but keeps the via hop pair.

    Dropping either side of the same-cell hop would fuse copper
    across layers (emission then drops a midpoint via with gaps on
    both sides), so both hop waypoints survive the splice.
    """
    branch = [(0, 0, 0), (5, 0, 0), (5, 3, 0), (5, 3, 1), (5, 6, 1)]
    out = _touchback_splice(branch, 1, 4, [2], (5.0, 3.0))
    assert out == [(0, 0, 0), (5, 3, 0), (5, 3, 1), (5, 6, 1)]
    # A different transition hiding inside: splice declined.
    assert _touchback_splice(branch, 0, 4, [2], (9.0, 9.0)) is None
    # Pseudo-via (no transition): plain chord drops the window but the
    # unrelated hop pair downstream is preserved as-is.
    assert _touchback_splice(branch, 0, 2, [], (5.0, 0.0)) == [
        (5, 3, 0), (5, 3, 1), (5, 6, 1)]


@pytest.mark.unit
def test_dedup_consecutive_keeps_via_hops():
    """Splice cleanup drops true dupes but never a via hop side.

    Same-cell different-layer pairs are layer transitions, not
    zero-length segs: collapsing them fuses copper across layers.
    """
    assert _dedup_consecutive([(0, 0, 0), (0, 0, 0), (5, 5, 0)]) == [
        (0, 0, 0), (5, 5, 0)]
    assert _dedup_consecutive([(0, 0, 0), (0, 0, 1), (5, 5, 1)]) == [
        (0, 0, 0), (0, 0, 1), (5, 5, 1)]


def _cross_cell_jumps(branch):
    """Consecutive waypoints changing layer off-cell (un-emittable)."""
    bad = []
    for a, b in zip(branch, branch[1:]):
        if a[2] != b[2] and (a[0], a[1]) != (b[0], b[1]):
            bad.append((a, b))
    return bad


@pytest.mark.unit
def test_splice_outputs_never_teleport_across_layers():
    """Every layer change in a spliced branch is a same-cell hop.

    Regression: the O4 disconnect came from splice paths dropping one
    side of a via hop, leaving a cross-layer edge that emission turns
    into a floating midpoint via (later removed as a kicad duplicate).
    """
    branch = [(0, 0, 0), (5, 0, 0), (5, 3, 0), (5, 3, 1), (5, 6, 1)]
    assert _cross_cell_jumps(
        _touchback_splice(branch, 1, 4, [2], (5.0, 3.0))) == []
    assert _cross_cell_jumps(
        _dedup_consecutive(branch[:2] + branch[2:])) == []


def _fake_result(pieces):
    return SimpleNamespace(success=True, path=[(0, 0, 0)],
                           arc_pieces=[pieces])


@pytest.mark.unit
def test_rank_nets_worst_jogs_first():
    """Ranking is jog count, then max angle; clean nets excluded."""
    results = {
        "mild": _fake_result(_straight_pieces()),
        "bad": _fake_result(_jogged_pieces() + [("via", 10.0, 10.0, 1, 0),
                                                ("seg", 10.0, 10.0, 0.0, 10.0, 0)]),
        "ok": _fake_result([("seg", 0.0, 0.0, 5.0, 0.0, 0)]),
    }
    order = rank_nets_for_viajog(results, 30.0, 8)
    assert order == ["bad"]  # straight-through and clean nets excluded
    assert rank_nets_for_viajog(results, 30.0, 1) == ["bad"]
    assert rank_nets_for_viajog(results, 170.0, 8) == []


@pytest.mark.unit
def test_branch_jogs_counts_and_max():
    """Pool helper reports (count, max) for adoption comparison."""
    assert _branch_jogs(_jogged_pieces()) == (1, pytest.approx(90.0))
    assert _branch_jogs(_straight_pieces()) == (0, 0.0)


@pytest.mark.unit
def test_viajog_params_round_trip_and_validation():
    """New knobs serialize and validate like the other revival params."""
    p = RoutingParams(viajog_max_nets=8, viajog_min_deg=45.0,
                      viajog_wire_tolerance=1.2, viajog_window_mm=5.0)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.viajog_max_nets == 8
    assert q.viajog_min_deg == 45.0
    assert q.viajog_wire_tolerance == 1.2
    assert q.viajog_window_mm == 5.0
    # Default buys copper for kink removal (score arbitrates the trade).
    assert RoutingParams().viajog_wire_tolerance == 1.20
    for bad in (dict(viajog_max_nets=65),
                dict(viajog_min_deg=5.0),
                dict(viajog_window_mm=25.0),
                dict(viajog_wire_tolerance=0.5)):
        with pytest.raises(ValueError):
            RoutingParams.from_dict(bad)
