"""Layer-aware courtyard collision: same side collides, opposite sides stack.

Courtyard collision is layer-aware; a B.Cu part does not repel F.Cu parts as
if coplanar:

- same placement layer -> collide (overlap + halo), as before;
- opposite sides, both SMD -> tolerated (no courtyard force);
- any pair involving through-hole pads -> collides (protruding leads);
- attraction/repulsion/rigid stay layer-blind (cross-layer electrical
  nearness keeps working through springs).

These tests use minimal two-footprint boards with heavy initial overlap so
the courtyard force dominates pad repulsion. Thresholds were calibrated by
running (see asserts); the properties are structural, not numeric.
"""

import math

import numpy as np
import pytest
from dataclasses import replace

from kicad_autorouter.board_model import (
    BoardModel,
    Point,
)
from kicad_autorouter.placement import (
    PlacementParams,
    run_placement,
)

from .helpers import make_fp, overlap_area


pytestmark = [pytest.mark.behavioral, pytest.mark.unit]


def _two_part_board(layer_b: str = "F.Cu", tht_b: bool = False, shared_net: bool = False):
    """Two 6x4mm parts 1mm apart in x, staggered 2mm in y (heavy overlap).

    The y-stagger keeps the pair in a generic position: exactly collinear
    head-on pairs are a measure-zero symmetric configuration where a
    deterministic local solver's symmetric manifold is invariant (pads
    slosh symmetrically, centroids lock, and the pair can re-stack instead
    of glancing off). Real boards are never bit-symmetric; the stagger
    preserves heavy initial overlap (~24mm^2) while letting the parts
    glance off each other as they would in practice.
    """
    def fp(ref, uuid, x, y, layer, tht, net_a, net_b):
        return make_fp(ref, uuid, x, y, (net_a, net_b),
                       layer=layer, footprint_id="test:R", hw=3.0, hh=2.0,
                       tht=tht,
                       pad_layers=("F.Cu", "B.Cu") if tht else ("F.Cu",),
                       pad_shape="circle", courtyard_origin=True)

    fa = fp("A", "uuid-a", 0.0, 0.0, "F.Cu", False, "SHARED" if shared_net else "N1", "N2")
    fb = fp("B", "uuid-b", 1.0, 2.0, layer_b, tht_b, "SHARED" if shared_net else "N3", "N4")
    fps = (fa, fb)
    edge = 30.0
    return BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={},
        by_ref={"A": fa, "B": fb},
        edge_cuts=(
            (Point(-edge, -edge), Point(edge, -edge)),
            (Point(edge, -edge), Point(edge, edge)),
            (Point(edge, edge), Point(-edge, edge)),
            (Point(-edge, edge), Point(-edge, -edge)),
        ),
        footprint_region={"uuid-a": 0, "uuid-b": 0},
    )


PARAMS = PlacementParams(
    max_iterations=30,  # 1mm/iter steps need the budget a 2mm vaulting solver did not
    convergence_eps_m=1e-15,
    repulsion_k_N_m2=1.0000000000000001e-07,
    attraction_k_N=5e-05,
    wall_k_N=0.01,
    wall_halo_m=0.003,
)


def test_same_layer_overlap_resolves():
    model = _two_part_board()
    before = overlap_area(model, {})
    prop = run_placement(model, PARAMS)
    after = overlap_area(model, prop.deltas)
    assert before > 10.0  # heavy initial overlap (6x4 rects 1mm apart)
    assert after == 0.0  # pushed fully apart


def test_tht_collides_across_layers():
    model = _two_part_board(layer_b="B.Cu", tht_b=True)
    prop = run_placement(model, PARAMS)
    assert overlap_area(model, prop.deltas) == 0.0


def test_cross_layer_smd_overlap_is_legal():
    """Opposite-side SMD courtyards may overlap in plan view (stacking).

    Legality mirrors the dynamics gate: no THT copper protrudes onto the
    far side, so a heavy plan-view overlap is not a violation.
    """
    from kicad_autorouter.placement.legality import check_legality

    model = _two_part_board(layer_b="B.Cu")
    assert overlap_area(model, {}) > 10.0
    rep = check_legality(model, {})
    assert rep.is_legal
    assert rep.overlapping_pairs == ()


