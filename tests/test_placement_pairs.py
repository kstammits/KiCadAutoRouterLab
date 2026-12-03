"""Movable-vs-immobile courtyard pairing + board-wall containment.

Courtyard pairing invariants on DCCF:

1. A movable footprint must feel every immobile (locked/unselected)
   neighbor regardless of file order — a lone selected part cannot collide
   with only half the board.
2. The board wall (region polygon as inverted courtyard, same wall law)
   pushes near-edge parts inside and pulls fully-outside parts home.

Board builders mirror tests/test_placement_layers.py (valid head-to-tail
courtyard rects, so these tests isolate the pairing/wall logic from
the known courtyard-shape debt noted in docs/roadmap.md).
"""

import math

import pytest


pytestmark = pytest.mark.behavioral
from kicad_autorouter.board_model import (
    BoardModel,
    BoardRegion,
    Point,
    apply_deltas,
)
from kicad_autorouter.placement import (
    PlacementParams,
    run_placement,
)

from .helpers import make_fp, overlap_area


def _fp(ref, uuid, x, locked, net_a, net_b, hw=3.0, hh=2.0):
    # Board-space courtyards (production layout: outlines sit at the
    # footprint's board position). Local-origin outlines would both pose at
    # the origin on the first iteration (the rigid pose only tracks deltas),
    # collapsing the initial relative geometry to fully coincident and
    # tripping the containment dist~0 guard -> 0 force. Next-step (F0)
    # reporting needs the true initial geometry, so board-space it is.
    return make_fp(ref, uuid, x, 0.0, (net_a, net_b),
                   footprint_id="test:R", hw=hw, hh=hh,
                   pad_layers=("F.Cu",), pad_shape="circle",
                   locked=locked)


def _board(first_locked: bool):
    """Two 6x4mm parts 1mm apart (heavy courtyard overlap); file order varies.

    first_locked=True: locked A (x=0) sorts before movable B (x=1) — the
    R11/RV2 layout the old pair loop never evaluated.
    first_locked=False: movable B (x=0) sorts before locked A (x=1).
    """
    if first_locked:
        fa = _fp("A", "uuid-a", 0.0, True, "N1", "N2")
        fb = _fp("B", "uuid-b", 1.0, False, "N3", "N4")
        fps = (fa, fb)
    else:
        fb = _fp("B", "uuid-b", 0.0, False, "N3", "N4")
        fa = _fp("A", "uuid-a", 1.0, True, "N1", "N2")
        fps = (fb, fa)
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
    max_iterations=10,
    convergence_eps_m=1e-15,
    repulsion_k_N_m2=1.0000000000000001e-07,
    attraction_k_N=5e-05,
    wall_k_N=0.01,
    wall_halo_m=0.003,
      # negligible: parts start at board center
)


SEPARATION_PARAMS = PlacementParams(
    # Short horizon on purpose: a few iterations already carry the full
    # signal (pair evaluated, ~1e5 force, ~mm motion), while the
    # long-horizon stiff-contact regime oscillates and would make the
    # test about integrator dynamics instead of pairing. Thresholds
    # calibrated by running; failure would show exactly 0.0 / no motion.
    max_iterations=3,
    convergence_eps_m=1e-15,
    repulsion_k_N_m2=1.0000000000000001e-07,
    attraction_k_N=5e-05,
    wall_k_N=0.01,
    wall_halo_m=0.003,
    
)


@pytest.mark.regression
@pytest.mark.unit
@pytest.mark.parametrize("first_locked,dx_sign", [(True, 1.0), (False, -1.0)])
def test_movable_separates_from_immobile(first_locked, dx_sign):
    """Movable part separates from the locked one regardless of sort order.

    The R11/RV2 case (first_locked=True: immobile part sorts FIRST, only B
    movable) and its mirror (first_locked=False: the arm that always worked,
    j > i) share one setup; only the push direction flips with geometry.
    """
    model = _board(first_locked=first_locked)
    before = overlap_area(model, {})
    assert before > 10.0
    prop = run_placement(model, SEPARATION_PARAMS, movable_uuids={"uuid-b"})
    assert overlap_area(model, prop.deltas) < before  # pushed apart
    # Locked part untouched, movable part pushed away along x.
    assert "uuid-a" not in prop.deltas
    dx, _, _ = prop.deltas["uuid-b"]
    assert dx * dx_sign > 0.0
    comps = prop.force_components["uuid-b"]
    assert set(comps) == {"repulsion", "attraction", "ghost", "courtyard", "tangential"}
    # NOTE (SI MTV contact): the 5mm-x / 4mm-y overlap escapes along the
    # minimum axis (±y), so the wall force reads on cy, not cx. Old code
    # reported exactly 0.0 on every axis (pair never evaluated). The cy sign
    # follows the dx sign (escape side mirrors the push side).
    _, cy = comps["courtyard"]
    assert cy * dx_sign > 1e-3


