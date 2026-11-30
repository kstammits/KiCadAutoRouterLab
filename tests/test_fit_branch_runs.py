"""Layer-split refit contract: the O5 short can never recur.

A mixed-layer branch refit through :func:`fit_branch_runs` must keep
every copper piece on its own run's layer, re-add ``via`` markers at
layer transitions, and gate each run against its own layer's grids —
so a sweep verified on one layer can never emit copper on another.
The whole-branch single-layer refit (pre-fix lift path) tagged every
piece ``run[0][2]``, dropped via markers, and spanned vias; the demo
below is that exact shape.
"""

import math

import numpy as np
import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.biarc import _arc_walkable
from kicad_autorouter.routing.lift import _hop_frozen
from kicad_autorouter.routing.smooth_pass import _split_runs, fit_branch_runs


def _grids(stamp=None):
    cost = np.zeros((2, 24, 24), dtype=np.int32)
    if stamp is not None:
        (layer, c, r, val) = stamp
        cost[layer, r, c] = val
    return cost


def _mixed_branch():
    # Layer-0 run, via hop at (8, 1), layer-1 jagged run (O5 b2 shape).
    return [(0, 0, 0), (4, 0, 0), (8, 1, 0),
            (8, 1, 1),
            (9, 2, 1), (8, 3, 1), (9, 4, 1), (12, 4, 1)]


@pytest.mark.unit
def test_split_runs_never_span_via():
    """The splitter every refit must use keeps the via hop intact."""
    runs = _split_runs(_mixed_branch(), set())
    assert len(runs) == 2
    assert all(p[2] == 0 for p in runs[0])
    assert all(p[2] == 1 for p in runs[1])
    assert runs[0][-1][:2] == (8, 1) and runs[1][0][:2] == (8, 1)


@pytest.mark.unit
def test_refit_keeps_layers_and_via():
    """Mixed branch in: per-layer copper + via marker out, no span."""
    pieces = fit_branch_runs(_mixed_branch(), _grids())
    assert pieces is not None
    vias = [p for p in pieces if p[0] == "via"]
    assert vias == [("via", 8.0, 1.0, 0, 1)]
    copper = [p for p in pieces if p[0] in ("seg", "arc")]
    assert copper, "refit must emit copper"
    seen_via = False
    for p in pieces:
        if p[0] == "via":
            seen_via = True
            continue
        if p[0] == "seg":
            _, c1, r1, c2, r2, lay = p
            xs = (c1, c2)
        else:
            _, c1, r1, _, _, c2, r2, lay = p
            xs = (c1, c2)
        # No copper piece crosses the via column on the wrong layer:
        # layer-0 copper stays at/left of the hop, layer-1 at/right.
        if not seen_via:
            assert lay == 0 and max(xs) <= 8.0
        else:
            assert lay == 1 and min(xs) >= 8.0


@pytest.mark.unit
def test_refit_gates_each_run_on_its_own_layer():
    """Foreign copper on layer 0 cannot leak into layer-1-gated copper.

    Stamps a foreign track core (cost 100 = impassable) on layer 0
    across the direct span, where the pre-fix whole-branch refit
    (verified on layer 1, tagged layer 0) would have swept. The
    split refit has no cross-layer sweep to offer: layer-0 copper
    must route around or refuse, never cross.
    """
    cost = _grids()
    for c in range(9, 13):
        cost[0, 3, c] = 100
    pieces = fit_branch_runs(_mixed_branch(), cost)
    assert pieces is not None
    for p in pieces:
        if p[0] == "seg":
            _, c1, r1, c2, r2, lay = p
            pts = [(c1, r1), (c2, r2)]
        elif p[0] == "arc":
            _, c1, r1, cm, rm, c2, r2, lay = p
            pts = [(c1, r1), (cm, rm), (c2, r2)]
        else:
            continue
        if lay == 0:
            for (c, r) in pts:
                assert not (9 <= c <= 12 and 2.5 <= r <= 3.5), p


@pytest.mark.unit
def test_arc_gate_exempt_ends_flag():
    """The 1-cell tangent-end exemption is opt-out for tent-moved refits."""
    cost = np.zeros((10, 10), dtype=np.int32)
    cost[5, 5] = 100  # foreign core under the arc start cell
    s, m, e = (5.5, 5.5), (6.5, 6.5), (5.5, 7.5)
    assert _arc_walkable(s, m, e, cost, None, 100, 0) is True
    assert _arc_walkable(s, m, e, cost, None, 100, 0,
                         exempt_ends=False) is False


@pytest.mark.unit
def test_hop_frozen_covers_window_layer_side():
    """Both hop endpoints freeze, even the one on the tent window layer.

    GND b49's hop straddled the span-window edge: the window-layer
    endpoint moved 0.22 mm, lost its THT-barrel reuse, and drilled a
    via onto C12's pad (hole_to_hole). The stage contract is that vias
    never move, so the rule covers both sides of every hop.
    """
    layers = [0, 0, 0, 0, 1, 1, 1]
    frozen = _hop_frozen(layers)
    assert frozen == {3, 4}
    # Single-layer branches freeze nothing extra.
    assert _hop_frozen([1, 1, 1, 1]) == set()


