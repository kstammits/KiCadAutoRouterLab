"""Tangent pad exits (post-processing repair only).

A trace should leave an elongated pad along the pad's long axis, not
graze out sideways. This generalizes the crowded-sibling repair
(``stage_flight._terminal_exit_stubs``) with an along-axis case, and
the emit-gate retry calls it instead of the legacy crowded-only
version — same adoption discipline (gate-clean and no longer than the
raw fallback), so the extra repair candidates can only rescue dirty
exits, never reroute clean nets.

Clearance-gated, deterministic, never moves vias or pins.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Set, Tuple

from .obstacle_costs import BLOCKED
from .pad_geom import _pad_spine_mm
from .smooth_core import (
    _blocked_footprint_hit,
    _footprint_clear,
    _line_walkable,
)

# Pads need at least this length/width aspect to own an exit axis; rounder
# pads keep legacy behavior (crowded-sibling stubs only).
_AXIS_MIN_ASPECT = 1.3
# A route already leaving within this angle of the pad axis is tangent
# enough — no stub (avoids churning clean exits on every board). Set high
# (45 deg): upfront stubs are corridor-changing, so they fire only on
# egregiously off-axis exits; the crowded-sibling repair below has no
# threshold and still catches grazes.
_AXIS_DEVIATION_DEG = 45.0
# Branch-end to pad-center match window, mirroring _terminal_exit_stubs.
_END_MATCH_CELLS = 3


def _pad_axis_mm(pad) -> Optional[Tuple[float, float, float]]:
    """Pad long-axis unit vector + major half-length, board mm.

    Oval/circle pads use the copper spine (exact, rotation-aware);
    rect-family pads use size aspect + pad angle (their spine
    degenerates to a point by design). Rounder than 1.3:1 or unknown
    shapes have no axis — None, legacy behavior for those pads.
    """
    try:
        w = float(pad.size_mm[0])
        h = float(pad.size_mm[1])
    except (TypeError, ValueError, IndexError):
        return None
    if w <= 0.0 or h <= 0.0:
        return None
    shape = (getattr(pad, "shape", "") or "").lower()
    if shape in ("oval", "circle"):
        x1, y1, x2, y2, _minor = _pad_spine_mm(pad)
        dx, dy = x2 - x1, y2 - y1
        norm = math.hypot(dx, dy)
        if norm <= 1e-9:
            return None  # round pad: no axis
        major = max(w, h) / 2.0
        minor = min(w, h) / 2.0
        if minor <= 0.0 or major / minor < _AXIS_MIN_ASPECT:
            return None
        return (dx / norm, dy / norm, major)
    if shape in ("rect", "roundrect", "chamfered", "trapezoid", "custom"):
        if max(w, h) / min(w, h) < _AXIS_MIN_ASPECT:
            return None
        ang = math.radians(-float(getattr(pad, "angle_deg", 0.0) or 0.0))
        ca, sa = math.cos(ang), math.sin(ang)
        if w >= h:
            return (ca, sa, w / 2.0)
        return (-sa, ca, h / 2.0)
    return None


def _route_exit_dir(branch, end_idx: int,
                    min_dist_cells: float = 0.0) -> Optional[Tuple[float, float]]:
    """Flow direction away from a branch end, cell units.

    Uses the first waypoint beyond ``min_dist_cells`` (the halo the stub
    itself will span) so a U-branch reports its local exit, not the far
    end; falls back to the far end, then the neighbor waypoint.
    """
    ex, er = branch[end_idx][0], branch[end_idx][1]
    order = range(len(branch)) if end_idx == 0 else range(len(branch) - 1, -1, -1)
    far = None
    for k in order:
        if k == end_idx:
            continue
        dx = float(branch[k][0]) - float(ex)
        dy = float(branch[k][1]) - float(er)
        if math.hypot(dx, dy) >= min_dist_cells:
            return (dx / math.hypot(dx, dy), dy / math.hypot(dx, dy))
        far = (dx, dy)
    if far is not None:
        norm = math.hypot(*far)
        if norm > 1e-9:
            return (far[0] / norm, far[1] / norm)
    return None


def tangent_exit_stubs(
    raw_res,
    model,
    net_name: str,
    grid,
    cost_grid,
    soft_mask,
    blocked_mask,
    clearance_mm: float,
    track_half_mm: float,
    corridor_radius: int,
    hard_radius: int,
    pinned,
):
    """Insert tangent exit stubs at branch ends leaving pads off-axis.

    Returns ``(branches, extra_pinned)`` like
    ``stage_flight._terminal_exit_stubs`` (``(None, set())`` when nothing
    fires). Each end of each branch is handled independently:

    - crowded sibling pad (gap too tight for a track between): straight
      stub directly away from the sibling — the legacy repair, unchanged;
    - otherwise, pad with a long axis whose route leaves more than ~25
      degrees off the axis: straight stub along the axis toward the side
      the route continues on, exactly clearing the pad halo.

    Already-tangent exits, round pads, and layer-mismatched ends keep
    legacy behavior. Stub legs are walkability-gated; callers pin the
    stub ends so the pull starts outside the halo instead of shortcutting
    across it.
    """
    from .stage_chunks import _branch_paths  # lazy: chunks never imports this module

    res_mm = float(getattr(grid, "resolution_mm", 0.0) or 0.0)
    if not (res_mm > 0.0):
        return None, set()
    try:
        branches = [list(b) for b in _branch_paths(raw_res)]
    except Exception:
        return None, set()
    if not branches:
        return None, set()
    try:
        ox, oy = grid.origin_mm
    except (TypeError, ValueError, AttributeError):
        return None, set()
    try:
        layer_names = list(getattr(grid, "layers", None) or ())
        layer_to_idx = dict(getattr(grid, "layer_to_idx", None)
                            or {n: i for i, n in enumerate(layer_names)})
    except (TypeError, ValueError, AttributeError):
        return None, set()
    try:
        cg = cost_grid
        sm = soft_mask
        bm = blocked_mask
        import numpy as _np

        H, W = int(cg.shape[1]), int(cg.shape[2])
        _cg = _np.asarray(cg)
    except (TypeError, ValueError, AttributeError, IndexError):
        return None, set()
    try:
        fit_gap_mm = 2.0 * (float(clearance_mm) + float(track_half_mm))
    except (TypeError, ValueError):
        return None, set()

    def _cell(x_mm: float, y_mm: float) -> Tuple[int, int]:
        return (int(round((x_mm - ox) / res_mm - 0.5)),
                int(round((y_mm - oy) / res_mm - 0.5)))

    # Own-net pads: axis + crowding-sibling info per pad.
    pads = []
    for fp in getattr(model, "footprints", ()):
        fp_layer = getattr(fp, "layer", "")
        try:
            own_here = [p for p in getattr(fp, "pads", (None,)) or ()
                        if getattr(p, "net_name", None) == net_name]
            sibs = [p for p in getattr(fp, "pads", (None,)) or ()
                    if getattr(p, "net_name", None) not in (None, "", net_name)]
        except (TypeError, ValueError, AttributeError):
            continue
        if not own_here:
            continue
        for pad in own_here:
            try:
                px = float(pad.position.x_mm)
                py = float(pad.position.y_mm)
                w = float(pad.size_mm[0])
                h = float(pad.size_mm[1])
                thru = bool(getattr(pad, "is_through_hole", False))
            except (TypeError, ValueError, AttributeError, IndexError):
                continue
            pc, pr = _cell(px, py)
            axis = _pad_axis_mm(pad)
            major = max(w, h) / 2.0
            crowder = None
            if sibs:
                for sib in sibs:
                    try:
                        sx = float(sib.position.x_mm)
                        sy = float(sib.position.y_mm)
                        sw = float(sib.size_mm[0])
                        sh = float(sib.size_mm[1])
                    except (TypeError, ValueError, AttributeError, IndexError):
                        continue
                    gap = (math.hypot(sx - px, sy - py) - major
                           - max(sw, sh) / 2.0)
                    if gap < fit_gap_mm + res_mm:
                        crowder = (sx, sy)
                        break
            pads.append((px, py, pc, pr, major, axis, fp_layer, thru,
                         crowder))

    def _walkable(c0, r0, c1, r1, layer) -> bool:
        try:
            cL = _cg[layer] if layer < _cg.shape[0] else None
            sL = (sm[layer] if sm is not None and layer < sm.shape[0]
                  else None)
            bL = (bm[layer] if bm is not None and layer < bm.shape[0]
                  else None)
        except (IndexError, TypeError, ValueError):
            return False
        if cL is None:
            return False
        try:
            return bool(_line_walkable(
                int(c0), int(r0), int(c1), int(r1), cL, sL,
                int(BLOCKED), int(corridor_radius),
                bL, int(hard_radius)))
        except Exception:
            return False

    new_branches = []
    extra_pinned = set()
    # Stub span per placed endpoint: a second stub landing inside another
    # stub's span would zigzag the branch (pinned backtrack the pull can
    # never remove), so the worse offender wins and the other end keeps
    # legacy geometry.
    placed: Dict[Tuple[int, int], int] = {}
    for branch in branches:
        if len(branch) < 2:
            new_branches.append(list(branch))
            continue
        new_branch = list(branch)
        for end_idx, n_idx in ((0, 1), (len(branch) - 1, len(branch) - 2)):
            try:
                ec = int(branch[end_idx][0])
                er = int(branch[end_idx][1])
                el = int(branch[end_idx][2])
            except (TypeError, ValueError, IndexError):
                continue
            match = None
            for rec in pads:
                px, py, pc, pr, major, axis, fp_layer, thru, crowder = rec
                if abs(pc - ec) + abs(pr - er) > _END_MATCH_CELLS:
                    continue
                try:
                    li = int(layer_to_idx.get(fp_layer, el))
                except (TypeError, ValueError):
                    li = el
                if li != el and not thru:
                    continue
                match = rec
                break
            if match is None:
                continue
            px, py, pc, pr, major, axis, fp_layer, thru, crowder = match
            ux, uy = 0.0, 0.0
            # Stub just clears the copper (+1 cell): the pull starts outside
            # the pad without claiming shared clearance halo as its own, so
            # corridor impact stays minimal. (The crowded-sibling repair
            # below keeps its longer halo-clearing leg.)
            leg_mm = (major + clearance_mm + track_half_mm + res_mm
                      if crowder is not None else major + res_mm)
            keep_radius = max(1, int(round(leg_mm / res_mm)) + 1)
            if crowder is not None:
                # Legacy: straight out, away from the crowding sibling.
                dx, dy = px - crowder[0], py - crowder[1]
                norm = math.hypot(dx, dy)
                if norm <= 1e-9:
                    continue
                ux, uy = dx / norm, dy / norm
            elif axis is not None:
                # First waypoint beyond the stub span: the local exit, so
                # U-branches report the end they actually leave by.
                route = _route_exit_dir(branch, end_idx,
                                        float(keep_radius) * 0.5)
                if route is None:
                    continue
                ax, ay, _major = axis
                # Off-axis only: already-tangent exits are untouched.
                sine = abs(route[0] * ay - route[1] * ax)
                if math.degrees(math.asin(min(1.0, sine))) <= (
                    _AXIS_DEVIATION_DEG + 1e-9
                ):
                    continue
                dot = route[0] * ax + route[1] * ay
                if abs(dot) <= 1e-9:
                    # Perpendicular exit: neither side is "the" continuation.
                    # Break the tie toward the far end so the stub never
                    # points past the branch interior (that backtracks).
                    other = branch[-1] if end_idx == 0 else branch[0]
                    fx = float(other[0]) - float(ec)
                    fy = float(other[1]) - float(er)
                    fnorm = math.hypot(fx, fy)
                    if fnorm > 1e-9:
                        dot = (fx * ax + fy * ay) / fnorm
                sign = 1.0 if dot >= 0.0 else -1.0
                ux, uy = sign * ax, sign * ay
            else:
                continue
            ex = int(round((px + ux * leg_mm - ox) / res_mm - 0.5))
            ey = int(round((py + uy * leg_mm - oy) / res_mm - 0.5))
            if not (0 <= ey < H and 0 <= ex < W):
                continue
            if (ex, ey) == (ec, er):
                continue
            if not _walkable(ec, er, ex, ey, el):
                continue
            if any(math.hypot(ex - qx, ey - qy) < keep_radius + qr
                   for (qx, qy), qr in placed.items()):
                continue
            if end_idx == 0:
                new_branch = [(ec, er, el), (ex, ey, el)] + [
                    w for w in new_branch[1:]
                    if tuple(w[:2]) in pinned
                    or tuple(w[:2]) in extra_pinned
                    or abs(int(w[0]) - ec) + abs(int(w[1]) - er) > keep_radius
                    or w == new_branch[-1]
                ]
            else:
                new_branch = [
                    w for w in new_branch[:-1]
                    if tuple(w[:2]) in pinned
                    or tuple(w[:2]) in extra_pinned
                    or abs(int(w[0]) - ec) + abs(int(w[1]) - er) > keep_radius
                    or w == new_branch[0]
                ] + [(ex, ey, el), (ec, er, el)]
            extra_pinned.add((ex, ey))
            placed[(ex, ey)] = keep_radius
        new_branches.append(new_branch)
    if not extra_pinned:
        return None, set()
    return new_branches, extra_pinned


# ---------------------------------------------------------------------------
# Octilinear snap (W1 revival, opt-in): quantize smoothed-run headings to
# 45-degree multiples. Only edges already near a multiple move; every new
# edge is clearance-gated and the run is rejected whole on drift, wire
# growth, or an unwalkable edge. Caps arrive as args from params (hot
# preset widens); legacy defaults keep the branch behavior exactly.
# ---------------------------------------------------------------------------

# Edge snaps to a 45-degree multiple only when already this close.
_SNAP_TOLERANCE_DEG = 8.0
# Legacy caps (params override when set).
_SNAP_MAX_DRIFT_CELLS = 2.0
_SNAP_MAX_WIRE_GROWTH = 1.02


def polyline_wire(pts: List[Tuple[float, float]]) -> float:
    """Cell-unit wire length of a float polyline."""
    return sum(
        math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])
    )


def seg_walkable(
    c1: float,
    r1: float,
    c2: float,
    r2: float,
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
) -> bool:
    """Float-endpoint twin of ``smooth_core._line_walkable``."""
    hr = corridor_radius if hard_radius is None else hard_radius
    dist = math.hypot(c2 - c1, r2 - r1)
    if dist == 0.0:
        if blocked_layer is not None:
            H, W = blocked_layer.shape
            ir, ic = int(round(r1)), int(round(c1))
            if 0 <= ir < H and 0 <= ic < W and bool(blocked_layer[ir, ic]):
                return False
        return True
    steps = int(math.ceil(dist * 2.0))
    if steps < 1:
        steps = 1
    for s in range(steps + 1):
        t = float(s) / float(steps)
        c_f = c1 + (c2 - c1) * t
        r_f = r1 + (r2 - r1) * t
        if blocked_layer is not None and not (
            math.hypot(c_f - c1, r_f - r1) < 0.5
            or math.hypot(c_f - c2, r_f - r2) < 0.5
        ):
            if _blocked_footprint_hit(blocked_layer, c_f, r_f, hr):
                return False
        if (
            math.hypot(c_f - c1, r_f - r1) < 1.0
            or math.hypot(c_f - c2, r_f - r2) < 1.0
        ):
            continue
        if not _footprint_clear(
            cost_layer, soft_layer, c_f, r_f, corridor_radius,
            blocked_threshold, blocked_layer, hr,
        ):
            return False
    return True


def _snap_heading_deg(heading_rad: float) -> Optional[float]:
    """Nearest 45-degree multiple, or None when farther than tolerance."""
    k = int(round(heading_rad / (math.pi / 4.0)))
    snapped = k * math.pi / 4.0
    dev = (heading_rad - snapped + math.pi) % (2.0 * math.pi) - math.pi
    if abs(dev) <= math.radians(_SNAP_TOLERANCE_DEG) + 1e-12:
        return snapped
    return None


def snap_run_octilinear(
    run: List[Tuple[float, float, int]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    max_drift_cells: float = _SNAP_MAX_DRIFT_CELLS,
    max_wire_growth: float = _SNAP_MAX_WIRE_GROWTH,
) -> Optional[List[Tuple[float, float, int]]]:
    """Snap a smoothed run's headings to 45-degree multiples.

    Vertices bracketed by two snapped edges move to the snapped rays'
    intersection; vertices touching an unsnapped edge stay put. Endpoints
    are always fixed. Returns the snapped run, or None when nothing
    moved or any gate trips (drift, wire growth, unwalkable edge).
    """
    try:
        _drift = float(max_drift_cells)
    except (TypeError, ValueError):
        _drift = _SNAP_MAX_DRIFT_CELLS
    try:
        _growth = float(max_wire_growth)
    except (TypeError, ValueError):
        _growth = _SNAP_MAX_WIRE_GROWTH
    pts = [(float(c), float(r)) for c, r, _ in run]
    layer = run[0][2]
    n = len(pts)
    if n < 3:
        return None
    heads: List[Optional[float]] = []
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        if math.hypot(bx - ax, by - ay) < 1e-9:
            heads.append(None)
            continue
        heads.append(_snap_heading_deg(math.atan2(by - ay, bx - ax)))
    if not any(h is not None for h in heads):
        return None
    dirs = [
        (math.cos(h), math.sin(h)) if h is not None else None for h in heads
    ]
    anchors = list(pts)
    out: List[Tuple[float, float]] = list(pts)
    for _ in range(2):
        moved = 0.0
        nxt = [anchors[0]]
        for i in range(1, n - 1):
            d0, d1 = dirs[i - 1], dirs[i]
            if d0 is None or d1 is None:
                nxt.append(anchors[i])
                continue
            cross = d0[0] * d1[1] - d0[1] * d1[0]
            if abs(cross) < 1e-9:
                nxt.append(anchors[i])
                continue
            px, py = anchors[i - 1]
            qx, qy = anchors[i]
            rx, ry = qx - px, qy - py
            t = (rx * d1[1] - ry * d1[0]) / cross
            cand = (px + t * d0[0], py + t * d0[1])
            if math.hypot(cand[0] - pts[i][0], cand[1] - pts[i][1]) > (
                _drift + 1e-9
            ):
                nxt.append(anchors[i])
                continue
            moved = max(moved, math.hypot(
                cand[0] - anchors[i][0], cand[1] - anchors[i][1]))
            nxt.append(cand)
        nxt.append(anchors[-1])
        out = nxt
        if moved < 1e-9:
            break
        anchors = list(out)
    if all(
        math.hypot(q[0] - p[0], q[1] - p[1]) < 1e-9
        for q, p in zip(out, pts)
    ):
        return None
    if polyline_wire(out) > polyline_wire(pts) * _growth + 1e-9:
        return None
    for (ax, ay), (bx, by) in zip(out, out[1:]):
        if not seg_walkable(
            ax, ay, bx, by, cost_layer, soft_layer, blocked_threshold,
            corridor_radius, blocked_layer, hard_radius,
        ):
            return None
    return [(c, r, layer) for c, r in out]


def snap_run_cells(
    run: List[Tuple[int, int, int]],
    cost_layer,
    soft_layer,
    blocked_threshold: int,
    corridor_radius: int,
    blocked_layer=None,
    hard_radius: Optional[int] = None,
    max_drift_cells: float = _SNAP_MAX_DRIFT_CELLS,
    max_wire_growth: float = _SNAP_MAX_WIRE_GROWTH,
) -> Optional[List[Tuple[int, int, int]]]:
    """Octilinear snap with the downstream int-cell contract."""
    try:
        _growth = float(max_wire_growth)
    except (TypeError, ValueError):
        _growth = _SNAP_MAX_WIRE_GROWTH
    layer = run[0][2]
    snapped = snap_run_octilinear(
        run, cost_layer, soft_layer, blocked_threshold, corridor_radius,
        blocked_layer, hard_radius, max_drift_cells, _growth)
    if snapped is None:
        return None
    out: List[Tuple[int, int, int]] = []
    for c, r, _ in snapped:
        node = (int(round(c)), int(round(r)), layer)
        if not out or (node[0], node[1]) != (out[-1][0], out[-1][1]):
            out.append(node)
    if len(out) < 2:
        return None
    orig_wire = polyline_wire([(float(c), float(r)) for c, r, _ in run])
    if polyline_wire([(float(c), float(r)) for c, r, _ in out]) > (
        orig_wire * _growth + 1e-9
    ):
        return None
    for (ax, ay, _), (bx, by, _) in zip(out, out[1:]):
        if not _line_walkable(
            ax, ay, bx, by, cost_layer, soft_layer,
            int(blocked_threshold), int(corridor_radius),
            blocked_layer, hard_radius,
        ):
            return None
    if all(a == b for a, b in zip(out, run)) and len(out) == len(run):
        return None
    return out