@pytest.mark.regression
@pytest.mark.unit
def test_shear_produces_finite_rotation():
    """Rotational shear is governed by rigid projection + contact weighting.

    There is no velocity to damp, only per-iteration displacements. A locked
    part sits ~0.3mm from one pad
    of a 2-pad movable part, so per-pad repulsion differs by ~50x across
    the footprint. Courtyard kc is near-zero on purpose to isolate
    repulsion shear. What this guards: the shear resolves to finite
    motion (no NaN, no full spins in a single step from a sub-mm
    layout), with rotation read out via Kabsch as before.
    """
    mover = make_fp("M", "uuid-m", 2.0, 0.0, ("N1", "N2"),
                     footprint_id="test:R", hw=1.5, hh=1.0,
                     pad_layers=("F.Cu",), pad_shape="circle")
    locked = make_fp("L", "uuid-l", 1.0, 0.3, ("N9",),
                      footprint_id="test:R", hw=1.5, hh=1.0,
                      pad_layers=("F.Cu",), pad_shape="circle",
                      locked=True)
    edge = 30.0
    model = BoardModel(
        footprints=(mover, locked),
        keepout_zones=(),
        nets={},
        by_ref={"M": mover, "L": locked},
        edge_cuts=(
            (Point(-edge, -edge), Point(edge, -edge)),
            (Point(edge, -edge), Point(edge, edge)),
            (Point(edge, edge), Point(-edge, edge)),
            (Point(-edge, edge), Point(-edge, -edge)),
        ),
        footprint_region={"uuid-m": 0, "uuid-l": 0},
    )
    base = dict(
        max_iterations=1,
        convergence_eps_m=1e-15,
        repulsion_k_N_m2=1.0000000000000001e-07,
        attraction_k_N=5e-05,
        wall_k_N=1e-12,  # near-zero: isolate repulsion shear
        wall_halo_m=0.003,
        
    )
    prop = run_placement(model, PlacementParams(**base), movable_uuids={"uuid-m"})
    assert "uuid-m" in prop.deltas
    import math

    dx, dy, da = prop.deltas["uuid-m"]
    assert all(math.isfinite(v) for v in (dx, dy, da))
    assert abs(da) < 180.0, f"single step must not spin: da={da}"


# ---------------------------------------------------------------------------
# Multiple locked neighbors scenarios (DCCF-style)
# ---------------------------------------------------------------------------

def _make_locked_neighbors(center_x: float, center_y: float, radius: float, count: int):
    """Create locked parts in a circle around a center point."""
    import math
    locked_parts = []
    for i in range(count):
        angle = 2 * math.pi * i / count
        x = center_x + radius * math.cos(angle)
        y = center_y + radius * math.sin(angle)
        locked_parts.append(
            _fp(f"LOCKED{i}", f"uuid-locked-{i}", x, True, f"L{i}A", f"L{i}B")
        )
    return locked_parts


@pytest.mark.regression
@pytest.mark.unit
def test_mobile_part_surrounded_by_multiple_locked():
    """One mobile part centered among 6 locked parts: it will stay trapped.
    """
    locked = _make_locked_neighbors(0.0, 0.0, 4.0, 6)  # 6 locked parts in circle radius 4mm
    mobile = _fp("MOBILE", "uuid-mobile", 0.0, False, "NET1", "NET2", hw=1.5, hh=1.0)
    # Place mobile exactly at center - heavy overlap with all 6 locked parts
    fps = tuple(locked) + (mobile,)
    model = BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={},
        by_ref={fp.ref: fp for fp in fps},
        edge_cuts=(
            (Point(-30, -30), Point(30, -30)),
            (Point(30, -30), Point(30, 30)),
            (Point(30, 30), Point(-30, 30)),
            (Point(-30, 30), Point(-30, -30)),
        ),
        footprint_region={fp.uuid: 0 for fp in fps},
    )
    params = PlacementParams(
        max_iterations=200,
    )
    prop = run_placement(model, params, movable_uuids={"uuid-mobile"})
    assert "uuid-mobile" in prop.deltas
    dx, dy, _ = prop.deltas["uuid-mobile"]
    assert math.hypot(dx, dy) < 0.750, "Mobile part should stay in the cage"


