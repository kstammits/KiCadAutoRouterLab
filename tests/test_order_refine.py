"""Order-space refine: several shuffled re-routes, keep the best.

Uses the X-crossing fixture (two diagonal nets that must cross): order
changes which net goes straight and which hops layers, so different
seeds score differently. All tests synthetic + fast (0.5mm grid).
"""

from pathlib import Path

import pytest

import kicad_autorouter.routing.pipeline as pipeline
from kicad_autorouter.board_model import board_model
from kicad_autorouter.io import add_footprint_to_tree
from kicad_autorouter.routing.pipeline import (
    RoutingParams,
    RoutingResult,
    refine_routing,
)
from kicad_autorouter.routing.route_raw import route_raw
from kicad_autorouter.sexpr import parse_file

from .helpers import make_fp

FIXTURES = Path("tests/fixtures")

CORNERS = {
    "XNW": (65.0, 55.0),
    "XNE": (205.0, 55.0),
    "XSW": (65.0, 135.0),
    "XSE": (205.0, 135.0),
}


pytestmark = [pytest.mark.behavioral, pytest.mark.minimal]


def _xcross_model():
    """Minimal fixture + 4 corner resistors wired into crossing X1/X2 nets."""
    pcb_tree = parse_file(FIXTURES / "minimal.kicad_pcb")
    specs = [
        ("XNW", "xcross-nw-uuid-0001", *CORNERS["XNW"], "X1", "STUB_NW"),
        ("XNE", "xcross-ne-uuid-0002", *CORNERS["XNE"], "X2", "STUB_NE"),
        ("XSW", "xcross-sw-uuid-0003", *CORNERS["XSW"], "X2", "STUB_SW"),
        ("XSE", "xcross-se-uuid-0004", *CORNERS["XSE"], "X1", "STUB_SE"),
    ]
    for spec in specs:
        pcb_tree = add_footprint_to_tree(
            pcb_tree,
            make_fp(spec[0], spec[1], spec[2], spec[3], (spec[4], spec[5]),
                    footprint_id="Test:R_0805_XCross"),
            "Test:R_0805_XCross")
    return pcb_tree, board_model(pcb_tree)


def _params(**kw):
    base = dict(grid_resolution_mm=0.5, run_drc=False, refill_zones=False)
    base.update(kw)
    return RoutingParams(**base)


def _winner(candidates):
    """Best candidate by (nets routed, then lowest score)."""
    return max(candidates, key=lambda c: (c["nets_routed"], -c["score"]))


def test_refine_explores_seeds_and_picks_best():
    tree, model = _xcross_model()
    result, _, _ = refine_routing(
        model, ["X1", "X2"], set(), params=_params(refine_seeds=3, refine_seed=7),
        original_pcb_tree=tree)
    # Seed 9 shuffles back to the identity order, so it is skipped silently.
    assert [c["seed"] for c in result.candidates] == [7, 8]
    # Trial 0 runs the input order; later trials permute the tangle group.
    assert result.candidates[0]["order"] == ["X1", "X2"]
    assert result.winner_seed in (7, 8)
    best = _winner(result.candidates)
    assert result.winner_seed == best["seed"]
    assert result.nets_routed + result.nets_failed == 2
    assert result.pcb_tree is not None


def test_refine_deterministic_same_seeds():
    kwargs = dict(net_names=["X1", "X2"], protected_nets=set(),
                   params=_params(refine_seeds=3, refine_seed=42))
    tree_a, model_a = _xcross_model()
    tree_b, model_b = _xcross_model()
    ra, _, _ = refine_routing(model_a, original_pcb_tree=tree_a, **kwargs)
    rb, _, _ = refine_routing(model_b, original_pcb_tree=tree_b, **kwargs)
    assert ra.winner_seed == rb.winner_seed
    assert [(c["seed"], c["nets_routed"], c["score"]) for c in ra.candidates] == \
           [(c["seed"], c["nets_routed"], c["score"]) for c in rb.candidates]
    assert (ra.tracks_added, ra.vias_added) == (rb.tracks_added, rb.vias_added)


def test_refine_never_worse_than_current():
    tree, model = _xcross_model()
    result, _, _ = refine_routing(
        model, ["X1", "X2"], set(), params=_params(refine_seeds=3, refine_seed=1),
        original_pcb_tree=tree)
    winner = next(c for c in result.candidates if c["seed"] == result.winner_seed)
    if result.winner_seed != -1:
        assert result.nets_routed == winner["nets_routed"]
    for c in result.candidates:
        if c["seed"] == result.winner_seed:
            continue
        assert (winner["nets_routed"], -winner["score"]) >= \
               (c["nets_routed"], -c["score"])


