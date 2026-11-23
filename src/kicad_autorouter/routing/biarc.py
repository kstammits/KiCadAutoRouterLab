"""Tangent-arc (biarc-style) copper fitting for routed branches.

Post-pass after grid smoothing: replaces sharp interior corners of a
same-layer branch with tangent circular arcs, keeping every straight stub
on the already clearance-checked chord. Output is KiCad-native copper —
(timestamp-free) ``(segment)`` stubs plus ``(arc start mid end)`` bends —
so nothing downstream (DRC, fabrication, viewer) needs a spline primitive.

Freeform curvature (varying radius, S-bends) is expressed as tangent-
joined arc chains, not single arcs: each corner gets its own fillet sized
to its legs, and consecutive short legs naturally chain into sweeps.

Safety contract (mirrors ``smooth.py``):
- Via (layer-transition) nodes and pinned terminals/Steiner attachments
  are never moved, removed, or filleted across.
- A candidate arc is accepted only if every sample along it (outside a
  1-cell allowance at its tangent-point ends, which sit on routed copper)
  has a clear corridor footprint: FREE cells, own-net pads exempt via
  ``soft_mask``, foreign-THT hard exclusion with no exemption.
- Straight stubs between fillets are sub-segments of already-checked
  smoother chords, so they need no re-check.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Set, Tuple

from ..board_model import sample_circular_arc
from .smooth import _blocked_footprint_hit, _footprint_clear

# Piece kinds in grid-float coordinates, layer-tagged:
# ("seg", c1, r1, c2, r2, layer), ("arc", cs, rs, cm, rm, ce, re, layer),
# or ("via", c, r, l1, l2) markers at layer transitions (pipeline-added).
SegPiece = Tuple[str, float, float, float, float, int]
ArcPiece = Tuple[str, float, float, float, float, float, float, int]

_EPS = 1e-9
# Cosine of the largest direction change still treated as straight.
_STRAIGHT_COS = math.cos(math.radians(1.0))


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def simplify_waypoints(
    pts: List[Tuple[float, float]],
    pinned: Set[Tuple[float, float]],
) -> List[Tuple[float, float]]:
    """Strip spikes, drops zero-lengths, merge near-collinear joints.

    Pinned waypoints (terminals, Steiner attachments) are never removed:
    any window touching one is left alone. Operates on float grid coords;
    exact-int waypoints compare exactly, so pinned membership is exact.
    """
    pts = [p for p in pts if p is not None]
    # Drop consecutive duplicates.
    out: List[Tuple[float, float]] = []
    for p in pts:
        if out and _dist(out[-1], p) < _EPS:
            continue
        out.append(p)
    # Strip A->B->A spikes (keep a single A).
    changed = True
    while changed:
        changed = False
        i = 0
        while i + 2 <= len(out) - 1:
            a, b, c = out[i], out[i + 1], out[i + 2]
            if (
                _dist(a, c) < _EPS
                and a not in pinned
                and b not in pinned
                and c not in pinned
            ):
                del out[i + 1 : i + 3]
                changed = True
                continue
            i += 1
    # Merge near-collinear middles.
    i = 0
    merged: List[Tuple[float, float]] = []
    for p in out:
        merged.append(p)
        while (
            len(merged) >= 3
            and merged[-2] not in pinned
        ):
            a, b, c = merged[-3], merged[-2], merged[-1]
            d1 = _dist(a, b)
            d2 = _dist(b, c)
            if d1 < _EPS or d2 < _EPS:
                del merged[-2]
                continue
            ux, uy = (b[0] - a[0]) / d1, (b[1] - a[1]) / d1
            vx, vy = (c[0] - b[0]) / d2, (c[1] - b[1]) / d2
            if ux * vx + uy * vy > _STRAIGHT_COS:
                del merged[-2]
                continue
            break
    return merged


def _corner_params(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    max_radius: float,
) -> Optional[Tuple[float, float, float, float, float, float, float]]:
    """Admitted ``(t, radius, ax, ay, bx, by, half)`` at corner ``p1``.

    Shared core of ranking and gating so both agree exactly: tangent
    length capped at half each leg (adjacent fillets never overlap) and
    at ``max_radius``; radius follows from ``t = R * tan(phi/2)``.
    None for straight/degenerate corners.
    """
    frame = _corner_frame(p0, p1, p2)
    if frame is None:
        return None
    ax, ay, bx, by, d1, d2 = frame
    cos_phi = ax * bx + ay * by
    phi = math.acos(max(-1.0, min(1.0, cos_phi)))
    half = phi / 2.0
    if half < _EPS or abs(math.tan(half)) < _EPS:
        return None
    t = min(max_radius, d1 * 0.5, d2 * 0.5)
    if t < _EPS:
        return None
    return t, t / math.tan(half), ax, ay, bx, by, half


def corner_radius(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    max_radius: float,
) -> float:
    """Admitted tangent-fillet radius at corner ``p1`` (pure geometry).

    No grid access. Returns 0.0 for straight/degenerate corners.
    Gating use — ranking prefers tangent length (see
    :func:`fillet_tangent`), which measures roominess, not sharpness.
    """
    params = _corner_params(p0, p1, p2, max_radius)
    return params[1] if params is not None else 0.0


def fillet_tangent(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    max_radius: float,
) -> float:
    """Admitted tangent length at corner ``p1`` (pure geometry).

    Diagnostic use: how much of each leg a fillet would consume.
    NOT a ranking metric — under a distance tie the candidate legs are
    near-equal, so tangents tie too and ranking would be vacuous (see
    ``corner_radius`` for the discriminator that survives ties).
    Returns 0.0 for straight/degenerate corners.
    """
    params = _corner_params(p0, p1, p2, max_radius)
    return params[0] if params is not None else 0.0


def _corner_frame(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
) -> Optional[Tuple[float, float, float, float, float]]:
    """Corner unit vectors and leg lengths: ``(ax, ay, bx, by, d1, d2)``.

    Shared core of :func:`corner_radius` and :func:`_corner_arc` so the
    ranking and gating geometries agree exactly. None when degenerate.
    """
    d1 = _dist(p0, p1)
    d2 = _dist(p1, p2)
    if d1 < _EPS or d2 < _EPS:
        return None
    ax, ay = (p0[0] - p1[0]) / d1, (p0[1] - p1[1]) / d1
    bx, by = (p2[0] - p1[0]) / d2, (p2[1] - p1[1]) / d2
    cos_phi = ax * bx + ay * by
    if cos_phi > _STRAIGHT_COS:
        return None  # straight: nothing to fillet
    if cos_phi < -1.0 + 1e-9:
        return None  # hairpin: simplify pass owns these, not the fitter
    return ax, ay, bx, by, d1, d2


def _corner_arc(
    p0: Tuple[float, float],
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    max_radius: float,
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]]:
    """Tangent arc fillet at corner ``p1``: returns ``(t1, mid, t2)``.

    Tangent length is capped at half each leg (adjacent fillets never
    overlap) and at ``max_radius`` worth of tangent length. Returns None
    for straight/degenerate corners.
    """
    params = _corner_params(p0, p1, p2, max_radius)
    if params is None:
        return None
    t, _radius, ax, ay, bx, by, half = params
    # True tangent radius: the tangent points sit ``t`` from the apex, so
    # R = t*tan(half) centers the circle on both legs. (The ``radius`` in
    # ``params`` is the ranking-scale reciprocal; using it here bows the
    # arc off the stubs with a kink on every non-90-degree corner.)
    radius = t * math.tan(half)
    # Bisector from the corner toward the arc.
    nx, ny = ax + bx, ay + by
    nl = math.hypot(nx, ny)
    if nl < _EPS:
        return None
    nx, ny = nx / nl, ny / nl
    dist_center = radius / math.sin(half)
    cx, cy = p1[0] + nx * dist_center, p1[1] + ny * dist_center
    t1 = (p1[0] + ax * t, p1[1] + ay * t)
    t2 = (p1[0] + bx * t, p1[1] + by * t)
    # Arc mid: circle point on the bisector toward the chord.
    qx, qy = (t1[0] + t2[0]) / 2.0, (t1[1] + t2[1]) / 2.0
    dx, dy = qx - cx, qy - cy
    dl = math.hypot(dx, dy)
    if dl < _EPS:
        return None
    mid = (cx + dx / dl * radius, cy + dy / dl * radius)
    return t1, mid, t2


def _arc_walkable(
    s: Tuple[float, float],
    m: Tuple[float, float],
    e: Tuple[float, float],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    spacing: float = 0.5,
) -> bool:
    """Clearance gate for one candidate arc (grid-float coords).

    Samples the arc at ``spacing`` cells; samples within 1 cell of either
    tangent end sit on routed copper and are exempt (same allowance the
    smoother grants chord endpoints). Every other sample needs a clear
    corridor footprint, with no soft exemption on hard exclusion.
    """
    chord = _dist(s, e)
    n = max(4, int(math.ceil(chord / max(spacing, _EPS))) + 1)
    pts = list(sample_circular_arc((s[0], s[1]), (m[0], m[1]), (e[0], e[1]), n))
    for (cf, rf) in pts:
        if math.hypot(cf - s[0], rf - s[1]) < 1.0 or math.hypot(cf - e[0], rf - e[1]) < 1.0:
            continue
        hr = corridor_radius if hard_radius is None else hard_radius
        if blocked_layer is not None and _blocked_footprint_hit(
            blocked_layer, float(cf), float(rf), int(hr)
        ):
            return False
        if not _footprint_clear(
            cost_layer, soft_layer, float(cf), float(rf),
            int(corridor_radius), int(blocked_threshold), blocked_layer,
        ):
            return False
    return True


def fit_branch_arcs(
    run: List[Tuple[int, int, int]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    pinned: Optional[Set[Tuple[int, int]]] = None,
    max_radius_cells: float = 10.0,
    min_leg_cells: float = 3.0,
    sample_spacing_cells: float = 0.5,
) -> List[tuple]:
    """Fillet the sharp corners of one same-layer smoothed run.

    Returns ordered pieces in grid-float coords (``("seg", ...)`` /
    ``("arc", ...)``). Corners at pinned nodes, with a leg shorter than
    ``min_leg_cells``, or whose arc fails the clearance gate keep their
    sharp joint. Runs shorter than 3 waypoints pass through unchanged.
    """
    pts: List[Tuple[float, float]] = [(float(c), float(r)) for c, r, _ in run]
    layer = run[0][2]
    if len(pts) < 3:
        return [("seg", pts[0][0], pts[0][1], pts[-1][0], pts[-1][1], layer)] if len(pts) == 2 else []
    pin_f = {(float(c), float(r)) for c, r in (pinned or set())}
    pts = simplify_waypoints(pts, pin_f)
    if len(pts) < 3:
        pieces: List[tuple] = []
        for a, b in zip(pts, pts[1:]):
            pieces.append(("seg", a[0], a[1], b[0], b[1], layer))
        return pieces
    # Fillet decisions per interior corner (geometry first).
    fillets: Dict[int, tuple] = {}
    for i in range(1, len(pts) - 1):
        if pts[i] in pin_f:
            continue
        d1 = _dist(pts[i - 1], pts[i])
        d2 = _dist(pts[i], pts[i + 1])
        if min(d1, d2) < min_leg_cells:
            continue
        arc = _corner_arc(pts[i - 1], pts[i], pts[i + 1], max_radius_cells)
        if arc is None:
            continue
        t1, mid, t2 = arc
        if not _arc_walkable(
            t1, mid, t2, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius, sample_spacing_cells,
        ):
            continue
        fillets[i] = (t1, mid, t2)
    # Stitch pieces: stub -> arc -> stub along the waypoint chain.
    pieces = []
    cursor = pts[0]
    for i in range(1, len(pts) - 1):
        if i in fillets:
            t1, mid, t2 = fillets[i]
            if _dist(cursor, t1) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], t1[0], t1[1], layer))
            pieces.append(("arc", t1[0], t1[1], mid[0], mid[1], t2[0], t2[1], layer))
            cursor = t2
        else:
            if _dist(cursor, pts[i]) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], pts[i][0], pts[i][1], layer))
            cursor = pts[i]
    if _dist(cursor, pts[-1]) > _EPS:
        pieces.append(("seg", cursor[0], cursor[1], pts[-1][0], pts[-1][1], layer))
    return pieces


# ---------------------------------------------------------------------------
# Broad sweeps: one arc across a jagged window (short legs, long span).
#
# Single-corner `_corner_arc` fillets stay the degenerate case (a 2-edge
# window): tangent by construction, wire-shortening, and the parity anchor
# for every existing test. Broad collapse attempts windows spanning >=3
# edges that contain a jagged step — a leg much shorter than the window
# chord — regardless of whether the tangent fitter would round every
# corner. The candidate is the circumcircle through the window endpoints
# and its middle waypoint (no new tangency claim at the window joints);
# the identical `_arc_walkable` clearance gate applies, and surviving
# window joints get their usual tangent fillets in a second pass
# ("pass twice" to walk around corners).
# ---------------------------------------------------------------------------

# Minimum edges a broad window must span (single corners stay tangent).
_BROAD_MIN_EDGES = 3
# A window is jagged when its shortest leg is well below its chord:
# uniform staircases (leg ~ chord/edges) and clean elbows (leg ~ chord)
# never qualify; dense wiggles and mixed step runs do. Scale-invariant
# (pure ratio), so it holds across grid resolutions.
_BROAD_JAGGED_FRACTION = 0.25
# Upper bounds keep the O(n * span) scan and the arc sample count (which
# grows with chord/spacing) bounded; an inch of stroke at 0.1mm grid is
# ~254 cells, inside the chord cap.
_BROAD_MAX_EDGES = 128
_BROAD_MAX_CHORD_CELLS = 300.0
_BROAD_SWEEPS = 3


def _circumradius(
    a: Tuple[float, float],
    m: Tuple[float, float],
    b: Tuple[float, float],
) -> Optional[float]:
    """Circumradius of the circle through ``a, m, b`` (pure geometry).

    None for degenerate (coincident) or collinear triples — no sweep worth.
    """
    ab = _dist(a, b)
    am = _dist(a, m)
    mb = _dist(m, b)
    if am < _EPS or mb < _EPS or ab < _EPS:
        return None
    cross = abs((m[0] - a[0]) * (b[1] - a[1]) - (m[1] - a[1]) * (b[0] - a[0]))
    area = cross / 2.0
    if area < _EPS:
        return None
    return (am * mb * ab) / (4.0 * area)


def broad_arc_for_window(
    a: Tuple[float, float],
    m: Tuple[float, float],
    b: Tuple[float, float],
    min_radius_cells: float = 0.0,
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]]:
    """Candidate broad sweep ``(start, mid, end)`` through a noisy window.

    Pure geometry (no grid access): rejects straight/hairpin triples via the
    same cosine thresholds as `_corner_frame`, and nubs below
    ``min_radius_cells`` so only visibly broad arcs are attempted. The
    clearance gate stays the caller's job (`_arc_walkable`, same as fillets).
    """
    if _corner_frame(a, m, b) is None:
        return None
    radius = _circumradius(a, m, b)
    if radius is None:
        return None
    if radius < min_radius_cells:
        return None
    return a, m, b


def collapse_noisy_windows(
    pts: List[Tuple[float, float]],
    pinned: Set[Tuple[float, float]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    sample_spacing_cells: float = 0.5,
    min_radius_cells: float = 0.0,
    min_leg_cells: float = 0.0,
    max_radius_cells: float = 0.0,
) -> Tuple[List[Tuple[float, float]], Dict[Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]]]:
    """Collapse jagged runs into window-spanning sweeps.

    Returns ``(new_pts, broad_mid)`` where ``broad_mid[(A, B)] = M`` records
    each accepted sweep so the stitcher can emit ``("arc", A, M, B)``
    instead of a straight stub. Interior pinned waypoints are never spanned;
    endpoints may be pinned (the arc starts/ends there without removing
    them). Every candidate pays `_arc_walkable` with the caller's masks and
    spacing before the splice.

    Candidacy is density-driven, not fillet-failure-driven: a window must
    span >=3 edges and contain a jagged step (shortest leg well below the
    window chord). Clean sparse chains — roomy kept corners and tidy elbows
    with legs on the chord scale — are never respanned and keep their
    tangent fillets exactly.
    """
    pts = list(pts)
    broad_mid: Dict[
        Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]
    ] = {}
    if len(pts) < _BROAD_MIN_EDGES + 1:
        return pts, broad_mid
    pin_f = set(pinned or set())
    for _ in range(_BROAD_SWEEPS):
        # Leg lengths once per pass; the per-window jagged test is a
        # C-speed min() over the window legs.
        legs = [_dist(pts[k], pts[k + 1]) for k in range(len(pts) - 1)]
        changed = False
        i = 0
        while i < len(pts) - _BROAD_MIN_EDGES:
            # Longest-first window from anchor i.
            best_j: Optional[int] = None
            best_m: Optional[Tuple[float, float]] = None
            j_cap = min(len(pts) - 1, i + _BROAD_MAX_EDGES)
            for j in range(j_cap, i + _BROAD_MIN_EDGES - 1, -1):
                a, b = pts[i], pts[j]
                straight = _dist(a, b)
                if straight > _BROAD_MAX_CHORD_CELLS:
                    continue
                if straight < _EPS:
                    continue  # no span to sweep
                if any(p in pin_f for p in pts[i + 1:j]):
                    continue  # would erase a pinned joint
                if min(legs[i:j]) >= _BROAD_JAGGED_FRACTION * straight:
                    continue  # clean span — leave it alone
                m = pts[(i + j) // 2]
                cand = broad_arc_for_window(a, m, b, min_radius_cells)
                if cand is None:
                    continue
                _, mid, _ = cand
                if not _arc_walkable(
                    a, mid, b, cost_layer, soft_layer, blocked_threshold,
                    corridor_radius, blocked_layer, hard_radius,
                    sample_spacing_cells,
                ):
                    continue
                best_j, best_m = j, mid
                break  # longest walkable wins from this anchor
            if best_j is not None and best_m is not None:
                a, b = pts[i], pts[best_j]
                broad_mid[(a, b)] = best_m
                pts = pts[: i + 1] + pts[best_j:]
                changed = True
                i += 1
            else:
                i += 1
        if not changed:
            break
    return pts, broad_mid


# ---------------------------------------------------------------------------
# Chain sweeps (Branch A revival, opt-in): span clean elbow pairs.
#
# Unlike collapse_noisy_windows (jagged steps only), this joins *clean*
# windows: every interior corner must be a genuine turn. Each candidate is
# the circumcircle through the window endpoints and its middle waypoint,
# accepted only above ``min_radius_cells``, within ``max_deg`` of both
# neighbor stubs (run ends pass vacuously), and through the identical
# ``_arc_walkable`` clearance gate. Pinned interior waypoints are never
# spanned; chained endpoints skip tangent fillets downstream (shared with
# the noisy pass).
# ---------------------------------------------------------------------------

# Minimum edges a chain window must span (single corners stay tangent).
_CHAIN_MIN_EDGES = 3
# Largest direction break a chain sweep may introduce where it meets the
# neighboring stubs (legacy default; hot preset widens via
# ``sweep_chain_max_deg``).
_CHAIN_MAX_JOINT_DEG = 10.0


def _arc_end_tangents(
    a: Tuple[float, float],
    m: Tuple[float, float],
    b: Tuple[float, float],
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """Unit end tangents of the circumcircle through ``a/m/b``, oriented ``a -> b``."""
    (x1, y1), (x2, y2), (x3, y3) = a, m, b
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    q1, q2, q3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (q1 * (y2 - y3) + q2 * (y3 - y1) + q3 * (y1 - y2)) / d
    cy = (q1 * (x3 - x2) + q2 * (x1 - x3) + q3 * (x2 - x1)) / d
    out = []
    for p in (a, b):
        tx, ty = -(p[1] - cy), (p[0] - cx)
        n = math.hypot(tx, ty)
        if n < _EPS:
            return None
        out.append((tx / n, ty / n))
    fx, fy = b[0] - a[0], b[1] - a[1]
    if out[0][0] * fx + out[0][1] * fy < 0:
        out[0] = (-out[0][0], -out[0][1])
    if out[1][0] * fx + out[1][1] * fy < 0:
        out[1] = (-out[1][0], -out[1][1])
    return out[0], out[1]


def _chain_joints_ok(
    pts: List[Tuple[float, float]],
    i: int,
    j: int,
    mid: Tuple[float, float],
    max_deg: float = _CHAIN_MAX_JOINT_DEG,
) -> bool:
    """True when a chain sweep ``pts[i..j]`` meets its neighbors tangentially."""
    a, b = pts[i], pts[j]
    tans = _arc_end_tangents(a, mid, b)
    if tans is None:
        return False
    t_start, t_end = tans
    checks = []
    if i > 0:
        prev = pts[i - 1]
        n = _dist(prev, a)
        if n < _EPS:
            return False
        checks.append((((a[0] - prev[0]) / n, (a[1] - prev[1]) / n), t_start))
    if j < len(pts) - 1:
        nxt = pts[j + 1]
        n = _dist(b, nxt)
        if n < _EPS:
            return False
        checks.append((((nxt[0] - b[0]) / n, (nxt[1] - b[1]) / n), t_end))
    for leg, tangent in checks:
        cos_a = max(-1.0, min(1.0, leg[0] * tangent[0] + leg[1] * tangent[1]))
        if math.degrees(math.acos(cos_a)) > max_deg:
            return False
    return True


def collapse_chain_windows(
    pts: List[Tuple[float, float]],
    pinned: Set[Tuple[float, float]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    sample_spacing_cells: float = 0.5,
    min_radius_cells: float = 0.0,
    chain_span_edges: int = 0,
    max_joint_deg: float = _CHAIN_MAX_JOINT_DEG,
) -> Tuple[List[Tuple[float, float]], Dict[Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]]]:
    """Span clean elbow pairs with one broad arc (opt-in chain mode)."""
    broad_mid: Dict[
        Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]
    ] = {}
    if chain_span_edges < _CHAIN_MIN_EDGES or len(pts) < _CHAIN_MIN_EDGES + 1:
        return pts, broad_mid
    span = min(int(chain_span_edges), _BROAD_MAX_EDGES)
    pts = list(pts)
    pin_f = set(pinned or set())
    for _ in range(_BROAD_SWEEPS):
        changed = False
        i = 0
        while i < len(pts) - 2:
            best_j: Optional[int] = None
            best_m: Optional[Tuple[float, float]] = None
            j_cap = min(len(pts) - 1, i + span)
            for j in range(j_cap, i + _CHAIN_MIN_EDGES - 1, -1):
                a, b = pts[i], pts[j]
                if _dist(a, b) > _BROAD_MAX_CHORD_CELLS or _dist(a, b) < _EPS:
                    continue
                if any(p in pin_f for p in pts[i + 1 : j]):
                    continue
                if any(
                    _corner_frame(pts[k - 1], pts[k], pts[k + 1]) is None
                    for k in range(i + 1, j)
                ):
                    continue
                m = pts[(i + j) // 2]
                cand = broad_arc_for_window(a, m, b, min_radius_cells)
                if cand is None:
                    continue
                _, mid, _ = cand
                if not _chain_joints_ok(pts, i, j, mid, max_joint_deg):
                    continue
                if not _arc_walkable(
                    a, mid, b, cost_layer, soft_layer, blocked_threshold,
                    corridor_radius, blocked_layer, hard_radius,
                    sample_spacing_cells,
                ):
                    continue
                best_j, best_m = j, mid
                break
            if best_j is not None and best_m is not None:
                a, b = pts[i], pts[best_j]
                broad_mid[(a, b)] = best_m
                pts = pts[: i + 1] + pts[best_j:]
                changed = True
                i += 1
            else:
                i += 1
        if not changed:
            break
    return pts, broad_mid


# ---------------------------------------------------------------------------
# Bend-fit sweeps (A1, opt-in): span shallow-wiggle windows.
#
# Complements both earlier passes: collapse_noisy_windows needs a jagged
# step (short leg vs chord) and collapse_chain_windows needs every
# interior corner to be a genuine turn. The gap is gentle wiggles —
# shallow direction changes (staircase diagonals with uniform legs,
# S-curves) that neither pass claims and the fillet pass only rounds
# tiny or leaves sharp. Each candidate is the circumcircle through the
# window endpoints and its middle waypoint (same constructor as chain),
# accepted only within ``max_deg`` of both neighbor stubs (run ends pass
# vacuously), through the identical ``_arc_walkable`` clearance gate, and
# within per-window wire caps vs the replaced polyline (bend arcs cut
# wiggle wire, so the caps bind only on pathological spans). Pinned
# interior waypoints are never spanned; spanned endpoints skip tangent
# fillets downstream (shared with the noisy/chain passes).
# ---------------------------------------------------------------------------

# Minimum edges a bend-fit window must span (single corners stay tangent).
_SPLFIT_MIN_EDGES = 3
# Sharpest interior turn a bend-fit window may contain, in degrees of
# direction change (0 = straight). Windows with a sharper elbow belong
# to chain (genuine turns) or the fillet pass.
_SPLFIT_MAX_BEND_DEG = 30.0


def _line_intersection(
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    p3: Tuple[float, float],
    p4: Tuple[float, float],
) -> Optional[Tuple[float, float]]:
    """Intersection of lines ``p1->p2`` and ``p3->p4`` (None if parallel)."""
    x1, y1, x2, y2 = p1[0], p1[1], p2[0], p2[1]
    x3, y3, x4, y4 = p3[0], p3[1], p4[0], p4[1]
    denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denom) < 1e-12:
        return None
    pre = x1 * y2 - y1 * x2
    post = x3 * y4 - y3 * x4
    return ((pre * (x3 - x4) - (x1 - x2) * post) / denom,
            (pre * (y3 - y4) - (y1 - y2) * post) / denom)


def _bend_interior_turn_deg(
    a: Tuple[float, float],
    b: Tuple[float, float],
    c: Tuple[float, float],
) -> Optional[float]:
    """Direction change at ``b`` walking ``a -> b -> c`` (degrees, >= 0)."""
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    n1 = math.hypot(*v1)
    n2 = math.hypot(*v2)
    if n1 < _EPS or n2 < _EPS:
        return None
    cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos_a))


def _bend_tangent_arc(
    pts: List[Tuple[float, float]],
    i: int,
    j: int,
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    sample_spacing_cells: float = 0.5,
    min_radius_cells: float = 0.0,
    max_radius_cells: float = 10.0,
    max_wire_factor: float = 1.5,
    max_wire_extra_cells: float = 30.0,
) -> Optional[Tuple[Tuple[Tuple[float, float], Tuple[float, float],
                         Tuple[float, float]],
                    Tuple[float, float]]]:
    """Window-scale tangent fillet for ``pts[i..j]`` (pure + gated).

    The outer legs ``pts[i-1]->pts[i]`` and ``pts[j]->pts[j+1]`` meet at
    ``X``; fit the tangent arc at ``X`` with the broadest tangent length
    that keeps both tangent points on their leg segments and the radius
    within ``[min_radius_cells, max_radius_cells]``. Returns
    ``((t1, mid, t2), radius)``. Exact G1 by construction (verified with
    a tangent-parallel sanity gate); the caller still pays
    ``_arc_walkable`` and the per-window wire caps.
    """
    if i <= 0 or j >= len(pts) - 1:
        return None
    x = _line_intersection(pts[i - 1], pts[i], pts[j], pts[j + 1])
    if x is None:
        return None  # parallel outer legs: caller falls back to sweep
    in_dir = (pts[i - 1][0] - x[0], pts[i - 1][1] - x[1])
    out_dir = (pts[j + 1][0] - x[0], pts[j + 1][1] - x[1])
    n_in = math.hypot(*in_dir)
    n_out = math.hypot(*out_dir)
    if n_in < _EPS or n_out < _EPS:
        return None
    in_dir = (in_dir[0] / n_in, in_dir[1] / n_in)
    out_dir = (out_dir[0] / n_out, out_dir[1] / n_out)
    cos_phi = max(-1.0, min(1.0, in_dir[0] * out_dir[0] +
                            in_dir[1] * out_dir[1]))
    if cos_phi > _STRAIGHT_COS or cos_phi < -1.0 + 1e-9:
        return None
    half = math.acos(cos_phi) / 2.0
    if half < _EPS or abs(math.tan(half)) < _EPS:
        return None
    d_inner = max(_dist(x, pts[i]), _dist(x, pts[j]))
    d_outer = min(n_in, n_out)
    t_hi = min(d_outer, float(max_radius_cells) / math.tan(half))
    if t_hi < d_inner - 1e-9 or t_hi < _EPS:
        return None  # legs too short for a tangent span
    arc = _forced_tangent_arc(x, in_dir, out_dir, t_hi)
    if arc is None:
        return None
    t1, mid, t2, radius = arc
    if radius < float(min_radius_cells) - 1e-9:
        return None
    # Sanity: exact tangency to both outer-leg lines.
    tans = _arc_end_tangents(t1, mid, t2)
    if tans is None:
        return None
    leg_in = (pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
    leg_out = (pts[j + 1][0] - pts[j][0], pts[j + 1][1] - pts[j][1])
    n_li, n_lo = math.hypot(*leg_in), math.hypot(*leg_out)
    if n_li < _EPS or n_lo < _EPS:
        return None
    leg_in = (leg_in[0] / n_li, leg_in[1] / n_li)
    leg_out = (leg_out[0] / n_lo, leg_out[1] / n_lo)
    if (abs(leg_in[0] * tans[0][0] + leg_in[1] * tans[0][1])
            < _STRAIGHT_COS):
        return None
    if (abs(leg_out[0] * tans[1][0] + leg_out[1] * tans[1][1])
            < _STRAIGHT_COS):
        return None
    if not _arc_walkable(
        t1, mid, t2, cost_layer, soft_layer, blocked_threshold,
        corridor_radius, blocked_layer, hard_radius,
        sample_spacing_cells,
    ):
        return None
    old_wire = sum(_dist(pts[k], pts[k + 1])
                   for k in range(i - 1, j + 1))
    new_wire = (_dist(pts[i - 1], t1)
                + pieces_wire_cells([("arc",) + t1 + mid + t2 + (0,)])
                + _dist(t2, pts[j + 1]))
    if new_wire > old_wire * float(max_wire_factor) + 1e-9:
        return None
    if new_wire > old_wire + float(max_wire_extra_cells) + 1e-9:
        return None
    return (t1, mid, t2), radius


def collapse_bend_windows(
    pts: List[Tuple[float, float]],
    pinned: Set[Tuple[float, float]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    sample_spacing_cells: float = 0.5,
    min_radius_cells: float = 0.0,
    max_radius_cells: float = 10.0,
    bend_span_edges: int = 0,
    max_joint_deg: float = _CHAIN_MAX_JOINT_DEG,
    max_wire_factor: float = 1.5,
    max_wire_extra_cells: float = 30.0,
) -> Tuple[List[Tuple[float, float]], Dict[Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]]]:
    """Span shallow-wiggle windows with one broad arc (opt-in bend mode).

    Two constructions, tangent-first: (1) when the outer legs meet at an
    intersection ``X``, fit the window-scale tangent fillet at ``X``
    (tangent points on the outer-leg segments, exact G1 by construction,
    no joint gate needed); (2) otherwise (parallel outer legs) fall back
    to the circumcircle through the endpoints with the joint gate.
    """
    broad_mid: Dict[
        Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]
    ] = {}
    if bend_span_edges < _SPLFIT_MIN_EDGES or len(pts) < _SPLFIT_MIN_EDGES + 1:
        return pts, broad_mid
    try:
        _wf = float(max_wire_factor)
    except (TypeError, ValueError):
        _wf = 1.5
    try:
        _wx = float(max_wire_extra_cells)
    except (TypeError, ValueError):
        _wx = 30.0
    span = min(int(bend_span_edges), _BROAD_MAX_EDGES)
    pts = list(pts)
    pin_f = set(pinned or set())
    for _ in range(_BROAD_SWEEPS):
        changed = False
        i = 0
        while i < len(pts) - _SPLFIT_MIN_EDGES:
            best_j: Optional[int] = None
            best_m: Optional[Tuple[float, float]] = None
            best_tan: Optional[Tuple[Tuple[float, float],
                                    Tuple[float, float]]] = None
            j_cap = min(len(pts) - 1, i + span)
            for j in range(j_cap, i + _SPLFIT_MIN_EDGES - 1, -1):
                a, b = pts[i], pts[j]
                if _dist(a, b) > _BROAD_MAX_CHORD_CELLS or _dist(a, b) < _EPS:
                    continue
                if any(p in pin_f for p in pts[i + 1 : j]):
                    continue
                turns = [_bend_interior_turn_deg(pts[k - 1], pts[k], pts[k + 1])
                         for k in range(i + 1, j)]
                if any(t is None for t in turns):
                    continue
                if max(turns) > _SPLFIT_MAX_BEND_DEG:
                    continue  # sharp elbow inside: chain/fillet territory
                # (1) Window-scale tangent fillet: the outer legs meet at X,
                # so one arc tangent to both replaces the whole window with
                # exact G1 boundaries (single-corner fillet generalized).
                tan = _bend_tangent_arc(
                    pts, i, j, cost_layer, soft_layer, blocked_threshold,
                    corridor_radius, blocked_layer, hard_radius,
                    sample_spacing_cells, min_radius_cells,
                    max_radius_cells, _wf, _wx,
                )
                if tan is not None:
                    (t1, mid, t2), _ = tan
                    best_j, best_m = j, mid
                    best_tan = (t1, t2)
                    break
                # (2) Parallel outer legs: circumcircle with the joint gate.
                m = pts[(i + j) // 2]
                cand = broad_arc_for_window(a, m, b, min_radius_cells)
                if cand is None:
                    continue
                _, mid, _ = cand
                if not _chain_joints_ok(pts, i, j, mid, max_joint_deg):
                    continue
                if not _arc_walkable(
                    a, mid, b, cost_layer, soft_layer, blocked_threshold,
                    corridor_radius, blocked_layer, hard_radius,
                    sample_spacing_cells,
                ):
                    continue
                old_wire = sum(_dist(pts[k], pts[k + 1])
                               for k in range(i, j))
                new_wire = pieces_wire_cells(
                    [("arc",) + a + mid + b + (0,)])
                if new_wire > old_wire * _wf + 1e-9:
                    continue
                if new_wire > old_wire + _wx + 1e-9:
                    continue
                best_j, best_m = j, mid
                break
            if best_j is not None and best_m is not None:
                if best_tan is not None:
                    t1, t2 = best_tan
                    broad_mid[(t1, t2)] = best_m
                    pts = pts[:i] + [t1, t2] + pts[best_j + 1:]
                else:
                    a, b = pts[i], pts[best_j]
                    broad_mid[(a, b)] = best_m
                    pts = pts[: i + 1] + pts[best_j:]
                changed = True
                i += 1
            else:
                i += 1
        if not changed:
            break
    return pts, broad_mid


# ---------------------------------------------------------------------------
# G1 sweep pairs (W2 revival, opt-in): two consecutive fillets merge into
# one tangent-continuous biarc pair sharing the middle stub's tangent.
# Radii always grow (same corner angle, longer tangent); wire grows too,
# so each pair pays per-pair growth caps from params (hot preset widens).
# ---------------------------------------------------------------------------

# Join-point candidates along the middle stub (fraction A->B).
_G1_JOIN_FRACTIONS = (0.5, 0.35, 0.65)
# Pinned waypoints hide inside the fitter's 1-cell end allowance; the
# extension spans are new copper, so reject a pair whose added spans
# pass this close to any pin.
_G1_PIN_CLEAR_CELLS = 0.6
# Legacy per-pair wire caps (hot preset widens via params).
_G1_MAX_WIRE_FACTOR = 1.5
_G1_MAX_WIRE_EXTRA_CELLS = 30.0


def _forced_tangent_arc(
    apex: Tuple[float, float],
    in_dir: Tuple[float, float],
    out_dir: Tuple[float, float],
    t_len: float,
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float],
                    Tuple[float, float], float]]:
    """Tangent arc at ``apex`` with FORCED tangent length ``t_len``."""
    if t_len < _EPS:
        return None
    cos_phi = in_dir[0] * out_dir[0] + in_dir[1] * out_dir[1]
    if cos_phi > _STRAIGHT_COS:
        return None
    if cos_phi < -1.0 + 1e-9:
        return None
    phi = math.acos(max(-1.0, min(1.0, cos_phi)))
    half = phi / 2.0
    if half < _EPS or abs(math.tan(half)) < _EPS:
        return None
    radius = t_len * math.tan(half)
    nx, ny = in_dir[0] + out_dir[0], in_dir[1] + out_dir[1]
    nl = math.hypot(nx, ny)
    if nl < _EPS:
        return None
    nx, ny = nx / nl, ny / nl
    dist_center = radius / math.sin(half)
    cx, cy = apex[0] + nx * dist_center, apex[1] + ny * dist_center
    t1 = (apex[0] + in_dir[0] * t_len, apex[1] + in_dir[1] * t_len)
    t2 = (apex[0] + out_dir[0] * t_len, apex[1] + out_dir[1] * t_len)
    qx, qy = (t1[0] + t2[0]) / 2.0, (t1[1] + t2[1]) / 2.0
    dx, dy = qx - cx, qy - cy
    dl = math.hypot(dx, dy)
    if dl < _EPS:
        return None
    mid = (cx + dx / dl * radius, cy + dy / dl * radius)
    return t1, mid, t2, radius


def _seg_point_dist(
    p: Tuple[float, float],
    a: Tuple[float, float],
    b: Tuple[float, float],
) -> float:
    """Distance from point ``p`` to segment ``a-b`` (pure geometry)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    seg2 = dx * dx + dy * dy
    if seg2 < _EPS:
        return _dist(p, a)
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / seg2
    t = max(0.0, min(1.0, t))
    return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))


