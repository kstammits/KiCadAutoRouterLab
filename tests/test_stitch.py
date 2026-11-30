"""Automatic GND continuity repair: stitching vias + bridge tracks (Phase 2).

- Overlap case: severed F.Cu pour over intact B.Cu pour → one via joining
  the groups, placed on copper on both layers with annulus clearance.
- Bridge case: single-layer sever with a short detour → GND tracks that
  stay clear of foreign copper by width/2 + clearance.
- Nothing to do: unfragmented pour → empty plan.
- Region isolation: panels sharing one file never join across regions.
- Budgets + determinism pins.
"""

import numpy as np
import pytest


pytestmark = pytest.mark.behavioral
from pathlib import Path

from dataclasses import replace

from kicad_autorouter.board_model import (
    BoardRegion,
    Footprint,
    NetConnection,
    Point,
)
from kicad_autorouter.routing.grid import board_to_grid, create_grid_from_model
from kicad_autorouter.routing.pipeline import RoutingParams, route_nets
from kicad_autorouter.routing.pour import gnd_islands, pour_islands
from kicad_autorouter.routing.stitch import (
    _foreign_mask,
    _verify_stitch_via,
    plan_stitches,
)

from .test_gnd_strip import _signal_board, _tree_for
from .test_pour import _board, _rect_zone, _track
from .helpers import make_fp, make_rect_courtyard, make_tht_pad


def _two_layer_severed():
    fp = make_fp("J1", "uuid-j1", 5.0, 15.0, ("GND",), tht=True)
    return _board(
        fps=[fp],
        zones=[_rect_zone("z1", "GND", ("F.Cu",)),
               _rect_zone("z2", "GND", ("B.Cu",))],
        tracks=[_track(20.0, -5.0, 20.0, 35.0, "SIG")],
    )


def _single_layer_severed():
    fp = make_fp("J1", "uuid-j1", 5.0, 6.0, ("GND",), tht=True)
    return _board(
        fps=[fp],
        zones=[_rect_zone("z1", "GND", ("F.Cu",), y1=12.0)],
        tracks=[_track(20.0, -5.0, 20.0, 17.0, "SIG")],
    )


@pytest.mark.unit
class TestStitchVias:
    def test_overlap_sever_gets_one_via(self):
        model = _two_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        assert plan.islands_before == 3
        assert len(plan.vias) == 1
        assert plan.islands_after == 1
        via = plan.vias[0]
        assert via.net_name == "GND"
        assert via.layers == ("F.Cu", "B.Cu")
        assert via.size_mm == pytest.approx(0.8)
        assert via.drill_mm == pytest.approx(0.4)

    def test_via_sits_on_copper_both_layers(self):
        from kicad_autorouter.routing.pour import pour_copper_mask
        model = _two_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        via = plan.vias[0]
        c, r = board_to_grid(grid, via.position.x_mm, via.position.y_mm)
        for layer in ("F.Cu", "B.Cu"):
            copper = pour_copper_mask(model, grid, "GND", layer)
            assert copper[r, c], f"via not on {layer} copper"

    def test_via_annulus_clear_of_foreign(self):
        model = _two_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        via = plan.vias[0]
        # Annulus (size/2 + clearance) must hold no foreign copper/drills.
        for layer in ("F.Cu", "B.Cu"):
            foreign = _foreign_mask(model, grid, "GND", layer, 0.6)
            c, r = board_to_grid(grid, via.position.x_mm, via.position.y_mm)
            H, W = foreign.shape
            rad = 2  # spot-check the via cell + ring
            window = foreign[max(0, r - rad):r + rad + 1, max(0, c - rad):c + rad + 1]
            assert not window.any(), f"foreign copper in via annulus on {layer}"

    def test_unfragmented_board_empty_plan(self):
        model = _board(zones=[_rect_zone("z1", "GND", ("F.Cu",))])
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        assert plan.vias == [] and plan.tracks == []
        assert plan.islands_before == 1
        assert plan.islands_after == 1

    def test_stacked_pours_get_one_stitch(self):
        # Same outline on both layers, no barrels: F and B pours are
        # genuinely disconnected → exactly one stitch via joins them.
        model = _board(zones=[_rect_zone("z1", "GND", ("F.Cu", "B.Cu"))])
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        assert plan.islands_before == 2
        assert len(plan.vias) == 1
        assert plan.islands_after == 1

    def test_max_vias_zero_disables(self):
        model = _two_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid, max_vias=0, max_bridges=0)
        assert plan.vias == [] and plan.tracks == []

    def test_deterministic(self):
        model = _two_layer_severed()
        grid = create_grid_from_model(model)
        a = plan_stitches(model, grid)
        b = plan_stitches(model, grid)
        assert [(v.position.x_mm, v.position.y_mm) for v in a.vias] == \
               [(v.position.x_mm, v.position.y_mm) for v in b.vias]


