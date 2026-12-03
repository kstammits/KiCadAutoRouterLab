"""Courtyard collision behavior: shape parsing, overlap force, layer gating, leniency, RV1 scenarios.

Tests the emergent behavior of courtyard repulsion without depending on halo internals.
"""

import math
from dataclasses import replace

import pytest

from kicad_autorouter.board_model import Point, Footprint
from kicad_autorouter.placement import PlacementParams, run_placement
from kicad_autorouter.placement import _courtyard_outline_polygon, _footprint_courtyard_polygon

from tests.helpers import make_board, make_fp, make_rect_courtyard, overlap_area


pytestmark = [pytest.mark.behavioral, pytest.mark.unit]


def _board(fps):
    return make_board(fps, edge=100.0)


def _base_params(**kw):
    base = dict(
        max_iterations=50,
        convergence_eps_m=1e-15,
        repulsion_k_N_m2=1.0000000000000001e-07,
        attraction_k_N=5e-05,
        wall_k_N=0.002,
        wall_halo_m=0.003,
        wall_exponent=1.0,
        momentum_alpha=0.0,
    )
    base.update(kw)
    return PlacementParams(**base)


# ---------------------------------------------------------------------------
# RV1-like fixture builders
# ---------------------------------------------------------------------------

def make_rv1_like(ref: str, uuid: str, x: float, y: float, angle_deg: float = 0.0, locked: bool = True):
    """RV1 slide potentiometer: ~76x10mm courtyard on F.Cu, 3 THT pads at ends, 4 mounting holes.
    
    Matches DCCF RV1: courtyard segments with reversed top edge (left->right instead of right->left),
    pads at local (0,0), (0,3.5), (73.5,0) + 4 MP pads.
    """
    from tests.helpers import make_tht_pad
    
    # Local pad positions (before rotation/translation)
    # Pad 1 at origin, Pad 2 at (0, 3.5), Pad 3 at (73.5, 0)
    # MP pads at (4.15, 5.95), (5.35, -2.45), (68.15, -2.45), (69.35, 5.95)
    local_pads = [
        (0.0, 0.0, "1", "B1"),
        (0.0, 3.5, "2", "Net-RV1-Pad2"),
        (73.5, 0.0, "3", "VR+"),
        (4.15, 5.95, "MP", None),
        (5.35, -2.45, "MP", None),
        (68.15, -2.45, "MP", None),
        (69.35, 5.95, "MP", None),
    ]
    
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    
    pads = []
    for lx, ly, num, net in local_pads:
        bx = x + lx * cos_a - ly * sin_a
        by = y + lx * sin_a + ly * cos_a
        pad = replace(
            make_tht_pad(num, net, drill_mm=1.2, size_mm=(1.75, 1.75)),
            position=Point(bx, by),
        )
        pads.append(pad)
    
    # RV1 courtyard segments (in local coords, centered at origin)
    # DCCF RV1 has reversed top edge: (-1.25, 6.75) -> (74.75, 6.75) i.e. left to right
    # instead of right to left. This tests polygonize handles unordered segments.
    local_courtyard = [
        (Point(-1.25, -3.25), Point(74.75, -3.25)),   # bottom: left -> right
        (Point(74.75, -3.25), Point(74.75, 6.75)),    # right: bottom -> top
        (Point(-1.25, 6.75), Point(74.75, 6.75)),     # top: LEFT -> RIGHT (REVERSED!)
        (Point(-1.25, -3.25), Point(-1.25, 6.75)),    # left: bottom -> top
    ]
    
    # Rotate courtyard segments to board coords
    board_courtyard = []
    for a, b in local_courtyard:
        ax = x + a.x_mm * cos_a - a.y_mm * sin_a
        ay = y + a.x_mm * sin_a + a.y_mm * cos_a
        bx = x + b.x_mm * cos_a - b.y_mm * sin_a
        by = y + b.x_mm * sin_a + b.y_mm * cos_a
        board_courtyard.append((Point(ax, ay), Point(bx, by)))
    
    return Footprint(
        ref=ref,
        footprint_id="Potentiometer_THT:Potentiometer_Bourns_PTA6043_Single_Slide",
        layer="F.Cu",
        x_mm=x,
        y_mm=y,
        angle_deg=angle_deg,
        pads=tuple(pads),
        courtyard=tuple(board_courtyard),
        locked=locked,
        uuid=uuid,
        ghost=False,
        ghost_attractions=(),
    )


