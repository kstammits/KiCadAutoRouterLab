"""Branch A (big-fillet): chain sweeps + pad-entry relax.

Off-path is byte-identical (chain_span_edges=0 / scale=1.0 reproduce
legacy exactly); opt-in flags only add arcs through the same clearance
gate plus a joint-tangent gate (sweeps must meet neighbor stubs within
10 degrees, so no sweep introduces a kink).
"""

import math

import pytest

from kicad_autorouter.routing.biarc import (
    _arc_end_tangents,
    collapse_chain_windows,
    fit_branch_arcs_with_sweeps,
)
from kicad_autorouter.routing.params import RoutingParams

from .helpers import zeros_plane as _clear


def _joint_deg(leg, tangent):
    """Direction break between a neighbor stub and an arc end tangent."""
    cos_a = max(-1.0, min(1.0, leg[0] * tangent[0] + leg[1] * tangent[1]))
    return math.degrees(math.acos(cos_a))


def _s_run():
    # S-turn: two clean 135-degree elbows with roomy legs. The jagged
    # pass leaves it alone (no short leg); the chain pass may span it.
    return [(0, 5, 0), (10, 5, 0), (15, 10, 0), (25, 10, 0)]


@pytest.mark.unit
def test_chain_off_matches_legacy_on_clean_s():
    """chain_span_edges=0 never triggers the chain scan (clean S untouched)."""
    run = _s_run()
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=3.0)
    assert (
        fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1, **kwargs)
        == fit_branch_arcs_with_sweeps(
            run, _clear(60), None, 100, 1, chain_span_edges=0, **kwargs
        )
    )


@pytest.mark.unit
def test_chain_never_spans_single_corner():
    """A lone elbow keeps its tangent fillet: 2-edge windows never chain."""
    run = [(0, 5, 0), (10, 5, 0), (10, 15, 0)]
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=0.6)
    chained = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                          chain_span_edges=4, **kwargs)
    plain = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                        **kwargs)
    assert chained == plain
    assert any(p[0] == "arc" for p in chained)  # tangent fillet owns it


@pytest.mark.unit
def test_chain_on_spans_clean_elbow_pair():
    """Opt-in chain joins the S into broad arc(s) through the same gate."""
    run = _s_run()
    off = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                      max_radius_cells=10.0, min_leg_cells=0.6)
    on = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                     max_radius_cells=10.0, min_leg_cells=0.6,
                                     chain_span_edges=4)
    assert any(p[0] == "arc" for p in on)
    # Chain strictly reduces piece count vs corner-by-corner fillets.
    assert len(on) < len(off)


@pytest.mark.unit
def test_chain_vetoed_by_blockage():
    """A BLOCKED cell on the sweep band (off every leg) kills the chain."""
    import numpy as np

    run = _s_run()
    grid = _clear(60)
    blocked = np.zeros((60, 60), dtype=bool)
    # Arc sample (17.1, 6.5) rides 3.5 cells off every leg: chain-only dirt.
    blocked[7, 17] = True
    on = fit_branch_arcs_with_sweeps(run, grid, None, 100, 1,
                                     blocked_layer=blocked, hard_radius=1,
                                     max_radius_cells=10.0, min_leg_cells=0.6,
                                     chain_span_edges=4)
    off = fit_branch_arcs_with_sweeps(run, grid, None, 100, 1,
                                      blocked_layer=blocked, hard_radius=1,
                                      max_radius_cells=10.0, min_leg_cells=0.6)
    assert on == off  # blockage kills the chain, legacy fillets survive
    assert any(p[0] == "arc" for p in off)


@pytest.mark.unit
def test_chain_never_spans_pinned():
    """A pinned joint inside the S survives the chain scan."""
    run = _s_run()
    on = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                     pinned={(15, 10)},
                                     max_radius_cells=10.0, min_leg_cells=0.6,
                                     chain_span_edges=4)
    flat = [c for p in on for c in
            ([(p[1], p[2]), (p[5], p[6])] if p[0] == "arc"
             else [(p[1], p[2]), (p[3], p[4])])]
    import math
    assert any(math.hypot(c[0] - 15, c[1] - 10) < 1e-9 for c in flat)


