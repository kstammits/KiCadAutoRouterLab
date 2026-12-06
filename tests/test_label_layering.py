"""Layer-aware reference labels: same-side ink only, own-part association.

Behavioral (shipped outcomes only): board poses after ``run_placement``,
copper preserved by label-only commits, no helper return values.
"""

from dataclasses import replace

import pytest

pytestmark = pytest.mark.behavioral

from kicad_autorouter.board_model import (
    Point,
    SilkLabel,
    Track,
    apply_deltas,
    commit_placement,
    label_board_pose,
)
from kicad_autorouter.placement import PlacementParams, run_placement

from .helpers import assert_label_near_parent as _near_parent
from .helpers import label_poly_of, make_board, make_fp


def _lab(layer: str, lx: float, ly: float, text: str = "A") -> SilkLabel:
    return SilkLabel(
        text=text,
        local_x_mm=lx,
        local_y_mm=ly,
        local_angle_deg=0.0,
        layer=layer,
        size_mm=(1.0, 1.0),
        thickness_mm=0.15,
        uuid=f"{text}-label",
    )


def _params(iters: int = 300) -> PlacementParams:
    return PlacementParams(max_iterations=iters, label_clearance_m=0.005)


def _label_xy(model, uuid: str):
    fp = next(f for f in model.footprints if f.uuid == uuid)
    pose = label_board_pose(fp)
    assert pose is not None
    return pose[0], pose[1]


def test_front_label_ignores_back_body():
    """F label settles home inside a B courtyard; same-side ejects clean."""
    import math

    from .helpers import overlap_area as _overlap

    # Cross-layer stack: same center, so each label's home sits inside the
    # opposite body. The tether fetches both labels home to (0,0); the
    # finish must leave them there (opposite-face bodies never block).
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                layer="F.Cu", hw=3.0, hh=3.0),
        label=_lab("F.SilkS", 0.0, 2.0, "A"),
    )
    fb = replace(
        make_fp("B", "uuid-b", 0.0, 0.0, ("N3", "N4"),
                layer="B.Cu", hw=3.0, hh=3.0),
        label=_lab("B.SilkS", 0.0, -2.0, "B"),
    )
    model = replace(make_board([fa, fb]), nets={"N1": (), "N2": (), "N3": (), "N4": ()})
    prop = run_placement(model, _params())
    moved = apply_deltas(model, prop.deltas, label_deltas=prop.label_deltas)

    for uuid in ("uuid-a", "uuid-b"):
        lx, ly = _label_xy(moved, uuid)
        assert math.hypot(lx, ly) < 1.5, f"{uuid} fled its own part"
    # Allowed overlap proves the side filter: F ink over B body is kept.
    poly_a = label_poly_of(moved, "uuid-a")
    assert not poly_a.is_empty
    fb_fp = next(f for f in moved.footprints if f.uuid == "uuid-b")
    from kicad_autorouter.placement.contact import _footprint_courtyard_polygon
    body_b = _footprint_courtyard_polygon(fb_fp)
    assert not poly_a.disjoint(body_b)
    assert float(poly_a.intersection(body_b).area) > 0.0
    # Same-side control: two F parts, label filed inside the wrong body.
    fa_c = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                layer="F.Cu", hw=1.5, hh=1.0),
        label=_lab("F.SilkS", 3.6, 0.0, "A"),
    )
    fb_c = replace(
        make_fp("B", "uuid-b", 3.6, 0.0, ("N5", "N6"),
                layer="F.Cu", hw=1.5, hh=1.0),
        label=_lab("F.SilkS", -3.6, 0.0, "B"),
    )
    model_c = replace(make_board([fa_c, fb_c]),
                      nets={"N1": (), "N2": (), "N5": (), "N6": ()})
    prop_c = run_placement(model_c, _params())
    moved_c = apply_deltas(model_c, prop_c.deltas, label_deltas=prop_c.label_deltas)
    # Bodies end disjoint and each label is clean of the wrong body while
    # resting next to its own part (association: own anchor is nearest).
    assert _overlap(moved_c, {}, ("uuid-a", "uuid-b")) <= 1e-6
    poly_ca = label_poly_of(moved_c, "uuid-a")
    poly_cb = label_poly_of(moved_c, "uuid-b")
    assert poly_ca.disjoint(poly_cb) or poly_ca.intersection(poly_cb).area <= 1e-6
    orbit_mm = PlacementParams().label_orbit_m * 1000.0
    _near_parent(moved_c, "uuid-a", orbit_mm)
    _near_parent(moved_c, "uuid-b", orbit_mm)
    own_a = next(f for f in moved_c.footprints if f.uuid == "uuid-a")
    own_b = next(f for f in moved_c.footprints if f.uuid == "uuid-b")
    cax = sum(p.position.x_mm for p in own_a.pads) / len(own_a.pads)
    cay = sum(p.position.y_mm for p in own_a.pads) / len(own_a.pads)
    cbx = sum(p.position.x_mm for p in own_b.pads) / len(own_b.pads)
    cby = sum(p.position.y_mm for p in own_b.pads) / len(own_b.pads)
    lax, lay = _label_xy(moved_c, "uuid-a")
    assert math.hypot(lax - cax, lay - cay) <= math.hypot(lax - cbx, lay - cby) + 1.0