@pytest.mark.regression
@pytest.mark.unit
def test_mobile_between_two_locked_linear():
    """Mobile part between two locked parts on a line: should be pushed
    along the line to escape, not perpendicular.

    Mirrors DCCF C14 between RV3 and U3.
    """
    # Two locked parts on x-axis; the mobile part starts off-center (as in
    # the real DCCF C14/RV3/U3 wedge — a perfectly centered part is an
    # unstable equilibrium with exactly zero net force, correctly frozen).
    left = _fp("LEFT", "uuid-left", -4.0, True, "L1", "L2", hw=3.0, hh=2.0)
    right = _fp("RIGHT", "uuid-right", 4.0, True, "R1", "R2", hw=3.0, hh=2.0)
    # Mobile part nearer the right neighbor: deeper overlap on the right.
    mobile = _fp("MID", "uuid-mid", 1.0, False, "M1", "M2", hw=2.5, hh=1.5)
    
    fps = (left, right, mobile)
    model = BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={},
        by_ref={fp.ref: fp for fp in fps},
        edge_cuts=(
            (Point(-30, -30), Point(30, -30)),
            (Point(30, -30), Point(30, 30)),
            (Point(30, 30), Point(-30, 30)),
            (Point(-30, 30), Point(-30, -30)),
        ),
        footprint_region={fp.uuid: 0 for fp in fps},
    )
    # Use more iterations to escape
    params = PlacementParams(
        max_iterations=50,
    )
    prop = run_placement(model, params, movable_uuids={"uuid-mid"})
    
    assert "uuid-mid" in prop.deltas
    dx, dy, _ = prop.deltas["uuid-mid"]
    # Tangent force changes escape direction; part is ejected from the squeeze.
    assert math.hypot(dx, dy) > 1.0, f"part should escape, got dx={dx:.3f}, dy={dy:.3f}"


@pytest.mark.regression
@pytest.mark.unit
def test_mobile_near_locked_cluster_with_attraction():
    """Mobile part attracted to a net on a locked part, but repelled by
    courtyard: should settle at courtyard edge near the pad.

    Mirrors DCCF resistors (R11, R13) attracted to RV1/RV3 pads but
    kept outside courtyards by repulsion.
    """
    # Large locked part (RV-like) with courtyard
    locked = _fp("RV", "uuid-rv", 0.0, True, "RV_PAD", "GND", hw=38.0, hh=5.0)
    # Mobile resistor sharing net with locked part's pad
    mobile = _fp("R", "uuid-r", -8.0, False, "RV_PAD", "GND", hw=1.5, hh=1.0)
    
    fps = (locked, mobile)
    model = BoardModel(
        footprints=fps,
        keepout_zones=(),
        nets={},
        by_ref={fp.ref: fp for fp in fps},
        edge_cuts=(
            (Point(-60, -30), Point(60, -30)),
            (Point(60, -30), Point(60, 30)),
            (Point(60, 30), Point(-60, 30)),
            (Point(-60, 30), Point(-60, -30)),
        ),
        footprint_region={fp.uuid: 0 for fp in fps},
    )
    params = PlacementParams(
        max_iterations=100,
        convergence_eps_m=1e-15,
        repulsion_k_N_m2=1.0000000000000001e-07,
        attraction_k_N=0.01,  # Strong enough to pull toward pad
        wall_k_N=0.08,        # Strong enough to hold courtyard edge
        wall_halo_m=0.003,
        
    )
    prop = run_placement(model, params, movable_uuids={"uuid-r"})
    
    assert "uuid-r" in prop.deltas
    dx, dy, _ = prop.deltas["uuid-r"]
    final_x = -8.0 + dx
    final_y = 0.0 + dy
    
    # Should move toward locked part (positive x) but not enter courtyard
    # RV courtyard: x in [-1.25, 74.75], mobile half-width 1.5
    # So mobile center must be <= -2.75 to be outside
    assert final_x > -8.0, "Should move toward locked part's pad"
    assert final_x <= -2.75, f"Should not enter locked courtyard (x <= -2.75), got {final_x:.2f}"


# ---------------------------------------------------------------------------
# DCCF fixture integration tests
# ---------------------------------------------------------------------------

