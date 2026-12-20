"""Shared label de-penetration: the parts' geometric eject for labels.

Covers the sibling pass in ``placement.depenetrate`` directly (pure
geometry, no placement run): overlapping labels split evenly, a label
takes the full correction against static bodies (one-way invariant),
own-parent silk strokes eject (ink touching text trips silk clearance
even though sitting inside the own courtyard stays legal), and clean
labels are untouched. Body obstacles go through the same
``_body_poly_map`` the parts pass uses (ghost courtyards here — no pad
rows needed); label bodies are bare-text rects (the halo is the loop's
soft settlement force, never finish dirt), same relax, no DRC margins.
Bound-limited labels (no clean spot in reach) report their residue
through the caller-owned ``residuals`` list instead of staying dirty
silently.
"""

import math

import numpy as np
import pytest

pytestmark = pytest.mark.structural
from shapely.geometry import LineString, Polygon

from kicad_autorouter.board_model import Footprint, Point, SilkSegment
from kicad_autorouter.board_model.labels import label_rect_poly
from kicad_autorouter.placement.depenetrate import (
    _depenetrate_labels,
    _find_spot,
)


def _clean_spot(rect_poly, obstacles, center_xy, radius_mm, cover_poly=None,
                bboxes=None, inside=None):
    """First fully-clean spiral spot (test helper over _find_spot)."""
    first_clean, _, _, _ = _find_spot(
        rect_poly, obstacles, center_xy, radius_mm, cover_poly,
        bboxes=bboxes, inside=inside,
    )
    return first_clean


def _best_spot(rect_poly, obstacles, center_xy, radius_mm, cover_poly=None,
               bboxes=None, inside=None):
    """Least-dirty spiral spot (test helper over _find_spot)."""
    _, best, best_area, _ = _find_spot(
        rect_poly, obstacles, center_xy, radius_mm, cover_poly,
        bboxes=bboxes, inside=inside,
    )
    return best, best_area


def _ghost(uuid, x0, y0, x1, y1):
    return Footprint(
        ref="", footprint_id="test:wall", layer="F.Cu",
        x_mm=0.0, y_mm=0.0, angle_deg=0.0, pads=(),
        courtyard=(
            (Point(x0, y0), Point(x1, y0)),
            (Point(x1, y0), Point(x1, y1)),
            (Point(x1, y1), Point(x0, y1)),
            (Point(x0, y1), Point(x0, y0)),
        ),
        locked=False, uuid=uuid, ghost=True, ghost_attractions=(),
    )


def _specs(nodes, angle=0.0):
    return [
        (f"u{i}", "R10", (1.0, 1.0), angle, nodes[i], f"parent-{i}")
        for i in range(len(nodes))
    ]


def _posed(*ghosts, copper=()):
    """Shared frozen geometry: box bodies from ghost courtyards + posed silk."""
    from kicad_autorouter.placement.posed import PosedGeometry
    g = PosedGeometry()
    for gh in ghosts:
        xs = [p.x_mm for seg in (gh.courtyard or ()) for p in seg]
        ys = [p.y_mm for seg in (gh.courtyard or ()) for p in seg]
        if xs and ys:
            g.bodies[gh.uuid] = Polygon([
                (min(xs), min(ys)), (max(xs), min(ys)),
                (max(xs), max(ys)), (min(xs), max(ys))])
        for st in (getattr(gh, "silk", ()) or ()):
            g.silk.setdefault(gh.uuid, []).append(
                (st.start.x_mm, st.start.y_mm, st.end.x_mm, st.end.y_mm,
                 float(st.width_mm)))
    g.copper = list(copper)
    return g


@pytest.mark.unit
def test_overlapping_labels_split_evenly():
    pos = np.array([[0.0, 0.0], [0.3, 0.0]], dtype=np.float64)
    nodes = [(0.0, 0.0), (0.3, 0.0)]
    assert _depenetrate_labels(
        pos, [0, 1], _specs(nodes), _posed(), None, 5.0)
    assert pos[0, 0] < 0.0 < pos[1, 0]
    assert math.isclose(pos[0, 0] + pos[1, 0], 0.3, abs_tol=1e-6)
    pa = label_rect_poly(
        "R10", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0), halo_mm=0.0)
    pb = label_rect_poly(
        "R10", pos[1, 0], pos[1, 1], 0.0, (1.0, 1.0), halo_mm=0.0)
    assert pa.disjoint(pb) or pa.intersection(pb).area <= 1e-6


@pytest.mark.unit
def test_label_takes_full_correction_against_body():
    ghost = _ghost("other", -1.0, -1.0, 1.0, 1.0)
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    assert _depenetrate_labels(
        pos, [0], _specs([(0.0, 0.0)]),
        _posed(ghost), None, 5.0)
    rect = label_rect_poly(
        "R10", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0), halo_mm=0.0)
    body = Polygon([(-1, -1), (1, -1), (1, 1), (-1, 1)])
    assert rect.disjoint(body) or rect.intersection(body).area <= 1e-6