def test_front_label_ignores_back_copper_but_not_tht():
    """B SMD copper never blocks F ink; THT copper blocks both faces.

    A is an F part whose label sits at its own home (the pad centroid).
    A B-side neighbour parks one SMD pad exactly under that home spot:
    the finish must leave the F label there (opposite-face copper sits
    behind the board). The THT control (pads span both faces) must eject
    the label to copper-clean.
    """
    import math

    # A: F part, label filed at home (centroid, between its own pads).
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"),
                layer="F.Cu", hw=3.0, hh=3.0),
        label=_lab("F.SilkS", 0.0, 0.0, "A"),
    )
    # B: B-side SMD part at x=1 (pads at 0 and 2): pad copper at 0 sits
    # under A's home, tiny body (0.5..1.5) clear of the label rect.
    fb = replace(
        make_fp("B", "uuid-b", 1.0, 0.0, ("N3", "N4"),
                layer="B.Cu", hw=0.5, hh=0.5, pad_dx=1.0),
        label=_lab("B.SilkS", 0.0, 5.0, "B"),
    )
    model = replace(make_board([fa, fb]), nets={"N1": (), "N2": (), "N3": (), "N4": ()})
    prop = run_placement(model, _params())
    moved = apply_deltas(model, prop.deltas, label_deltas=prop.label_deltas)
    lax, lay = _label_xy(moved, "uuid-a")
    assert math.hypot(lax, lay) < 0.75

    # THT control: same geometry, THT pads span both faces → must eject.
    ft = replace(
        make_fp("T", "uuid-t", 1.0, 0.0, ("N5", "N6"),
                layer="F.Cu", hw=0.5, hh=0.5, pad_dx=1.0, tht=True),
        label=_lab("F.SilkS", 0.0, 5.0, "T"),
    )
    model_t = replace(make_board([fa, ft]), nets={"N1": (), "N2": (), "N5": (), "N6": ()})
    prop_t = run_placement(model_t, _params())
    moved_t = apply_deltas(model_t, prop_t.deltas, label_deltas=prop_t.label_deltas)
    poly_t = label_poly_of(moved_t, "uuid-a")
    from kicad_autorouter.placement.contact import pad_copper_polygon
    ft2 = next(f for f in moved_t.footprints if f.uuid == "uuid-t")
    dirt = 0.0
    for pad in ft2.pads:
        poly = pad_copper_polygon(pad)
        if poly is not None and not poly.is_empty and not poly_t.disjoint(poly):
            dirt += float(poly_t.intersection(poly).area)
    assert dirt <= 1e-6


def test_label_only_commit_preserves_copper():
    """A label-only writeback moves ink and rips no copper."""
    fa = replace(
        make_fp("A", "uuid-a", 0.0, 0.0, ("N1", "N2"), hw=1.5, hh=1.0),
        label=_lab("F.SilkS", 2.0, 0.0, "A"),
    )
    fb = replace(
        make_fp("B", "uuid-b", 8.0, 0.0, ("N1", "N3"), hw=1.5, hh=1.0),
        label=_lab("F.SilkS", -2.0, 0.0, "B"),
    )
    track = Track(start=Point(0.0, 0.0), end=Point(8.0, 0.0),
                  width_mm=0.25, layer="F.Cu", net_name="N1")
    model = replace(make_board([fa, fb]),
                    nets={"N1": (), "N2": (), "N3": ()},
                    tracks=(track,))
    before = [(t.start.x_mm, t.start.y_mm, t.end.x_mm, t.end.y_mm)
              for t in model.tracks]
    moved = commit_placement(model, {}, set(), label_deltas={"uuid-a": (1.0, 0.0)})
    after = [(t.start.x_mm, t.start.y_mm, t.end.x_mm, t.end.y_mm)
             for t in moved.tracks]
    assert after == before
    fp = next(f for f in moved.footprints if f.uuid == "uuid-a")
    assert fp.label is not None
    assert fp.label.local_x_mm == 2.0 + 1.0
