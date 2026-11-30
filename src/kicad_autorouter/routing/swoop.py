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

from ..board_model import sample_circular_arc

_EPS = 1e-9

# Radii above this are not real curves: a circumcircle through three
# near-collinear points can report 100mm+ on a 100mm board (single-net
# rivers, keep-floor micro-corners). Such arcs are effectively straight
# copper, and averaging them in inflates mean_radius_mm by an order of
# magnitude. The clip is 2x the largest intentional radius (hot maxR
# 25.4mm); clipped arcs are counted separately (n_clipped_radii) so the
# raw mean stays available for audit.
_MAX_SCORED_RADIUS_MM = 50.0

# Direction break that counts as a sharp joint, in degrees. Shared by
# seg->seg joints and via jogs so both rulers speak the same language.
_SHARP_JOINT_DEG = 30.0
# Direction break that counts as an acid trap, in degrees: the interior
# copper angle drops below 90 deg, where etchant pools and over-etches.
# Traps are a subset of sharps (copper-only joints; via jogs are scored
# separately and never double-counted).
_TRAP_JOINT_DEG = 90.0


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


def _turn_angle_deg(v1: Tuple[float, float], v2: Tuple[float, float],
                    eps: float = 1e-9) -> float | None:
    """Turning angle (deg) between raw vectors; None when degenerate.

    Same clamp/acos core as :func:`_joint_angle_deg`, plus length
    normalization: one helper for every vector-pair joint in the
    pipeline (waypoints, piece dirs, stub legs).
    """
    n1, n2 = math.hypot(*v1), math.hypot(*v2)
    if n1 <= eps or n2 <= eps:
        return None
    cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos_a))


def _piece_dirs(pieces) -> Tuple[list, list]:
    """Per-piece in/out unit directions (None where degenerate)."""
    dirs_in, dirs_out = [], []
    for p in pieces:
        if p[0] == "seg":
            d = _seg_dir((p[1], p[2]), (p[3], p[4]))
            dirs_in.append(d)
            dirs_out.append(d)
        elif p[0] == "arc":
            s, m, e = (p[1], p[2]), (p[3], p[4]), (p[5], p[6])
            dirs_in.append(_arc_tangent(s, m, e, True))
            dirs_out.append(_arc_tangent(s, m, e, False))
        else:
            dirs_in.append(None)
            dirs_out.append(None)
    return dirs_in, dirs_out


def _iter_copper_joints(pieces):
    """Yield ``(a, b, ang)`` for consecutive copper piece pairs.

    Via markers and via-adjacent pairs are topology breaks, never
    joints; ``ang`` is None when either side is degenerate. Pure
    geometry — thresholds and locations stay with callers.
    """
    try:
        dirs_in, dirs_out = _piece_dirs(pieces)
    except Exception:
        return
    copper = [m for m, p in enumerate(pieces) if p[0] != "via"]
    for a, b in zip(copper, copper[1:]):
        if b != a + 1:
            continue
        try:
            ang = _joint_angle_deg(dirs_out[a], dirs_in[b])
        except Exception:
            continue
        yield a, b, ang


