"""Tests for cost grid building primitives (obstacles)."""

import pytest
import numpy as np
from shapely.geometry import Polygon

from kicad_autorouter.board_model import BoardModel, Footprint, Pad, Point
from kicad_autorouter.routing.grid import create_grid_from_model, board_to_grid, grid_to_board
from kicad_autorouter.routing import obstacles as obstacles_mod
from kicad_autorouter.routing.obstacles import (
    build_occupancy_grid,
    build_fanout_cost,
    build_via_block_mask,
    FREE, COURTYARD, BLOCKED, HIGH_COST, EDGE_KEEPOUT,
    FANOUT_HALO_INNER, FANOUT_HALO_OUTER, THT_EXCLUSION,
    _block_courtyard,
    _fill_polygon,
    _mark_pad,
    _mark_zone,
    _mark_edge_keepout,
)

from .helpers import make_fp as make_test_fp


pytestmark = [pytest.mark.structural, pytest.mark.unit]


class TestCourtyardBlocking:
    """Tests for _block_courtyard."""

    def test_block_courtyard_marks_both_layers(self, grid, minimal_model):
        """Courtyard outlines mark F.Cu and B.Cu as COURTYARD (not BLOCKED).

        Courtyards are placement guides, not copper keepouts: tracks route
        through them freely. COURTYARD (25) is below SOFT_THRESHOLD (50) so
        the smoother can shortcut through courtyard outlines.
        """
        fp = next(fp for fp in minimal_model.footprints if fp.ref == "MH1")
        cost_grid = np.full((2, grid.height_cells, grid.width_cells), FREE, dtype=np.int16)

        _block_courtyard(cost_grid, grid, fp)

        # Both layers should have COURTYARD cells, none BLOCKED
        assert np.any(cost_grid[0] == COURTYARD)
        assert np.any(cost_grid[1] == COURTYARD)
        assert not np.any(cost_grid >= BLOCKED)


class TestFanoutCost:
    """Tests for build_fanout_cost (per-net secondary halo grid)."""

    def _two_pad_model(self, grid):
        from dataclasses import replace

        from kicad_autorouter.board_model import BoardModel
        x0, y0 = grid.origin_mm[0] + 50, grid.origin_mm[1] + 50

        def _pad_only_fp(ref, uuid, x, net):
            fp = make_test_fp(ref, uuid, x, y0, (net,),
                              footprint_id="",
                              pad_shape="circle", pad_layers=("F.Cu",))
            return replace(fp, courtyard=())

        return BoardModel(
            footprints=(
                _pad_only_fp("R1", "uuid-r1", x0, "A"),
                _pad_only_fp("R2", "uuid-r2", x0 + 10, "B"),
            ),
            keepout_zones=(),
            nets={},
            by_ref={},
        ), x0, y0

    def test_own_net_excluded_others_penalized(self, grid):
        """Current net's pads stay 0; other nets get hard exclusion + outer halo."""
        model, x0, y0 = self._two_pad_model(grid)
        secondary = build_fanout_cost(model, grid, "A",
                                      clearance_mm=0.2, track_half_mm=0.125)
        assert secondary.shape == (2, grid.height_cells, grid.width_cells)
        assert secondary.dtype.name == "int16"
        # Own pad (R1, net A): no halo
        c1, r1 = board_to_grid(grid, x0, y0)
        assert secondary[0, r1, c1] == 0
        # Other pad (R2, net B): hard exclusion at center (SMD pads now get THT_EXCLUSION)
        c2, r2 = board_to_grid(grid, x0 + 10, y0)
        assert secondary[0, r2, c2] == THT_EXCLUSION
        # SMD pad on F.Cu only: B.Cu untouched
        assert secondary[1, r2, c2] == 0
        # Outer ring present beyond inner (soft shoulder, strictly weaker)
        assert secondary[0].max() == THT_EXCLUSION
        assert FANOUT_HALO_OUTER in secondary[0]

    def test_pour_joined_pad_gets_halved_halo(self, grid):
        """A pad inside its own net's pour needs no breakout: steering
        tolls halve (hard core untouched). Unpoured pads keep full halos.
        """
        from dataclasses import replace

        from kicad_autorouter.board_model import (
            BoardModel, FilledPolygon, Zone,
        )
        from kicad_autorouter.routing.obstacle_costs import FANOUT_HALO_STEEP
        from .helpers import make_fp as make_test_fp

        x0, y0 = grid.origin_mm[0] + 50, grid.origin_mm[1] + 50

        def _pad_only_fp(ref, uuid, x, net):
            fp = make_test_fp(ref, uuid, x, y0, (net,),
                              footprint_id="",
                              pad_shape="circle", pad_layers=("F.Cu",))
            return replace(fp, courtyard=())

        poured = _pad_only_fp("R1", "uuid-r1", x0, "PWR")
        plain = _pad_only_fp("R2", "uuid-r2", x0 + 10, "SIG")
        fill = FilledPolygon(
            layer="F.Cu",
            polygon=tuple(
                Point(x0 - 2 + dx, y0 - 2 + dy)
                for dx, dy in ((0, 0), (4, 0), (4, 4), (0, 4))),
        )
        zone = Zone(uuid="uuid-z", layers=("F.Cu",),
                    polygon=((x0 - 2, y0 - 2), (x0 + 2, y0 - 2),
                             (x0 + 2, y0 + 2), (x0 - 2, y0 + 2)),
                    net_name="PWR", filled_polygons=(fill,))
        model = BoardModel(
            footprints=(poured, plain),
            zones=(zone,),
            keepout_zones=(),
            nets={},
            by_ref={},
        )
        secondary = build_fanout_cost(model, grid, "A",
                                      clearance_mm=0.2, track_half_mm=0.125)
        # Hard core (copper touch impossible) is identical for both.
        cp, rp = board_to_grid(grid, x0, y0)
        cs, rs = board_to_grid(grid, x0 + 10, y0)
        assert secondary[0, rp, cp] == THT_EXCLUSION
        assert secondary[0, rs, cs] == THT_EXCLUSION
        # Steering tolls: poured pad halved, plain pad full.
        assert secondary[0].max() == THT_EXCLUSION
        ring_poured = {int(v) for v in np.unique(secondary[0])
                       if 0 < v < THT_EXCLUSION}
        assert FANOUT_HALO_STEEP // 2 in secondary[0]
        assert FANOUT_HALO_STEEP in secondary[0]
        assert FANOUT_HALO_OUTER // 2 in secondary[0]
        assert FANOUT_HALO_OUTER in secondary[0]
        assert ring_poured == {FANOUT_HALO_STEEP // 2, FANOUT_HALO_OUTER // 2,
                               FANOUT_HALO_STEEP, FANOUT_HALO_OUTER}