@pytest.mark.unit
class TestBridgeTracks:
    def test_single_layer_sever_gets_bridge(self):
        model = _single_layer_severed()
        grid = create_grid_from_model(model)
        assert len(pour_islands(model, grid, "GND")["F.Cu"]) == 2
        plan = plan_stitches(model, grid)
        assert plan.vias == []  # no opposite-layer copper to stitch to
        assert len(plan.tracks) > 0
        assert plan.islands_after == 1
        for track in plan.tracks:
            assert track.net_name == "GND"
            assert track.layer == "F.Cu"
            assert track.width_mm == pytest.approx(0.3)

    def test_bridge_clears_foreign_copper(self):
        from kicad_autorouter.routing.grid import grid_to_board
        model = _single_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid, bridge_width_mm=0.5, clearance_mm=0.2)
        # Every bridge cell must clear foreign copper by width/2 + clearance.
        foreign = _foreign_mask(model, grid, "GND", "F.Cu", 0.0)
        res = grid.resolution_mm
        need = int(0.5 / 2 / res + 0.2 / res) + 1
        H, W = foreign.shape
        for track in plan.tracks:
            for end in (track.start, track.end):
                c, r = board_to_grid(grid, end.x_mm, end.y_mm)
                window = foreign[max(0, r - need):r + need + 1,
                                 max(0, c - need):c + need + 1]
                assert not window.any(), f"bridge endpoint too close to foreign @ {end}"

    def test_max_bridges_zero_skips_tracks(self):
        model = _single_layer_severed()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid, max_bridges=0)
        assert plan.tracks == []
        assert plan.islands_after == 2  # joined network + unjoined group


def _borehole_fp(ref, uuid, x, y, drill_mm=3.0):
    """Mounting borehole: net-less through hole (no copper net)."""
    pad = replace(
        make_tht_pad("1", None, drill_mm=drill_mm,
                     size_mm=(drill_mm, drill_mm)),
        position=Point(x, y),
    )
    return Footprint(
        ref=ref, footprint_id="Test:MountingHole", layer="F.Cu",
        x_mm=x, y_mm=y, angle_deg=0.0, pads=(pad,),
        courtyard=make_rect_courtyard(x, y, drill_mm, drill_mm),
        locked=False, uuid=uuid, ghost=False, ghost_attractions=(),
    )


@pytest.mark.unit
class TestVerifyStitchVia:
    def test_rejects_site_near_netless_borehole(self):
        # J3-style: 3mm mounting borehole; a GND stitch via 1.9mm from its
        # center is 0.21mm hole-edge to drill-edge (< 0.25 hole clearance).
        model = _board(
            fps=[_borehole_fp("H1", "uuid-h1", 10.0, 10.0)],
            zones=[_rect_zone("z1", "GND", ("F.Cu", "B.Cu"))],
        )
        grid = create_grid_from_model(model)
        assert not _verify_stitch_via(
            model, grid, "GND", 10.0 + 1.25, 10.0 + 1.45,
            0.8, 0.4, ("F.Cu", "B.Cu"), 0.2,
        )
        assert _verify_stitch_via(
            model, grid, "GND", 20.0, 20.0,
            0.8, 0.4, ("F.Cu", "B.Cu"), 0.2,
        )

    def test_hole_clearance_applies_same_net(self):
        model = _board(
            fps=[make_fp("U1", "uuid-u1", 10.0, 10.0, ("GND", "GND"), tht=True)],
            zones=[_rect_zone("z1", "GND", ("F.Cu", "B.Cu"))],
        )
        grid = create_grid_from_model(model)
        # Via drill inside a same-net pad's drill + hole clearance: holes
        # must never merge, regardless of net.
        assert not _verify_stitch_via(
            model, grid, "GND", 10.0 + 1.0, 10.0,
            0.8, 0.4, ("F.Cu", "B.Cu"), 0.2,
        )

    def test_rejects_site_near_foreign_track(self):
        model = _board(
            zones=[_rect_zone("z1", "GND", ("F.Cu", "B.Cu"))],
            tracks=[_track(10.0, 0.0, 10.0, 30.0, "SIG",
                           layer="F.Cu", width=0.5)],
        )
        grid = create_grid_from_model(model)
        # 0.5mm from a 0.5-wide foreign spine: inside
        # 0.4 (annulus) + 0.2 (clearance) + 0.25 (half width).
        assert not _verify_stitch_via(
            model, grid, "GND", 10.5, 15.0,
            0.8, 0.4, ("F.Cu", "B.Cu"), 0.2,
        )
        assert _verify_stitch_via(
            model, grid, "GND", 25.0, 15.0,
            0.8, 0.4, ("F.Cu", "B.Cu"), 0.2,
        )


