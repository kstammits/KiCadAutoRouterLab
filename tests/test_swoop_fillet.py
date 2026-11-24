"""Pad-entry relax: endpoint-adjacent nubs fillet with a relaxed leg floor.

Relax keeps short terminal legs round instead of leaving a sharp stub
into the annulus; 0 / scale 1.0 is the legacy path.
"""

import pytest

from kicad_autorouter.routing.biarc import (
    fit_branch_arcs_with_sweeps,
)
from kicad_autorouter.routing.params import RoutingParams

from .helpers import zeros_plane as _clear


@pytest.mark.unit
def test_pad_entry_relax_rounds_terminal_nub():
    """Endpoint-adjacent nub (2.8-cell turning leg) fillets only with relax.

    The middle joint is pinned so the noisy-sweep pass cannot span the
    whole run (it would eat the nub as a jagged step); the test isolates
    the tangent-fillet leg floor at the endpoint-adjacent corner B.
    """
    run = [(0, 5, 0), (10, 5, 0), (12, 7, 0), (12, 17, 0), (22, 17, 0)]
    kwargs = dict(max_radius_cells=10.0, min_leg_cells=3.0,
                  pinned={(12, 7)})
    off = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1, **kwargs)
    # Roomy far corner fillets either way; the terminal nub stays sharp.
    assert sum(p[0] == "arc" for p in off) == 1
    on = fit_branch_arcs_with_sweeps(run, _clear(60), None, 100, 1,
                                     end_leg_scale=0.5, **kwargs)
    assert sum(p[0] == "arc" for p in on) == 2
    # Truly interior nub (index 2 of 5, both neighbors roomy) stays sharp:
    # the nub leg touches corners C and D, neither endpoint-adjacent.
    run2 = [(0, 5, 0), (10, 5, 0), (20, 5, 0), (22, 5, 0), (22, 15, 0),
            (32, 15, 0)]
    off2 = fit_branch_arcs_with_sweeps(run2, _clear(60), None, 100, 1, **kwargs)
    on2 = fit_branch_arcs_with_sweeps(run2, _clear(60), None, 100, 1,
                                      end_leg_scale=0.5, **kwargs)
    assert on2 == off2


@pytest.mark.unit
def test_params_round_trip_relax():
    """pad_entry_relax survives to_dict/from_dict; unknown rejected."""
    p = RoutingParams(pad_entry_relax=True)
    q = RoutingParams.from_dict(p.to_dict())
    assert q.pad_entry_relax is True
    d = RoutingParams()
    assert d.pad_entry_relax is True
    with pytest.raises(ValueError):
        RoutingParams.from_dict({"pad_entry_relax": "yes"})
