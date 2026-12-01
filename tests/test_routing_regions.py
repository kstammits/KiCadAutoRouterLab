"""Panel-aware routing: one net spanning two board regions.

Regression for the tube111 +12V case — a netlist name shared across
panels must route per region (each side up to its own pads; assembly
bridges join the boards), never as one copper track across the gap.
Also covers the tube111 C2TubeOut case — single-region nets must never
leave the board outline (hard outside-board block + per-region
confinement for all nets, not just multi-region ones).
"""

from pathlib import Path

import pytest

from shapely.geometry import Point as ShapelyPoint
from shapely.geometry import Polygon as ShapelyPolygon

from kicad_autorouter.board_model import (
    BoardModel,
    BoardRegion,
    NetConnection,
    Point,
    arcs,
    board_model,
    tracks,
)
from kicad_autorouter.io import parse_file as parse_tree
from kicad_autorouter.routing.pipeline import (
    RoutingParams,
    _group_terminals_by_region,
    create_grid_from_model,
    route_nets,
)
from kicad_autorouter.sexpr import parse_file
from tests.helpers import make_fp

TUBE111_PCB = Path(__file__).parent / "fixtures" / "tube111.kicad_pcb"
MINIMAL_PCB = Path(__file__).parent / "fixtures" / "minimal.kicad_pcb"


pytestmark = [pytest.mark.behavioral, pytest.mark.unit]


def _rect_cuts(x0, y0, x1, y1):
    c = [Point(x0, y0), Point(x1, y0), Point(x1, y1), Point(x0, y1)]
    return tuple((c[i], c[(i + 1) % 4]) for i in range(4))


def _two_panel_model() -> BoardModel:
    """Two 20x20mm panels with a 10mm gap; SIG has two pads per panel."""
    poly_a = (Point(0, 0), Point(20, 0), Point(20, 20), Point(0, 20))
    poly_b = (Point(30, 0), Point(50, 0), Point(50, 20), Point(30, 20))
    regions = (
        BoardRegion(uuid="reg-a", polygon=poly_a, bbox=(0, 20, 0, 20)),
        BoardRegion(uuid="reg-b", polygon=poly_b, bbox=(30, 50, 0, 20)),
    )
    fps = (
        make_fp("U1", "uuid-a1", 5.0, 10.0, nets=("SIG",)),
        make_fp("U2", "uuid-a2", 15.0, 10.0, nets=("SIG",)),
        make_fp("U3", "uuid-b1", 35.0, 10.0, nets=("SIG",)),
        make_fp("U4", "uuid-b2", 45.0, 10.0, nets=("SIG",)),
    )
    return BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={"SIG": tuple(NetConnection(ref=fp.ref, pad_number="1") for fp in fps)},
        by_ref={fp.ref: fp for fp in fps},
        edge_cuts=_rect_cuts(0, 0, 20, 20) + _rect_cuts(30, 0, 50, 20),
        board_regions=regions,
        footprint_region={
            "uuid-a1": 0, "uuid-a2": 0, "uuid-b1": 1, "uuid-b2": 1,
        },
    )


def test_group_terminals_by_region_splits_panels():
    model = _two_panel_model()
    grid = create_grid_from_model(model, 0.5, 2.0)
    groups = _group_terminals_by_region(model, grid, "SIG", None)
    assert [ri for ri, _ in groups] == [0, 1]
    assert [len(t) for _, t in groups] == [2, 2]


def test_tube111_plus12v_spans_two_regions():
    """tube111 +12V pads live on two panels — routing must split, not join."""
    model = board_model(parse_file(TUBE111_PCB))
    assert len(model.board_regions) == 3
    grid = create_grid_from_model(model, 0.5, 2.0)
    groups = dict(
        (ri, len(t)) for ri, t in _group_terminals_by_region(model, grid, "+12V", None)
    )
    assert set(groups) == {1, 2}
    assert sum(groups.values()) == len(model.nets["+12V"])


def _single_panel_model_with_blocker() -> BoardModel:
    """One 20x20mm panel; SIG must detour around a foreign mid-board track.

    The blocker spans nearly the full width at y=10, so the cheapest
    toll-avoiding detour would swing outside the outline (y<0 / y>20)
    when outside copper is merely penalized. The hard outside-board
    block must keep the detour inside.
    """
    from kicad_autorouter.board_model import Track

    poly = (Point(0, 0), Point(20, 0), Point(20, 20), Point(0, 20))
    regions = (BoardRegion(uuid="reg-a", polygon=poly, bbox=(0, 20, 0, 20)),)
    fps = (
        make_fp("U1", "uuid-s1", 2.0, 10.0, nets=("SIG",)),
        make_fp("U2", "uuid-s2", 18.0, 10.0, nets=("SIG",)),
    )
    blocker = Track(
        start=Point(3.0, 10.0), end=Point(17.0, 10.0),
        width_mm=0.5, layer="F.Cu", net_name="FOREIGN",
    )
    return BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={"SIG": tuple(NetConnection(ref=fp.ref, pad_number="1") for fp in fps)},
        by_ref={fp.ref: fp for fp in fps},
        tracks=(blocker,),
        edge_cuts=_rect_cuts(0, 0, 20, 20),
        board_regions=regions,
        footprint_region={"uuid-s1": 0, "uuid-s2": 0},
    )


