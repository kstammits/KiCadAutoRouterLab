"""Routed-net connectivity: one net, one copper component.

A routed multi-terminal net must be a single copper trace within the
board. Search success plus clean gates do not guarantee it — a viajog
repull splice once dropped a via-landing waypoint, splitting tube +12V
into C11/C12 islands with kicad DRC silent. These tests pin the splice
(the root cause) and the exact-geometry island audit (the teeth).
"""

import pytest

from types import SimpleNamespace

from kicad_autorouter.board_model.model import (
    BoardRegion, Footprint, NetConnection, Pad, Point, Track, Via,
)
from kicad_autorouter.routing.verify import (
    net_copper_islands, net_shorts, pad_region_groups,
)
from kicad_autorouter.routing.smooth_pass import attachment_pins
from kicad_autorouter.routing.viajog import _splice_repull


pytestmark = pytest.mark.behavioral


def _pad(ref, num, x, y, net="X1", layer="F.Cu", pad_type="smd",
         size=(1.0, 1.0), drill=0.0):
    return Footprint(
        ref=ref, footprint_id="test:fp", layer=layer,
        x_mm=x, y_mm=y, angle_deg=0.0,
        pads=(Pad(number=num, net_name=net,
                  position=Point(x, y), size_mm=size,
                  shape="rect", angle_deg=0.0, pad_type=pad_type,
                  drill_mm=drill,
                  layers=(layer,) if pad_type == "smd" else
                  ("F.Cu", "B.Cu")),),
    )


def _model(tracks=(), vias=(), footprints=(), arcs=()):
    return SimpleNamespace(
        tracks=tuple(tracks), arcs=tuple(arcs), vias=tuple(vias),
        footprints=tuple(footprints),
        copper_layers=("F.Cu", "B.Cu"), zones=(),
        nets={"X1": [None, None]},
    )


def _track(x1, y1, x2, y2, layer="F.Cu", net="X1"):
    return Track(start=Point(x1, y1), end=Point(x2, y2),
                 width_mm=0.25, layer=layer, net_name=net)


def _islands(model, net="X1", extra=()):
    return net_copper_islands(model, net, extra_connectors=extra)


def _pads_of(islands):
    return [{m[1] + "." + str(m[2]) for m in isl if m[0] == "pad"}
            for isl in islands]


def test_connected_line_is_one_island():
    m = _model(
        tracks=[_track(0, 0, 10, 0)],
        footprints=[_pad("R1", "1", 0, 0), _pad("R2", "1", 10, 0)])
    islands = _islands(m)
    assert len(islands) == 1
    assert _pads_of(islands) == [{"R1.1", "R2.1"}]


def test_split_net_reports_two_islands():
    m = _model(
        tracks=[_track(0, 0, 4, 0), _track(6, 0, 10, 0)],
        footprints=[_pad("R1", "1", 0, 0), _pad("R2", "1", 10, 0)])
    islands = _islands(m)
    assert len(islands) == 2
    assert sorted(map(sorted, _pads_of(islands))) == [["R1.1"], ["R2.1"]]


def test_via_stitches_layers():
    m = _model(
        tracks=[_track(0, 0, 5, 0, "F.Cu"),
                _track(5, 0, 10, 0, "B.Cu")],
        vias=[Via(position=Point(5, 0), size_mm=0.8, drill_mm=0.4,
                  layers=("F.Cu", "B.Cu"), net_name="X1")],
        footprints=[_pad("R1", "1", 0, 0),
                    _pad("R2", "1", 10, 0, layer="B.Cu")])
    assert len(_islands(m)) == 1


def test_smd_pad_does_not_bridge_layers():
    # F.Cu track straight over a B.Cu SMD pad: still an open.
    m = _model(
        tracks=[_track(0, 0, 10, 0, "F.Cu")],
        footprints=[_pad("R1", "1", 5, 0, layer="B.Cu")])
    assert len(_islands(m)) == 2


def test_plated_barrel_bridges_layers():
    m = _model(
        tracks=[_track(0, 0, 5, 0, "F.Cu"),
                _track(5, 0, 10, 0, "B.Cu")],
        footprints=[_pad("J1", "1", 5, 0, pad_type="thru_hole",
                         drill=0.4, size=(1.5, 1.5))])
    assert len(_islands(m)) == 1


def test_npth_bore_does_not_bridge_layers():
    m = _model(
        tracks=[_track(0, 0, 5, 0, "F.Cu"),
                _track(5, 0, 10, 0, "B.Cu")],
        footprints=[_pad("H1", "1", 5, 0, pad_type="np_thru_hole",
                         drill=0.4, size=(1.5, 1.5))])
    assert len(_islands(m)) == 2


