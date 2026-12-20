"""Detector/gate internals: overlap reporting, joint splitting, edge cover.

Structural coverage for the helpers the behavioral copper tests rely
on: these assert helper return values (not shipped copper), so they
live apart from the behavioral tier per the test bar.
"""

import pytest

from tests.test_routing_groom import _BoardGrid


pytestmark = [pytest.mark.structural, pytest.mark.unit]


def test_split_inserts_shared_joint_for_overlap():
    # Overlapping branches need the shared joint the deleter removes
    # through: exact anti-parallel overlap must split both branches
    # at the shared cell (one joint owned by both sides).
    from kicad_autorouter.routing.groom import _split_at_crossings
    grid = _BoardGrid()
    branches = [[(605, 383, 1), (605, 385, 1)],
                [(605, 386, 1), (605, 382, 1)]]
    new_branches, inserted = _split_at_crossings(
        branches, [(), ()], grid, overlap_cells=2.5)
    assert inserted != set()
    flat = [tuple(v) for b in new_branches for v in b]
    assert len(flat) > 4
    for cell in inserted:
        assert sum(1 for b in new_branches if tuple(cell) in
                   [tuple(v) for v in b]) == 2


def test_emitted_crossings_reports_overlap():
    # Collinear copper sharing a run is not a Point crossing, so the
    # detector reports it as overlap ("o"): exact centerline overlap,
    # and near-parallel touch once the track width is known.
    from kicad_autorouter.routing.verify import emitted_crossings
    branches = [[(605, 383, 1), (605, 385, 1)],
                [(605, 386, 1), (605, 382, 1)]]
    found = emitted_crossings(branches, ())
    assert [f for f in found if f[5] == "o"] != []
    # Near-parallel copper sharing copper along a run (centerlines a
    # fraction of a track width apart) reports too once the width is
    # known — without it, offset doublebacks stay invisible.
    branches = [[(605, 385, 1), (604, 386, 1)],
                [(604, 387, 1), (605, 386, 1)]]
    assert [f for f in emitted_crossings(branches, ())
            if f[5] == "o"] == []
    assert [f for f in emitted_crossings(branches, (), overlap_cells=5.0)
            if f[5] == "o"] != []


def test_emit_inside_board_checks_copper_not_centerline():
    # Centerline-vs-copper gate: a centerline-only cover test passes
    # copper hanging over the outline. Buffered by half width it fails;
    # the legacy default (0, 0) preserves the old verdict.
    from kicad_autorouter.routing.verify import _emit_inside_board
    from types import SimpleNamespace
    west = SimpleNamespace(
        polygon=(SimpleNamespace(x_mm=0, y_mm=0),
                 SimpleNamespace(x_mm=10, y_mm=0),
                 SimpleNamespace(x_mm=10, y_mm=10),
                 SimpleNamespace(x_mm=0, y_mm=10),
                 SimpleNamespace(x_mm=0, y_mm=0)))
    model = SimpleNamespace(board_regions=(west,))
    grid = SimpleNamespace(origin_mm=(0.0, 0.0), resolution_mm=0.1)
    branches = [[(99, 50, 0), (99, 60, 0)]]
    assert _emit_inside_board(branches, (), grid, model) is True
    assert _emit_inside_board(branches, (), grid, model, 0.25) is False
    assert _emit_inside_board(branches, (), grid, model, 0.0, 0.0) is True