@pytest.mark.unit
def test_own_parent_body_is_sitable():
    # Silk over its own courtyard is DRC-legal, so the parent body never
    # ejects its own label (its copper still would — covered separately).
    ghost = _ghost("parent-0", -1.0, -1.0, 1.0, 1.0)
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    assert not _depenetrate_labels(
        pos, [0], specs, _posed(ghost), None, 5.0)
    assert pos[0, 0] == 0.0 and pos[0, 1] == 0.0


@pytest.mark.unit
def test_clean_label_untouched():
    ghost = _ghost("other", 10.0, 10.0, 12.0, 12.0)
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    assert not _depenetrate_labels(
        pos, [0], _specs([(0.0, 0.0)]),
        _posed(ghost), None, 5.0)
    assert pos[0, 0] == 0.0 and pos[0, 1] == 0.0


def _silk_ghost(uuid, segments):
    base = _ghost(uuid, 10.0, 10.0, 12.0, 12.0)
    from dataclasses import replace
    return replace(base, silk=tuple(segments))


@pytest.mark.unit
def test_own_parent_silk_ejects_label():
    # A label parked on its own parent's silk stroke is pushed clear:
    # ink touching text trips silk clearance even though the own
    # courtyard stays sit-able ground.
    parent = _silk_ghost("parent-0", [
        SilkSegment(Point(-3.0, 0.0), Point(3.0, 0.0), 0.12),
    ])
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    assert _depenetrate_labels(
        pos, [0], specs, _posed(parent), None, 5.0)
    assert math.hypot(pos[0, 0], pos[0, 1]) <= 5.0
    rect = label_rect_poly("R10", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0))
    ink = LineString([(-3.0, 0.0), (3.0, 0.0)]).buffer(0.06 + 0.2)
    assert rect.disjoint(ink) or rect.intersection(ink).area <= 1e-6


@pytest.mark.unit
def test_sweep_scores_label_rect_not_nearby_silk():
    # Regression: the sweep's nearby-silk collection loop once rebound
    # the ``poly`` variable holding the label rect to the last silk
    # stroke, so a clean label with silk within anchor reach was scored
    # — and relocated — as the silk rect instead of its own rect.
    parent = _ghost("parent-0", 10.0, 10.0, 12.0, 12.0)
    blocker = _ghost("blocker", 4.0, -0.5, 5.0, 0.5)
    from dataclasses import replace
    silked = replace(
        _ghost("silk-parent", 10.0, 10.0, 12.0, 12.0),
        silk=(SilkSegment(Point(3.5, 0.0), Point(5.5, 0.0), 0.12),),
    )
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    assert not _depenetrate_labels(
        pos, [0], specs, _posed(parent, blocker, silked), None, 5.0)
    assert pos[0, 0] == 0.0 and pos[0, 1] == 0.0


@pytest.mark.unit
def test_own_pad_copper_ejects_label():
    # Own copper is a real obstacle: a label parked on its parent's pads
    # must move off, not sit on copper. The eject pushes it out and the
    # search relocates it to nearest-clean.
    parent = _ghost("parent-0", 10.0, 10.0, 12.0, 12.0)
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    copper = [Polygon([(0.5, -0.5), (1.5, -0.5), (1.5, 0.5), (0.5, 0.5)])]
    assert _depenetrate_labels(
        pos, [0], specs, _posed(parent, copper=copper), None, 5.0)
    rect = label_rect_poly("R10", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0))
    assert rect.disjoint(copper[0]) \
        or rect.intersection(copper[0]).area <= 1e-6


def _square_loop(half):
    pts = [(-half, -half), (half, -half), (half, half), (-half, half)]
    return [
        SilkSegment(Point(*pts[i]), Point(*pts[(i + 1) % 4]), 0.12)
        for i in range(4)
    ]


@pytest.mark.unit
def test_clean_spot_finds_gap_and_reports_trapped():
    from shapely.geometry import box

    rect = box(-1.0, -1.0, 1.0, 1.0)
    # Walls overlap three sides, open to the east: the first clean spiral
    # hit must be straight +x (dust-tolerant touching does not count).
    walls = [
        box(-3.0, -4.0, -0.5, 4.0),
        box(-4.0, 0.5, 4.0, 4.0),
        box(-4.0, -4.0, 4.0, -0.5),
    ]
    spot = _clean_spot(rect, walls, (0.0, 0.0), 5.0)
    assert spot is not None and spot[0] > 1.0 and abs(spot[1]) < 1e-9
    # Sealed on all sides past reach: no candidate is clean.
    cage = walls + [
        box(0.5, -4.0, 7.0, 4.0),
        box(-7.0, 0.5, 7.0, 6.0),
        box(-7.0, -6.0, 7.0, -0.5),
        box(-7.0, -4.0, -0.5, 4.0),
    ]
    assert _clean_spot(rect, cage, (0.0, 0.0), 5.0) is None
    # Clean where it sits never moves, even off-center.
    assert _clean_spot(rect, [], (3.0, 4.0), 5.0) == (0.0, 0.0)