def test_untouched_pad_is_its_own_island():
    m = _model(
        tracks=[_track(0, 0, 4, 0)],
        footprints=[_pad("R1", "1", 0, 0), _pad("R2", "1", 10, 0)])
    islands = _islands(m)
    assert len(islands) == 2
    assert sorted(map(sorted, _pads_of(islands))) == [["R1.1"], ["R2.1"]]


def test_zone_outline_joins_as_connector():
    outline = [(-1, -1), (8, -1), (8, 1), (-1, 1)]
    m = _model(tracks=[_track(0, 0, 2, 0), _track(5, 0, 7, 0)])
    assert len(_islands(m)) == 2
    assert len(_islands(m, extra=[outline])) == 1


def test_off_center_via_landing_still_connects():
    # 0.5mm track ending 0.15mm off a r0.4 via center: copper
    # overlaps (centerline distance alone would report an open).
    m = _model(
        tracks=[_track(0, 0, 5, 0.15)],
        vias=[Via(position=Point(5.4, 0), size_mm=0.8, drill_mm=0.4,
                  layers=("F.Cu", "B.Cu"), net_name="X1")],
        footprints=[_pad("R1", "1", 0, 0)])
    assert len(_islands(m)) == 1


def test_out_of_reach_gap_stays_split():
    # Same geometry 2mm farther out: copper truly does not touch.
    m = _model(
        tracks=[_track(0, 0, 3, 0.15)],
        vias=[Via(position=Point(5.4, 0), size_mm=0.8, drill_mm=0.4,
                  layers=("F.Cu", "B.Cu"), net_name="X1")],
        footprints=[_pad("R1", "1", 0, 0)])
    assert len(_islands(m)) == 2


def test_empty_net_yields_single_empty_component():
    assert _islands(_model()) == [[]]


def test_pad_region_groups_split_by_polygon():
    west = BoardRegion(uuid="w", polygon=(
        Point(0, 0), Point(10, 0), Point(10, 10), Point(0, 10),
        Point(0, 0)), bbox=(0, 10, 0, 10))
    east = BoardRegion(uuid="e", polygon=(
        Point(20, 0), Point(30, 0), Point(30, 10), Point(20, 10),
        Point(20, 0)), bbox=(20, 30, 0, 10))
    fps = (
        _pad("R1", "1", 5, 5), _pad("R2", "1", 6, 5),
        _pad("R3", "1", 25, 5),
    )
    m = SimpleNamespace(
        tracks=(), arcs=(), vias=(), footprints=fps,
        copper_layers=("F.Cu", "B.Cu"), zones=(),
        board_regions=(west, east),
        nets={"X1": [NetConnection(ref="R1", pad_number="1"),
                     NetConnection(ref="R2", pad_number="1"),
                     NetConnection(ref="R3", pad_number="1")]},
        by_ref={f.ref: f for f in fps},
    )
    groups = pad_region_groups(m, "X1")
    assert sorted(groups[0]) == [("R1", "1"), ("R2", "1")]
    assert groups[1] == [("R3", "1")]


def test_pad_region_groups_outside_own_group():
    m = SimpleNamespace(
        tracks=(), arcs=(), vias=(),
        footprints=[_pad("R1", "1", 50, 50)],
        copper_layers=("F.Cu", "B.Cu"), zones=(),
        board_regions=(BoardRegion(
            uuid="w", polygon=(Point(0, 0), Point(10, 0),
                               Point(10, 10), Point(0, 10),
                               Point(0, 0)),
            bbox=(0, 10, 0, 10)),),
        nets={"X1": [NetConnection(ref="R1", pad_number="1")]},
        by_ref={"R1": _pad("R1", "1", 50, 50)},
    )
    assert pad_region_groups(m, "X1") == {-1: [("R1", "1")]}


def test_pad_region_groups_no_regions_single_group():
    m = SimpleNamespace(
        tracks=(), arcs=(), vias=(), footprints=(),
        copper_layers=("F.Cu", "B.Cu"), zones=(),
        nets={"X1": [NetConnection(ref="R1", pad_number="1")]},
        by_ref={},
    )
    assert pad_region_groups(m, "X1") == {0: [("R1", "1")]}


def test_tree_touch_same_layer_overlap():
    m = _model(
        tracks=[_track(0, 0, 10, 0, net="X1"),
                _track(5, -1, 5, 1, net="Y2")],
        footprints=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 30,
                                                net="Y2")],
    )
    m.nets = {"X1": [None, None], "Y2": [None, None]}
    assert net_shorts(m, "X1") == ["Y2"]
    assert net_shorts(m, "Y2") == ["X1"]