def _brute_force_crossings(branches, arc_pieces, overlap_cells):
    """Verbatim pre-vectorization pair scan — the exactness reference.

    Mirrors the original O(n^2) nested loop of ``emitted_crossings``
    (enumeration, bbox precheck, per-pair classification) so the
    vectorized scan can be pinned to bit-identical output. The old
    defensive malformed-input except paths are omitted: this corpus is
    clean by construction.
    """
    from shapely.geometry import LineString

    from kicad_autorouter.routing.verify import (
        _flatten_arc, _near_parallel_overlap)

    segs = []
    per_branch = list(arc_pieces or ())
    use_fitted = bool(per_branch) and len(per_branch) == len(
        list(branches or ()))
    for bi, branch in enumerate(branches or ()):
        pieces = [p for p in (per_branch[bi] if bi < len(per_branch)
                              else ()) if p]
        if use_fitted and pieces:
            k = 0
            for p in pieces:
                if not p:
                    continue
                if p[0] == "seg":
                    _, c1, r1, c2, r2, layer = p
                    if c1 == c2 and r1 == r2:
                        continue
                    line = LineString([(float(c1), float(r1)),
                                       (float(c2), float(r2))])
                    segs.append((layer, line, (bi, k), True, line.bounds))
                    k += 1
                elif p[0] == "arc":
                    _, c1, r1, cm, rm, c2, r2, layer = p
                    pts = _flatten_arc(c1, r1, cm, rm, c2, r2)
                    for m in range(len(pts) - 1):
                        (ax, ay), (bx, by) = pts[m], pts[m + 1]
                        if ax == bx and ay == by:
                            continue
                        _ln = LineString([(ax, ay), (bx, by)])
                        segs.append((layer, _ln, (bi, k), True,
                                     _ln.bounds))
                        k += 1
            continue
        pts = list(branch)
        for i in range(len(pts) - 1):
            c1, r1, l1 = pts[i]
            c2, r2, l2 = pts[i + 1]
            x1, y1, x2, y2 = (float(c1), float(r1),
                              float(c2), float(r2))
            if l1 != l2 or (x1 == x2 and y1 == y2):
                continue
            _ln = LineString([(x1, y1), (x2, y2)])
            segs.append((l1, _ln, (bi, i), False, _ln.bounds))

    def _is_end(line, px, py, eps=1e-9):
        c0, cn = line.coords[0], line.coords[-1]
        return ((abs(c0[0] - px) <= eps and abs(c0[1] - py) <= eps)
                or (abs(cn[0] - px) <= eps and abs(cn[1] - py) <= eps))

    out = []
    for a in range(len(segs)):
        la, ga, pa, _fa, ba = segs[a]
        for b in range(a + 1, len(segs)):
            lb, gb, pb, _fb, bb = segs[b]
            if la != lb:
                continue
            (ax0, ay0, ax1, ay1), (bx0, by0, bx1, by1) = ba, bb
            exact_touch = not (ax1 < bx0 or bx1 < ax0
                               or ay1 < by0 or by1 < ay0)
            if not exact_touch:
                if overlap_cells and overlap_cells > 0:
                    h = float(overlap_cells) / 2.0
                    near_touch = not (
                        ax1 + h < bx0 or bx1 + h < ax0
                        or ay1 + h < by0 or by1 + h < ay0)
                    if near_touch:
                        _near = _near_parallel_overlap(
                            ga, gb, pa, pb, float(overlap_cells))
                        if _near is not None:
                            out.append(_near + (la, pa, pb, "o"))
                continue
            inter = ga.intersection(gb)
            if inter.is_empty:
                if overlap_cells and overlap_cells > 0:
                    _near = _near_parallel_overlap(
                        ga, gb, pa, pb, float(overlap_cells))
                    if _near is not None:
                        out.append(_near + (la, pa, pb, "o"))
                continue
            if inter.geom_type == "Point":
                px, py = float(inter.x), float(inter.y)
                end_a, end_b = _is_end(ga, px, py), _is_end(gb, px, py)
                if end_a and end_b:
                    continue
                kind = "t" if (end_a != end_b) else "x"
                out.append((px, py, la, pa, pb, kind))
                continue
            gtype = inter.geom_type
            has_linear = gtype in ("LineString", "MultiLineString")
            multi_touch = gtype == "MultiPoint" and len(
                getattr(inter, "geoms", ())) > 1
            contains_line = False
            if gtype == "GeometryCollection":
                contains_line = any(
                    g.geom_type in ("LineString", "MultiLineString")
                    for g in getattr(inter, "geoms", ()))
                multi_touch = multi_touch or sum(
                    1 for g in getattr(inter, "geoms", ())
                    if g.geom_type == "Point") > 1
            if not (has_linear or contains_line or multi_touch):
                continue
            cx, cy = float(inter.centroid.x), float(inter.centroid.y)
            (abi, aii), (bbi, bii) = pa, pb
            if abi == bbi and abs(aii - bii) <= 1:
                la0 = ga.coords[0]
                la1 = ga.coords[-1]
                lb0 = gb.coords[0]
                lb1 = gb.coords[-1]
                a_end = {(round(float(la0[0]), 9), round(float(la0[1]), 9)),
                         (round(float(la1[0]), 9), round(float(la1[1]), 9))}
                b_end = {(round(float(lb0[0]), 9), round(float(lb0[1]), 9)),
                         (round(float(lb1[0]), 9), round(float(lb1[1]), 9))}
                same = a_end == b_end
                if not (has_linear or contains_line) and not same:
                    continue
            out.append((cx, cy, la, pa, pb, "o"))
    return out