def _cost2(stamps=(), shape=(2, 24, 24)):
    import numpy as np
    cost = np.zeros(shape, dtype=np.int32)
    for (lay, c, r, v) in stamps:
        cost[lay, r, c] = v
    return cost


@pytest.mark.unit
def test_final_gate_catches_wrong_layer_arc():
    """The O5 hole, closed: copper verified on one layer but emitted on
    another trips the final gate (hard exclusion alone cannot see it)."""
    from kicad_autorouter.routing.verify import fitted_copper_violate
    branches = [[(0, 12, 0), (16, 12, 0)]]
    arc0 = [[("arc", 8.0, 12.0, 12.0, 14.0, 16.0, 12.0, 0)]]
    cost = _cost2([(0, 12, 13, 100)])
    hits = fitted_copper_violate(branches, arc0, cost, None)
    assert len(hits) == 1
    assert "@0" in hits[0] and "foreign copper" in hits[0]


@pytest.mark.unit
def test_final_gate_is_layer_specific():
    """Foreign copper on another layer is not a hit (the O5 arc was
    clean on layer 1 and dirty on layer 0 — the gate must agree)."""
    from kicad_autorouter.routing.verify import fitted_copper_violate
    branches = [[(0, 12, 0), (16, 12, 0)]]
    arc0 = [[("arc", 8.0, 12.0, 12.0, 14.0, 16.0, 12.0, 0)]]
    assert fitted_copper_violate(branches, arc0, _cost2([(1, 12, 13, 100)]),
                                 None) == []
    assert fitted_copper_violate(branches, arc0, _cost2(), None) == []


@pytest.mark.unit
def test_final_gate_covers_segs_and_chord_fallback():
    """Straight stubs are checked too, as is the legacy chord fallback
    when a branch carries no fitted pieces."""
    from kicad_autorouter.routing.verify import fitted_copper_violate
    branches = [[(8, 12, 0), (16, 12, 0)]]
    seg = [[("seg", 8.0, 12.0, 16.0, 12.0, 0)]]
    cost = _cost2([(0, 12, 12, 100)])
    assert fitted_copper_violate(branches, seg, cost, None) != []
    assert fitted_copper_violate(branches, [], cost, None) != []
    assert fitted_copper_violate(branches, seg, _cost2(), None) == []


@pytest.mark.unit
def test_final_gate_soft_exempts_own_pads_and_fails_closed():
    """Own-pad cells are fully exempt; bad layer tags can never pass.

    The gate is overlap-only: a penalized halo cell (75) is not a hit
    with or without soft, while a foreign core (100) trips unless the
    cell is soft-covered (own copper)."""
    from kicad_autorouter.routing.verify import fitted_copper_violate
    branches = [[(0, 12, 0), (16, 12, 0)]]
    arc0 = [[("arc", 8.0, 12.0, 12.0, 14.0, 16.0, 12.0, 0)]]
    soft = np.zeros((2, 24, 24), dtype=bool)
    soft[0, 13, 12] = True
    assert fitted_copper_violate(branches, arc0, _cost2([(0, 12, 13, 100)]),
                                 soft) == []
    assert fitted_copper_violate(branches, arc0, _cost2([(0, 12, 13, 100)]),
                                 None) != []
    assert fitted_copper_violate(branches, arc0, _cost2([(0, 12, 13, 75)]),
                                 None) == []
    bad_layer = [[("arc", 8.0, 12.0, 12.0, 14.0, 16.0, 12.0, 5)]]
    assert fitted_copper_violate(branches, bad_layer,
                                 _cost2([(0, 12, 13, 100)]), None) != []


@pytest.mark.unit
def test_short_runs_skip_gate_when_unmoved():
    """Untouched short-run stubs pass through even on blocked grids;
    moved ones pay the line gate. Re-gating frozen input copper at
    full corridor vetoes honest router output (s2 VIN b1 tail)."""
    import numpy as np
    from kicad_autorouter.routing.smooth_pass import fit_branch_runs
    branch = [(0, 0, 0), (4, 0, 0),
              (4, 0, 1),
              (5, 1, 1), (6, 0, 1), (7, 0, 1)]
    cost = np.full((2, 24, 24), 100, dtype=np.int32)
    cost[:, :, :] = 0
    cost[0, 0, 0:5] = 100  # hostile row under the layer-0 stub
    out = fit_branch_runs(branch, cost, moved=[])
    assert out is not None
    assert ("via", 4.0, 0.0, 0, 1) in out
    out2 = fit_branch_runs(branch, cost, moved=[0, 1])
    assert out2 is None