def g1_pair_for_corners(
    pts: List[Tuple[float, float]],
    fillet_t: Dict[int, float],
    fillets: Dict[int, tuple],
    i: int,
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    sample_spacing_cells: float = 0.5,
    broad_min_radius_cells: float = 0.0,
    pin_f: Optional[Set[Tuple[float, float]]] = None,
    max_wire_factor: float = _G1_MAX_WIRE_FACTOR,
    max_wire_extra_cells: float = _G1_MAX_WIRE_EXTRA_CELLS,
) -> Optional[Tuple[Tuple[float, float], Tuple[float, float],
                     Tuple[float, float], Tuple[float, float],
                     Tuple[float, float]]]:
    """Merge filleted corners ``i`` and ``i+1`` into one tangent arc pair."""
    a_apex, b_apex = pts[i], pts[i + 1]
    stub_len = _dist(a_apex, b_apex)
    if stub_len < _EPS:
        return None
    ux, uy = (b_apex[0] - a_apex[0]) / stub_len, (b_apex[1] - a_apex[1]) / stub_len
    t_a, t_b = fillet_t[i], fillet_t[i + 1]
    ax, ay = a_apex[0] + ux * t_a, a_apex[1] + uy * t_a
    bx, by = b_apex[0] - ux * t_b, b_apex[1] - uy * t_b
    leg_in = _dist(pts[i - 1], a_apex)
    leg_out = _dist(b_apex, pts[i + 2])
    room_in = leg_in - fillet_t.get(i - 1, 0.0)
    room_out = leg_out - fillet_t.get(i + 2, 0.0)
    in_dir = ((pts[i - 1][0] - a_apex[0]) / leg_in,
              (pts[i - 1][1] - a_apex[1]) / leg_in) if leg_in > _EPS else None
    out_dir = ((pts[i + 2][0] - b_apex[0]) / leg_out,
               (pts[i + 2][1] - b_apex[1]) / leg_out) if leg_out > _EPS else None
    if in_dir is None or out_dir is None:
        return None
    old_t1a, old_m1, old_t2a = fillets[i]
    old_t1b, old_m2, old_t2b = fillets[i + 1]
    try:
        _wf = float(max_wire_factor)
    except (TypeError, ValueError):
        _wf = _G1_MAX_WIRE_FACTOR
    try:
        _wx = float(max_wire_extra_cells)
    except (TypeError, ValueError):
        _wx = _G1_MAX_WIRE_EXTRA_CELLS
    for frac in _G1_JOIN_FRACTIONS:
        jx, jy = ax + (bx - ax) * frac, ay + (by - ay) * frac
        t1 = math.hypot(jx - a_apex[0], jy - a_apex[1])
        t2 = math.hypot(jx - b_apex[0], jy - b_apex[1])
        if t1 > room_in + 1e-9:
            continue
        if t2 > room_out + 1e-9:
            continue
        arc1 = _forced_tangent_arc(a_apex, in_dir, (ux, uy), t1)
        arc2 = _forced_tangent_arc(b_apex, (-ux, -uy), out_dir, t2)
        if arc1 is None or arc2 is None:
            continue
        t1a, m1, _e1, r1 = arc1
        _s2, m2, t2b, r2 = arc2
        if min(r1, r2) < broad_min_radius_cells:
            continue
        pins = pin_f or set()
        if any(_seg_point_dist(p, t1a, old_t1a) < _G1_PIN_CLEAR_CELLS
               or _seg_point_dist(p, old_t2b, t2b) < _G1_PIN_CLEAR_CELLS
               for p in pins):
            continue
        if not _arc_walkable(
            t1a, m1, (jx, jy), cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius, sample_spacing_cells,
        ):
            continue
        if not _arc_walkable(
            (jx, jy), m2, t2b, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius, sample_spacing_cells,
        ):
            continue
        old_wire = (pieces_wire_cells(
            [("arc",) + old_t1a + old_m1 + old_t2a + (0,)])
            + _dist(old_t2a, old_t1b)
            + pieces_wire_cells(
            [("arc",) + old_t1b + old_m2 + old_t2b + (0,)]))
        new_wire = (_dist(old_t1a, t1a)
            + pieces_wire_cells(
            [("arc",) + t1a + m1 + (jx, jy) + (0,)])
            + pieces_wire_cells(
            [("arc",) + (jx, jy) + m2 + t2b + (0,)])
            + _dist(t2b, old_t2b))
        if new_wire > old_wire * _wf + 1e-9:
            continue
        if new_wire > old_wire + _wx + 1e-9:
            continue
        return t1a, m1, (jx, jy), m2, t2b
    return None