def test_tree_touch_respects_layers():
    m = _model(
        tracks=[_track(0, 0, 10, 0, layer="F.Cu", net="X1"),
                _track(5, -1, 5, 1, layer="B.Cu", net="Y2")],
        footprints=[_pad("R1", "1", 0, 0), _pad("R2", "1", 30, 30,
                                                net="Y2")],
    )
    m.nets = {"X1": [None, None], "Y2": [None, None]}
    assert net_shorts(m, "X1") == []
    assert net_shorts(m, "Y2") == []


@pytest.mark.unit
def test_attachment_pins_t_junction_waypoint():
    # b2 ends at (10, 5), leaning on b1's interior waypoint (10, 6):
    # the interior cell must pin so no sweep spans it.
    b1 = [(0, 6, 0), (10, 6, 0), (20, 6, 0)]
    b2 = [(10, 0, 0), (10, 5, 0)]
    pins = attachment_pins([b1, b2])
    assert (10, 6) in pins
    assert (10, 5) in pins


@pytest.mark.unit
def test_attachment_pins_ignore_distant_branches():
    b1 = [(0, 0, 0), (50, 0, 0)]
    b2 = [(0, 50, 1), (50, 50, 1)]
    pins = attachment_pins([b1, b2])
    assert pins == {(0, 0), (50, 0), (0, 50), (50, 50)}


@pytest.mark.unit
def test_attachment_pins_plus12_c11_c12_joint():
    # Seed-5 shape: b16 ends at (1016, 745) while b13 runs through the
    # adjacent (1016, 746). The joint cell must pin so the fit cannot
    # span it and leave b16's stub in air.
    b13 = [(1044, 735, 1), (1016, 746, 1), (1018, 759, 1), (996, 763, 1)]
    b16 = [(1045, 615, 1), (1016, 745, 1)]
    pins = attachment_pins([b13, b16])
    assert (1016, 746) in pins
    assert (1016, 745) in pins


def test_splice_repull_keeps_window_start_via_landing():
    # The +12V shape: repull window starts on a via landing; the old
    # splice dropped branch[ws], jumping layers with no via cell.
    branch = [(895, 247, 0), (895, 247, 1), (897, 244, 1),
              (897, 244, 0), (908, 162, 0), (908, 162, 1),
              (912, 158, 1)]
    win = [(897, 244, 0), (908, 162, 0)]
    out = _splice_repull(branch, 3, 4, win)
    assert (897, 244, 0) in out
    assert out[0] == (895, 247, 0) and out[-1] == (912, 158, 1)
    # No cross-layer teleport: every layer change shares its cell.
    for a, b in zip(out, out[1:]):
        if a[2] != b[2]:
            assert (a[0], a[1]) == (b[0], b[1])


def test_splice_repull_zero_start_unchanged():
    branch = [(0, 0, 0), (5, 0, 0), (9, 4, 0)]
    win = [(0, 0, 0), (4, 1, 0), (9, 4, 0)]
    out = _splice_repull(branch, 0, 2, win)
    assert out[0] == (0, 0, 0) and out[-1] == (9, 4, 0)


def test_emitted_segs_mirrors_emitter_when_pieces_present():
    # Phantom-copper fix: when fitted pieces exist for a branch, the
    # emitter draws pieces and never chords. The old _emitted_segs
    # yielded both, so exact-geometry gates measured copper the tree
    # never contains.
    from kicad_autorouter.routing.verify import _emitted_segs
    branches = [[(0, 0, 0), (12, 0, 0)]]
    pieces = [[("seg", 0, 5, 12, 5, 0)]]
    segs = list(_emitted_segs(branches, pieces))
    assert segs == [(0, 5, 12, 5, 0)]
    # No pieces: chords are the copper.
    assert list(_emitted_segs(branches, [])) == [(0, 0, 12, 0, 0)]
    assert list(_emitted_segs(branches, [[]])) == [(0, 0, 12, 0, 0)]


def test_adopt_shove_fixes_carries_net_routes_without_mocks():
    # Copper in the tree with no net_routes entry blinds shaping,
    # census, and the connectivity audit (tube +12V routed but
    # invisible downstream). Direct contract, no route_nets mocks.
    from kicad_autorouter.routing.retry import _adopt_shove_fixes
    from kicad_autorouter.routing.pipeline import RoutingResult
    from kicad_autorouter.routing.shove_evict import ShoveReport
    base = RoutingResult(
        tracks_added=0, vias_added=0, nets_routed=0, nets_failed=1,
        drc_clean=False, drc_violations=0, pcb_tree=object(),
        failed_reasons={"S": "no path"},
        net_routes={"A": "ra"},
    )
    rep = ShoveReport(net="S", routed=True, reason="gap repair")
    rep.route = "rb-solo"
    out = _adopt_shove_fixes(base, object(), {"S": rep})
    assert out.net_routes["S"] == "rb-solo"
    assert out.net_routes["A"] == "ra"
    assert out.nets_routed == 1
    assert out.failed_reasons == {}


