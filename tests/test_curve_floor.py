"""Minimum curve size on shipped copper: sub-millimeter fillets never emit.

The curve floor (`arc_min_radius_mm`) is a product rule, not a knob
detail: every fillet arc that reaches the board carries radius >= the
floor; corners that cannot afford a floor-sized curve keep their sharp
joint. Pinned on a tube111 net that is proven to fillet.
"""

import math
from pathlib import Path

import pytest

from kicad_autorouter.board_model import board_model
from kicad_autorouter.routing.pipeline import RoutingParams, route_nets
from kicad_autorouter.sexpr import parse_file

pytestmark = pytest.mark.behavioral

FIXTURES = Path("tests/fixtures")


def _route(floor_mm):
    model = board_model(parse_file(FIXTURES / "tube111.kicad_pcb"))
    tree = parse_file(FIXTURES / "minimal.kicad_pcb")
    params = RoutingParams(run_drc=False, grid_resolution_mm=0.5,
                           arc_fillets=True, arc_max_radius_mm=3.0,
                           arc_min_radius_mm=floor_mm)
    result, _, _ = route_nets(model, ["C2TubeOut"], set(), params=params,
                              original_pcb_tree=tree)
    assert result.nets_routed == 1, f"C2TubeOut must route: {result.failed_reasons}"
    return result.pcb_tree


def _shipped_arc_radii(tree):
    out = []
    for node in tree.children("arc"):
        pts = {}
        for a in node.args:
            if a.head in ("start", "mid", "end"):
                pts[a.head] = (float(a.args[0]), float(a.args[1]))
        p0, p1, p2 = pts["start"], pts["mid"], pts["end"]
        d = lambda a, b: math.hypot(b[0] - a[0], b[1] - a[1])
        area2 = abs((p1[0] - p0[0]) * (p2[1] - p0[1])
                    - (p2[0] - p0[0]) * (p1[1] - p0[1]))
        assert area2 > 1e-9, "shipped a degenerate (straight) arc"
        out.append(d(p0, p1) * d(p1, p2) * d(p0, p2) / (2.0 * area2))
    return out


def test_shipped_arcs_respect_the_curve_floor():
    baseline = _shipped_arc_radii(_route(0.0))
    assert baseline, "C2TubeOut must ship fillet arcs (fillets on, cap 3 mm)"
    floored = _shipped_arc_radii(_route(1.0))
    assert floored, "the floor must not erase fillets the corner can afford"
    assert all(r >= 1.0 - 1e-9 for r in floored), \
        f"shipped arcs below the 1 mm curve floor: {[round(r, 3) for r in floored]}"