def fit_branch_arcs_with_sweeps(
    run: List[Tuple[int, int, int]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    pinned: Optional[Set[Tuple[int, int]]] = None,
    max_radius_cells: float = 10.0,
    min_leg_cells: float = 3.0,
    sample_spacing_cells: float = 0.5,
    broad_min_radius_cells: float = 0.0,
    end_leg_scale: float = 1.0,
    chain_span_edges: int = 0,
    chain_max_deg: float = _CHAIN_MAX_JOINT_DEG,
    g1_sweeps: bool = False,
    g1_max_wire_factor: float = _G1_MAX_WIRE_FACTOR,
    g1_max_wire_extra_cells: float = _G1_MAX_WIRE_EXTRA_CELLS,
    splfit_span_edges: int = 0,
    splfit_max_deg: float = _CHAIN_MAX_JOINT_DEG,
    splfit_max_wire_factor: float = 1.5,
    splfit_max_wire_extra_cells: float = 30.0,
) -> List[tuple]:
    """Smooth-branch fitter: broad sweeps first, tangent fillets second.

    Same output contract as :func:`fit_branch_arcs` (ordered ``seg``/``arc``
    pieces, vias/pins untouched). Broad collapse spans windows of >=3 edges
    containing a jagged step with one circumcircle arc each
    (clearance-gated); whatever sharp joints remain get the usual
    single-corner tangent fillets in the same pass
    ("pass twice" to walk around corners). A 2-edge window is exactly the
    single-corner case, so isolated elbows fillet identically to
    :func:`fit_branch_arcs` — the old pointy corners are subsumed, not
    regressed. Broad endpoints never fillet (no overlapping trims).

    ``end_leg_scale`` in (0, 1] relaxes the leg floor for endpoint-adjacent
    corners (pad entry/exit nubs) so short terminal legs still round;
    values outside are clamped.

    ``chain_span_edges`` >= 3 additionally spans clean elbow pairs with one
    broad arc (0 disables, byte-identical). ``g1_sweeps`` merges consecutive
    fillet pairs into tangent-continuous biarcs (False keeps two fillets).
    ``splfit_span_edges`` >= 3 additionally spans shallow-wiggle windows
    (all interior turns <= 30 degrees) with one broad arc (0 disables,
    byte-identical). When enabled the bend pass runs before the noisy
    pass so exact tangent windows win over kinked sweeps.
    """
    pts: List[Tuple[float, float]] = [(float(c), float(r)) for c, r, _ in run]
    layer = run[0][2]
    if len(pts) < 3:
        return [("seg", pts[0][0], pts[0][1], pts[-1][0], pts[-1][1], layer)] if len(pts) == 2 else []
    pin_f = {(float(c), float(r)) for c, r in (pinned or set())}
    pts = simplify_waypoints(pts, pin_f)
    if len(pts) < 3:
        pieces: List[tuple] = []
        for a, b in zip(pts, pts[1:]):
            pieces.append(("seg", a[0], a[1], b[0], b[1], layer))
        return pieces
    collapsed = pts
    broad_mid: Dict[
        Tuple[Tuple[float, float], Tuple[float, float]], Tuple[float, float]
    ] = {}
    # Bend-fit first (opt-in only: span 0 returns immediately, so the
    # legacy noisy -> chain order is unobservable when off). Exact-G1
    # tangent windows beat kinked circumcircles for the same copper, so
    # the bend pass gets first pick when enabled.
    try:
        _splfit_span = int(splfit_span_edges or 0)
    except (TypeError, ValueError):
        _splfit_span = 0
    if _splfit_span > 0:
        try:
            _splfit_deg = float(splfit_max_deg)
        except (TypeError, ValueError):
            _splfit_deg = _CHAIN_MAX_JOINT_DEG
        collapsed, bend_mid = collapse_bend_windows(
            collapsed, pin_f, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius,
            sample_spacing_cells, broad_min_radius_cells,
            max_radius_cells, _splfit_span, _splfit_deg,
            splfit_max_wire_factor, splfit_max_wire_extra_cells,
        )
        broad_mid.update(bend_mid)
    collapsed, noisy_mid = collapse_noisy_windows(
        collapsed, pin_f, cost_layer, soft_layer, blocked_threshold,
        corridor_radius, blocked_layer, hard_radius,
        sample_spacing_cells, broad_min_radius_cells,
        min_leg_cells, max_radius_cells,
    )
    broad_mid.update(noisy_mid)
    try:
        _chain_span = int(chain_span_edges or 0)
    except (TypeError, ValueError):
        _chain_span = 0
    if _chain_span > 0:
        try:
            _chain_deg = float(chain_max_deg)
        except (TypeError, ValueError):
            _chain_deg = _CHAIN_MAX_JOINT_DEG
        collapsed, chain_mid = collapse_chain_windows(
            collapsed, pin_f, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius,
            sample_spacing_cells, broad_min_radius_cells,
            _chain_span, _chain_deg,
        )
        broad_mid.update(chain_mid)
    broad_endpoints: Set[Tuple[float, float]] = set()
    for (a, b) in broad_mid:
        broad_endpoints.add(a)
        broad_endpoints.add(b)
    # Tangent fillets on the collapsed chain (broad endpoints excluded).
    # Endpoint-adjacent corners (pad entry/exit) may use a relaxed leg
    # floor so short terminal nubs still round tangentially instead of
    # keeping a sharp stub into the annulus.
    fillets: Dict[int, tuple] = {}
    fillet_t: Dict[int, float] = {}
    last_interior = len(collapsed) - 2
    end_scale = max(0.0, min(1.0, float(end_leg_scale)))
    for i in range(1, len(collapsed) - 1):
        if collapsed[i] in pin_f or collapsed[i] in broad_endpoints:
            continue
        d1 = _dist(collapsed[i - 1], collapsed[i])
        d2 = _dist(collapsed[i], collapsed[i + 1])
        leg_floor = min_leg_cells
        if end_scale != 1.0 and (i == 1 or i == last_interior):
            leg_floor = min_leg_cells * end_scale
        if min(d1, d2) < leg_floor:
            continue
        if g1_sweeps:
            _gp = _corner_params(
                collapsed[i - 1], collapsed[i], collapsed[i + 1],
                max_radius_cells,
            )
            if _gp is None:
                continue
            _gt = _gp[0]
        arc = _corner_arc(
            collapsed[i - 1], collapsed[i], collapsed[i + 1], max_radius_cells
        )
        if arc is None:
            continue
        t1, mid, t2 = arc
        if not _arc_walkable(
            t1, mid, t2, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius, sample_spacing_cells,
        ):
            continue
        fillets[i] = (t1, mid, t2)
        if g1_sweeps:
            fillet_t[i] = _gt
    # G1 sweep pairs over consecutive fillets (tiling left-to-right).
    pairs: Dict[int, tuple] = {}
    consumed: Set[int] = set()
    if g1_sweeps:
        try:
            _gwf = float(g1_max_wire_factor)
        except (TypeError, ValueError):
            _gwf = _G1_MAX_WIRE_FACTOR
        try:
            _gwx = float(g1_max_wire_extra_cells)
        except (TypeError, ValueError):
            _gwx = _G1_MAX_WIRE_EXTRA_CELLS
        idx = sorted(fillets)
        k = 0
        while k < len(idx) - 1:
            i, j = idx[k], idx[k + 1]
            if j == i + 1 and (i + 2) < len(collapsed):
                pair = g1_pair_for_corners(
                    collapsed, fillet_t, fillets, i,
                    cost_layer, soft_layer, blocked_threshold,
                    corridor_radius, blocked_layer, hard_radius,
                    sample_spacing_cells, broad_min_radius_cells, pin_f,
                    _gwf, _gwx,
                )
                if pair is not None:
                    pairs[i] = pair
                    consumed.add(j)
                    k += 2
                    continue
            k += 1
    # Stitch in corner order (mirrors fit_branch_arcs): each step first
    # closes the incoming edge (broad sweep or straight stub), then rounds
    # the corner itself if it filleted. Broad endpoints never fillet, so a
    # sweep arc and a tangent fillet can never claim the same copper.
    # G1 pairs emit two tangent-joined arcs and consume both corners.
    pieces: List[tuple] = []
    cursor = collapsed[0]
    n = len(collapsed)
    for i in range(1, n):
        prev, cur = collapsed[i - 1], collapsed[i]
        if (prev, cur) in broad_mid:
            m = broad_mid[(prev, cur)]
            if _dist(cursor, prev) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], prev[0], prev[1], layer))
            pieces.append(("arc", prev[0], prev[1], m[0], m[1], cur[0], cur[1], layer))
            cursor = cur
            continue
        if i in consumed:
            continue
        if i == n - 1:
            if _dist(cursor, cur) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], cur[0], cur[1], layer))
            cursor = cur
        elif i in pairs:
            t1a, m1, jpt, m2, t2b = pairs[i]
            if _dist(cursor, t1a) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], t1a[0], t1a[1], layer))
            pieces.append(("arc", t1a[0], t1a[1], m1[0], m1[1], jpt[0], jpt[1], layer))
            pieces.append(("arc", jpt[0], jpt[1], m2[0], m2[1], t2b[0], t2b[1], layer))
            cursor = t2b
        elif i in fillets:
            t1, mid, t2 = fillets[i]
            if _dist(cursor, t1) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], t1[0], t1[1], layer))
            pieces.append(("arc", t1[0], t1[1], mid[0], mid[1], t2[0], t2[1], layer))
            cursor = t2
        else:
            if _dist(cursor, cur) > _EPS:
                pieces.append(("seg", cursor[0], cursor[1], cur[0], cur[1], layer))
            cursor = cur
    return pieces


def pieces_wire_cells(pieces: List[tuple]) -> float:
    """Wire length of fitted pieces in grid cells (arcs via chord chain)."""
    total = 0.0
    for p in pieces:
        if p[0] == "seg":
            total += math.hypot(p[3] - p[1], p[4] - p[2])
        else:
            pts = list(sample_circular_arc((p[1], p[2]), (p[3], p[4]), (p[5], p[6]), 12))
            total += sum(
                math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
            )
    return total
