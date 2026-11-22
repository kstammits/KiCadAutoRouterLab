"""Curvature relax (Branch B): Laplacian flow on smoothed runs.

Post-pass between the string-puller and the arc fitter: iteratively moves
each interior waypoint toward its neighbors' midpoint (corner cutting),
so sharp joints migrate outward into broad multi-point bends that the
downstream sweep/fillet pass fits as large-radius arcs. Pure length
minimization would collapse everything to straight chords; the clearance
gate stops the collapse at obstacles, leaving smooth obstacle-hugging
curves — the swoopy look — instead of sharp stubs.

Safety contract (mirrors ``biarc``):
- Run endpoints (terminals, via nodes, Steiner attachments) and pinned
  interior waypoints never move.
- A move is accepted only when both incident edges keep a clear corridor
  footprint (float-native check with the same endpoint allowance as the
  string-puller); rejected moves keep the old point.
- Topology never changes: same waypoint count and order, monotone wire
  (Laplacian moves strictly shorten or hold), bounded iterations with an
  early stop. Deterministic (Gauss-Seidel, no randomness).
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Set, Tuple

from .smooth_core import _blocked_footprint_hit, _footprint_clear

_EPS = 1e-9


def _edge_walkable(
    a: Tuple[float, float],
    b: Tuple[float, float],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
) -> bool:
    """Float-native any-angle edge check (same gate as the string-puller).

    Samples the edge at half-cell steps; each sample's corridor footprint
    must read clear, except within one cell of either endpoint (terminal
    allowance, mirroring :func:`smooth_core._line_walkable`). The
    foreign-THT exclusion has no endpoint allowance (own pads read False
    there by construction). Reimplemented float-native because the
    puller's entry point truncates inputs to ints.
    """
    hr = corridor_radius if hard_radius is None else hard_radius
    dist = math.hypot(b[0] - a[0], b[1] - a[1])
    if dist < _EPS:
        return True
    steps = max(1, int(math.ceil(dist * 2.0)))
    for s in range(steps + 1):
        t = s / steps
        cf = a[0] + (b[0] - a[0]) * t
        rf = a[1] + (b[1] - a[1]) * t
        if hr and not (
            math.hypot(cf - a[0], rf - a[1]) < 0.5
            or math.hypot(cf - b[0], rf - b[1]) < 0.5
        ):
            if blocked_layer is not None and _blocked_footprint_hit(
                blocked_layer, cf, rf, hr
            ):
                return False
        if (
            math.hypot(cf - a[0], rf - a[1]) < 1.0
            or math.hypot(cf - b[0], rf - b[1]) < 1.0
        ):
            continue
        if not _footprint_clear(
            cost_layer, soft_layer, cf, rf,
            corridor_radius, blocked_threshold, blocked_layer,
            hard_radius=hr,
        ):
            return False
    return True


def relax_run_points(
    pts: List[Tuple[float, float]],
    pinned: Set[Tuple[float, float]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    iters: int = 8,
    step: float = 0.5,
) -> List[Tuple[float, float]]:
    """Laplacian-relax one same-layer run (grid-float coords).

    Each pass moves every interior unpinned waypoint a ``step`` fraction
    toward its neighbors' midpoint; moves whose incident edges fail
    :func:`_edge_walkable` are rejected in place. Endpoints never move.
    Returns the relaxed waypoint list (same count/order). ``iters <= 0``
    returns the input unchanged.
    """
    pts = list(pts)
    if iters <= 0 or len(pts) < 3:
        return pts
    omega = max(0.0, min(1.0, float(step)))
    if omega <= 0.0:
        return pts
    pin_f = set(pinned or set())
    for _ in range(int(iters)):
        moved = 0
        for i in range(1, len(pts) - 1):
            if pts[i] in pin_f:
                continue
            prev, cur, nxt = pts[i - 1], pts[i], pts[i + 1]
            cx = (prev[0] + nxt[0]) / 2.0
            cy = (prev[1] + nxt[1]) / 2.0
            cand = (cur[0] + omega * (cx - cur[0]),
                    cur[1] + omega * (cy - cur[1]))
            if math.hypot(cand[0] - cur[0], cand[1] - cur[1]) < _EPS:
                continue
            if not _edge_walkable(prev, cand, cost_layer, soft_layer,
                                  blocked_threshold, corridor_radius,
                                  blocked_layer, hard_radius):
                continue
            if not _edge_walkable(cand, nxt, cost_layer, soft_layer,
                                  blocked_threshold, corridor_radius,
                                  blocked_layer, hard_radius):
                continue
            pts[i] = cand
            moved += 1
        if not moved:
            break
    return pts


def polyline_wire(pts: List[Tuple[float, float]]) -> float:
    """Euclidean length of a grid-float polyline (cells)."""
    return sum(
        math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
    )