@pytest.mark.unit
def test_best_spot_minimizes_when_nothing_is_clean():
    from shapely.geometry import box

    from kicad_autorouter.placement.depenetrate import _score_spots
    rect = box(-1.0, -1.0, 1.0, 1.0)
    cage = [
        box(-3.0, -4.0, -0.5, 4.0),
        box(-4.0, 0.5, 4.0, 4.0),
        box(-4.0, -4.0, 4.0, -0.5),
        box(0.5, -4.0, 7.0, 4.0),
        box(-7.0, 0.5, 7.0, 6.0),
        box(-7.0, -6.0, 7.0, -0.5),
        box(-7.0, -4.0, -0.5, 4.0),
    ]
    scored = list(_score_spots(rect, cage, (0.0, 0.0), 5.0))
    center_area = scored[0][1]
    best, area = _best_spot(rect, cage, (0.0, 0.0), 5.0)
    assert best is not None
    assert area == min(a for _, a in scored)
    assert area < center_area - 1e-9


@pytest.mark.unit
def test_trapped_in_closed_loop_searches_clean_spot():
    # D1-style trap: a label centered in an enclosing outline gets equal
    # "away from nearest ink" pushes from all sides that cancel. The
    # clean-spot search resolves it by testing candidates instead of
    # pushing: first fully-clean spiral spot from the anchor wins. The
    # loop is sized so bare text touches the enclosing strokes (halo is
    # loop-only, never finish dirt).
    parent = _silk_ghost("parent-0", _square_loop(0.7))
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "D1", (1.0, 1.0), 0.0, (2.0, 0.0), "parent-0")]
    assert _depenetrate_labels(
        pos, [0], specs, _posed(parent), None, 6.0)
    assert math.hypot(pos[0, 0] - 2.0, pos[0, 1]) <= 6.0
    rect = label_rect_poly("D1", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0))
    for s in parent.silk:
        ink = LineString([
            (s.start.x_mm, s.start.y_mm), (s.end.x_mm, s.end.y_mm),
        ]).buffer(s.width_mm / 2.0 + 0.2)
        assert rect.disjoint(ink) or rect.intersection(ink).area <= 1e-6


@pytest.mark.unit
def test_search_reaches_neighbor_silk():
    # D5/J2 case: the label overlaps a neighbor parent's strokes, which
    # ejectors ignore by design. The search tests the full obstacle set
    # (own + nearby-neighbor silk), so it relocates fully clean.
    parent = _silk_ghost("parent-0", [])
    other = _silk_ghost("other", [
        SilkSegment(Point(-3.0, 0.0), Point(3.0, 0.0), 0.12),
    ])
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    assert _depenetrate_labels(
        pos, [0], specs, _posed(parent, other), None, 5.0)
    rect = label_rect_poly("R10", pos[0, 0], pos[0, 1], 0.0, (1.0, 1.0))
    for s in other.silk:
        ink = LineString([
            (s.start.x_mm, s.start.y_mm), (s.end.x_mm, s.end.y_mm),
        ]).buffer(s.width_mm / 2.0 + 0.2)
        assert rect.disjoint(ink) or rect.intersection(ink).area <= 1e-6


@pytest.mark.unit
def test_bound_limited_label_reports_residual():
    # A label sealed in a cage of bodies has no clean spot in reach: the
    # mechanism tries alternate positions, then reports the residue
    # (stay-put or best-improved overlap area) instead of silently
    # leaving dirty text behind.
    from shapely.geometry import box

    parent = _ghost("parent-0", 10.0, 10.0, 12.0, 12.0)
    cage_boxes = [
        box(-3.0, -4.0, -0.5, 4.0),
        box(-4.0, 0.5, 4.0, 4.0),
        box(-4.0, -4.0, 4.0, -0.5),
        box(0.5, -4.0, 7.0, 4.0),
        box(-7.0, 0.5, 7.0, 6.0),
        box(-7.0, -6.0, 7.0, -0.5),
        # West strip seal: the bare "R10" rect is 1.8 x 1.0, so the
        # y in [-0.5, 0.5] band between the north/south walls is exactly
        # wide enough to slip through without it.
        box(-7.0, -1.0, -3.0, 1.0),
    ]
    cage = [
        _ghost("c%d" % i, b.bounds[0], b.bounds[1], b.bounds[2], b.bounds[3])
        for i, b in enumerate(cage_boxes)
    ]
    pos = np.array([[0.0, 0.0]], dtype=np.float64)
    specs = [("u0", "R10", (1.0, 1.0), 0.0, (0.0, 0.0), "parent-0")]
    residuals: list = []
    _depenetrate_labels(
        pos, [0], specs, _posed(parent, *cage), None, 5.0,
        residuals=residuals)
    assert len(residuals) == 1
    u, text, area = residuals[0]
    assert u == "u0" and text == "R10" and area > 0.0