@pytest.mark.unit
def test_pad_entry_relax_rounds_terminal_nub():
    """Endpoint-adjacent nub (2.8-cell turning leg) fillets only with relax.

    The middle joint is pinned so the noisy-sweep pass cannot span the
    whole run (it would eat the nub as a jagged step); the test isolates
    the tangent-fillet leg floor at the endpoint-adjacent corner B.
    """
    run = [(0, 5, 0), (10, 5, 0), (12, 7, 0), (12, 17, 0), (22, 17, 0)]
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=3.0,
                  pinned={(12, 7)})
    off = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1, **kwargs)
    # Roomy far corner fillets either way; the terminal nub stays sharp.
    assert sum(p[0] == "arc" for p in off) == 1
    on = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                     end_leg_scale=0.5, **kwargs)
    assert sum(p[0] == "arc" for p in on) == 2
    # Truly interior nub (index 2 of 5, both neighbors roomy) stays sharp:
    # the nub leg touches corners C and D, neither endpoint-adjacent.
    run2 = [(0, 5, 0), (10, 5, 0), (20, 5, 0), (22, 5, 0), (22, 15, 0),
            (32, 15, 0)]
    off2 = fit_branch_arcs_with_sweeps(run2, _clear(60), None, 100, 1, **kwargs)
    on2 = fit_branch_arcs_with_sweeps(run2, _clear(60), None, 100, 1,
                                      end_leg_scale=0.5, **kwargs)
    assert on2 == off2


@pytest.mark.unit
def test_params_round_trip_branch_a():
    """New params survive to_dict/from_dict; unknown span rejected."""
    p = RoutingParams(sweep_chain_span=4, pad_entry_relax=True)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.sweep_chain_span == 4 and q.pad_entry_relax is True
    # Chain stays off by default (byte-identical legacy path); pad
    # relax defaulted True at merge (measured win, zero churn).
    d = RoutingParams()
    assert d.sweep_chain_span == 0 and d.pad_entry_relax is True
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"sweep_chain_span": 999})


@pytest.mark.unit
def test_swoop_scores_chain_improvement():
    """Scorer sees the chain win: fewer sharps, higher arc fraction."""
    from kicad_autorouter.routing.swoop import score_pieces_mm

    run = _s_run()
    off = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                      max_radius_cells=10.0, min_leg_cells=0.6)
    on = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                     max_radius_cells=10.0, min_leg_cells=0.6,
                                     chain_span_edges=4)
    # Pieces are in grid cells; scale to mm like the pipeline does.
    sc_off = score_pieces_mm([("seg", *(c * 0.1 for c in p[1:5]), p[5]) if p[0] == "seg"
                              else ("arc", *(c * 0.1 for c in p[1:7]), p[7]) for p in off])
    sc_on = score_pieces_mm([("seg", *(c * 0.1 for c in p[1:5]), p[5]) if p[0] == "seg"
                             else ("arc", *(c * 0.1 for c in p[1:7]), p[7]) for p in on])
    assert sc_on["sharp_joints"] <= sc_off["sharp_joints"]
    assert sc_on["arc_fraction"] >= sc_off["arc_fraction"]


def _gentle_lead_run():
    # Gentle S with straight lead-ins on a 100-cell plane. Window
    # 1..4 is clean (legs ~10 vs chord ~30) so the noisy pass skips it;
    # the chain pass may take it through the joint gate.
    return [(10.0, 20.0), (20.0, 20.0), (30.0, 20.0),
            (40.0, 22.0), (50.0, 22.0), (60.0, 22.0)]


def _sharp_lead_run():
    # Same skeleton with a sharp middle: the circumcircle exits ~30
    # degrees off the outgoing stub, so the joint gate must refuse it.
    return [(10.0, 20.0), (20.0, 20.0), (30.0, 20.0),
            (35.0, 25.0), (45.0, 25.0), (55.0, 25.0)]


@pytest.mark.unit
def test_chain_gate_accepts_gentle_interior():
    """A gentle interior sweep chains, and its joints stay kink-free."""
    pts = _gentle_lead_run()
    out, mid = collapse_chain_windows(list(pts), set(), _clear(100), None,
                                      100, 1, chain_span_edges=6)
    assert mid, "gentle interior window must chain"
    for (a, b), m in mid.items():
        i, j = pts.index(a), pts.index(b)
        t_start, t_end = _arc_end_tangents(a, m, b)
        if i > 0:
            prev = pts[i - 1]
            n = math.hypot(a[0] - prev[0], a[1] - prev[1])
            leg = ((a[0] - prev[0]) / n, (a[1] - prev[1]) / n)
            assert _joint_deg(leg, t_start) <= 10.0
        if j < len(pts) - 1:
            nxt = pts[j + 1]
            n = math.hypot(nxt[0] - b[0], nxt[1] - b[1])
            leg = ((nxt[0] - b[0]) / n, (nxt[1] - b[1]) / n)
            assert _joint_deg(leg, t_end) <= 10.0


@pytest.mark.unit
def test_chain_gate_rejects_sharp_interior():
    """A sharp interior sweep is refused: stubs survive for the fitter."""
    pts = _sharp_lead_run()
    out, mid = collapse_chain_windows(list(pts), set(), _clear(100), None,
                                      100, 1, chain_span_edges=6)
    assert mid == {}
    assert out == pts
    # The gate had something to refuse: the full-span circumcircle exits
    # well off the outgoing stub (the kink the gate exists to prevent).
    t_start, t_end = _arc_end_tangents(pts[1], pts[2], pts[4])
    assert _joint_deg((1.0, 0.0), t_end) > 10.0
