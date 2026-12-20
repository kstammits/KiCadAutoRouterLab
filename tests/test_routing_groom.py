"""Grooming tests: pad-buried trim, pad re-entry shortcut, hairpin shortcut.

The final copper stage must remove electrically void copper (segments
buried in own pads), excursions that leave an own pad and re-enter it,
and near-180-degree doublebacks — without moving legal copper and
without adopting chords that approach foreign copper. Arced branches
and via-anchored runs are never touched.
"""

import pytest

from types import SimpleNamespace

from kicad_autorouter.board_model.model import (
    Footprint, Pad, Point, Via,
)
from kicad_autorouter.routing.groom import groom_branch, groom_routes
from kicad_autorouter.routing.groom import _own_pad_polys, _own_via_discs
from kicad_autorouter.routing.groom import _copper_islands, _own_pad_keys
from kicad_autorouter.routing.groom import _emitted_track_count
from kicad_autorouter.routing.groom import _copper_islands, _own_pad_keys
from kicad_autorouter.routing.groom import _branch_wire_mm, _cells_to_mm
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.router import RouteResult


pytestmark = [pytest.mark.behavioral, pytest.mark.unit]


class _BoardGrid:
    layers = ("F.Cu", "B.Cu")
    origin_mm = (0.0, 0.0)
    resolution_mm = 0.1

    @property
    def layer_to_idx(self):
        return {"F.Cu": 0, "B.Cu": 1}


def _pad(net, x, y, size=(1.0, 1.0), thru=False, ref="U1",
         layer="F.Cu"):
    layers = ("*.Cu",) if thru else (layer,)
    return Footprint(
        ref=ref, footprint_id="test:fp", layer=layer,
        x_mm=x, y_mm=y, angle_deg=0.0,
        pads=(Pad(number="1", net_name=net,
                  position=Point(x, y), size_mm=size,
                  shape="rect", angle_deg=0.0,
                  pad_type="thru_hole" if thru else "smd",
                  drill_mm=0.8 if thru else 0.0, layers=layers),),
    )


def _model(net_pads=(), foreign_pads=(), vias=(), net="X1"):
    fps = tuple(net_pads) + tuple(foreign_pads)
    conns = [SimpleNamespace(ref=fp.ref, pad_number=p.number)
             for fp in net_pads for p in fp.pads]
    return SimpleNamespace(
        footprints=fps,
        vias=tuple(vias),
        copper_layers=("F.Cu", "B.Cu"),
        net_netclass={}, net_classes={},
        nets={net: tuple(conns)} if conns else {},
        by_ref={fp.ref: fp for fp in fps},
        board_regions=(),
    )


def _route(branches, net="X1"):
    flat = []
    for b in branches:
        flat.extend(b)
    return RouteResult(
        path=list(dict.fromkeys(flat)),
        wire_mm=0.0, via_count=0, cost=0.0, success=True,
        branches=tuple(tuple(b) for b in branches),
        arc_pieces=(),
    )


def _half():
    return 0.125


def test_pad_bridged_trunk_cut_vetoed():
    # C1Output shape, aimed straight at _drop_redundant_segments: two
    # branches sharing endpoint K=(100,50,0) (one component), a middle
    # pad covering K and the kink chord into it, ends anchored
    # elsewhere. Dropping the kink chord abandons no pad (both sides
    # still touch the middle pad), shrinks emission (3 tracks -> 2,
    # exposed never up), and passes region checks — yet severs the
    # trunk into two track-disjoint runs with a pad-bridged air gap.
    # Track-track continuity is independent of pad copper, so the
    # trial is vetoed even though the result is DRC-clean either way.
    from shapely.geometry import box
    from kicad_autorouter.routing.groom import (
        _drop_redundant_segments, _track_components)
    grid = _BoardGrid()
    p0 = box(-0.2, 4.8, 0.3, 5.3)
    pm = box(9.4, 4.9, 10.2, 5.7)
    p1 = box(14.8, 4.8, 15.3, 5.3)
    own_pads = {0: [p0, pm, p1], 1: []}
    pad_keys = {(0, 0): ("R1", "1"), (0, 1): ("J10", "7"),
                (0, 2): ("R2", "1")}
    pairs = [([(0, 50, 0), (95, 55, 0), (100, 50, 0)], ()),
             ([(100, 50, 0), (150, 50, 0)], ())]
    assert _track_components([b for b, _ in pairs]) == 1
    out, changed, _veto = _drop_redundant_segments(
        pairs, own_pads, pad_keys, grid, None, "X1", {})
    assert changed is False
    assert _track_components([b for b, _ in out]) == 1
    flat = [tuple(v) for b, _ in out for v in b]
    assert (100, 50, 0) in flat and (95, 55, 0) in flat