def _crossing_corpus(seed):
    """Mixed-geometry corpus: seeded random walks plus explicit
    collinear overlap, a one-cell near-parallel pair, a cross-layer
    duplicate, and one fitted branch (seg + flattened arc)."""
    import random
    rng = random.Random(seed)
    branches = []
    for _ in range(6):
        x = rng.uniform(2, 18)
        y = rng.uniform(2, 18)
        layer = rng.choice((0, 1))
        branch = [(int(x * 10), int(y * 10), layer)]
        for _ in range(7):
            x += rng.uniform(-3, 3)
            y += rng.uniform(-3, 3)
            branch.append((int(x * 10), int(y * 10), layer))
        branches.append(branch)
    # Cross-layer duplicate of branch 0: the layer filter must skip it.
    branches.append([(c, r, 1 - l) for (c, r, l) in branches[0]])
    # Explicit collinear overlap: the shared run reports "o".
    branches.append([(50, 50, 0), (90, 50, 0)])
    branches.append([(70, 50, 0), (110, 50, 0)])
    # Near-parallel pair one cell apart: invisible without a width,
    # shared-copper "o" once overlap_cells is known.
    branches.append([(100, 200, 0), (160, 200, 0)])
    branches.append([(100, 201, 0), (160, 201, 0)])
    arc_pieces = [()] * (len(branches) - 1) + [
        [("seg", 130, 30, 134, 32, 0),
         ("arc", 134, 32, 136, 36, 138, 32, 0)]]
    return branches, arc_pieces


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_emitted_crossings_scan_matches_brute_force(seed):
    # The vectorized pair scan must reproduce the pre-change O(n^2)
    # enumeration bit-for-bit: same crossings, same provenance, same
    # order — for interior X crossings, T touches, joints, collinear
    # overlaps, near-parallel runs (with and without overlap_cells),
    # cross-layer pairs, and fitted arc pieces.
    from kicad_autorouter.routing.verify import emitted_crossings
    branches, arc_pieces = _crossing_corpus(seed)
    for oc in (0.0, 2.5):
        found = emitted_crossings(branches, arc_pieces, overlap_cells=oc)
        assert found == _brute_force_crossings(branches, arc_pieces, oc)
        assert found
        assert any(f[5] == "o" for f in found)


def test_near_parallel_projection_precheck_is_exact():
    # The projection-disjointness precheck must never change a probe
    # result: strictly disjoint flat-buffer projections cannot
    # intersect, so the skip equals the GEOS None. Touching pairs —
    # which can share a degenerate buffer line and are real
    # detections, as measured on tube111 — must stay on the GEOS path.
    import math

    from shapely.geometry import LineString

    from kicad_autorouter.routing.verify import _near_parallel_overlap

    def probe(ga_pts, gb_pts, oc=5.0):
        return _near_parallel_overlap(LineString(ga_pts),
                                      LineString(gb_pts), (0, 0), (1, 0),
                                      oc)

    # Degenerate touch (measured violation sample): buffers share a
    # line, linear run 4 cells >= 1 -> real point, never skipped.
    pt = probe([(680, 497), (680, 476)], [(679, 476), (679, 475)])
    assert pt == pytest.approx((680.0, 476.0))
    # Chord-run adjacency: disjoint flat buffers -> None (the ~99.9%
    # of probes the precheck makes free).
    assert probe([(0, 0), (10, 0)], [(20, 0), (30, 0)]) is None
    # One-cell collinear gap: buffers still disjoint -> None.
    assert probe([(0, 0), (1, 0)], [(2, 0), (3, 0)]) is None
    # Touching collinear pair: shared buffer line -> real point.
    assert probe([(0, 0), (10, 0)], [(10, 0), (20, 0)]) is not None
    # Corridor overlap: parallel run sharing copper -> real point.
    assert probe([(0, 0), (20, 0)], [(5, 1), (25, 1)], oc=2.5) is not None
    # 20-degree non-parallel, disjoint: the s-scaled extent keeps the
    # skip exact — buffers separated along the axis by more than h*s.
    gx = 10 * math.cos(math.radians(20))
    gy = 10 * math.sin(math.radians(20))
    assert probe([(0, 0), (10, 0)], [(20, 0), (20 + gx, gy)]) is None