def test_cross_layer_tht_pin_keepout_in_legality():
    """Cross-layer THT pairs are judged by pin copper, not courtyards.

    A B.Cu body nested inside an F.Cu THT courtyard but clear of the pin
    copper is legal; the same body sitting on a pin is illegal.
    """
    from kicad_autorouter.board_model import Pad
    from kicad_autorouter.placement.legality import check_legality

    def _tht_a():
        fa = make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                      layer="F.Cu", footprint_id="test:THT", hw=3.0, hh=2.0,
                      pad_dx=1.0, pad_shape="circle")
        tht_pads = tuple(
            Pad(
                number=p.number, net_name=p.net_name, position=p.position,
                size_mm=(2.0, 2.0), shape="circle", angle_deg=0.0,
                pad_type="thru_hole", drill_mm=0.8,
                layers=("*.Cu", "*.Mask"),
            )
            for p in fa.pads
        )
        return replace(fa, pads=tht_pads)

    def _board(fb):
        fa_tht = _tht_a()
        edge = 30.0
        return BoardModel(
            footprints=(fa_tht, fb),
            keepout_zones=(),
            nets={},
            by_ref={"A": fa_tht, "B": fb},
            edge_cuts=(
                (Point(-edge, -edge), Point(edge, -edge)),
                (Point(edge, -edge), Point(edge, edge)),
                (Point(edge, edge), Point(-edge, edge)),
                (Point(-edge, edge), Point(-edge, -edge)),
            ),
            footprint_region={"uuid-a": 0, "uuid-b": 0},
        )

    # B nested under A's courtyard (2.5mm^2 plan overlap) but 0.09mm clear
    # of the +x pin copper (r=1.41 at (1,0); B body bottom edge y=1.5).
    fb_clear = make_fp("B", "uuid-b", 1.0, 3.5, ("N3", "N4"),
                        layer="B.Cu", footprint_id="test:R", hw=3.0, hh=2.0,
                        pad_shape="rect")
    model = _board(fb_clear)
    assert overlap_area(model, {}) > 1.0
    rep = check_legality(model, {})
    assert rep.is_legal, rep.overlapping_pairs

    # Slide B onto A's +x pin: pin copper now inside B's courtyard.
    fb_on_pin = make_fp("B", "uuid-b", 1.0, 0.0, ("N3", "N4"),
                         layer="B.Cu", footprint_id="test:R", hw=3.0, hh=2.0,
                         pad_shape="rect")
    rep2 = check_legality(_board(fb_on_pin), {})
    assert not rep2.is_legal
    assert len(rep2.overlapping_pairs) == 1


def test_tube111_d2_r3_cross_layer_accepted():
    """tube111 input pose: D2 (F.Cu THT) vs R3 (B.Cu SMD) is not a violation.

    R3 sits inside D2's plan-view courtyard but ~3mm clear of D2's pin
    copper, so the cross-layer pin keep-out passes. The board as a whole
    is still illegal (same-layer squeezes elsewhere) and no cross-layer
    pair may remain flagged.
    """
    from pathlib import Path

    from kicad_autorouter.board_model import board_model
    from kicad_autorouter.placement.legality import check_legality
    from kicad_autorouter.sexpr import parse_file

    model = board_model(parse_file(Path(__file__).parent / "fixtures" / "tube111.kicad_pcb"))
    rep = check_legality(model, {})
    refs = {f.uuid: (f.ref, f.layer) for f in model.footprints}
    d2 = next(f.uuid for f in model.footprints if f.ref == "D2")
    r3 = next(f.uuid for f in model.footprints if f.ref == "R3")
    assert not any({a, b} == {d2, r3} for a, b, _ in rep.overlapping_pairs)
    assert not rep.is_legal  # same-layer squeezes elsewhere still count
    assert all(
        refs[a][1] == refs[b][1] for a, b, _ in rep.overlapping_pairs
    ), "only same-layer pairs may be flagged"