def test_hairpin_chord_settles_to_floor():
    # C1TubeIn shape: a 100-degree V whose apex sits outside the
    # middle pad while the straight chord dives through it. The chord
    # margin (0.42 to a foreign pad) sits below the bow's (1.4) yet far
    # above the floor (0.21 rule + 0.1). Legacy no-regression keeps
    # the bow; the floor gate takes the chord.
    grid = _BoardGrid()
    p0 = _pad("X1", 0.05, 5.05, size=(0.5, 0.5), ref="R1")
    pm = _pad("X1", 1.05, 5.15, size=(0.5, 0.5), ref="J10")
    p1 = _pad("X1", 2.05, 5.05, size=(0.5, 0.5), ref="R2")
    pf = _pad("X2", 1.05, 4.45, size=(0.3, 0.3), ref="R9")
    model = _model(net_pads=(p0, pm, p1), foreign_pads=(pf,))
    res = _route([[(0, 50, 0), (10, 62, 0), (20, 50, 0)]], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "groomed"
    assert new_results["X1"].branches == (((0, 50, 0), (20, 50, 0)),)


def test_tee_spoke_lands_grazed_pad():
    # U2-1 shape: a trunk joint parks just outside its own pad while a
    # diagonal only corner-clips through it (overlap below two track
    # widths). The graze is legal but reads as a near-miss, and no
    # deleter can fix a misplaced vertex by deletion — so the pad grows
    # a short tee spoke from the joint into its interior.
    grid = _BoardGrid()
    p0 = _pad("X1", 0.05, 0.55, size=(0.5, 0.5), ref="R1")
    pm = _pad("X1", 1.3, 0.55, size=(0.5, 0.5), ref="J10")
    p1 = _pad("X1", 1.25, 0.95, size=(0.5, 0.5), ref="R2")
    model = _model(net_pads=(p0, pm, p1))
    res = _route([[(0, 5, 0), (9, 5, 0), (12, 9, 0)]], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "groomed"
    assert report["nets"]["X1"]["spokes"] == 1
    out = [tuple(tuple(v) for v in b)
           for b in new_results["X1"].branches]
    assert ((9, 5, 0), (12, 5, 0)) in out


def test_tee_spoke_skips_solid_pad():
    # A trunk diving straight through a pad overlaps it by more than
    # two track widths: already an unmistakable joint, no spoke.
    grid = _BoardGrid()
    p0 = _pad("X1", 0.05, 0.55, size=(0.5, 0.5), ref="R1")
    pm = _pad("X1", 1.05, 0.55, size=(0.5, 0.5), ref="R2")
    model = _model(net_pads=(p0, pm))
    res = _route([[(0, 5, 0), (20, 5, 0)]], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "kept"
    assert new_results["X1"] is res


def test_co_barrel_hop_merge():
    # J1-1 shape: two branches hop through one THT barrel 0.1mm apart.
    # The second branch arrives on F.Cu, hops, and doubles back on B.Cu
    # to a shared joint instead of touching the first branch's F.Cu
    # stub standing in the same barrel. The hop and its double-back
    # stub merge away: the branch re-terminates onto the existing F.Cu
    # vertex, and the load-bearing hop (whose tail carries R2) stays.
    grid = _BoardGrid()
    j1 = _pad("X1", 9.45, 7.45, size=(1.7, 1.7), thru=True, ref="J1")
    r1 = _pad("X1", 8.05, 6.05, size=(0.5, 0.5), thru=True, ref="R1")
    # R3 locks b1's head (exclusive solid contact: the deleter cannot
    # lift the head the way it could a shared-only stub), R2 locks b1's
    # tail solid so no spoke fires there either. Both are single-layer
    # SMD: a thru pad touched on one layer only would read as grazed
    # on the other and invite a spoke of its own.
    r3 = _pad("X1", 9.45, 7.9, size=(0.5, 1.0), ref="R3")
    r2 = _pad("X1", 9.75, 6.95, size=(1.0, 1.0), ref="R2", layer="B.Cu")
    model = _model(net_pads=(j1, r1, r3, r2))
    b1 = [(94, 79, 0), (94, 74, 0), (94, 73, 0), (94, 73, 1),
          (95, 71, 1), (96, 70, 1), (97, 69, 1), (98, 68, 1),
          (99, 67, 1)]
    b2 = [(80, 60, 0), (90, 70, 0), (93, 73, 0),
          (93, 73, 1), (93, 71, 1), (95, 71, 1)]
    res = _route([b1, b2], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "groomed"
    assert report["nets"]["X1"].get("spokes", 0) == 0
    assert report["nets"]["X1"].get("merges", 0) == 1
    out = [tuple(tuple(v) for v in b)
           for b in new_results["X1"].branches]
    # b1 untouched; b2 re-terminated on F.Cu, hop + stub gone.
    assert tuple(tuple(v) for v in b1) in out
    assert ((80, 60, 0), (90, 70, 0), (93, 73, 0), (94, 74, 0)) in out
    # The doubled-back hop is gone; the load-bearing hop (whose tail
    # carries R2/R3) stays — one hop left, not zero.
    hops = [(a, c) for b in out for a, c in zip(b, b[1:])
            if a[2] != c[2] and a[0] == c[0] and a[1] == c[1]]
    assert ((93, 73, 0), (93, 73, 1)) not in hops
    assert ((93, 73, 1), (93, 73, 0)) not in hops
    assert len(hops) == 1


def test_tee_spoke_floor_vetoed():
    # Same graze as the landing test, but foreign copper sits on the
    # spoke path: the spoke would violate the margin floor, so no
    # spoke even though the pad stays grazed.
    grid = _BoardGrid()
    p0 = _pad("X1", 0.05, 0.55, size=(0.5, 0.5), ref="R1")
    pm = _pad("X1", 1.3, 0.55, size=(0.5, 0.5), ref="J10")
    p1 = _pad("X1", 1.25, 0.95, size=(0.5, 0.5), ref="R2")
    pf = _pad("X2", 1.275, 0.55, size=(0.15, 0.2), ref="R9")
    model = _model(net_pads=(p0, pm, p1), foreign_pads=(pf,))
    res = _route([[(0, 5, 0), (9, 5, 0), (12, 9, 0)]], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    out = [tuple(tuple(v) for v in b)
           for b in new_results["X1"].branches]
    assert ((9, 5, 0), (12, 5, 0)) not in out
    assert report["nets"]["X1"].get("spokes", 0) == 0


def _shipped_overlap_free(new_results, name, width_mm):
    # Shipped-copper overlap probe: emit tracks exactly like the
    # router and require no same-layer pair to share copper (exact
    # centerline overlap or touching near-parallel runs).
    from shapely.geometry import LineString
    from kicad_autorouter.routing.output import routes_to_tracks_vias
    res = new_results[name]
    tracks, _vias, _arcs = routes_to_tracks_vias(
        {name: res}, _BoardGrid(), net_class_widths={"X1": width_mm})
    segs = []
    for t in tracks:
        try:
            a = (float(t.start.x_mm), float(t.start.y_mm))
            b = (float(t.end.x_mm), float(t.end.y_mm))
        except (TypeError, ValueError, AttributeError):
            continue
        if a == b:
            continue
        segs.append((t.layer, LineString([a, b])))
    for i in range(len(segs)):
        for j in range(i + 1, len(segs)):
            if segs[i][0] != segs[j][0]:
                continue
            ga, gb = segs[i][1], segs[j][1]
            try:
                inter = ga.intersection(gb)
            except Exception:
                continue
            if inter.is_empty:
                try:
                    if ga.distance(gb) >= float(width_mm):
                        continue
                except Exception:
                    continue
                return False
            try:
                gtype = inter.geom_type
            except Exception:
                continue
            if gtype == "Point":
                continue
            return False
    return True


def test_antiparallel_overlap_collapses():
    # Braided-tangle shape (seed21 -12V 425 vs 436): two branches
    # covering the same vertical run in opposite directions. One copy
    # is electrically void: the overlap collapses, both pads stay
    # touched, wire drops.
    grid = _BoardGrid()
    r1 = _pad("X1", 1.05, 5.05, size=(0.5, 0.5), ref="R1")
    r2 = _pad("X1", 1.05, 5.55, size=(0.5, 0.5), ref="R2")
    model = _model(net_pads=(r1, r2))
    b0 = [(10, 50, 0), (10, 54, 0)]
    b1 = [(10, 55, 0), (10, 51, 0)]
    res = _route([b0, b1], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "groomed"
    assert _shipped_overlap_free(new_results, "X1", 0.25)
    out = [tuple(tuple(v) for v in b)
           for b in new_results["X1"].branches]
    new_wire = sum(_branch_wire_mm(_cells_to_mm(list(b), grid)) for b in out)
    old_wire = sum(_branch_wire_mm(_cells_to_mm(list(b), grid)) for b in (b0, b1))
    assert new_wire < old_wire - 1e-9


def test_offset_parallel_overlap_collapses():
    # Braided-tangle shape (seed21 -12V 426 vs 435): two diagonals one
    # cell apart — centerlines never meet, but 0.25mm copper touches
    # along the run. The redundant copy collapses like an exact overlap.
    grid = _BoardGrid()
    r1 = _pad("X1", 1.65, 3.45, size=(0.5, 0.5), ref="R1")
    r2 = _pad("X1", 2.15, 3.05, size=(0.5, 0.5), ref="R2")
    model = _model(net_pads=(r1, r2))
    b0 = [(16, 34, 0), (20, 30, 0)]
    b1 = [(17, 34, 0), (21, 30, 0)]
    res = _route([b0, b1], net="X1")
    params = RoutingParams()
    new_results, report = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    assert report["nets"]["X1"]["status"] == "groomed"
    assert _shipped_overlap_free(new_results, "X1", 0.25)
    out = [tuple(tuple(v) for v in b)
           for b in new_results["X1"].branches]
    new_wire = sum(_branch_wire_mm(_cells_to_mm(list(b), grid)) for b in out)
    old_wire = sum(_branch_wire_mm(_cells_to_mm(list(b), grid)) for b in (b0, b1))
    assert new_wire < old_wire - 1e-9


def _foreign_line_copper(model):
    """Attach foreign track/arc/keepout stubs to a fixture model."""
    model.tracks = (SimpleNamespace(
        net_name="X2", width_mm=0.25, layer="F.Cu",
        start=Point(4.0, 4.0), end=Point(7.0, 4.0)),)
    model.arcs = (SimpleNamespace(
        net_name="X2", width_mm=0.25, layer="F.Cu",
        start=Point(4.8, 6.6), mid=Point(5.5, 7.0),
        end=Point(6.2, 6.6)),)
    model.keepout_zones = (SimpleNamespace(
        tracks_allowed=False,
        polygon=(Point(6.8, 4.8), Point(7.3, 4.8), Point(7.3, 5.3)),
        layers=("F.Cu",)),)


def test_margin_cache_matches_fresh_build():
    # Exactness bar for _ForeignCopper: pruned, build-order candidate
    # queries reproduce a fresh rebuild's margins bit-for-bit — across
    # pads/vias/keepouts/tracks/arcs, with own-net filtering and
    # multi-segment pruning active.
    from kicad_autorouter.routing.verify import (
        _ForeignCopper, _touch_margin, gate_touch_margin)
    grid = _BoardGrid()
    # An own-net pad sits directly on the path: if the net filter
    # leaks, the margin collapses toward 0, so a positive finite
    # margin proves the filter.
    own = _pad("X1", 5.0, 5.05, size=(0.6, 0.6), ref="R1")
    pf1 = _pad("X2", 5.0, 4.3, size=(0.6, 0.6), ref="R9")
    pf2 = _pad("X2", 5.2, 5.9, size=(0.6, 0.6), ref="R10")
    pf3 = _pad("X2", 4.2, 4.65, size=(0.3, 0.3), ref="R11")
    via = Via(position=Point(6.0, 5.8), size_mm=0.8, drill_mm=0.4,
              layers=("F.Cu",), net_name="X2")
    model = _model(net_pads=(own,), foreign_pads=(pf1, pf2, pf3),
                   vias=(via,))
    _foreign_line_copper(model)
    # Four-segment branch: the first segment scans the whole layer
    # (running min inf), later ones prune against the running min.
    branches = [[(40, 50, 0), (45, 50, 0), (50, 50, 0), (55, 50, 0),
                 (60, 50, 0)]]
    m_fresh = _touch_margin(branches, (), grid, model, "X1", 0.125)
    m_cached = _touch_margin(branches, (), grid, model, "X1", 0.125,
                             obstacles=_ForeignCopper(model, grid))
    assert 0.0 < m_fresh < float("inf")
    assert m_cached == m_fresh
    # The gate's early-exit value depends on scan order (the first new
    # running min under the rule is what returns); build-order
    # candidates must reproduce the fresh tuple exactly. pf3 sits
    # under the 0.2 rule.
    g_fresh = gate_touch_margin(branches, (), grid, model, "X1", 0.125, 0.2)
    g_cached = gate_touch_margin(branches, (), grid, model, "X1", 0.125,
                                 0.2, obstacles=_ForeignCopper(
                                     model, grid, kinds=("pad", "via")))
    assert g_fresh[0] is True
    assert g_cached == g_fresh


def _groom_identity_setup(scenario):
    grid = _BoardGrid()
    params = RoutingParams()
    if scenario == "hairpin":
        p0 = _pad("X1", 0.05, 5.05, size=(0.5, 0.5), ref="R1")
        pm = _pad("X1", 1.05, 5.15, size=(0.5, 0.5), ref="J10")
        p1 = _pad("X1", 2.05, 5.05, size=(0.5, 0.5), ref="R2")
        pf = _pad("X2", 1.05, 4.45, size=(0.3, 0.3), ref="R9")
        model = _model(net_pads=(p0, pm, p1), foreign_pads=(pf,))
        res = _route([[(0, 50, 0), (10, 62, 0), (20, 50, 0)]], net="X1")
    elif scenario == "spoke":
        p0 = _pad("X1", 0.05, 0.55, size=(0.5, 0.5), ref="R1")
        pm = _pad("X1", 1.3, 0.55, size=(0.5, 0.5), ref="J10")
        p1 = _pad("X1", 1.25, 0.95, size=(0.5, 0.5), ref="R2")
        model = _model(net_pads=(p0, pm, p1))
        res = _route([[(0, 5, 0), (9, 5, 0), (12, 9, 0)]], net="X1")
    else:
        j1 = _pad("X1", 9.45, 7.45, size=(1.7, 1.7), thru=True, ref="J1")
        r1 = _pad("X1", 8.05, 6.05, size=(0.5, 0.5), thru=True, ref="R1")
        r3 = _pad("X1", 9.45, 7.9, size=(0.5, 1.0), ref="R3")
        r2 = _pad("X1", 9.75, 6.95, size=(1.0, 1.0), ref="R2", layer="B.Cu")
        model = _model(net_pads=(j1, r1, r3, r2))
        b1 = [(94, 79, 0), (94, 74, 0), (94, 73, 0), (94, 73, 1),
              (95, 71, 1), (96, 70, 1), (97, 69, 1), (98, 68, 1),
              (99, 67, 1)]
        b2 = [(80, 60, 0), (90, 70, 0), (93, 73, 0),
              (93, 73, 1), (93, 71, 1), (95, 71, 1)]
        res = _route([b1, b2], net="X1")
    return model, grid, params, res


@pytest.mark.parametrize("scenario", ["hairpin", "spoke", "merge"])
def test_groom_routes_cache_identity(scenario):
    # The scope-built cache must reproduce the fresh-build groom
    # decisions bit-for-bit: same per-net statuses, same wire counts,
    # same adopted branches — speed never changes adoption.
    from kicad_autorouter.routing.verify import _ForeignCopper
    model, grid, params, res = _groom_identity_setup(scenario)
    results_a, report_a = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"])
    results_b, report_b = groom_routes(
        {"X1": res}, {"X1": 0.25}, model, grid, params, ["X1"],
        obstacles=_ForeignCopper(model, grid))
    assert report_a == report_b
    ra, rb = results_a["X1"], results_b["X1"]
    assert ra.branches == rb.branches
    assert ra.arc_pieces == rb.arc_pieces
    assert ra.wire_mm == rb.wire_mm
    assert report_a["nets"]["X1"]["status"] == "groomed"