def test_refine_keeps_current_when_all_trials_fail():
    tree, model = _xcross_model()
    result, cost_grid, routing_grid = refine_routing(
        model, ["X1", "X2"], set(),
        params=_params(refine_seeds=2, refine_seed=0, max_expansions_per_net=1),
        original_pcb_tree=tree)
    assert result.winner_seed == -1
    assert result.tracks_added == 0 and result.vias_added == 0
    # Relay: trial 0 fails every net, so trial 1's failed-first order is
    # the identity order again — dedup skips the provably-identical
    # re-route (routing is deterministic per order on a fresh grid).
    assert len(result.candidates) == 1
    assert result.candidates[0]["nets_routed"] == 0
    assert cost_grid is None and routing_grid is None


def test_refine_refuses_protected_and_overcap():
    tree, model = _xcross_model()
    result, _, _ = refine_routing(
        model, ["X1", "X2"], {"X1"},
        params=_params(refine_seeds=2, refine_seed=0),
        original_pcb_tree=tree)
    assert result.failed_reasons["X1"].startswith("protected")
    # The refusal set rides on the result so adoption can carry the
    # refused nets' incoming copper instead of destroying it.
    assert result.refused == {"X1": result.failed_reasons["X1"]}
    # X2's diagonal used to die at the emit gate: the keep rule kinked a
    # walkable chord into foreign 0805 copper (smoother-manufactured trip).
    # Keep-cut kinks are walkability-gated now, so X2 routes cleanly alone
    # (verified DRC-clean outside this test) — the gate still guards real
    # touches, it just no longer fires on manufactured geometry.
    assert result.nets_routed == 1
    assert result.tracks_added > 0
    assert result.pcb_tree is not None
    _, model_probe = _xcross_model()
    raw, _, _ = route_raw(model_probe, ["X2"], set(),
                          params=_params(refine_seeds=2, refine_seed=0))
    assert raw.nets_routed == 1
    assert "X2" not in raw.ripup.net_failures
    # Single attempt, no retry burn (deterministic success first try).
    assert raw.ripup.attempts["X2"] == 0

    result2, cost_grid2, routing_grid2 = refine_routing(
        model, ["X1", "X2"], set(),
        params=_params(refine_seeds=2, refine_seed=0, max_terminals_per_net=1))
    assert set(result2.failed_reasons) == {"X1", "X2"}
    assert all("over max_terminals_per_net" in r
               for r in result2.failed_reasons.values())
    assert set(result2.refused) == {"X1", "X2"}
    assert all("over max_terminals_per_net" in r
               for r in result2.refused.values())
    # Nothing routed, nothing committed: grids pass through untouched.
    assert cost_grid2 is None and routing_grid2 is None


def test_refine_cancel_keeps_current():
    _, model = _xcross_model()
    calls = {"n": 0}

    def _cancel():
        calls["n"] += 1
        return True

    result, cost_grid, routing_grid = refine_routing(
        model, ["X1", "X2"], set(),
        params=_params(refine_seeds=3, refine_seed=0),
        should_cancel=_cancel)
    assert result.cancelled
    assert result.winner_seed == -1
    assert result.tracks_added == 0 and result.vias_added == 0
    assert cost_grid is None and routing_grid is None
    assert calls["n"] >= 1


def test_split_route_raw_finish_matches_route_nets():
    """Stage split guard: route_nets == finish_routes(route_raw(...))."""
    from kicad_autorouter.routing.pipeline import finish_routes, route_raw
    from kicad_autorouter.sexpr import to_sexpr
    tree, model = _xcross_model()
    kw = dict(net_names=["X1", "X2"], protected_nets=set(),
               params=_params(), original_pcb_tree=tree)
    r1, _, _ = pipeline.route_nets(model, **kw)
    raw, _, _ = route_raw(model, **kw)
    r2, _, _ = finish_routes(raw, _params())
    assert to_sexpr(r1.pcb_tree) == to_sexpr(r2.pcb_tree)
    for field in ("tracks_added", "vias_added", "nets_routed", "nets_failed",
                  "total_wire_mm", "expansions", "stitch_vias_added",
                  "stitch_tracks_added", "arcs_added", "fanout_vias_added",
                  "gnd_islands_before", "gnd_islands_after", "gnd_stripped"):
        assert getattr(r1, field) == getattr(r2, field), field
