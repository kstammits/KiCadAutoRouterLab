"""Via keep-away: via_clearance_extra_mm widens every via halo."""

import pytest


pytestmark = pytest.mark.structural
from kicad_autorouter.routing.pad_geom import via_halo_radius_cells
from kicad_autorouter.routing.params import RoutingParams


def test_default_is_small_positive_keep_away():
    assert RoutingParams().via_clearance_extra_mm == 0.05


def test_halo_grows_with_extra():
    base = via_halo_radius_cells(0.8, 0.2, 0.125, 0.1)
    wider = via_halo_radius_cells(0.8, 0.2, 0.125, 0.1, extra_mm=0.1)
    assert wider > base
    assert wider - base == 1  # 0.1mm at 0.1mm res = exactly one cell


def test_explicit_zero_matches_default_call():
    a = via_halo_radius_cells(0.8, 0.21, 0.25, 0.1)
    b = via_halo_radius_cells(0.8, 0.21, 0.25, 0.1, extra_mm=0.0)
    assert a == b


def test_params_round_trip_and_validation():
    p = RoutingParams(via_clearance_extra_mm=0.1)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.via_clearance_extra_mm == 0.1
    for bad in ({"via_clearance_extra_mm": -0.1},
                {"via_clearance_extra_mm": 0.6},
                {"via_clearance_extra_mm": True}):
        with pytest.raises(ValueError):
            RoutingParams.from_dict(bad)