@pytest.mark.unit
class TestTinySliverSkipped:
    def _boxed_sliver(self):
        # Closed 2.5mm foreign box on F.Cu carves a ~1mm^2 GND pocket with
        # no pad or via inside: unfed and below the 2mm^2 default.
        x0, y0, s = 20.0, 15.0, 2.5
        box = [
            _track(x0, y0, x0 + s, y0, "SIG", width=0.5),
            _track(x0 + s, y0, x0 + s, y0 + s, "SIG", width=0.5),
            _track(x0 + s, y0 + s, x0, y0 + s, "SIG", width=0.5),
            _track(x0, y0 + s, x0, y0, "SIG", width=0.5),
        ]
        return _board(
            zones=[_rect_zone("z1", "GND", ("F.Cu", "B.Cu"))],
            tracks=box,
        ), (x0, y0, s)

    def test_sliver_gets_no_via(self):
        from kicad_autorouter.routing.pour import pour_islands
        model, (x0, y0, s) = self._boxed_sliver()
        grid = create_grid_from_model(model)
        assert len(pour_islands(model, grid, "GND")["F.Cu"]) >= 2
        plan = plan_stitches(model, grid)
        for via in plan.vias:
            assert not (x0 - 1.0 <= via.position.x_mm <= x0 + s + 1.0
                        and y0 - 1.0 <= via.position.y_mm <= y0 + s + 1.0), (
                f"stitch via in part-less sliver: {via.position}")
        assert plan.islands_after == 1

    def test_sliver_stitched_when_threshold_zero(self):
        # min_island_mm2=0 restores the old behavior: the pocket is joined,
        # proving the filter (not geometry) skips it by default.
        model, (x0, y0, s) = self._boxed_sliver()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid, min_island_mm2=0.0)
        assert any(x0 - 1.0 <= v.position.x_mm <= x0 + s + 1.0
                   and y0 - 1.0 <= v.position.y_mm <= y0 + s + 1.0
                   for v in plan.vias), "expected the pocket to be stitched"


@pytest.mark.unit
class TestRegionIsolation:
    def _two_panels(self):
        # Two disjoint 40x30 panels; panel A severed, panel B intact.
        ra = BoardRegion(
            uuid="ra", polygon=(Point(0, 0), Point(40, 0), Point(40, 30), Point(0, 30)),
            bbox=(0.0, 40.0, 0.0, 30.0),
        )
        rb = BoardRegion(
            uuid="rb",
            polygon=(Point(60, 0), Point(100, 0), Point(100, 30), Point(60, 30)),
            bbox=(60.0, 100.0, 0.0, 30.0),
        )
        za = _rect_zone("za", "GND", ("F.Cu", "B.Cu"))
        zb = _rect_zone(
            "zb", "GND", ("F.Cu", "B.Cu"),
            x0=60.0, y0=0.0, x1=100.0, y1=30.0,
        )
        fa = make_fp("JA", "uuid-ja", 5.0, 15.0, ("GND",), tht=True)
        fb = make_fp("JB", "uuid-jb", 65.0, 15.0, ("GND",), tht=True)
        model = _board(
            fps=[fa, fb], zones=[za, zb],
            tracks=[_track(20.0, -5.0, 20.0, 35.0, "SIG")],
        )
        from dataclasses import replace
        return replace(
            model,
            board_regions=(ra, rb),
            footprint_region={"uuid-ja": 0, "uuid-jb": 1},
        )

    def test_no_cross_region_join(self):
        model = self._two_panels()
        grid = create_grid_from_model(model)
        plan = plan_stitches(model, grid)
        # Panel A repaired internally; panel B untouched; regions never merge.
        for via in plan.vias:
            assert via.position.x_mm < 40.0, f"via leaked across panels: {via.position}"
        for track in plan.tracks:
            for end in (track.start, track.end):
                assert end.x_mm < 40.0, f"bridge leaked across panels: {end}"
        assert plan.islands_after == 2  # one network per panel