def make_disc_cap(ref: str, uuid: str, x: float, y: float, diameter: float = 2.0):
    """Small disc capacitor: ~circular courtyard approximation, 2 SMD pads."""
    hw = diameter / 2.0
    hh = diameter / 2.0
    # 8-segment polygon approximation of circle
    import math
    segs = []
    n_seg = 8
    for i in range(n_seg):
        a1 = 2 * math.pi * i / n_seg
        a2 = 2 * math.pi * (i + 1) / n_seg
        x1 = x + hw * math.cos(a1)
        y1 = y + hh * math.sin(a1)
        x2 = x + hw * math.cos(a2)
        y2 = y + hh * math.sin(a2)
        segs.append((Point(x1, y1), Point(x2, y2)))
    
    pad1 = replace(
        make_fp("", "", 0, 0, ("NET1",), pad_layers=("F.Cu", "F.Paste", "F.Mask")).pads[0],
        number="1",
        net_name="NET1",
        position=Point(x - 1.0, y),
    )
    pad2 = replace(
        make_fp("", "", 0, 0, ("NET2",), pad_layers=("F.Cu", "F.Paste", "F.Mask")).pads[0],
        number="2",
        net_name="NET2",
        position=Point(x + 1.0, y),
    )
    
    return Footprint(
        ref=ref,
        footprint_id="Capacitor_SMD:C_Disc_D2.0mm",
        layer="F.Cu",
        x_mm=x,
        y_mm=y,
        angle_deg=0.0,
        pads=(pad1, pad2),
        courtyard=tuple(segs),
        locked=False,
        uuid=uuid,
        ghost=False,
        ghost_attractions=(),
    )


def make_smd_resistor(ref: str, uuid: str, x: float, y: float, net_a: str, net_b: str, hw: float = 1.5, hh: float = 1.0):
    """Standard 0805-style SMD resistor with rectangular courtyard."""
    return make_fp(ref, uuid, x, y, (net_a, net_b), hw=hw, hh=hh, pad_layers=("F.Cu",))


# ---------------------------------------------------------------------------
# Test Classes
# ---------------------------------------------------------------------------


class TestCourtyardGapRepair:
    """Micro-gap courtyards must collide as their full declared body."""

    def test_mover_is_ejected_from_gapped_courtyard(self):
        large = make_smd_resistor(
            "LARGE", "uuid-large", 0.0, 0.0, "N1", "N2", hw=5.0, hh=5.0
        )
        gapped = (
            (Point(-5, -5), Point(5, -5)),
            (Point(5, -5), Point(5, 5)),
            (Point(5, 5), Point(0.005, 5)),
            (Point(-0.005, 5), Point(-5, 5)),
            (Point(-5, 5), Point(-5, -5)),
        )
        large = replace(large, courtyard=gapped, locked=True)
        # Small part is well inside the 10x10 body but outside the thin pad
        # strip the old fallback used.
        small = make_smd_resistor(
            "SMALL", "uuid-small", 0.0, 3.0, "N3", "N4", hw=1.0, hh=0.5
        )
        model = _board([large, small])

        prop = run_placement(model, _base_params(max_iterations=300))

        final_area = overlap_area(
            model, prop.deltas, uuids=("uuid-large", "uuid-small")
        )
        assert final_area < 0.01, (
            f"gapped courtyard should eject contained part, got {final_area:.3f}mm²"
        )


class TestOverlapForce:
    """Overlap repulsion force mechanics."""

    def test_overlap_resolves_to_zero_area(self):
        """Run to convergence: final intersection area ~0."""
        fa = make_smd_resistor("A", "uuid-a", 0.0, 0.0, "N1", "N2", hw=3.0, hh=2.0)
        fb = make_smd_resistor("B", "uuid-b", 1.0, 0.0, "N3", "N4", hw=3.0, hh=2.0)  # Heavy overlap
        model = _board([fa, fb])
        prop = run_placement(model, _base_params(max_iterations=200))
        
        final_area = overlap_area(model, prop.deltas)
        assert final_area <= 1e-6, f"Overlap should resolve to ~0, got {final_area:.6f}mm²"