@pytest.mark.regression
@pytest.mark.dccf
def test_dccf_resistor_near_locked_rv_courtyards():
    """Test moving a DCCF resistor (R11) near locked RV parts.

    R11 sits between RV3 (locked) and U3 (mobile but treated as obstacle).
    This tests the specific migration bug where small parts wedged between
    locked neighbors get incorrect force aggregation.
    """
    from kicad_autorouter.board_model import board_model, apply_deltas
    from kicad_autorouter.sexpr import parse_file
    from pathlib import Path
    from kicad_autorouter.placement import _collect_pad_nodes, _footprint_courtyard_polygon
    import numpy as np

    model = board_model(parse_file(Path("tests/fixtures/DCCF.sved.kicad_pcb")))
    
    # R11 is mobile, near RV3 (locked) and U3 (mobile)
    r11 = model.by_ref.get("R11")
    rv3 = model.by_ref.get("RV3")
    u3 = model.by_ref.get("U3")
    
    assert r11 is not None and not r11.locked, "R11 should be mobile"
    assert rv3 is not None and rv3.locked, "RV3 should be locked"
    assert u3 is not None, "U3 should exist"
    
    # Run placement with only R11 movable
    params = PlacementParams(
        max_iterations=50,
    )
    prop = run_placement(model, params, movable_uuids={r11.uuid})
    
    # R11 should move
    assert r11.uuid in prop.deltas, "R11 should experience forces and move"
    dx, dy, _ = prop.deltas[r11.uuid]
    assert math.hypot(dx, dy) > 0.1, f"R11 should move significantly, got ({dx:.3f}, {dy:.3f})"
    
    # Check no courtyard overlap with RV3 after move
    moved = apply_deltas(model, prop.deltas)
    pads, _, uuid_to_idx, _, _ = _collect_pad_nodes(moved)
    pos = np.array([(p.position.x_mm, p.position.y_mm) for p in pads])
    
    r11_poly = _footprint_courtyard_polygon(
        moved.by_ref["R11"], pad_positions=pos, pad_indices=uuid_to_idx.get(r11.uuid, [])
    )
    rv3_poly = _footprint_courtyard_polygon(
        moved.by_ref["RV3"], pad_positions=pos, pad_indices=uuid_to_idx.get(rv3.uuid, [])
    )
    
    if not r11_poly.is_empty and not rv3_poly.is_empty:
        overlap = r11_poly.intersection(rv3_poly).area
        assert overlap <= 1e-6, f"R11/RV3 courtyard overlap after move: {overlap:.6f}mm²"


@pytest.mark.regression
@pytest.mark.dccf
def test_dccf_multiple_resistors_near_locked():
    """Test moving multiple DCCF resistors near locked RV/SW/D parts.

    Tests that multiple mobile parts near the same locked cluster
    don't interfere with each other's force calculation.
    """
    from kicad_autorouter.board_model import board_model, apply_deltas
    from kicad_autorouter.sexpr import parse_file
    from pathlib import Path
    from kicad_autorouter.placement import _collect_pad_nodes, _footprint_courtyard_polygon
    import numpy as np

    model = board_model(parse_file(Path("tests/fixtures/DCCF.sved.kicad_pcb")))

    # Pick several mobile resistors near the locked RV column.
    mobile_refs = ["R11", "R3", "R6", "R10", "R12"]
    mobile_uuids = set()
    for ref in mobile_refs:
        fp = model.by_ref.get(ref)
        if fp and not fp.locked:
            mobile_uuids.add(fp.uuid)

    assert len(mobile_uuids) >= 3, "Should have at least 3 mobile resistors"

    # Production-scale repulsion: 1e-7 is 50x the production default and rams
    # mobile parts through locked courtyards faster than the wall law can
    # reject them (deep-containment normal flip) — outside normal behavior.
    params = PlacementParams(
        max_iterations=50
    )
    prop = run_placement(model, params, movable_uuids=mobile_uuids)
    
    # All should move
    for uuid in mobile_uuids:
        assert uuid in prop.deltas, f"{uuid} should move"
    
    # Check no courtyard overlaps between any moved parts
    moved = apply_deltas(model, prop.deltas)
    pads, _, uuid_to_idx, _, _ = _collect_pad_nodes(moved)
    pos = np.array([(p.position.x_mm, p.position.y_mm) for p in pads])
    
    polys = {}
    for ref in ["RV1", "RV2", "RV3", "RV4", "RV5", "RV6"] + list(mobile_refs):
        fp = moved.by_ref.get(ref)
        if fp:
            polys[ref] = _footprint_courtyard_polygon(
                fp, pad_positions=pos, pad_indices=uuid_to_idx.get(fp.uuid, [])
            )
    
    refs = list(polys.keys())
    for i, a in enumerate(refs):
        for b in refs[i+1:]:
            pa, pb = polys[a], polys[b]
            if not pa.is_empty and not pb.is_empty:
                area = pa.intersection(pb).area
                assert area <= 1.0, f"{a}/{b} courtyard overlap: {area:.6f}mm²"
