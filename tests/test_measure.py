"""Honest emitted-copper measurement: geometry in, geometry out.

These tests pin the measurer on hand-built copper (no fixtures):
straight runs measure exact, hairpins count, small arcs and tangent
breaks are caught, tees split chains without false joints, and empty
nets read zero (never missing).
"""

import math

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.measure import (
    measure_emitted_copper,
    measure_net_copper,
)
from kicad_autorouter.routing.output import Arc, Track


def _t(x1, y1, x2, y2, net="N1", layer="F.Cu"):
    return Track(start=(x1, y1), end=(x2, y2), width_mm=0.25,
                 layer=layer, net_name=net)


def _a(sx, sy, mx, my, ex, ey, net="N1", layer="F.Cu"):
    return Arc(start=(sx, sy), mid=(mx, my), end=(ex, ey),
               width_mm=0.25, layer=layer, net_name=net)


@pytest.mark.unit
def test_straight_run_measures_exact():
    """Two collinear tracks: exact wire, no joints."""
    m = measure_net_copper([_t(0, 0, 3, 0), _t(3, 0, 7, 0)], [])
    assert m["wire_mm"] == pytest.approx(7.0)
    assert m["sharps"] == 0 and m["traps"] == 0
    assert m["arc_kinks"] == 0 and m["small_arcs"] == 0


@pytest.mark.unit
def test_hairpin_counts_sharp_and_trap():
    """134-degree turn (the J2 shape): one sharp, one trap."""
    m = measure_net_copper([_t(81.5, 77.6, 76.4, 77.7),
                            _t(76.4, 77.7, 77.2, 78.5)], [])
    assert m["wire_mm"] == pytest.approx(
        math.hypot(5.1, 0.1) + math.hypot(0.8, 0.8))
    assert m["sharps"] == 1
    assert m["traps"] == 1
    assert m["max_turn_deg"] == pytest.approx(133.9, abs=0.2)


@pytest.mark.unit
def test_small_arc_counts_and_tangent_break_counts():
    """Tiny arc: small_arcs=1; arc meeting a straight at a G1 break
    counts an arc kink but not a straight sharp."""
    # Quarter circle radius 0.3: sharp by radius.
    r = 0.3
    m = measure_net_copper([], [_a(r, 0, r / math.sqrt(2), r / math.sqrt(2),
                                   0, r)])
    assert m["n_arc"] == 1
    assert m["small_arcs"] == 1
    assert m["wire_mm"] == pytest.approx(math.pi / 2 * r, rel=1e-6)
    # Gentle 90-degree arc (r=5) into a straight with a 20-degree
    # tangent break: no sharp (arc-involved), one arc kink.
    import math as _m
    a = 20.0
    rad = _m.radians(a)
    # Arc ends heading east; straight leaves 20 deg off.
    m2 = measure_net_copper(
        [_t(5.0, 0.0, 5.0 + _m.cos(rad), _m.sin(rad))],
        [_a(0.0, -5.0, 5 - 5 * _m.cos(_m.pi / 4), -5 + 5 * _m.sin(_m.pi / 4),
            5.0, 0.0)])
    assert m2["sharps"] == 0
    assert m2["arc_kinks"] == 1


@pytest.mark.unit
def test_tee_splits_chains_without_false_joints():
    """Three spokes at one node: no joints across spokes."""
    m = measure_net_copper([_t(0, 0, 5, 0), _t(5, 0, 5, 4),
                            _t(5, 0, 9, 0)], [])
    assert m["wire_mm"] == pytest.approx(5 + 4 + 4)
    assert m["sharps"] == 0 and m["traps"] == 0


@pytest.mark.unit
def test_empty_net_reads_zero():
    """Adopted-but-empty nets must read zero, never go missing."""
    out = measure_emitted_copper([], [], net_names=["N1", "N2"])
    assert set(out) == {"N1", "N2"}
    assert out["N1"]["wire_mm"] == 0.0
    assert out["N1"]["sharps"] == 0


@pytest.mark.unit
def test_out_and_back_is_a_trap():
    """Exact doubleback: 180-degree foldback counts as a trap."""
    m = measure_net_copper([_t(0, 0, 4, 0), _t(4, 0, 0, 0)], [])
    assert m["wire_mm"] == pytest.approx(8.0)
    assert m["traps"] == 1