class TestRV1Scenarios:
    """DCCF RV1 regression scenarios: resistor migration, pad attraction, clustering."""

    def test_resistor_migrates_out_of_rv1_courtyard(self):
        """Resistor placed inside RV1 courtyard gets pushed OUT, not tangential migration."""
        rv1 = make_rv1_like("RV1", "uuid-rv1", 0.0, 0.0, 0.0, locked=True)
        
        # Resistor centered in RV1 courtyard (at x=37, y=1.75)
        resistor = make_smd_resistor("R1", "uuid-r1", 37.0, 1.75, "NET_A", "NET_B", hw=1.5, hh=1.0)
        
        model = _board([rv1, resistor])
        # NOTE (SI damping): the damped escape needs ~200 iterations to
        # cover the ~6mm to the top edge; direction was always correct
        # (nearest-edge MTV escape), only the runway changed.
        prop = run_placement(model, _base_params(max_iterations=200))

        # Check final position - should be outside RV1 courtyard
        dx, dy, da = prop.deltas.get("uuid-r1", (0, 0, 0))
        final_x = 37.0 + dx
        final_y = 1.75 + dy
        
        # RV1 courtyard spans x: -1.25 to 74.75, y: -3.25 to 6.75
        # Resistor courtyard half-width 1.5, half-height 1.0
        # So resistor center must be outside: x < -2.75 or x > 76.25 or y < -4.25 or y > 7.75
        outside = (
            final_x < -2.75 or final_x > 76.25 or
            final_y < -4.25 or final_y > 7.75
        )
        assert outside, f"Resistor should be pushed outside RV1 courtyard, ended at ({final_x:.2f}, {final_y:.2f})"

    def test_resistor_attracted_to_rv1_pad_stays_outside_courtyard(self):
        """Resistor shares net with RV1 pad at courtyard edge -> attraction pulls toward pad,
        courtyard repulsion keeps it outside."""
        rv1 = make_rv1_like("RV1", "uuid-rv1", 0.0, 0.0, 0.0, locked=True)
        
        # RV1 pad 1 is at local (0,0) -> board (0,0)
        # Place resistor FAR from RV1 (outside halo reach) so only attraction acts initially
        # Halo reach = min(1.5*(1.5+38), 3) = 3mm (capped)
        # Place at x=-10 so gap = 8.75mm > halo_reach
        resistor = make_smd_resistor("R1", "uuid-r1", -10.0, 0.0, "B1", "NET_B", hw=1.5, hh=1.0)
        
        model = _board([rv1, resistor])
        # NOTE (SI force scales): ka=0.002 loses to the ~mN Coulomb field
        # of RV1's 7 pads at 10mm, so the part drifts away. ka=0.01 wins
        # the approach while wall=0.08 (8x margin at contact) still holds
        # the courtyard edge — the calibrated balance this scenario pins.
        prop = run_placement(model, _base_params(
            max_iterations=100,
            attraction_k_N=0.01,
            wall_k_N=0.08,
        ))
        
        dx, dy, da = prop.deltas.get("uuid-r1", (0, 0, 0))
        final_x = -10.0 + dx
        final_y = 0.0 + dy
        
        # Should move toward RV1 (positive x) but not enter courtyard (x > -1.25 - 1.5 = -2.75)
        assert final_x > -10.0, "Should move toward RV1 pad"
        assert final_x <= -2.75, f"Should not enter RV1 courtyard (x <= -2.75), got {final_x:.2f}"

    def test_multiple_resistors_cluster_near_rv1_pads_no_overlap(self):
        """3 resistors sharing nets with RV1's 3 pads -> converge near pads, zero courtyard overlap."""
        rv1 = make_rv1_like("RV1", "uuid-rv1", 0.0, 0.0, 0.0, locked=True)
        
        # RV1 pads: "1"=B1 at (0,0), "2"=Net-RV1-Pad2 at (0,3.5), "3"=VR+ at (73.5,0)
        r1 = make_smd_resistor("R1", "uuid-r1", -5.0, 0.0, "B1", "GND", hw=1.5, hh=1.0)
        r2 = make_smd_resistor("R2", "uuid-r2", -5.0, 3.5, "Net-RV1-Pad2", "GND", hw=1.5, hh=1.0)
        r3 = make_smd_resistor("R3", "uuid-r3", 78.5, 0.0, "VR+", "GND", hw=1.5, hh=1.0)
        
        model = _board([rv1, r1, r2, r3])
        prop = run_placement(model, _base_params(
            max_iterations=200,
            attraction_k_N=0.002,
        ))
        
        # Check no courtyard overlaps
        from kicad_autorouter.board_model import apply_deltas
        from kicad_autorouter.placement import _collect_pad_nodes
        import numpy as np
        
        moved = apply_deltas(model, prop.deltas)
        pads, _, uuid_to_idx, _, _ = _collect_pad_nodes(moved)
        pos = np.array([(p.position.x_mm, p.position.y_mm) for p in pads])
        
        polys = {}
        for ref in ["RV1", "R1", "R2", "R3"]:
            fp = moved.by_ref[ref]
            polys[ref] = _footprint_courtyard_polygon(
                fp, pad_positions=pos, pad_indices=uuid_to_idx.get(fp.uuid, [])
            )
        
        # Check all pairs
        refs = ["RV1", "R1", "R2", "R3"]
        for i, a in enumerate(refs):
            for b in refs[i+1:]:
                pa, pb = polys[a], polys[b]
                if not pa.is_empty and not pb.is_empty:
                    area = pa.intersection(pb).area
                    assert area <= 1e-6, f"{a}/{b} courtyard overlap: {area:.6f}mm²"
        
        # Check resistors moved toward their respective pads
        for ref, expected_region in [("R1", "left"), ("R2", "left"), ("R3", "right")]:
            fp = model.by_ref[ref]
            dx, dy, _ = prop.deltas.get(fp.uuid, (0, 0, 0))
            final_x = fp.x_mm + dx
            if expected_region == "left":
                assert final_x < 0, f"{ref} should stay on left side near pad"
            else:
                assert final_x > 50, f"{ref} should stay on right side near pad"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])