def test_audit_routed_tree_flags_split_and_short():
    # One shared helper serves route output and shaped copper: a net
    # split across pads fails connectivity, a net touching foreign
    # copper fails shorts, clean nets pass both.
    from kicad_autorouter.routing.verify import audit_routed_tree

    west = BoardRegion(uuid="w", polygon=(
        Point(0, 0), Point(10, 0), Point(10, 10), Point(0, 10),
        Point(0, 0)), bbox=(0, 10, 0, 10))
    fps = (_pad("R1", "1", 5, 5, net="X1"),
           _pad("R2", "1", 8, 5, net="X1"),
           _pad("R3", "1", 25, 5, net="Y2"))

    def tree_with(tracks):
        return SimpleNamespace(
            tracks=tuple(tracks), arcs=(), vias=(), footprints=fps,
            copper_layers=("F.Cu", "B.Cu"), zones=(),
            board_regions=(west,),
            nets={"X1": [NetConnection(ref="R1", pad_number="1"),
                         NetConnection(ref="R2", pad_number="1")],
                  "Y2": [NetConnection(ref="R3", pad_number="1")]},
            by_ref={f.ref: f for f in fps},
        )

    # Split: R1/R2 share region 0 but no copper joins them.
    out = audit_routed_tree(tree_with([]), {"X1": object()})
    assert set(out["connectivity_splits"]) == {"X1"}
    assert out["copper_shorts"] == {}

    # Joined: one track covers both pads.
    out = audit_routed_tree(
        tree_with([_track(5, 5, 8, 5, net="X1")]), {"X1": object()})
    assert out["connectivity_splits"] == {}
    assert out["copper_shorts"] == {}

    # Short: X1 track crossing the Y2 pad copper on the same layer.
    out = audit_routed_tree(
        tree_with([_track(20, 5, 30, 5, net="X1")]),
        {"X1": object(), "Y2": object()})
    assert out["copper_shorts"]["X1"] == {"touches": ["Y2"]}
    assert "X1" in out["failed_reasons"]


def test_commit_shaped_copper_reverts_split_net():
    # Shaping backstop: corrupted new copper for S (first half of the
    # branch only — B pad left in air) must revert to incoming routes
    # and tree instead of shipping a split.
    from dataclasses import replace as _replace
    from tests._shove_boards import easy_board, shove_params
    from kicad_autorouter.routing.flow import run_product_flow
    from kicad_autorouter.routing.verify import (
        audit_routed_tree, commit_shaped_copper)
    model, tree = easy_board()
    params = shove_params()
    result, _, grid, _ = run_product_flow(
        model, tree, ["S"], set(), params,
        polish=False, use_recovery=False)
    assert result.nets_routed == 1
    stored = dict(result.net_routes)
    cur = stored["S"]
    branches = [list(b) for b in cur.branches]
    assert branches and len(branches[0]) >= 2
    cut = _replace(cur, branches=(tuple(branches[0][:1]),),
                   arc_pieces=())
    assert audit_routed_tree(result.pcb_tree, stored)["failed_reasons"] == {}
    common = dict(net_class_widths=dict(result.width_map or {}),
                  default_width_mm=params.track_width_mm,
                  power_width_mm=params.power_width_mm,
                  via_size_mm=params.via_size_mm,
                  via_drill_mm=params.via_drill_mm,
                  tht_sites={}, extra_power=())
    new_tree, kept, reverted = commit_shaped_copper(
        result.pcb_tree, stored, {"S": cut}, ["S"], common, grid)
    assert reverted == ["S"]
    assert kept == []
    assert audit_routed_tree(new_tree, stored)["failed_reasons"] == {}


def test_product_flow_signoff_keys_present_and_clean_on_easy_board():
    # The flow.py connectivity/copper-short sign-offs are new behavior
    # with no committed test: a clean real route must expose the keys
    # and not false-positive.
    from tests._shove_boards import easy_board, shove_params
    from kicad_autorouter.routing.flow import run_product_flow
    model, tree = easy_board()
    params = shove_params()
    result, _, _, info = run_product_flow(
        model, tree, ["S"], set(), params,
        polish=False, use_recovery=False)
    assert result.nets_routed == 1
    assert info["connectivity_splits"] == {}
    assert info["copper_shorts"] == {}
    # Every routed net must be one copper island on the final tree.
    from kicad_autorouter.board_model import board_model as _bm
    audit = _bm(result.pcb_tree)
    for net in (result.net_routes or {}):
        islands = net_copper_islands(audit, net)
        assert len(islands) == 1, f"{net} split: {islands}"
