"""Swoop metrics: read-only curvature/kink scoring for A/B comparisons.

Pure geometry over emitted copper (mm units). No board access, no
clearance logic — this is the ruler, not the router. Used to judge
whether fillet/spline/river experiments actually move toward the
hand-made swoopy look (large radii, no sharp joints, high arc
fraction) without regressing wire length.
"""

from __future__ import annotations

import math
from typing import Dict, List, Sequence, Tuple

_EPS = 1e-9


def arc_radius_mm(
    start: Tuple[float, float],
    mid: Tuple[float, float],
    end: Tuple[float, float],
) -> float | None:
    """Circumradius of three on-arc points; None for collinear/degenerate."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    ab = math.hypot(bx - ax, by - ay)
    bc = math.hypot(cx - bx, cy - by)
    ca = math.hypot(ax - cx, ay - cy)
    if min(ab, bc, ca) < _EPS:
        return None
    cross = abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax))
    area = cross / 2.0
    if area < _EPS:
        return None
    return (ab * bc * ca) / (4.0 * area)


def _seg_dir(a: Tuple[float, float], b: Tuple[float, float]) -> Tuple[float, float] | None:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < _EPS:
        return None
    return (dx / n, dy / n)


def _arc_tangent(
    s: Tuple[float, float], m: Tuple[float, float], e: Tuple[float, float], at_start: bool
) -> Tuple[float, float] | None:
    """Unit tangent of the circumcircle at an endpoint, oriented s -> e."""
    (x1, y1), (x2, y2), (x3, y3) = s, m, e
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return None
    q1, q2, q3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (q1 * (y2 - y3) + q2 * (y3 - y1) + q3 * (y1 - y2)) / d
    cy = (q1 * (x3 - x2) + q2 * (x1 - x3) + q3 * (x2 - x1)) / d
    p = s if at_start else e
    tx, ty = -(p[1] - cy), (p[0] - cx)
    n = math.hypot(tx, ty)
    if n < 1e-12:
        return None
    tx, ty = tx / n, ty / n
    fx, fy = e[0] - s[0], e[1] - s[1]
    if tx * fx + ty * fy < 0:
        tx, ty = -tx, -ty
    return (tx, ty)


def _joint_angle_deg(
    out_dir: Tuple[float, float] | None, in_dir: Tuple[float, float] | None
) -> float | None:
    if out_dir is None or in_dir is None:
        return None
    cos_a = max(-1.0, min(1.0, out_dir[0] * in_dir[0] + out_dir[1] * in_dir[1]))
    return math.degrees(math.acos(cos_a))


def score_pieces_mm(pieces: Sequence[tuple]) -> Dict[str, float]:
    """Score fitted pieces in mm coords.

    Accepts ``("seg", x1, y1, x2, y2, layer)`` /
    ``("arc", xs, ys, xm, ym, xe, ye, layer)`` tuples (mm units).
    Returns a JSON-safe dict: counts, wire, arc fraction, kink stats,
    radius stats. ``sharp_joints`` counts seg->seg joints >= 30 degrees;
    arc joints report ``max_arc_kink_deg`` (G1 break, ~0 when tangent).
    """
    n_seg = sum(1 for p in pieces if p[0] == "seg")
    n_arc = sum(1 for p in pieces if p[0] == "arc")
    wire_mm = 0.0
    arc_wire_mm = 0.0
    radii: List[float] = []
    for p in pieces:
        if p[0] == "seg":
            wire_mm += math.hypot(p[3] - p[1], p[4] - p[2])
        elif p[0] == "arc":
            s, m, e = (p[1], p[2]), (p[3], p[4]), (p[5], p[6])
            r = arc_radius_mm(s, m, e)
            # Chord-chain length (matches pieces_wire_cells sampling).
            pts = _sample_arc(s, m, e, 12)
            length = sum(
                math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
            )
            wire_mm += length
            arc_wire_mm += length
            if r is not None:
                radii.append(r)

    # Joint analysis: direction out of piece k vs into piece k+1.
    sharp_joints = 0
    max_kink_deg = 0.0
    max_arc_kink_deg = 0.0
    n_joints = 0
    dirs_out: List[Tuple[float, float] | None] = []
    dirs_in: List[Tuple[float, float] | None] = []
    for p in pieces:
        if p[0] == "seg":
            d = _seg_dir((p[1], p[2]), (p[3], p[4]))
            dirs_in.append(d)
            dirs_out.append(d)
        elif p[0] == "arc":
            s, m, e = (p[1], p[2]), (p[3], p[4]), (p[5], p[6])
            dirs_in.append(_arc_tangent(s, m, e, True))
            dirs_out.append(_arc_tangent(s, m, e, False))
        else:  # "via" markers: topology break, not a joint.
            dirs_in.append(None)
            dirs_out.append(None)
    for k in range(len(pieces) - 1):
        if pieces[k][0] == "via" or pieces[k + 1][0] == "via":
            continue
        ang = _joint_angle_deg(dirs_out[k], dirs_in[k + 1])
        if ang is None:
            continue
        n_joints += 1
        max_kink_deg = max(max_kink_deg, ang)
        involves_arc = pieces[k][0] == "arc" or pieces[k + 1][0] == "arc"
        if involves_arc:
            max_arc_kink_deg = max(max_arc_kink_deg, ang)
        elif ang >= 30.0:
            sharp_joints += 1

    arc_fraction = (arc_wire_mm / wire_mm) if wire_mm > 0 else 0.0
    return {
        "n_seg": float(n_seg),
        "n_arc": float(n_arc),
        "n_joints": float(n_joints),
        "sharp_joints": float(sharp_joints),
        "max_kink_deg": max_kink_deg,
        "max_arc_kink_deg": max_arc_kink_deg,
        "min_radius_mm": min(radii) if radii else 0.0,
        "mean_radius_mm": (sum(radii) / len(radii)) if radii else 0.0,
        "arc_fraction": arc_fraction,
        "wire_mm": wire_mm,
    }


def _sample_arc(
    s: Tuple[float, float], m: Tuple[float, float], e: Tuple[float, float], n: int
) -> List[Tuple[float, float]]:
    """Sample the circumcircle through s/m/e (uniform angle, s -> e)."""
    (x1, y1), (x2, y2), (x3, y3) = s, m, e
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12 or n < 2:
        return [s, e]
    q1, q2, q3 = x1 * x1 + y1 * y1, x2 * x2 + y2 * y2, x3 * x3 + y3 * y3
    cx = (q1 * (y2 - y3) + q2 * (y3 - y1) + q3 * (y1 - y2)) / d
    cy = (q1 * (x3 - x2) + q2 * (x1 - x3) + q3 * (x2 - x1)) / d
    r = math.hypot(x1 - cx, y1 - cy)
    if r < _EPS:
        return [s, e]
    a0 = math.atan2(y1 - cy, x1 - cx)
    a1 = math.atan2(y3 - cy, x3 - cx)
    am = math.atan2(y2 - cy, x2 - cx)
    # Choose the sweep direction that passes through the mid angle.
    two_pi = 2.0 * math.pi
    ccw = (a1 - a0) % two_pi  # s -> e counter-clockwise span
    mid_ccw = (am - a0) % two_pi
    if mid_ccw <= ccw:
        angles = [a0 + ccw * k / (n - 1) for k in range(n)]
    else:
        cw = two_pi - ccw
        angles = [a0 - cw * k / (n - 1) for k in range(n)]
    return [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in angles]


def score_result_pieces(result, res_mm: float) -> Dict[str, float]:
    """Score a ``RouteResult``'s ordered ``arc_pieces`` (grid cells -> mm).

    Sums per-branch ``score_pieces_mm`` wire/counts; kink/radius stats
    take the worst/mean across branches. Empty pieces -> zeros.
    """
    agg = {
        "n_seg": 0.0, "n_arc": 0.0, "n_joints": 0.0, "sharp_joints": 0.0,
        "max_kink_deg": 0.0, "max_arc_kink_deg": 0.0,
        "min_radius_mm": math.inf, "mean_radius_mm": 0.0,
        "arc_fraction": 0.0, "wire_mm": 0.0,
    }
    radii_sum = 0.0
    radii_n = 0
    arc_wire = 0.0
    branches = getattr(result, "arc_pieces", ()) or ()
    for branch_pieces in branches:
        scaled = []
        for p in branch_pieces:
            if p[0] == "seg":
                scaled.append(("seg", p[1] * res_mm, p[2] * res_mm,
                               p[3] * res_mm, p[4] * res_mm, p[5]))
            elif p[0] == "arc":
                scaled.append(("arc", p[1] * res_mm, p[2] * res_mm,
                               p[3] * res_mm, p[4] * res_mm,
                               p[5] * res_mm, p[6] * res_mm, p[7]))
        if not scaled:
            continue
        s = score_pieces_mm(scaled)
        for k in ("n_seg", "n_arc", "n_joints", "sharp_joints", "wire_mm"):
            agg[k] += s[k]
        agg["max_kink_deg"] = max(agg["max_kink_deg"], s["max_kink_deg"])
        agg["max_arc_kink_deg"] = max(agg["max_arc_kink_deg"], s["max_arc_kink_deg"])
        agg["min_radius_mm"] = min(agg["min_radius_mm"], s["min_radius_mm"] or math.inf)
        arc_wire += s["arc_fraction"] * s["wire_mm"]
        if s["mean_radius_mm"]:
            radii_sum += s["mean_radius_mm"]
            radii_n += 1
    if agg["min_radius_mm"] is math.inf:
        agg["min_radius_mm"] = 0.0
    agg["mean_radius_mm"] = (radii_sum / radii_n) if radii_n else 0.0
    agg["arc_fraction"] = (arc_wire / agg["wire_mm"]) if agg["wire_mm"] > 0 else 0.0
    return agg


def score_tracks_arcs(tracks, arcs) -> Dict[str, float]:
    """Score emitted ``Track``/``Arc`` dataclass lists (mm, board coords)."""
    pieces: List[tuple] = []
    for t in tracks:
        layer = getattr(t, "layer", "F.Cu")
        pieces.append(("seg", t.start[0], t.start[1], t.end[0], t.end[1], layer))
    for a in arcs:
        s = tuple(a.start) if not hasattr(a.start, "x_mm") else (a.start.x_mm, a.start.y_mm)
        m = tuple(a.mid) if not hasattr(a.mid, "x_mm") else (a.mid.x_mm, a.mid.y_mm)
        e = tuple(a.end) if not hasattr(a.end, "x_mm") else (a.end.x_mm, a.end.y_mm)
        layer = getattr(a, "layer", "F.Cu")
        pieces.append(("seg", 0, 0, 0, 0, layer)) if False else None
        pieces.append(("arc", s[0], s[1], m[0], m[1], e[0], e[1], layer))
    # NOTE: tracks+arcs lose joint order across the two lists, so joint
    # stats are only meaningful via score_pieces_mm on ordered pieces.
    # Here report counts/wire/radii; joints come from the ordered path.
    sub = score_pieces_mm([p for p in pieces if p[0] != "seg" or (p[1], p[2]) != (p[3], p[4])])
    sub["note"] = "unordered: joint stats need ordered pieces"
    return sub
