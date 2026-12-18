"""Straightaway merge: grid-quantized straight runs ship as long chords.

Contract (ADR 0016): measure emitted copper. A net routed as a straight
multi-pad run must ship as a small number of long chords, not the
grid-resolution ladder the router emits — the human-scale merge in
:func:`apply_routes_to_tree` collapses it. The ship must stay connected
(one island), short-free, and the merged chords must keep the run's
end-to-end span.
"""

import math

import pytest


pytestmark = pytest.mark.behavioral

from dataclasses import replace

from kicad_autorouter.board_model import NetConnection, board_model
from kicad_autorouter.routing.flow import run_product_flow
from kicad_autorouter.routing.verify import net_copper_islands, net_shorts

from ._shove_boards import shove_params as _params, tree_for
from .helpers import make_fp
from .test_pour import _board


def _straight_board(xs):
    fps = [make_fp(f"P{i}", f"u-p{i}", x, 6.0, ("S",), hw=0.25, hh=0.25)
           for i, x in enumerate(xs)]
    model = _board(fps=fps, edge=25.0)
    nets = {"S": tuple(NetConnection(f"P{i}", "1") for i in range(len(xs)))}
    model = replace(model, nets=nets)
    tree = tree_for(model, [(fp, "Test:R_0805") for fp in fps])
    return model, tree


def _net_tracks(model, net):
    return [t for t in model.tracks if t.net_name == net]


def _len(t):
    return math.hypot(t.end.x_mm - t.start.x_mm, t.end.y_mm - t.start.y_mm)


def test_straight_run_ships_as_long_chords():
    xs = [3.0, 9.0, 15.0, 21.0]
    model, tree = _straight_board(xs)
    result, _, _, _ = run_product_flow(model, tree, ["S"], set(), _params())
    shipped = board_model(result.pcb_tree)
    segs = sorted((_len(t) for t in _net_tracks(shipped, "S")), reverse=True)
    span = xs[-1] - xs[0]
    # The run must collapse to a handful of chords, the longest spanning
    # most of the straightaway (not the 0.2 mm grid ladder it routed as).
    assert segs[0] >= 0.8 * span, f"no long chord: {segs}"
    assert len(segs) <= 6, f"run stayed a ladder: {segs}"


def test_merged_run_stays_connected_and_clean():
    xs = [3.0, 9.0, 15.0, 21.0]
    model, tree = _straight_board(xs)
    result, _, _, _ = run_product_flow(model, tree, ["S"], set(), _params())
    shipped = board_model(result.pcb_tree)
    islands = net_copper_islands(shipped, "S")
    pads = {m[1] + "." + str(m[2]) for isl in islands for m in isl
            if m[0] == "pad"}
    assert len(islands) == 1, "merge split the net"
    assert pads == {f"P{i}.1" for i in range(len(xs))}, "merge orphaned a pad"
    assert net_shorts(shipped, "S") == []


def test_good_copper_minimal_board():
    # Full "good copper" contract on a minimal synthetic straightaway:
    # long chords, one island, no shorts, all pads landed, curve floor.
    xs = [2.0, 7.0, 12.0, 17.0]
    model, tree = _straight_board(xs)
    result, _, _, info = run_product_flow(model, tree, ["S"], set(), _params())
    assert result.nets_failed == 0, result.failed_reasons
    assert not info.get("connectivity_splits"), info.get("connectivity_splits")
    assert not [n for n, s in (info.get("copper_shorts") or {}).items() if s]
    shipped = board_model(result.pcb_tree)
    # Curve floor: no shipped fillet arc below 1 mm.
    for a in shipped.arcs:
        p0 = (a.start.x_mm, a.start.y_mm)
        p1 = (a.mid.x_mm, a.mid.y_mm)
        p2 = (a.end.x_mm, a.end.y_mm)
        d = lambda x, y: math.hypot(y[0] - x[0], y[1] - x[1])
        ar = abs((p1[0] - p0[0]) * (p2[1] - p0[1])
                 - (p2[0] - p0[0]) * (p1[1] - p0[1]))
        if ar <= 1e-9:
            continue
        r = d(p0, p1) * d(p1, p2) * d(p0, p2) / (2 * ar)
        assert r >= 1.0 - 1e-9, f"sub-floor arc: {round(r, 3)}"
    # Long chords, not a grid ladder.
    segs = sorted((_len(t) for t in _net_tracks(shipped, "S")), reverse=True)
    span = xs[-1] - xs[0]
    assert segs and segs[0] >= 0.8 * span, f"no long chord: {segs}"
    assert sum(1 for L in segs if L < 0.5) <= 2, f"grid ladder remains: {segs}"
    # Single island, all pads landed.
    islands = net_copper_islands(shipped, "S")
    pads = {m[1] + "." + str(m[2]) for isl in islands for m in isl
            if m[0] == "pad"}
    assert len(islands) == 1, "good copper split the net"
    assert pads == {f"P{i}.1" for i in range(len(xs))}, "good copper orphaned a pad"


