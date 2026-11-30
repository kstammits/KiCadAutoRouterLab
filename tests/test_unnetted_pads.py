"""Unconnected pads get per-pad dummy nets: never routed, still repellent.

Parsing assigns ``__UNNETTED__<fp-uuid>.<pad>#<index>`` to pads without
a net (e.g. mounting holes; the index keeps duplicated/empty pad
numbers from collapsing into one net). Each dummy is a singleton by
construction, so the router skips it; netlist() drops dummies so
model.nets is unchanged; the writeback maps them back to ``(net 0)``;
and the via masks exclude them so no via lands in a hole that belongs
to no net.
"""

import numpy as np
import pytest

from kicad_autorouter.board_model import (
    BoardModel,
    NetConnection,
    Point,
)
from kicad_autorouter.board_model.parse import footprints, netlist
from kicad_autorouter.io import footprint_to_sexpr
from kicad_autorouter.routing.grid import RoutingGrid, board_to_grid
from kicad_autorouter.routing.obstacles import _build_tht_via_mask
from kicad_autorouter.sexpr import parse as parse_sexpr
from kicad_autorouter.sexpr import to_sexpr

from tests.helpers import make_fp

pytestmark = [pytest.mark.behavioral, pytest.mark.unit]

DUMMY = "__UNNETTED__mp-uuid-1.1#0"


def _mp_tree():
    return parse_sexpr(
        '(kicad_pcb (version 7) (paper "A4")'
        ' (footprint "MountingHole:MP" (layer F.Cu)'
        '  (uuid "mp-uuid-1") (at 10 20)'
        '  (pad "1" thru_hole circle (at 0 0) (size 3 3) (drill 2)'
        '   (layers "*.Cu" "*.Mask")))'
        ' (footprint "R:R_1" (layer F.Cu)'
        '  (uuid "r-uuid-1") (at 30 20)'
        '  (pad "1" smd rect (at -0.5 0) (size 1 1)'
        '   (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "N1"))'
        '  (pad "2" smd rect (at 0.5 0) (size 1 1)'
        '   (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "N1"))))'
    )


def test_parse_assigns_dummy_and_netlist_skips_it():
    fps = footprints(_mp_tree())
    mp = next(f for f in fps if f.uuid == "mp-uuid-1")
    assert mp.pads[0].net_name == DUMMY
    nets = netlist(_mp_tree())
    assert set(nets) == {"N1"}
    assert not any(n.startswith("__UNNETTED__") for n in nets)


def test_writeback_maps_dummy_back_to_net_zero():
    fp = make_fp("U1", "uuid-u1", 5.0, 5.0, nets=(None,))
    assert fp.pads[0].net_name is None
    import dataclasses

    pads = tuple(
        dataclasses.replace(p, net_name=DUMMY) for p in fp.pads
    )
    tree = footprint_to_sexpr(
        dataclasses.replace(fp, pads=pads), "Test:R_0805"
    )
    s = to_sexpr(tree)
    assert "(net 0)" in s
    assert "__UNNETTED__" not in s


def _two_pad_model():
    mp = make_fp("MP1", "uuid-mp", 5.0, 5.0, nets=(None,), tht=True)
    own = make_fp("U1", "uuid-u1", 25.0, 5.0, nets=("N",), tht=True)
    cuts = [
        Point(0.0, 0.0),
        Point(30.0, 0.0),
        Point(30.0, 10.0),
        Point(0.0, 10.0),
    ]
    ring = tuple((cuts[i], cuts[(i + 1) % 4]) for i in range(4))
    return BoardModel(
        footprints=(mp, own),
        keepout_zones=(),
        nets={"N": (NetConnection(ref="U1", pad_number="1"),)},
        by_ref={"MP1": mp, "U1": own},
        edge_cuts=ring,
        footprint_region={"uuid-mp": 0, "uuid-u1": 0},
    ), mp, own


def test_mounting_hole_drill_is_no_free_via_site():
    model, mp, own = _two_pad_model()
    grid = RoutingGrid(
        resolution_mm=0.1,
        layers=("F.Cu", "B.Cu"),
        origin_mm=(0.0, 0.0),
        width_cells=320,
        height_cells=120,
    )
    mask = _build_tht_via_mask(model, grid)
    mp_c, mp_r = board_to_grid(
        grid, mp.pads[0].position.x_mm, mp.pads[0].position.y_mm
    )
    own_c, own_r = board_to_grid(
        grid, own.pads[0].position.x_mm, own.pads[0].position.y_mm
    )
    assert not mask[mp_r, mp_c]
    assert mask[own_r, own_c]