class TestCopperEndToEnd:
    """Route-level copper proofs: route + auto-stitch/rebuild on one board.

    (Folded from test_routing_pour.TestEndToEnd, test_gnd_strip
    signal-preservation, and the DCCF stitch writeback below: same
    build-a-board / route / assert-copper contract.)
    """

    @pytest.mark.unit
    def test_route_and_stitch_leaves_one_network(self):
        # Single-layer sever: S routes around the wall end, the split pour
        # gets auto-bridged. (Compact board: keeps A* fast.)
        fa = make_fp("A", "uuid-a", 3.0, 6.0, ("S",), hw=0.25, hh=0.25)
        fb = make_fp("B", "uuid-b", 17.0, 6.0, ("S",), hw=0.25, hh=0.25)
        model = _board(
            fps=[fa, fb],
            zones=[_rect_zone("z1", "GND", ("F.Cu",), x1=20.0, y1=12.0)],
            tracks=[_track(10.0, -2.0, 10.0, 14.0, "X")],
            edge=25.0,
        )
        model = replace(model, nets={
            "S": (NetConnection("A", "1"), NetConnection("B", "1")),
        })
        res, _, grid = route_nets(model, ["S"], set(), params=RoutingParams())
        assert res.nets_routed == 1
        assert res.gnd_islands_before >= 2
        assert res.gnd_islands_after == 1
        assert res.stitch_vias_added + res.stitch_tracks_added >= 1

    @pytest.mark.unit
    def test_signal_routing_preserves_bystander_and_strips_gnd(self):
        from kicad_autorouter.board_model import board_model

        model = _signal_board()
        res, _, _ = route_nets(
            model, ["S"], set(), params=RoutingParams(run_drc=False),
            original_pcb_tree=_tree_for(model),
        )
        assert res.nets_routed == 1
        assert res.gnd_stripped == 1
        final = board_model(res.pcb_tree)
        # Bystander signal copper survives exactly.
        assert [(t.start, t.end, t.net_name) for t in final.tracks if t.net_name == "K"] == \
               [(t.start, t.end, t.net_name) for t in model.tracks if t.net_name == "K"]
        # Foreign wall X survives (never a victim).
        assert any(t.net_name == "X" for t in final.tracks)
        # Old GND via is gone; stitcher rebuilt continuity from scratch.
        assert not any(
            v.net_name == "GND" and v.position.x_mm == pytest.approx(10.0)
            and v.position.y_mm == pytest.approx(6.0)
            for v in final.vias
        )

    @pytest.mark.dccf
    @pytest.mark.slow
    def test_stitch_vias_in_tree_and_reparsed(self):
        """Stitch vias survive writeback and re-parse with their GND net."""
        from dataclasses import replace
        from pathlib import Path

        from kicad_autorouter.board_model import Track, board_model
        from kicad_autorouter.routing.grid import create_grid_from_model
        from kicad_autorouter.routing.pipeline import RoutingParams, route_nets
        from kicad_autorouter.routing.pour import gnd_islands
        from kicad_autorouter.sexpr import parse_file

        tree = parse_file(Path(__file__).parent / "fixtures" / "DCCF.sved.kicad_pcb")
        model = board_model(tree)
        # The post-ab5735a pour is one intact island per layer, so routing a
        # small net never fragments GND and the stitcher is legitimately
        # idle. Sever it artificially with a model-only foreign box in solid
        # panel-2 pour: the enclosed F.Cu island has no barrel union to B.Cu,
        # forcing exactly the overlap-via repair this test exercises. The
        # SEVER tracks never enter the written tree (scaffolding only).
        x0, y0, s = 226.0, 136.0, 8.0
        corners = [(x0, y0), (x0 + s, y0), (x0 + s, y0 + s), (x0, y0 + s)]
        sever = tuple(
            Track(start=Point(*corners[k]), end=Point(*corners[(k + 1) % 4]),
                  width_mm=0.5, layer="F.Cu", net_name="SEVER")
            for k in range(4)
        )
        model = replace(model, tracks=model.tracks + sever)
        islands = gnd_islands(model, create_grid_from_model(model))["F.Cu"]
        assert len(islands) >= 2, (
            "sever box did not fragment GND — fixture drifted, re-site it")
        small = [n for n, conns in model.nets.items() if 2 <= len(conns) <= 6]
        net = sorted(small)[0]
        res, _, _ = route_nets(
            model, [net], set(),
            params=RoutingParams(run_drc=False),
            original_pcb_tree=tree,
        )
        assert res.nets_routed == 1
        assert res.stitch_vias_added + res.stitch_tracks_added >= 1
        assert res.pcb_tree is not None
        gnd_copper = [
            v for v in res.pcb_tree.args
            if getattr(v, "head", None) in ("via", "segment")
            and v.find("net") is not None
            and v.find("net").args and v.find("net").args[-1] == "GND"
        ]
        assert len(gnd_copper) >= 1
        reparsed = board_model(res.pcb_tree)
        assert any(v.net_name == "GND" for v in reparsed.vias) or any(
            t.net_name == "GND" for t in reparsed.tracks
        )