class TestNoNetPadHalos:
    """Tests for no-net pad handling in fanout cost."""

    def test_unconnected_net_pad_gets_normal_halo(self, grid):
        """Pads with 'unconnected-' net name get normal halos (not skipped)."""
        x0, y0 = grid.origin_mm[0] + 50, grid.origin_mm[1] + 50

        pad = Pad(
            number="2",
            net_name="unconnected-(Q2-Pad2)",
            position=Point(x_mm=x0, y_mm=y0),
            size_mm=(1.0, 1.0),
            shape="rect",
            angle_deg=0.0,
            pad_type="smd",
            drill_mm=0.0,
            layers=("F.Cu", "F.Paste", "F.Mask"),
        )

        fp = Footprint(
            ref="Q2",
            footprint_id="TestConn",
            layer="F.Cu",
            x_mm=x0,
            y_mm=y0,
            angle_deg=0.0,
            pads=(pad,),
            courtyard=(),
            locked=False,
            uuid="uuid-q2",
            ghost=False,
            ghost_attractions=(),
        )

        model = BoardModel(
            footprints=(fp,),
            keepout_zones=(),
            nets={},
            by_ref={"Q2": fp},
        )

        secondary = build_fanout_cost(model, grid, "OTHER_NET",
                                      clearance_mm=0.2, track_half_mm=0.125)

        c, r = board_to_grid(grid, x0, y0)

        # Should get hard exclusion (not skipped, not own net)
        assert secondary[0, r, c] == THT_EXCLUSION
        # Outer ring should exist nearby
        assert np.any(secondary[0] == FANOUT_HALO_OUTER)
        # B.Cu untouched (SMD)
        assert secondary[1, r, c] == 0


class TestPadMarking:
    """Tests for _mark_pad."""

    def test_mark_pad_tht_both_layers(self, grid):
        """Through-hole pad marks both layers as HIGH_COST."""
        tht_fp = make_test_fp("R1", "uuid-r1", 100.0, 100.0, ("N1",),
                              tht=True)
        tht_pad = next(p for p in tht_fp.pads if p.is_through_hole)

        cost_grid = np.full((2, grid.height_cells, grid.width_cells), FREE, dtype=np.int16)

        _mark_pad(cost_grid, grid, tht_fp, tht_pad, {}, 2)

        col, row = board_to_grid(grid, tht_pad.position.x_mm, tht_pad.position.y_mm)
        # Should mark HIGH_COST on both layers around pad
        assert cost_grid[0, row, col] >= HIGH_COST
        assert cost_grid[1, row, col] >= HIGH_COST

    def test_mark_pad_smd_single_layer(self, grid):
        """SMD pad marks only its layer."""
        smd_fp = make_test_fp("R1", "uuid-r1", 100.0, 100.0, ("N1",))
        smd_pad = next(p for p in smd_fp.pads if not p.is_through_hole)

        cost_grid = np.full((2, grid.height_cells, grid.width_cells), FREE, dtype=np.int16)
        _mark_pad(cost_grid, grid, smd_fp, smd_pad, {}, 2)

        col, row = board_to_grid(grid, smd_pad.position.x_mm, smd_pad.position.y_mm)
        layer_idx = 0 if smd_fp.layer == "F.Cu" else 1
        other_layer = 1 - layer_idx

        # Only pad's layer should be marked
        assert cost_grid[layer_idx, row, col] >= HIGH_COST
        assert cost_grid[other_layer, row, col] == FREE


