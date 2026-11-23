"""Stage R (regional river redraw): window math and relaxed finder.

Off-path is byte-identical (river_max_windows=0 never triggers the
scan); opt-in flags redraw shared entry/exit windows as concentric
bundles through the canonical Stage-F gate. Routing behavior is
covered by the sweep mini-grid; these tests pin the window geometry
and the finder precondition.
"""

from types import SimpleNamespace

import pytest

from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.rivers import (
    _circle_segment_entry,
    _disc_crossing,
    _entries_match,
    _window_side,
    find_windows,
    join_rivers,
)


def _grid():
    return SimpleNamespace(origin_mm=(0.0, 0.0), resolution_mm=0.1)


def _fake_result(cells_runs):
    branches = [[(int(x), int(y), 0) for x, y in run]
                for run in cells_runs]
    flat = [p for b in branches for p in b]
    return SimpleNamespace(success=True, path=flat, branches=branches)


@pytest.mark.unit
def test_circle_entry_finds_first_crossing():
    """Segment into the disc reports the entry point (not the exit)."""
    hit = _circle_segment_entry(-10.0, 0.0, 10.0, 0.0, 0.0, 0.0, 5.0)
    assert hit is not None
    assert hit[0] == pytest.approx(-5.0)
    assert hit[1] == pytest.approx(0.0)
    assert _circle_segment_entry(6.0, 0.0, 10.0, 0.0, 0.0, 0.0, 5.0) is None


@pytest.mark.unit
def test_disc_crossing_longest_stretch_with_interpolation():
    """Crossing spans the disc with interpolated boundary points."""
    poly = [(float(x), 0.0) for x in range(-10, 11)]
    cross = _disc_crossing(poly, (0.0, 0.0), 5.0)
    assert cross is not None
    assert cross["entry"][0] == pytest.approx(-5.0, abs=1e-9)
    assert cross["exit"][0] == pytest.approx(5.0, abs=1e-9)
    assert cross["length"] == pytest.approx(10.0)
    assert cross["i0"] > 0 and cross["i1"] < len(poly) - 1


@pytest.mark.unit
def test_disc_crossing_none_when_disjoint():
    """A polyline clear of the disc yields no crossing."""
    poly = [(float(x), 100.0) for x in range(5)]
    assert _disc_crossing(poly, (0.0, 0.0), 5.0) is None


@pytest.mark.unit
def test_entries_match_either_flow_direction():
    """Shared entry/exit zones match in both flow orders."""
    assert _entries_match((0, 0), (10, 0), (0.5, 0.5), (10.5, 0.5), 2.0)
    assert _entries_match((0, 0), (10, 0), (10.5, 0.5), (0.5, 0.5), 2.0)
    assert not _entries_match((0, 0), (10, 0), (0.5, 5.0), (10.5, 0.5), 2.0)


@pytest.mark.unit
def test_window_side_votes_lateral_sign():
    """Joiner above the reference spine votes +1."""
    ref = [(float(x), 0.0) for x in range(11)]
    above = [(float(x), 2.0) for x in range(11)]
    below = [(float(x), -2.0) for x in range(11)]
    assert _window_side(above, ref) == 1
    assert _window_side(below, ref) == -1


def _two_run_results(offset_cells=15, reversed_b=False):
    a = [(x, 100) for x in range(-40, 81)]
    b = [(x, 100 + offset_cells) for x in range(-35, 76)]
    if reversed_b:
        b = list(reversed(b))
    return {"na": _fake_result([a]), "nb": _fake_result([b])}


@pytest.mark.unit
def test_find_windows_shared_entry_exit():
    """Two runs through one disc with matching zones form a window."""
    wins = find_windows(_two_run_results(), _grid(),
                        5.0, 2.0, 3.0, 1.0, 8, 0.25)
    assert len(wins) == 1
    win = wins[0]
    # Either run may hold still; the other re-seats around it.
    assert {win["ref"], win["joiners"][0]["joiner"]} == {"na", "nb"}
    assert win["joiners"][0]["pitch"] == pytest.approx(1.0)
    assert win["joiners"][0]["dev"] > 0.25


@pytest.mark.unit
def test_find_windows_reversed_flow_matches():
    """Opposite flow through the same zones is the same window."""
    wins = find_windows(_two_run_results(reversed_b=True), _grid(),
                        5.0, 2.0, 3.0, 1.0, 8, 0.25)
    assert len(wins) == 1
    win = wins[0]
    assert {win["ref"], win["joiners"][0]["joiner"]} == {"na", "nb"}


@pytest.mark.unit
def test_find_windows_skips_already_uniform():
    """Runs already at target pitch are not windows."""
    wins = find_windows(_two_run_results(offset_cells=10), _grid(),
                        5.0, 2.0, 3.0, 1.0, 8, 0.25)
    assert wins == []


@pytest.mark.unit
def test_find_windows_ignores_distant_runs():
    """Runs that never share a disc never form windows."""
    far = {"na": _fake_result([[(x, 100) for x in range(-40, 81)]]),
           "nb": _fake_result([[(x, 500) for x in range(-35, 76)]])}
    assert find_windows(far, _grid(), 5.0, 2.0, 3.0, 1.0, 8, 0.25) == []


@pytest.mark.unit
def test_join_rivers_effort_zero_is_noop():
    """smooth_effort=0 returns copper untouched (off-parity seam)."""
    results = _two_run_results()
    params = RoutingParams(smooth_effort=0.0, river_max_windows=8)
    out, report = join_rivers(results, {"na": 0.2, "nb": 0.2},
                              None, _grid(), params, ["na", "nb"])
    assert out == results
    assert report["fixed"] == 0


@pytest.mark.unit
def test_river_params_round_trip_and_caps():
    """River knobs ride to_dict/from_dict; budgets are capped."""
    p = RoutingParams(river_max_windows=8, river_window_mm=10.0,
                      river_entry_tol_mm=1.0, river_spacing_mm=1.5,
                      river_wire_tolerance=1.2, river_uniform_tol_mm=0.5,
                      river_max_sharp_gain=1)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.river_max_windows == 8
    assert q.river_window_mm == 10.0
    assert q.river_entry_tol_mm == 1.0
    assert q.river_spacing_mm == 1.5
    assert q.river_wire_tolerance == 1.2
    assert q.river_uniform_tol_mm == 0.5
    assert q.river_max_sharp_gain == 1
    assert RoutingParams().river_max_windows == 0
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"river_max_windows": 65}, strict=True)
