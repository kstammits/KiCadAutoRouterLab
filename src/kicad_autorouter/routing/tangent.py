"""Tangent pad exits (post-processing repair only).

A trace should leave an elongated pad along the pad's long axis, not
graze out sideways. This generalizes the crowded-sibling repair
(``stage_flight._terminal_exit_stubs``) with an along-axis case, and
the emit-gate retry calls it instead of the legacy crowded-only
version — same adoption discipline (gate-clean and no longer than the
raw fallback), so the extra repair candidates can only rescue dirty
exits, never reroute clean nets.

Round pads get the same treatment via the pad row: an exit leaving in
the graze band (diagonal to both row and normal) gets a short
orthogonal stub first — either side, the footprint interior between
rows is legal copper — never diagonally between neighbors. Clean row
exits and clean fanout rays are untouched.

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
# Row-fanout (round pads in a footprint row): fire when the exit leaves
# in the graze band — diagonal to both the row and its normal — instead
# of fanning out first. Lower than the axis bar (45 deg): round pads have
# no other repair, so true diagonals are caught, not just egregious
# exits. Clean row exits, clean fanout rays, and isolated round pads
# keep legacy behavior (a kink hugging the pad without diagonal
# misdirection is the smoother's job; stubbing those built hairpins).
_FANOUT_DEVIATION_DEG = 30.0
# Span/angle floor for _end_kinked (kept for the polish shape scorer;
# the stub trigger itself uses the graze band only).
_FANOUT_KINK_SPAN_CELLS = 10
_FANOUT_KINK_MIN_DEG = 30.0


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


def _stub_doubles_back(pad, stub_end, nxt, frac: float = 0.5) -> bool:
    """True when a stubbed exit folds back onto its pad.

    Measures the closest approach of the pad to the return leg
    (stub end -> next kept waypoint): under ``frac`` of the stub
    length, the return undoes the stub's excursion — the
    pad->stub->pad hairpin the pull then freezes in. Checked on the
    stripped geometry, not the stub direction: the span strip's
    via-keep can preserve a waypoint a few cells from the pad, so a
    well-aimed stub can still return through a kept neighbor.
    """
    sl = math.hypot(stub_end[0] - pad[0], stub_end[1] - pad[1])
    if sl <= 1e-9:
        return False
    rx = nxt[0] - stub_end[0]
    ry = nxt[1] - stub_end[1]
    rl = math.hypot(rx, ry)
    if rl <= 1e-9:
        return True
    t = ((pad[0] - stub_end[0]) * rx
         + (pad[1] - stub_end[1]) * ry) / (rl * rl)
    t = max(0.0, min(1.0, t))
    md = math.hypot(stub_end[0] + rx * t - pad[0],
                    stub_end[1] + ry * t - pad[1])
    return md < frac * sl


def _row_dir_mm(pad, mates) -> Optional[Tuple[float, float]]:
    """Unit vector along the pad row: pad to nearest same-footprint mate.

    No neighbor math beyond one pass; round pads in a row point along
    the row through either adjacent mate (sign is irrelevant — both
    row normals are tried). No mates, or a coincident mate, is None:
    no row, legacy behavior for that pad.
    """
    try:
        px = float(pad.position.x_mm)
        py = float(pad.position.y_mm)
    except (TypeError, ValueError, AttributeError):
        return None
    best = None
    for m in mates or ():
        if m is pad:
            continue
        try:
            mx = float(m.position.x_mm)
            my = float(m.position.y_mm)
        except (TypeError, ValueError, AttributeError):
            continue
        dist = math.hypot(mx - px, my - py)
        if dist <= 1e-9:
            continue
        if best is None or dist < best[0]:
            best = (dist, mx - px, my - py)
    if best is None:
        return None
    return (best[1] / best[0], best[2] / best[0])


def _end_kinked(branch, end_idx: int,
                span_cells: float = _FANOUT_KINK_SPAN_CELLS,
                min_deg: float = _FANOUT_KINK_MIN_DEG) -> bool:
    """A sharp joint hugging the branch end (arrival/departure hook).

    Walks inward from the end; True on the first joint at or past
    ``min_deg`` within ``span_cells`` of travel. Zero-length steps
    (same-cell layer transitions) carry no angle and are skipped.
    """
    idxs = (range(len(branch)) if end_idx == 0
            else range(len(branch) - 1, -1, -1))
    pts = [branch[i] for i in idxs]
    if len(pts) < 3:
        return False
    dist = 0.0
    for k in range(1, len(pts) - 1):
        a, b, c = pts[k - 1], pts[k], pts[k + 1]
        dist += math.hypot(float(b[0]) - float(a[0]),
                           float(b[1]) - float(a[1]))
        if dist > span_cells + 1e-9:
            break
        v1 = (float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
        v2 = (float(c[0]) - float(b[0]), float(c[1]) - float(b[1]))
        n1, n2 = math.hypot(*v1), math.hypot(*v2)
        if n1 <= 1e-9 or n2 <= 1e-9:
            continue
        cos_a = (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)
        if math.degrees(math.acos(max(-1.0, min(1.0, cos_a)))) >= min_deg:
            return True
    return False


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

    Returns     ``(branches, extra_pinned)`` like
    ``stage_flight._terminal_exit_stubs`` (``(None, set())`` when nothing
    fires). Each end of each branch is handled independently:

    - crowded sibling pad (gap too tight for a track between): straight
      stub directly away from the sibling — the legacy repair, unchanged;
    - otherwise, pad with a long axis whose route leaves more than ~45
      degrees off the axis: straight stub along the axis toward the side
      the route continues on, exactly clearing the pad halo.
    - otherwise, round pad in a footprint row whose route leaves in the
      graze band (diagonal to both row and normal) or hooks near the
      pad: straight stub orthogonal to the row on the raw route's side
      (either side — the footprint interior is legal copper), falling
      back to the other side when blocked.

    Already-tangent exits, clean normal exits, isolated round pads, and
    layer-mismatched ends keep legacy behavior. Stub legs are
    walkability-gated; callers pin the stub ends so the pull starts
    outside the halo instead of shortcutting across it.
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
            all_fp_pads = tuple(getattr(fp, "pads", ()) or ())
        except (TypeError, ValueError, AttributeError):
            all_fp_pads = ()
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
                         crowder, pad, all_fp_pads))

    def _walkable(c0, r0, c1, r1, layer, corr=None, hard=None) -> bool:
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
                int(BLOCKED),
                int(corr if corr is not None else corridor_radius),
                bL,
                int(hard if hard is not None else hard_radius)))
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
                px, py, pc, pr, major, axis, fp_layer, thru, crowder, _, _ = rec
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
            px, py, pc, pr, major, axis, fp_layer, thru, crowder, pad, all_mates = match
            ux, uy = 0.0, 0.0
            # Gate mode for the shared leg check below: None restores the
            # strict full-corridor disc; fanout sets the lenient radii its
            # side was picked under (re-verified, not trusted).
            _leg_corr, _leg_hard = None, None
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
                # Round/near-round pads have no axis, but a footprint row
                # still defines fanout: the exit must leave orthogonal to
                # the row (either side — the interior between rows is
                # legal copper), never diagonally between neighbors.
                # Elongated pads keep the axis repair above.
                row = _row_dir_mm(pad, all_mates)
                if row is None:
                    continue
                route = _route_exit_dir(branch, end_idx,
                                        float(keep_radius) * 0.5)
                if route is None:
                    continue
                # Graze band only: diagonal to both the row and its normal.
                # Clean row exits and clean fanout rays are untouched; a
                # kink hugging the pad without diagonal misdirection is
                # the smoother's job, not a stub (stubbing those built
                # hairpins the pull then froze in place).
                cross = abs(route[0] * row[1] - route[1] * row[0])
                diag = math.degrees(math.asin(min(1.0, cross)))
                if min(diag, 90.0 - diag) <= (
                    _FANOUT_DEVIATION_DEG + 1e-9
                ):
                    continue
                # Side follows the raw route (search already found that
                # side viable). Each side is tried strict first (full
                # corridor disc, which double-counts clearance already
                # baked into stamped neighbors) then lenient
                # (copper-vs-copper only); the adopt gate re-verifies
                # real clearance on the re-smoothed candidate, so a
                # merely-tight stub can only cost a wasted smooth, never
                # dirty copper.
                nx, ny = -row[1], row[0]
                s = route[0] * nx + route[1] * ny
                order = (1.0, -1.0) if s >= 0.0 else (-1.0, 1.0)
                picked = None
                for _sgn in order:
                    _cx, _cy = _sgn * nx, _sgn * ny
                    _ex = int(round((px + _cx * leg_mm - ox) / res_mm
                                     - 0.5))
                    _ey = int(round((py + _cy * leg_mm - oy) / res_mm
                                     - 0.5))
                    if not (0 <= _ey < H and 0 <= _ex < W):
                        continue
                    if (_ex, _ey) == (ec, er):
                        continue
                    _strict_ok = _walkable(ec, er, _ex, _ey, el)
                    _mode = (None, None)
                    if not _strict_ok:
                        if not _walkable(ec, er, _ex, _ey, el,
                                        corr=hard_radius,
                                        hard=hard_radius):
                            continue
                        _mode = (hard_radius, hard_radius)
                    if any(math.hypot(_ex - qx, _ey - qy)
                           < keep_radius + qr
                           for (qx, qy), qr in placed.items()):
                        continue
                    picked = (_cx, _cy, _mode)
                    break
                if picked is None:
                    continue
                ux, uy = picked[0], picked[1]
                _leg_corr, _leg_hard = picked[2]
            ex = int(round((px + ux * leg_mm - ox) / res_mm - 0.5))
            ey = int(round((py + uy * leg_mm - oy) / res_mm - 0.5))
            if not (0 <= ey < H and 0 <= ex < W):
                continue
            if (ex, ey) == (ec, er):
                continue
            if not _walkable(ec, er, ex, ey, el,
                             corr=_leg_corr, hard=_leg_hard):
                continue
            if any(math.hypot(ex - qx, ey - qy) < keep_radius + qr
                   for (qx, qy), qr in placed.items()):
                continue
            # Stripping the stub span must never eat a layer transition:
            # pruning one side of a same-cell via (or either side of a
            # chunk-joint hop) fuses copper across layers, and emission
            # then drops a midpoint via with gaps on both sides. Keep any
            # waypoint adjacent to a layer change. Everything else within
            # the span goes: the re-smooth redraws the exit from the
            # pinned stub end, and leftover hook waypoints would pin a
            # pad->stub->pad hairpin into the copper that no later pass
            # can remove.
            _layers = [int(w[2]) for w in new_branch]
            _via_cells = set()
            for _k, _w in enumerate(new_branch):
                _ln = _layers[_k]
                if ((_k > 0 and _layers[_k - 1] != _ln)
                        or (_k + 1 < len(new_branch)
                            and _layers[_k + 1] != _ln)):
                    _via_cells.add((int(_w[0]), int(_w[1]), int(_ln)))
            if end_idx == 0:
                _cand = [(ec, er, el), (ex, ey, el)] + [
                    w for w in new_branch[1:]
                    if tuple(w[:2]) in pinned
                    or tuple(w[:2]) in extra_pinned
                    or abs(int(w[0]) - ec) + abs(int(w[1]) - er) > keep_radius
                    or w == new_branch[-1]
                    or (int(w[0]), int(w[1]), int(w[2])) in _via_cells
                ]
            else:
                _cand = [
                    w for w in new_branch[:-1]
                    if tuple(w[:2]) in pinned
                    or tuple(w[:2]) in extra_pinned
                    or abs(int(w[0]) - ec) + abs(int(w[1]) - er) > keep_radius
                    or w == new_branch[0]
                    or (int(w[0]), int(w[1]), int(w[2])) in _via_cells
                ] + [(ex, ey, el), (ec, er, el)]
            if len(_cand) >= 3:
                _nxt = _cand[2] if end_idx == 0 else _cand[-3]
                _nd = abs(int(_nxt[0]) - ec) + abs(int(_nxt[1]) - er)
                if _nd <= keep_radius and _stub_doubles_back(
                        (ec, er), (ex, ey),
                        (int(_nxt[0]), int(_nxt[1]))):
                    # Strip-forced return inside the span that approaches
                    # the pad: the via-keep, a pinned cell, or a tiny
                    # branch preserved a neighbor the return must pass
                    # through, so the stubbed exit folds back on itself.
                    # That hairpin is what the pull freezes in, so keep
                    # the legacy exit instead. Returns beyond the span
                    # are ordinary copper: the rung smooths them and the
                    # adopt gate verifies.
                    continue
            new_branch = _cand
            extra_pinned.add((ex, ey))
            placed[(ex, ey)] = keep_radius
        new_branches.append(new_branch)
    if not extra_pinned:
        return None, set()
    return new_branches, extra_pinned
