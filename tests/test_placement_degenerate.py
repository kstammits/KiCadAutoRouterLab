"""Degenerate courtyards and unconnected copper.

Beads-2m findings, reproduced synthetically (no 1.4MB fixture):

- Some chips carry no real outline: the Fab layer holds only pin-marker
  dots. The outline gate falls back to the pad-copper hull and the run
  proposal names the offenders. Coverage gaps (partial outlines, pins
  outside a closed courtyard) keep their drawn body — reporting only.
- Pots with no-net mounting pins wandered on long runs: unconnected pads
  were excluded from pad nodes, leaving a collinear netted subset that
  degenerates the Kabsch rigid fit. Mounted copper joins as geometry-only
  nodes (no Coulomb charge); attraction still keys on net_name.

Markers: unit
"""

import math
from dataclasses import replace

import pytest

from kicad_autorouter.board_model import BoardModel, Footprint, Pad, Point
from kicad_autorouter.mass import courtyard_bbox_area_m2
from kicad_autorouter.placement import PlacementParams, run_placement
from kicad_autorouter.placement.contact import (
    _footprint_courtyard_polygon,
    _pad_copper_hull,
    courtyard_is_degenerate,
)
from kicad_autorouter.placement.model import (
    _collect_pad_nodes,
    _find_decap_pad_indices,
)

from .helpers import make_board, make_fp, make_rect_courtyard


pytestmark = [pytest.mark.behavioral, pytest.mark.unit]


def _dots_courtyard():
    """Five disjoint 0.2mm Fab-style marker squares (IC2 pattern)."""
    segs = []
    for dx in (-2.0, -1.0, 0.0, 1.0, 2.0):
        s = 0.1
        c = [
            Point(dx - s, 2.8 - s), Point(dx + s, 2.8 - s),
            Point(dx + s, 2.8 + s), Point(dx - s, 2.8 + s),
            Point(dx - s, 2.8 - s),
        ]
        segs.extend(zip(c, c[1:]))
    return tuple(segs)


def _dots_chip():
    base = make_fp("U1", "uuid-u1", 0.0, 0.0, ("N1", "N2"),
                   layer="F.Cu", hw=3.0, hh=2.0, pad_dx=1.0)
    return replace(base, courtyard=_dots_courtyard())


def _board(*fps):
    return make_board(fps)


def _pot_fp():
    """ALPS-style pot: 3 collinear signal pads + 2 wide no-net mounts."""
    pads = (
        Pad(number="1", net_name="S1", position=Point(-1.5, 0.0),
            size_mm=(1.9, 1.9), shape="rect", angle_deg=0.0,
            pad_type="thru_hole", drill_mm=1.0, layers=("*.Cu", "*.Mask")),
        Pad(number="2", net_name="S2", position=Point(0.0, 0.0),
            size_mm=(1.9, 1.9), shape="rect", angle_deg=0.0,
            pad_type="thru_hole", drill_mm=1.0, layers=("*.Cu", "*.Mask")),
        Pad(number="3", net_name="S3", position=Point(1.5, 0.0),
            size_mm=(1.9, 1.9), shape="rect", angle_deg=0.0,
            pad_type="thru_hole", drill_mm=1.0, layers=("*.Cu", "*.Mask")),
        Pad(number="P$4", net_name=None, position=Point(-3.0, 2.5),
            size_mm=(4.0, 2.0), shape="oval", angle_deg=0.0,
            pad_type="thru_hole", drill_mm=1.2, layers=("*.Cu", "*.Mask")),
        Pad(number="P$5", net_name=None, position=Point(3.0, 2.5),
            size_mm=(4.0, 2.0), shape="oval", angle_deg=0.0,
            pad_type="thru_hole", drill_mm=1.2, layers=("*.Cu", "*.Mask")),
    )
    return Footprint(
        ref="R1", footprint_id="test:POT", layer="F.Cu",
        x_mm=0.0, y_mm=0.0, angle_deg=0.0, pads=pads,
        courtyard=make_rect_courtyard(0.0, 0.0, 5.0, 3.5),
        locked=False, uuid="uuid-pot", ghost=False, ghost_attractions=(),
    )


def test_degenerate_bodies_surfaces_in_proposal():
    model = _board(_dots_chip())
    prop = run_placement(model, PlacementParams(max_iterations=5))
    assert "U1" in prop.degenerate_bodies


def test_pot_stays_in_region_on_long_run():
    pot = _pot_fp()
    shover = make_fp("R9", "uuid-r9", 0.0, 6.0, ("N9", "N10"),
                     layer="F.Cu", hw=2.0, hh=1.5, pad_dx=1.0)
    model = _board(pot, shover)
    prop = run_placement(
        model, PlacementParams(max_iterations=500, wall_halo_m=0.004))
    assert prop.wall_violations == ()
    for fp in (pot, shover):
        dx, dy, _ = prop.deltas.get(fp.uuid, (0.0, 0.0, 0.0))
        assert abs(fp.x_mm + dx) < 28.0
        assert abs(fp.y_mm + dy) < 28.0
