"""Space awareness: congestion halos over not-yet-routed nets' pads.

Soft cost only (never a wall): the search prices future breakout room
instead of forbidding it. Tier sits far below SECONDARY_BLOCKED.
"""

from pathlib import Path

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.board_model import board_model
from kicad_autorouter.routing.grid import create_grid_from_model
from kicad_autorouter.routing.obstacle_costs import CONGESTION_HALO
from kicad_autorouter.routing.occupancy import build_congestion_cost
from kicad_autorouter.routing.params import RoutingParams
from kicad_autorouter.routing.router import SECONDARY_BLOCKED
from kicad_autorouter.sexpr import parse_file


def _model_grid():
    model = board_model(parse_file(
        Path("tests/fixtures/tube111.kicad_pcb")))
    grid = create_grid_from_model(model)
    return model, grid


def _pad_nets(model):
    return {p.net_name for fp in model.footprints for p in fp.pads
            if p.net_name}


def test_empty_future_is_zeros():
    model, grid = _model_grid()
    nets = sorted(_pad_nets(model))[:3]
    out = build_congestion_cost(model, grid, nets[0], [])
    assert out.shape[0] == len(grid.layers)
    assert not out.any()


def test_only_future_nets_stamped_own_excluded():
    model, grid = _model_grid()
    nets = sorted(_pad_nets(model))
    me, future = nets[0], nets[1:4]
    out = build_congestion_cost(model, grid, me, future)
    assert out.max() == CONGESTION_HALO
    assert out.max() < SECONDARY_BLOCKED
    # Own pads excluded: rebuild with only the current net "future"
    # (discarded inside) -> zeros.
    own = build_congestion_cost(model, grid, me, [me])
    assert not own.any()


def test_routed_nets_not_stamped():
    model, grid = _model_grid()
    nets = sorted(_pad_nets(model))
    me, future = nets[0], [nets[1]]
    full = build_congestion_cost(model, grid, me, future)
    assert full.any()
    # A net outside the future set (already routed: copper hard-blocks
    # it in the cost grid) contributes nothing.
    assert not build_congestion_cost(model, grid, me, []).any()


def test_params_round_trip_and_validation():
    assert RoutingParams().congestion_weight == 0.5  # standard flow
    p = RoutingParams(congestion_weight=1.5)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.congestion_weight == 1.5
    for bad in ({"congestion_weight": -0.5},
                {"congestion_weight": 2.5},
                {"congestion_weight": True}):
        with pytest.raises(ValueError):
            RoutingParams.from_dict(bad)


@pytest.mark.unit
def test_explicit_default_matches_default():
    """congestion_weight=0.5 is byte-identical to the default params."""
    from kicad_autorouter.routing.pipeline import route_nets
    model = board_model(parse_file(
        Path("tests/fixtures/tube111.kicad_pcb")))
    tree = parse_file(Path("tests/fixtures/minimal.kicad_pcb"))
    kw = dict(run_drc=False, grid_resolution_mm=0.5, arc_fillets=True)
    a, _, _ = route_nets(model, ["C2TubeOut"], set(),
                         params=RoutingParams(**kw),
                         original_pcb_tree=tree)
    b, _, _ = route_nets(model, ["C2TubeOut"], set(),
                         params=RoutingParams(congestion_weight=0.5, **kw),
                         original_pcb_tree=tree)
    assert (round(a.total_wire_mm, 6), a.arcs_added) == \
        (round(b.total_wire_mm, 6), b.arcs_added)