class TestZoneMarking:
    """Tests for _mark_zone."""

    def test_zone_marking_keeps_thin_strips_thin(self, grid, minimal_model):
        """Regression: minimal's full-width keepout strips must not become
        full-height blocked bars (board_to_grid returns (col, row)).

        Columns outside the board outline are hard-blocked by design
        (outside copper is impassable), so only inside-board columns are
        checked here.
        """
        from kicad_autorouter.routing.obstacles import inside_board_mask

        cost_grid = build_occupancy_grid(minimal_model, grid, default_clearance_mm=0.2)
        H, W = cost_grid.shape[1], cost_grid.shape[2]
        inside = inside_board_mask(grid, minimal_model)
        for layer_idx in range(cost_grid.shape[0]):
            blocked = cost_grid[layer_idx] >= BLOCKED
            if inside is not None:
                # Only columns with inside-board cells can fail this test;
                # margin columns outside the outline are fully blocked.
                full_height_cols = [
                    c for c in range(W)
                    if inside[:, c].any()
                    and (blocked[:, c] & inside[:, c]).sum() >= inside[:, c].sum() - 2
                ]
            else:
                full_height_cols = np.where(blocked.sum(axis=0) >= H - 2)[0]
            assert len(full_height_cols) == 0


class TestFillPolygon:
    """Golden tests for _fill_polygon (numba kernel + numpy mirror).

    Hand-derived expectations pin the half-open scanline rule: the top
    and left edges of a rect fill, the bottom row does not. The
    paths-agree test keeps the mirror from drifting (differential fuzz
    over 10k random polygons lives in scratch, not the suite).
    """

    def test_rect_fills_top_and_left_not_bottom(self):
        grid = np.zeros((5, 6), dtype=np.int16)
        _fill_polygon(grid, [(1, 1), (1, 4), (3, 4), (3, 1)], 7)
        expected = np.zeros((5, 6), dtype=np.int16)
        expected[1, 1:5] = 7
        expected[2, 1:5] = 7
        assert np.array_equal(grid, expected)

    def test_triangle_tapers(self):
        grid = np.zeros((5, 5), dtype=np.int16)
        _fill_polygon(grid, [(0, 0), (0, 3), (3, 0)], 5)
        expected = np.zeros((5, 5), dtype=np.int16)
        expected[0, 0:4] = 5
        expected[1, 0:3] = 5
        expected[2, 0:2] = 5
        assert np.array_equal(grid, expected)

    def test_fewer_than_three_points_is_noop(self):
        grid = np.zeros((4, 4), dtype=np.int16)
        _fill_polygon(grid, [(1, 1), (2, 2)], 9)
        assert not np.any(grid)

    def test_max_semantics_keep_higher_existing(self):
        grid = np.full((4, 4), 9, dtype=np.int16)
        _fill_polygon(grid, [(0, 0), (0, 3), (3, 3), (3, 0)], 7)
        assert np.all(grid == 9)

    def test_offboard_polygon_clips(self):
        grid = np.zeros((4, 4), dtype=np.int16)
        _fill_polygon(grid, [(-2, -2), (-2, 2), (2, 2), (2, -2)], 4)
        assert grid[0, 0:3].tolist() == [4, 4, 4]
        assert grid[1, 0:3].tolist() == [4, 4, 4]
        assert grid[2, 0].tolist() == 0

    def test_numba_and_mirror_agree(self):
        polys = [
            [(1, 1), (1, 4), (3, 4), (3, 1)],
            [(0, 0), (0, 3), (3, 0)],
            [(0.5, 0.5), (0.5, 3.5), (3.5, 3.5), (3.5, 0.5)],
            [(2, 2), (8, 8), (2, 8), (8, 2)],  # bowtie
            [(1, 1), (1, 1), (2, 3), (3, 1)],  # duplicate vertex
        ]
        prev = obstacles_mod.FILL_POLYGON_USE_NUMBA
        try:
            for pts in polys:
                grids = []
                for use_nb in (False, True):
                    obstacles_mod.FILL_POLYGON_USE_NUMBA = use_nb
                    g = np.zeros((10, 10), dtype=np.int16)
                    _fill_polygon(g, pts, 100)
                    grids.append(g)
                assert np.array_equal(grids[0], grids[1])
        finally:
            obstacles_mod.FILL_POLYGON_USE_NUMBA = prev