def score_pieces_mm(pieces: Sequence[tuple]) -> Dict[str, float]:
    """Score fitted pieces in mm coords.

    Accepts ``("seg", x1, y1, x2, y2, layer)`` /
    ``("arc", xs, ys, xm, ym, xe, ye, layer)`` tuples (mm units).
    Returns a JSON-safe dict: counts, wire, arc fraction, kink stats,
    radius stats. ``sharp_joints`` counts seg->seg joints >= 30 degrees;
    ``trap_joints`` counts the acute subset >= 90 degrees (etch pools);
    arc joints report ``max_arc_kink_deg`` (G1 break, ~0 when tangent).
    ``via_jogs`` counts direction breaks >= 30 degrees across via
    markers (collinear vias with a micro-jog); ``via``-adjacent copper
    missing on either side is not a jog. ``mean_radius_mm`` is the raw
    mean over all arcs (kept for audit); ``mean_radius_clipped_mm``
    excludes radii above ``_MAX_SCORED_RADIUS_MM`` and
    ``n_clipped_radii`` counts them.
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
            # Chord-chain length (same sampler the board model uses for
            # copper queries, so scorer wire matches obstacle wire).
            pts = list(sample_circular_arc(s, m, e, 12))
            length = sum(
                math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
            )
            wire_mm += length
            arc_wire_mm += length
            if r is not None:
                radii.append(r)

    # Joint analysis: direction out of piece k vs into piece k+1.
    sharp_joints = 0
    trap_joints = 0
    via_jogs = 0
    max_kink_deg = 0.0
    max_arc_kink_deg = 0.0
    max_via_jog_deg = 0.0
    n_joints = 0
    # "via" markers are topology breaks, not joints (_piece_dirs maps
    # them to None).
    dirs_in, dirs_out = _piece_dirs(pieces)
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
        elif ang >= _SHARP_JOINT_DEG:
            sharp_joints += 1
            if ang >= _TRAP_JOINT_DEG:
                trap_joints += 1

    # Via jogs: a kink hidden by a layer change. For each maximal run
    # of via markers with copper on both sides, compare the direction
    # into the run (out of the previous copper) with the direction out
    # (into the next copper). Straight-through vias score ~0; a jogged
    # via scores its break. One jog per run: consecutive vias share the
    # same neighbor pair.
    copper_idx = [m for m, p in enumerate(pieces) if p[0] != "via"]
    for k, p in enumerate(pieces):
        if p[0] != "via":
            continue
        if k > 0 and pieces[k - 1][0] == "via":
            continue  # same run as the previous via
        prev_m = next((m for m in reversed(copper_idx) if m < k), None)
        next_m = next((m for m in copper_idx if m > k), None)
        if prev_m is None or next_m is None:
            continue
        ang = _joint_angle_deg(dirs_out[prev_m], dirs_in[next_m])
        if ang is None:
            continue
        if ang >= _SHARP_JOINT_DEG:
            via_jogs += 1
            max_via_jog_deg = max(max_via_jog_deg, ang)

    arc_fraction = (arc_wire_mm / wire_mm) if wire_mm > 0 else 0.0
    # <= with a float-noise epsilon: an exact R=50.0 circumcircle can
    # compute as 50.0000000001 and must not flip the boundary.
    clipped = [r for r in radii
               if r <= _MAX_SCORED_RADIUS_MM * (1.0 + 1e-9)]
    return {
        "n_seg": float(n_seg),
        "n_arc": float(n_arc),
        "n_joints": float(n_joints),
        "sharp_joints": float(sharp_joints),
        "trap_joints": float(trap_joints),
        "via_jogs": float(via_jogs),
        "max_kink_deg": max_kink_deg,
        "max_arc_kink_deg": max_arc_kink_deg,
        "max_via_jog_deg": max_via_jog_deg,
        "min_radius_mm": min(radii) if radii else 0.0,
        "mean_radius_mm": (sum(radii) / len(radii)) if radii else 0.0,
        "mean_radius_clipped_mm": (sum(clipped) / len(clipped)) if clipped else 0.0,
        "n_clipped_radii": float(len(radii) - len(clipped)),
        "arc_fraction": arc_fraction,
        "wire_mm": wire_mm,
    }


def score_result_pieces(result, res_mm: float) -> Dict[str, float]:
    """Score a ``RouteResult``'s ordered ``arc_pieces`` (grid cells -> mm).

    Sums per-branch ``score_pieces_mm`` wire/counts; kink/radius stats
    take the worst/mean across branches. Empty pieces -> zeros.
    """
    agg = {
        "n_seg": 0.0, "n_arc": 0.0, "n_joints": 0.0, "sharp_joints": 0.0,
        "trap_joints": 0.0, "via_jogs": 0.0,
        "max_kink_deg": 0.0, "max_arc_kink_deg": 0.0, "max_via_jog_deg": 0.0,
        "min_radius_mm": math.inf, "mean_radius_mm": 0.0,
        "mean_radius_clipped_mm": 0.0, "n_clipped_radii": 0.0,
        "arc_fraction": 0.0, "wire_mm": 0.0,
    }
    radii_sum = 0.0
    radii_n = 0
    clipped_sum = 0.0
    clipped_n = 0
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
            else:
                # "via" markers carry no copper but break joints: a kink
                # scored across a layer change would be meaningless, so
                # keep them for the joint skip in score_pieces_mm.
                scaled.append(p)
        if not scaled:
            continue
        s = score_pieces_mm(scaled)
        for k in ("n_seg", "n_arc", "n_joints", "sharp_joints", "trap_joints",
                    "wire_mm", "via_jogs", "n_clipped_radii"):
            agg[k] += s[k]
        agg["max_kink_deg"] = max(agg["max_kink_deg"], s["max_kink_deg"])
        agg["max_arc_kink_deg"] = max(agg["max_arc_kink_deg"], s["max_arc_kink_deg"])
        agg["max_via_jog_deg"] = max(agg["max_via_jog_deg"], s["max_via_jog_deg"])
        agg["min_radius_mm"] = min(agg["min_radius_mm"], s["min_radius_mm"] or math.inf)
        arc_wire += s["arc_fraction"] * s["wire_mm"]
        if s["n_arc"]:
            radii_sum += s["mean_radius_mm"] * s["n_arc"]
            radii_n += s["n_arc"]
            clipped_sum += s["mean_radius_clipped_mm"] * (s["n_arc"] - s["n_clipped_radii"])
            clipped_n += s["n_arc"] - s["n_clipped_radii"]
    if agg["min_radius_mm"] is math.inf:
        agg["min_radius_mm"] = 0.0
    agg["mean_radius_mm"] = (radii_sum / radii_n) if radii_n else 0.0
    agg["mean_radius_clipped_mm"] = (clipped_sum / clipped_n) if clipped_n else 0.0
    agg["arc_fraction"] = (arc_wire / agg["wire_mm"]) if agg["wire_mm"] > 0 else 0.0
    scored_pieces = agg["n_seg"] + agg["n_arc"]
    agg["pieces_absent"] = 1.0 if scored_pieces == 0 else 0.0
    return agg


def _xy(p) -> Tuple[float, float]:
    """Board point (Point or tuple) -> ``(x_mm, y_mm)`` tuple."""
    if hasattr(p, "x_mm"):
        return (p.x_mm, p.y_mm)
    return (tuple(p)[0], tuple(p)[1])


def score_tracks_arcs(tracks, arcs) -> Dict[str, float]:
    """Score emitted ``Track``/``Arc`` dataclass lists (mm, board coords).

    The two lists carry no joint order (all segs, then all arcs), so only
    order-independent stats are reported: counts, wire, arc fraction,
    radii. Joint/kink stats need ordered pieces — see
    :func:`score_pieces_mm`.
    """
    pieces: List[tuple] = []
    for t in tracks:
        layer = getattr(t, "layer", "F.Cu")
        s, e = _xy(t.start), _xy(t.end)
        pieces.append(("seg", s[0], s[1], e[0], e[1], layer))
    for a in arcs:
        s, m, e = _xy(a.start), _xy(a.mid), _xy(a.end)
        layer = getattr(a, "layer", "F.Cu")
        pieces.append(("arc", s[0], s[1], m[0], m[1], e[0], e[1], layer))
    pieces = [p for p in pieces
              if p[0] != "seg" or (p[1], p[2]) != (p[3], p[4])]
    sub = score_pieces_mm(pieces)
    return {
        "n_seg": sub["n_seg"],
        "n_arc": sub["n_arc"],
        "wire_mm": sub["wire_mm"],
        "arc_fraction": sub["arc_fraction"],
        "min_radius_mm": sub["min_radius_mm"],
        "mean_radius_mm": sub["mean_radius_mm"],
        "mean_radius_clipped_mm": sub["mean_radius_clipped_mm"],
        "n_clipped_radii": sub["n_clipped_radii"],
        "via_jogs": sub["via_jogs"],
        "max_via_jog_deg": sub["max_via_jog_deg"],
        "note": "unordered: joint stats need ordered pieces",
    }