def test_outside_board_cells_are_blocked():
    """Grid cells outside every board polygon are impassable."""
    from kicad_autorouter.routing.grid import board_to_grid
    from kicad_autorouter.routing.obstacles import (
        BLOCKED,
        build_occupancy_grid,
        inside_board_mask,
    )

    model = _single_panel_model_with_blocker()
    grid = create_grid_from_model(model, 0.5, 2.0)
    inside = inside_board_mask(grid, model)
    assert inside is not None and inside.any() and (~inside).any()
    cost = build_occupancy_grid(model, grid)
    assert bool((cost[:, ~inside] >= BLOCKED).all())
    c, r = board_to_grid(grid, -1.0, 10.0)  # 1mm outside the left edge
    assert not inside[r, c]
    assert bool((cost[:, r, c] >= BLOCKED).all())


def test_single_region_net_never_leaves_outline():
    """SIG detours around the blocker but stays inside the panel."""
    model = _single_panel_model_with_blocker()
    tree = parse_tree(MINIMAL_PCB)
    result, _, _ = route_nets(
        model, ["SIG"], set(),
        params=RoutingParams(run_drc=False, grid_resolution_mm=0.25),
        original_pcb_tree=tree,
    )
    assert result.nets_routed == 1, f"SIG must route inside: {result.failed_reasons}"
    poly = ShapelyPolygon([(p.x_mm, p.y_mm) for p in model.board_regions[0].polygon])
    checked = 0
    for tr in tracks(result.pcb_tree):
        if tr.net_name != "SIG":
            continue
        mid = ShapelyPoint(
            (tr.start.x_mm + tr.end.x_mm) / 2.0,
            (tr.start.y_mm + tr.end.y_mm) / 2.0,
        )
        assert poly.covers(mid), f"SIG left board outline: {tr.start}-{tr.end}"
        checked += 1
    from kicad_autorouter.board_model import sample_circular_arc
    for ar in arcs(result.pcb_tree):
        if ar.net_name != "SIG":
            continue
        for x, y in sample_circular_arc(
                (ar.start.x_mm, ar.start.y_mm),
                (ar.mid.x_mm, ar.mid.y_mm),
                (ar.end.x_mm, ar.end.y_mm), 12):
            assert poly.covers(ShapelyPoint(x, y)), \
                f"SIG arc left board outline: {ar.start}-{ar.end}"
            checked += 1
    assert checked > 0, "expected SIG copper (tracks or arcs)"


def test_tube111_c2tubeout_stays_inside_outline():
    """tube111 C2TubeOut (region 2) must not hug the outline from outside."""
    model = board_model(parse_file(TUBE111_PCB))
    tree = parse_tree(MINIMAL_PCB)
    result, _, _ = route_nets(
        model, ["C2TubeOut"], set(),
        params=RoutingParams(run_drc=False, grid_resolution_mm=0.5),
        original_pcb_tree=tree,
    )
    assert result.nets_routed == 1, f"C2TubeOut must route: {result.failed_reasons}"
    polys = [
        ShapelyPolygon([(p.x_mm, p.y_mm) for p in r.polygon])
        for r in model.board_regions
    ]
    checked = 0
    for tr in tracks(result.pcb_tree):
        if tr.net_name != "C2TubeOut":
            continue
        mid = ShapelyPoint(
            (tr.start.x_mm + tr.end.x_mm) / 2.0,
            (tr.start.y_mm + tr.end.y_mm) / 2.0,
        )
        assert any(p.covers(mid) for p in polys), (
            f"C2TubeOut left board outline: {tr.start}-{tr.end}"
        )
        checked += 1
    assert checked > 0, "expected C2TubeOut copper"


def test_two_panel_net_never_crosses_gap():
    """SIG routes per panel; no emitted copper touches the void between."""
    model = _two_panel_model()
    tree = parse_tree(MINIMAL_PCB)
    result, _, _ = route_nets(
        model, ["SIG"], set(),
        params=RoutingParams(run_drc=False, grid_resolution_mm=0.25),
        original_pcb_tree=tree,
    )
    assert result.nets_routed == 1, f"SIG must route per-region: {result.failed_reasons}"
    assert result.nets_failed == 0
    polys = [
        ShapelyPolygon([(p.x_mm, p.y_mm) for p in r.polygon])
        for r in model.board_regions
    ]
    assert result.pcb_tree is not None
    checked = 0
    for tr in tracks(result.pcb_tree):
        if tr.net_name != "SIG":
            continue
        mid = ShapelyPoint(
            (tr.start.x_mm + tr.end.x_mm) / 2.0,
            (tr.start.y_mm + tr.end.y_mm) / 2.0,
        )
        assert any(p.covers(mid) for p in polys), (
            f"cross-region copper across the panel gap: {tr.start}-{tr.end}"
        )
        checked += 1
    assert checked > 0, "expected per-region SIG copper"