class TestPadInsideCourtyard:
    """Regression: SMD pad enclosed by its own courtyard must escape."""

    def test_pad_inside_own_courtyard_can_route_out(self, grid):
        """Regression: an SMD pad enclosed by its own courtyard outline
        must still reach a cell outside it (outlines are HIGH_COST)."""
        from kicad_autorouter.routing.router import SingleNetRouter, CostMap

        x_mm = grid.origin_mm[0] + 50
        y_mm = grid.origin_mm[1] + 50
        fp = make_test_fp("T1", "uuid-t1", x_mm, y_mm, ("N1",),
                          footprint_id="", hw=1.5, hh=1.0,
                          pad_shape="circle", pad_layers=("F.Cu",))
        cost_grid = np.full((2, grid.height_cells, grid.width_cells), FREE, dtype=np.int16)
        _block_courtyard(cost_grid, grid, fp)

        sc, sr = board_to_grid(grid, x_mm, y_mm)
        gc, gr = board_to_grid(grid, x_mm + 10, y_mm)
        router = SingleNetRouter(grid, cost_grid, CostMap(),
                                 np.zeros((grid.height_cells, grid.width_cells), dtype=bool))
        result = router._a_star((sc, sr, 0), (gc, gr, 0))
        assert result.success


@pytest.mark.structural
@pytest.mark.unit
class TestEdgeWall:
    """Per-net board-edge wall: cells within half width + clearance of
    the outline are unroutable, so emitted copper always stays inside.
    Own terminal pads stay carved out and reachable."""

    def test_edge_band_blocked_own_pad_carved(self, grid):
        from kicad_autorouter.board_model import BoardModel, BoardRegion, Point
        from kicad_autorouter.routing.grid import (
            create_grid_from_model, board_to_grid,
        )
        from kicad_autorouter.routing.obstacles import build_occupancy_grid
        from kicad_autorouter.routing.params import RoutingParams
        from kicad_autorouter.routing.router import CostMap
        from kicad_autorouter.routing.stage_flight import _setup_flight
        from .helpers import make_fp as make_test_fp

        reg = BoardRegion(
            uuid="r", polygon=tuple(
                Point(x, y) for x, y in
                ((0, 0), (20, 0), (20, 20), (0, 20), (0, 0))),
            bbox=(0, 20, 0, 20))
        fp = make_test_fp("R1", "uuid-r1", 5, 10, ("X1",),
                          footprint_id="", hw=0.5, hh=0.5,
                          pad_shape="rect", pad_layers=("F.Cu",))
        fps = (fp, make_test_fp("R2", "uuid-r2", 15, 10, ("X1",),
                                footprint_id="", hw=0.5, hh=0.5,
                                pad_shape="rect", pad_layers=("F.Cu",)))
        model = BoardModel(
            footprints=fps, zones=(), keepout_zones=(), nets={},
            by_ref={f.ref: f for f in fps}, board_regions=(reg,),
            edge_cuts=((Point(0, 0), Point(20, 0)),
                       (Point(20, 0), Point(20, 20)),
                       (Point(20, 20), Point(0, 20)),
                       (Point(0, 20), Point(0, 0))),
        )
        rgrid = create_grid_from_model(model, resolution_mm=0.1,
                                       margin_mm=2.0)
        cost = build_occupancy_grid(model, rgrid)
        params = RoutingParams()
        setup = _setup_flight(
            model, rgrid, cost, CostMap(),
            np.zeros((rgrid.height_cells, rgrid.width_cells),
                     dtype=bool),
            np.zeros((rgrid.height_cells, rgrid.width_cells),
                     dtype=bool),
            None, params, "X1")
        from kicad_autorouter.routing.router import SECONDARY_BLOCKED
        sec = setup.secondary
        # One cell inside the east edge: wall (half width + clearance).
        c, r = board_to_grid(rgrid, 19.95, 10.0)
        assert sec[0, r, c] >= SECONDARY_BLOCKED
        assert sec[1, r, c] >= SECONDARY_BLOCKED
        # Own pad cells carved out and reachable.
        c0, r0 = board_to_grid(rgrid, 5.0, 10.0)
        assert sec[0, r0, c0] == 0
        # Mid-board stays free of the wall.
        cm, rm = board_to_grid(rgrid, 10.0, 10.0)
        assert sec[0, rm, cm] < SECONDARY_BLOCKED