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
