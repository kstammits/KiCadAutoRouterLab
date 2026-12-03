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


def _single_layer_severed():
    fp = make_fp("J1", "uuid-j1", 5.0, 6.0, ("GND",), tht=True)
    return _board(
        fps=[fp],
        zones=[_rect_zone("z1", "GND", ("F.Cu",), y1=12.0)],
        tracks=[_track(20.0, -5.0, 20.0, 17.0, "SIG")],
    )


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