@pytest.mark.needs_cli
@pytest.mark.slow
def test_post_merge_refill_and_drc_stays_clean():
    # Shipped copper must be re-poured by the kicad engine and kicad-cli
    # DRC-clean after the terminal straightaway merge. The merge re-emits
    # copper (stale pours) and runs after finish_routes' refill+DRC, so the
    # product flow re-fills pours then re-runs DRC before sign-off.
    xs = [2.0, 7.0, 12.0, 17.0]
    model, tree = _straight_board(xs)
    params = _params(refill_zones=True, run_drc=True)
    result, _, _, info = run_product_flow(model, tree, ["S"], set(), params)
    assert result.refill_zones_done is True, "pour must be re-filled after merge"
    assert result.drc_clean is True, f"post-merge DRC not clean: {result.drc_violations}"
    shipped = board_model(result.pcb_tree)
    islands = net_copper_islands(shipped, "S")
    pads = {m[1] + "." + str(m[2]) for isl in islands for m in isl
            if m[0] == "pad"}
    assert len(islands) == 1
    assert pads == {f"P{i}.1" for i in range(len(xs))}
    assert net_shorts(shipped, "S") == []


@pytest.mark.tube111
def test_real_board_straightaways_collapse_with_clean_audits():
    # The terminal merge on a real board: a routed straightaway ships as a
    # few long chords, the merge never splits/shorts, and the curve floor
    # survives the whole flow.
    from kicad_autorouter.routing.power import identify_power_nets
    from kicad_autorouter.sexpr import parse_file

    model = board_model(parse_file("tests/fixtures/tube111.kicad_pcb"))
    tree = parse_file("tests/fixtures/tube111.kicad_pcb")
    power, ground, extra = identify_power_nets(model, set())
    inp, ing = set(power), set(ground)
    nets = [n for n, c in model.nets.items() if len(c) >= 2]
    nets = ([n for n in nets if n in inp] + [n for n in nets if n in ing]
            + [n for n in nets if n not in inp and n not in ing])
    params = _params()
    result, _, _, info = run_product_flow(model, tree, nets, set(), params)
    # Merge contract (not a routing-quality bar): the terminal merge never
    # splits, shorts, or ships a sub-floor curve.
    assert not info.get("connectivity_splits"), info.get("connectivity_splits")
    assert not [n for n, s in (info.get("copper_shorts") or {}).items() if s]
    shipped = board_model(result.pcb_tree)
    # Curve floor survives: no shipped fillet arc below 1 mm.
    for a in shipped.arcs:
        p0 = (a.start.x_mm, a.start.y_mm)
        p1 = (a.mid.x_mm, a.mid.y_mm)
        p2 = (a.end.x_mm, a.end.y_mm)
        d = lambda x, y: math.hypot(y[0]-x[0], y[1]-x[1])
        ar = abs((p1[0]-p0[0])*(p2[1]-p0[1]) - (p2[0]-p0[0])*(p1[1]-p0[1]))
        if ar <= 1e-9:
            continue
        r = d(p0, p1)*d(p1, p2)*d(p0, p2)/(2*ar)
        assert r >= 1.0 - 1e-9, f"arc below curve floor: {round(r,3)}"
    # A straightaway net collapsed to a few long chords, not a grid ladder
    # (pre-merge C1TubeIn routes as a 17-chord ladder of ~0.2-0.5 mm steps).
    segs = sorted((_len(t) for t in _net_tracks(shipped, "C1TubeIn")),
                  reverse=True)
    assert segs and segs[0] >= 2.5, f"C1TubeIn has no real chord: {segs}"
    ladder = sum(1 for L in segs if L < 0.5)
    assert ladder <= 6, f"C1TubeIn kept a grid ladder: {segs}"
    # ADR-0040: the terminal merge commits on a real board. Pre-fix the
    # via'd nets crashed the emit inside the caller's try/except, so the
    # stage silently shipped nothing on every tube111 seed (report null).
    rep = info.get("straight_merge_report")
    assert rep and rep.get("changed"), rep
