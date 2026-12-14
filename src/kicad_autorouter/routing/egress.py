"""Stage F (standard flow): route-directed pad exits — escape early, not polish late.

Freshly routed copper leaves pads at whatever angle the grid path took.
Acute exits wedge thin copper against the pad edge (poor heat flow into
the plane, etch traps) and tangle the first millimeter in tight fanout.
This stage nudges the first interior waypoint of each pad exit toward
the exit's relevant angle — the local route continuation, floored so it
never leaves through an acute pad-edge wedge — and lets the standard
refit bridge the correction while copper is still fluid (pre-reflow).

One small exact move per exit, not a ladder: the correction is the
projection onto the relevant ray, capped at ``egress_dist_mm``. A
candidate adopts only when the fitted copper is gate-clean, the exit
angle strictly improves, wire stays within the tight per-net cap, and
no new sharp joints appear. Terminals, vias, and off-layer waypoints
never move; unimprovable exits keep their incoming copper — egress
never fails a routed net.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from .grid import RoutingGrid, board_to_grid
from .lift import _branch_kink_max, _build_lift_gate, _hop_frozen
from .measure import emitted_deltas
from .obstacles import (
    build_occupancy_grid,
)
from .pour import _pad_layers
from .output import routes_to_tracks_vias
from .pair import _cand_wire_mm, _cells_to_mm, _mm_to_cells
from .params import RoutingParams
from .router import RoutingCancelled
from .router import RouteResult as NetRouteResult
from .smooth import (
    resolve_config as resolve_smooth_config,
)
from .stage_chunks import (
    _branch_paths,
    _rip_up_nets_from_model,
    union_paths,
)
from .stage_grid import _tht_sites_by_net
from .stitch import _region_masks as _board_region_masks
from .swoop import _TRAP_JOINT_DEG, score_result_pieces
from .verify import copper_clears, fitted_copper_violate, fitted_pieces_violate
from .verify import _tally as _gate_tally


# Below this deviation a pad exit already follows its relevant angle.
EGRESS_MIN_DEV_DEG = 20.0
# Local route context used to choose the relevant exit direction. This is
# deliberately not the far terminal: the exit's job is to clear the pad
# area along the copper actually arriving there.
EGRESS_ROUTE_LOOKAHEAD_MM = 2.0
# A route leaving through a pad edge more parallel than this forms an
# acute copper wedge. The target rotates minimally to this floor.
EGRESS_EDGE_FLOOR_DEG = 45.0
# Near-square pads exit radially by construction — no long axis to align.
EGRESS_SQUARE_RATIO = 0.8


def _pad_long_axis(size_mm, angle_deg: float) -> Optional[Tuple[float, float]]:
    """Unit long-axis vector of a pad in board mm, or None when the pad
    has no meaningful long axis (round / near-square: every exit is
    already broadside to the edge)."""
    try:
        w, h = float(size_mm[0]), float(size_mm[1])
    except (IndexError, TypeError, ValueError):
        return None
    if min(w, h) <= 0 or min(w, h) / max(w, h) >= EGRESS_SQUARE_RATIO:
        return None
    # Board-geometry sign convention R(-angle): the same negation used by
    # the board transform, SVG pad paint, and pad copper polygons. R(+angle)
    # mirrors a rotated pad's axis across its pad row.
    a = math.radians(-float(angle_deg or 0.0))
    if w >= h:
        return (math.cos(a), math.sin(a))
    return (-math.sin(a), math.cos(a))


def _exit_dev_deg(exit_xy, axis_xy) -> float:
    """Deviation of an exit vector from broadside (0 = along the long
    axis in either direction, 90 = fully sideways across the pad)."""
    ex, ey = exit_xy
    ax, ay = axis_xy
    me = math.hypot(ex, ey)
    if me <= 1e-12:
        return 0.0
    cosdev = min(1.0, abs((ex * ax + ey * ay) / me))
    return math.degrees(math.acos(cosdev))


def _dir_dev_deg(exit_xy, target_xy) -> float:
    """Unsigned deviation of an exit vector from a directed target ray.

    Unlike :func:`_exit_dev_deg` (which folds opposite broadside signs),
    the relevant route direction has a sign: leaving toward the route is
    0 degrees and leaving back across it is 180 degrees.
    """
    ex, ey = exit_xy
    tx, ty = target_xy
    me = math.hypot(ex, ey)
    mt = math.hypot(tx, ty)
    if me <= 1e-12 or mt <= 1e-12:
        return 0.0
    cosdev = min(1.0, max(-1.0, (ex * tx + ey * ty) / (me * mt)))
    return math.degrees(math.acos(cosdev))


def _rotate_xy(vec_xy, angle_deg: float) -> Tuple[float, float]:
    """Rotate a board-mm vector by ``angle_deg`` (standard math sense)."""
    ux, uy = vec_xy
    a = math.radians(float(angle_deg))
    ca, sa = math.cos(a), math.sin(a)
    return (ux * ca - uy * sa, ux * sa + uy * ca)


def _route_exit_dir_mm(branch_mm, layers, end: int,
                       lookahead_mm: float = EGRESS_ROUTE_LOOKAHEAD_MM,
                       ) -> Optional[Tuple[float, float]]:
    """Local route direction away from a branch end, board mm.

    Uses the first same-copper-layer waypoint at or beyond
    ``lookahead_mm`` of path distance, so a U-branch reports its local
    exit rather than its far end. A layer break ends the walk: an exit
    cannot meaningfully follow copper that immediately changes layers.
    Returns None when the same-layer path is degenerate or too short to
    establish a direction.
    """
    try:
        n = len(branch_mm)
        need = float(lookahead_mm)
    except (TypeError, ValueError):
        return None
    if n < 2 or not math.isfinite(need) or need < 0.0:
        return None
    order = range(1, n) if end == 0 else range(n - 2, -1, -1)
    ox, oy = branch_mm[end]
    px, py = ox, oy
    acc = 0.0
    for k in order:
        if layers[k] != layers[end]:
            break
        qx, qy = branch_mm[k]
        acc += math.hypot(qx - px, qy - py)
        px, py = qx, qy
        if acc + 1e-12 >= need:
            dx, dy = px - ox, py - oy
            norm = math.hypot(dx, dy)
            if norm > 1e-9:
                return (dx / norm, dy / norm)
    return None


def _relevant_exit_dir(pad, route_dir, origin_xy=None) -> Tuple[Optional[Tuple[float, float]], str]:
    """Relevant exit target for a route direction, board mm.

    Returns ``(target, source)`` where ``source`` is ``"route"`` when the
    local continuation already clears the pad edge, or
    ``"floor-rotated"`` when it was rotated minimally onto the acute-edge
    floor. Returns ``(None, "ambiguous")`` for degenerate directions or
    unusable pad geometry; callers keep incoming copper in that case.

    ``origin_xy`` defaults to the pad center. Callers pass the actual
    terminal when available: the wedge is a property of the ray the
    copper starts on, not of the pad center.
    """
    try:
        rx, ry = route_dir
        rl = math.hypot(rx, ry)
        if rl <= 1e-9:
            return None, "ambiguous"
        ux, uy = rx / rl, ry / rl
    except (TypeError, ValueError):
        return None, "ambiguous"
    try:
        from ..board_model.copper import pad_copper_polygon
        poly = pad_copper_polygon(pad)
    except Exception:
        return None, "ambiguous"
    ring = list(getattr(getattr(poly, "exterior", None), "coords", ()) or ())
    if len(ring) < 4:
        return None, "ambiguous"
    try:
        ox = float(pad.position.x_mm)
        oy = float(pad.position.y_mm)
        pts = [(float(x), float(y)) for x, y in ring]
    except (AttributeError, TypeError, ValueError):
        return None, "ambiguous"
    if origin_xy is not None:
        try:
            from shapely.geometry import Point as _ShapelyPoint
            qx, qy = float(origin_xy[0]), float(origin_xy[1])
            if bool(poly.contains(_ShapelyPoint(qx, qy))):
                ox, oy = qx, qy
        except (AttributeError, TypeError, ValueError, IndexError):
            return None, "ambiguous"
    floor_deg = float(EGRESS_EDGE_FLOOR_DEG)
    first_t: Optional[float] = None
    crossings: List[Tuple[float, float]] = []
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        ex, ey = bx - ax, by - ay
        if math.hypot(ex, ey) <= 1e-12:
            continue
        denom = ux * ey - uy * ex
        if abs(denom) <= 1e-12:
            continue
        qx, qy = ax - ox, ay - oy
        t = (qx * ey - qy * ex) / denom
        u = (qx * uy - qy * ux) / denom
        if t > 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
            if first_t is None or t < first_t - 1e-9:
                first_t = t
                crossings = [(ex, ey)]
            elif abs(t - first_t) <= 1e-9:
                crossings.append((ex, ey))
    if first_t is None or not crossings:
        return None, "ambiguous"
    cands: List[Tuple[float, float]] = []
    for ex, ey in crossings:
        el = math.hypot(ex, ey)
        if el <= 1e-12:
            continue
        tx, ty = ex / el, ey / el
        wedge = math.degrees(math.acos(min(
            1.0, abs(ux * tx + uy * ty))))
        if wedge + 1e-9 >= floor_deg:
            cands.append((ux, uy))
            continue
        for bx, by in ((tx, ty), (-tx, -ty)):
            for sign in (1.0, -1.0):
                cands.append(_rotate_xy((bx, by), sign * floor_deg))
    if not cands:
        return None, "ambiguous"
    best = min(cands, key=lambda c: _dir_dev_deg((ux, uy), c))
    # Exact-route candidates can carry sub-nanodegree floating-point error
    # from normalization; anything this close is the route, not a floor.
    if _dir_dev_deg((ux, uy), best) <= 1e-6:
        return (ux, uy), "route"
    return best, "floor-rotated"


def _pad_at_cell(model: BoardModel, grid: RoutingGrid, net: str,
                 cell: Tuple[int, int], layer_idx: int):
    """First pad of ``net`` covering ``cell`` on ``layer_idx``, or None
    (branch endpoints on tee points / Steiner nodes have no pad).

    Copper membership follows the routing convention (same as the
    obstacle painter): through-hole spans every layer, SMD lives on
    its footprint layer — the file's ``*.Cu`` wildcards are not
    routing truth."""
    for fp in model.footprints:
        for pad in fp.pads:
            if pad.net_name != net:
                continue
            if layer_idx not in _pad_layers(fp, pad, grid):
                continue
            try:
                cc, rr = board_to_grid(
                    grid, pad.position.x_mm, pad.position.y_mm)
            except Exception:
                continue
            if (cc, rr) == cell:
                return pad
    return None


def rank_exits_for_egress(all_results, model: BoardModel,
                          grid: RoutingGrid,
                          max_exits: int) -> List[dict]:
    """Worst-first pad exits across all routed nets.

    Detection runs on branch ends: each end on a long-axis pad whose
    immediate exit deviates from its relevant direction maps to one
    candidate. Ends on via hops (layer changes at the terminal) and
    ends with no pad (tee points) are skipped — THT barrels and
    junctions are not exits. Each (net, branch, end) appears at most
    once. Pure function of results.
    """
    try:
        cap = max(0, int(max_exits))
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return []
    res_mm = float(getattr(grid, "resolution_mm", 0.1) or 0.1)
    origin_mm = getattr(grid, "origin_mm", (0.0, 0.0))
    cands = []
    for net, result in all_results.items():
        if (not isinstance(net, str) or not net
                or not getattr(result, "success", False)):
            continue
        branches = _branch_paths(result)
        for bi, branch in enumerate(branches):
            if len(branch) < 3:
                continue
            layers = [l for _c, _r, l in branch]
            branch_mm = _cells_to_mm(branch, origin_mm, res_mm)
            for end in (0, len(branch) - 1):
                if layers[end] != layers[1 if end == 0 else -2]:
                    continue  # via hop at the terminal: frozen barrel
                ec, er = branch[end][0], branch[end][1]
                pad = _pad_at_cell(
                    model, grid, net, (int(round(ec)), int(round(er))),
                    layers[end])
                if pad is None:
                    continue
                axis = _pad_long_axis(
                    getattr(pad, "size_mm", (0.0, 0.0)),
                    getattr(pad, "angle_deg", 0.0))
                if axis is None:
                    continue
                route = _route_exit_dir_mm(branch_mm, layers, end)
                p0_mm = branch_mm[end]
                if route is None:
                    # Too little same-layer route to establish a direction:
                    # keep the broadside tiebreak rather than guessing.
                    target, source = axis, "broadside-tiebreak"
                else:
                    target, source = _relevant_exit_dir(pad, route, p0_mm)
                    if target is None:
                        continue
                inner = 1 if end == 0 else len(branch_mm) - 2
                ex = branch_mm[inner][0] - branch_mm[end][0]
                ey = branch_mm[inner][1] - branch_mm[end][1]
                dev = _dir_dev_deg((ex, ey), target)
                if dev < EGRESS_MIN_DEV_DEG:
                    continue
                cands.append({"net": net, "branch": bi, "end": end,
                              "target_xy": target, "target_source": source,
                              "target_deg": round(math.degrees(math.atan2(
                                  target[1], target[0])), 1),
                              "dev_deg": dev})
    cands.sort(key=lambda c: (-c["dev_deg"], c["net"], c["branch"]))
    seen, ranked = set(), []
    for c in cands:
        key = (c["net"], c["branch"], c["end"])
        if key in seen:
            continue
        seen.add(key)
        ranked.append(c)
        if len(ranked) >= cap:
            break
    return ranked


def _egress_attempt(exit_cand: dict, current: NetRouteResult,
                    model: BoardModel, routing_grid: RoutingGrid,
                    base: np.ndarray, cur: Dict[str, NetRouteResult],
                    width_map: Dict[str, float], params: RoutingParams,
                    res_mm: float, region_masks, multi_region: bool,
                    extra_power_nets: Collection[str],
                    tolerance: float, max_dist_mm: float,
                    ) -> Tuple[str, Optional[NetRouteResult], float]:
    """One pad exit, exact correction capped at ``max_dist_mm``."""
    branches = _branch_paths(current)
    bi = exit_cand["branch"]
    if bi >= len(branches):
        return "stale-spec", None, math.inf
    branch = [tuple(p) for p in branches[bi]]
    end = exit_cand["end"]
    if end >= len(branch):
        return "stale-spec", None, math.inf
    origin = routing_grid.origin_mm
    branch_mm = _cells_to_mm(branch, origin, res_mm)
    layers = [l for _c, _r, l in branch]
    ec, er = branch[end][0], branch[end][1]
    pad = _pad_at_cell(
        model, routing_grid, exit_cand["net"],
        (int(round(ec)), int(round(er))), layers[end])
    if pad is None:
        return "stale-spec", None, math.inf
    axis = _pad_long_axis(getattr(pad, "size_mm", (0.0, 0.0)),
                          getattr(pad, "angle_deg", 0.0))
    if axis is None:
        return "already-smooth", None, 0.0
    p0 = branch_mm[end]
    inner = 1 if end == 0 else len(branch_mm) - 2
    p1 = branch_mm[inner]
    seg = (p1[0] - p0[0], p1[1] - p0[1])
    seg_len = math.hypot(*seg)
    if seg_len <= 1e-9:
        return "no-op", None, math.inf
    target = exit_cand.get("target_xy")
    source = str(exit_cand.get("target_source") or "broadside-tiebreak")
    try:
        tx, ty = float(target[0]), float(target[1])
    except (TypeError, ValueError, IndexError):
        tx, ty = 0.0, 0.0
    if math.hypot(tx, ty) <= 1e-9:
        # Ranked exits always carry a target; this is only stale-spec
        # defense for direct callers.
        if axis is None:
            return "already-smooth", None, 0.0
        tx, ty = axis
        source = "broadside-tiebreak"
    if source == "broadside-tiebreak":
        # The unsigned axis is only a tiebreak: keep the side closer to
        # the incoming exit. Route and floor-rotated targets are signed.
        s = 1.0 if seg[0] * tx + seg[1] * ty >= 0 else -1.0
        tx, ty = s * tx, s * ty
    tnorm = math.hypot(tx, ty)
    tx, ty = tx / tnorm, ty / tnorm
    foot = (p0[0] + tx * seg_len, p0[1] + ty * seg_len)
    corr = (foot[0] - p1[0], foot[1] - p1[1])
    corr_len = math.hypot(*corr)
    dev_before = _dir_dev_deg(seg, (tx, ty))
    if corr_len <= 1e-9 or dev_before < EGRESS_MIN_DEV_DEG:
        return "already-smooth", None, 0.0
    step = min(corr_len, max_dist_mm)
    if step <= 1e-9:
        return "no-op", None, math.inf
    moved_mm = [tuple(p) for p in branch_mm]
    moved_mm[inner] = (p1[0] + corr[0] / corr_len * step,
                       p1[1] + corr[1] / corr_len * step)
    changed = [inner]
    frozen = {0, len(branch) - 1}
    for i, lay in enumerate(layers):
        if lay != layers[end]:
            frozen.add(i)
    frozen |= _hop_frozen(layers)
    if inner in frozen:
        return "no-op", None, math.inf
    # Refit through the canonical gate (same pinned-matrix scheme as
    # the other shaping stages; terminals stay pinned, the gate
    # verifies).
    gate = _build_lift_gate(
        model, routing_grid, exit_cand["net"], float(
            width_map.get(exit_cand["net"], params.track_width_mm)),
        cur, width_map, params, base, region_masks, multi_region,
        current, res_mm)
    track_half_mm = gate["track_half_mm"]
    cost = gate["cost"]
    corridor = gate["corridor"]
    soft_mask = gate["soft_mask"]
    blocked = gate["blocked"]
    pinned = gate["pinned"]
    fit_cfg = resolve_smooth_config(
        float(params.smooth_effort), params)
    wire_before = float(getattr(current, "wire_mm", math.inf))
    try:
        scored_before = score_result_pieces(current, res_mm)
        sharps_before = int(scored_before.get("sharp_joints", 0) or 0)
        traps_before = int(scored_before.get("trap_joints", 0) or 0)
    except Exception:
        return "sharps", None, math.inf
    kink_before = _branch_kink_max(
        list(getattr(current, "arc_pieces", ()) or ())[bi]
        if bi < len(list(getattr(current, "arc_pieces", ()) or ()))
        else ())
    moved_cells = _mm_to_cells(moved_mm, origin, res_mm)
    new_branch = [(c, r, layers[i])
                  for i, (c, r) in enumerate(moved_cells)]
    from .smooth_pass import fit_branch_runs  # lazy: single layer-split refit entry
    via_nodes = {(b[0], b[1]) for k, b in enumerate(new_branch)
                 if (k > 0 and new_branch[k - 1][2] != b[2])
                 or (k < len(new_branch) - 1 and new_branch[k + 1][2] != b[2])}
    pieces_bi = fit_branch_runs(
        [tuple(p) for p in new_branch],
        cost,
        100,
        max(0, corridor),
        set(pinned) | via_nodes,
        soft_mask,
        blocked,
        max(0, corridor - 1),
        fit_cfg["max_radius_mm"] / res_mm if res_mm > 0 else 0.0,
        max(fit_cfg["min_leg_mm"] / res_mm if res_mm > 0 else 0.0,
            0.5 / res_mm if res_mm > 0 else 0.0),
        max(fit_cfg["sample_mm"] / res_mm, 0.25) if res_mm > 0 else 0.25,
        fit_cfg["keep_min_radius_mm"] / res_mm if res_mm > 0 else 0.0,
        fit_cfg.get("end_leg_scale", 1.0),
        False,
        changed,
        min_radius_cells=(fit_cfg.get("min_radius_mm", 0.0) / res_mm
                          if res_mm > 0 else 0.0),
    )
    if pieces_bi is None:
        return "gate", None, math.inf
    new_branches = [list(b) for b in branches]
    new_branches[bi] = [tuple(p) for p in new_branch]
    old_pieces = list(getattr(current, "arc_pieces", ()) or ())
    while len(old_pieces) < len(new_branches):
        old_pieces.append(())
    old_pieces[bi] = tuple(pieces_bi)
    try:
        cand = replace(
            current,
            branches=tuple(tuple(b) for b in new_branches),
            path=union_paths(new_branches, coerce_int=True),
            arc_pieces=tuple(old_pieces),
            wire_mm=float(getattr(current, "wire_mm", math.inf)),
        )
    except Exception as exc:
        return "error:%s" % type(exc).__name__, None, math.inf
    if fitted_pieces_violate(
        _branch_paths(cand),
        tuple(getattr(cand, "arc_pieces", ()) or ()),
        blocked, routing_grid,
    ):
        _gate_tally("egress_gate.overlap_trip")
        return "gate", None, math.inf
    # Cheap vetoes first: wire, angle, and sharps/trap/kink checks run
    # before the copper-vs-copper graze second opinion below, which
    # rebuilds foreign geometry and costs seconds per call
    # (tube111 move-reroute paid ~4s per vetoed exit). All checks are
    # independent vetoes on the same candidate, so reordering changes
    # only the reported veto label on multi-fail candidates, never the
    # adopt/veto outcome.
    wire = _cand_wire_mm(cand, res_mm)
    if not math.isfinite(wire):
        return "wire", None, math.inf
    if wire > wire_before * tolerance + 1e-9:
        return "wire", None, math.inf
    # Exit angle must strictly improve on relevant-ray geometry.
    new_mm = _cells_to_mm(new_branch, origin, res_mm)
    n0, n1 = (new_mm[end], new_mm[inner])
    dev_after = _dir_dev_deg((n1[0] - n0[0], n1[1] - n0[1]), (tx, ty))
    if not dev_after < dev_before - 1.0:
        return "angle", None, dev_after
    try:
        scored_after = score_result_pieces(cand, res_mm)
        sharps_after = int(scored_after.get("sharp_joints", 0) or 0)
        traps_after = int(scored_after.get("trap_joints", 0) or 0)
    except Exception:
        return "sharps", None, math.inf
    if sharps_after > sharps_before:
        return "sharps", None, math.inf
    if traps_after > traps_before:
        return "trap", None, math.inf
    if _branch_kink_max(old_pieces[bi]) > max(kink_before,
                                              _TRAP_JOINT_DEG):
        return "trap", None, math.inf
    if fitted_copper_violate(
        _branch_paths(cand),
        tuple(getattr(cand, "arc_pieces", ()) or ()),
        cost, soft_mask,
    ):
        _gate_tally("egress_gate.overlap_trip")
        try:
            graze_ok, _ = copper_clears(
                _branch_paths(cand),
                tuple(getattr(cand, "arc_pieces", None) or ()),
                routing_grid, model, exit_cand["net"],
                gate["track_half_mm"], gate["clearance_mm"])
        except Exception:
            graze_ok = False
        if graze_ok:
            _gate_tally("egress_gate.overlap_graze_adopted")
        if not graze_ok:
            _gate_tally("egress_gate.overlap_vetoed")
            return "gate", None, math.inf
    if abs(wire - wire_before) > 1e-9:
        cand = replace(cand, wire_mm=wire)
    return "ok", cand, dev_after


def egress_exits(all_results: Dict[str, NetRouteResult],
                 model: BoardModel, routing_grid: RoutingGrid,
                 params: RoutingParams,
                 net_names: List[str],
                 extra_power_nets: Collection[str] = (),
                 progress_cb=None,
                 should_cancel=None,
                 ) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Straighten pad exits toward their relevant angle (Stage F).

    Exits are attempted worst-first and adopted per exit through the
    angle-better + gate-clean + wire-cap + no-new-sharps rule.
    Returns ``(new_results, report)``. Input nets never touched on
    failure.
    """
    report: dict = {"exits": [], "vetoed": [], "fixed": 0,
                    "skipped": 0, "wire_delta_mm": 0.0,
                    "dev_removed_deg": 0.0}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    pool = [n for n in net_names if isinstance(n, str) and n]
    try:
        tolerance = float(getattr(params, "egress_wire_tolerance", 1.10))
        max_dist = float(getattr(params, "egress_dist_mm", 1.0) or 1.0)
    except (TypeError, ValueError):
        return new_results, report
    if not math.isfinite(tolerance) or tolerance < 1.0:
        tolerance = 1.10
    if not math.isfinite(max_dist) or max_dist <= 0:
        return new_results, report
    width_map = {n: float(getattr(
        params, "net_widths", {}).get(n, params.track_width_mm))
        for n in pool}
    exits = rank_exits_for_egress(
        {n: all_results[n] for n in pool if n in all_results},
        model, routing_grid,
        int(getattr(params, "egress_max_exits", 0) or 0))
    if (float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0
            or not exits):
        report["skipped"] = len(exits)
        return new_results, report
    try:
        ripped = _rip_up_nets_from_model(model, pool)
        base = build_occupancy_grid(
            ripped, routing_grid,
            default_clearance_mm=params.clearance_mm,
            via_extra_mm=params.via_clearance_extra_mm)
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        report["skipped"] = len(exits)
        return new_results, report
    multi_region = (bool(getattr(model, "board_regions", ()))
                    and len(region_masks) > 1)
    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    for done, exit_cand in enumerate(exits):
        if progress_cb is not None:
            try:
                progress_cb(exit_cand["net"], done, len(exits))
            except Exception:
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled during pad-exit egress of "
                                   f"{exit_cand['net']}")
        current = cur.get(exit_cand["net"])
        if current is None:
            # Ranked from branches; fall back to the full map before
            # giving up (a route with branches but no flat path still
            # carries the copper the attempt rewrites).
            current = all_results.get(exit_cand["net"])
        if current is None:
            report["skipped"] += 1
            continue
        try:
            status, improved, dev_after = _egress_attempt(
                exit_cand, current, model, routing_grid, base, cur,
                {exit_cand["net"]: float(width_map.get(
                    exit_cand["net"], params.track_width_mm))},
                params, res_mm, region_masks, multi_region,
                extra_power_nets, tolerance, max_dist,
            )
        except RoutingCancelled:
            raise
        except Exception as exc:
            status, improved, dev_after = (
                "error:%s" % type(exc).__name__, None, math.inf)
        if status != "ok" or improved is None:
            report["skipped"] += 1
            report["vetoed"].append({
                "net": exit_cand["net"], "branch": exit_cand["branch"],
                "stage": status,
                "source": exit_cand.get("target_source",
                                        "broadside-tiebreak"),
                "target_deg": exit_cand.get("target_deg"),
                "dev_deg": round(exit_cand["dev_deg"], 1)})
            continue
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        wire_after = _cand_wire_mm(improved, res_mm)
        new_results[exit_cand["net"]] = improved
        cur[exit_cand["net"]] = improved
        report["exits"].append({
            "net": exit_cand["net"], "branch": exit_cand["branch"],
            "source": exit_cand.get("target_source", "broadside-tiebreak"),
            "target_deg": exit_cand.get("target_deg"),
            "dev_before_deg": round(exit_cand["dev_deg"], 1),
            "dev_after_deg": round(dev_after, 1),
            "wire_before_mm": wire_before, "wire_after_mm": wire_after})
        report["fixed"] += 1
        report["wire_delta_mm"] += wire_after - wire_before
        report["dev_removed_deg"] += max(
            0.0, exit_cand["dev_deg"] - dev_after)
    if progress_cb is not None:
        try:
            progress_cb("", len(exits), len(exits))
        except Exception:
            pass
    return new_results, report


def egress_and_rewrite(result, routing_grid: RoutingGrid,
                       params: RoutingParams,
                       extra_power_nets: Collection[str] = (),
                       should_cancel=None) -> object:
    """Run route-directed pad-exit egress over a finished result and rewrite copper.

    Same writeback idiom as the other finishing stages (rip-up +
    apply through the final-copper audit): counts, wire, timings, and
    DRC fields follow the new copper. Nets that cannot improve keep
    their incoming copper — the input result is returned untouched
    when nothing changes. Raises RoutingCancelled when
    ``should_cancel`` fires; never raises for gate reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = egress_exits(
        stored, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted({
        e.get("net") for e in report.get("exits", [])
        if isinstance(e, dict) and e.get("net")})
    if not changed:
        timings = dict(getattr(result, "timings", None) or {})
        timings["egress_s"] = round(time.perf_counter() - t0, 4)
        return replace(result, timings=timings,
                       egress_report=dict(report))
    common = dict(
        net_class_widths=widths,
        default_width_mm=params.track_width_mm,
        power_width_mm=params.power_width_mm,
        via_size_mm=params.via_size_mm,
        via_drill_mm=params.via_drill_mm,
        tht_sites=_tht_sites_by_net(copper_model, routing_grid),
        extra_power=extra_power_nets,
    )
    # Commit through the final-copper audit: revert any net whose new
    # copper splits or shorts (restores its incoming routes/copper).
    from .verify import commit_shaped_copper
    _tree, _kept, _reverted = commit_shaped_copper(
        result.pcb_tree, stored, new_results, changed, common,
        routing_grid)
    tree = _tree
    if _reverted:
        report["short_reverts"] = _reverted
    changed = _kept
    old_tracks, old_vias, old_arcs = routes_to_tracks_vias(
        {n: stored[n] for n in changed}, routing_grid, **common)
    new_tracks, new_vias, new_arcs = routes_to_tracks_vias(
        {n: new_results[n] for n in changed}, routing_grid, **common)
    try:
        report["emitted"] = emitted_deltas(
            old_tracks, old_arcs, new_tracks, new_arcs, changed)
    except Exception:
        pass
    wire_delta = sum(
        float(getattr(new_results[n], "wire_mm", 0.0) or 0.0)
        - float(getattr(stored[n], "wire_mm", 0.0) or 0.0)
        for n in changed)
    drc_clean = bool(getattr(result, "drc_clean", True))
    drc_violations = int(getattr(result, "drc_violations", 0) or 0)
    drc_result = getattr(result, "drc_result", None)
    if params.run_drc:
        try:
            drc = run_drc_on_tree(tree)
            drc_clean = bool(drc.clean)
            drc_violations = int(drc.filtered_total_issues())
            drc_result = drc
        except Exception:
            pass
    timings = dict(getattr(result, "timings", None) or {})
    timings["egress_s"] = round(time.perf_counter() - t0, 4)
    out = replace(
        result,
        tracks_added=int(getattr(result, "tracks_added", 0) or 0)
        + len(new_tracks) - len(old_tracks),
        vias_added=int(getattr(result, "vias_added", 0) or 0)
        + len(new_vias) - len(old_vias),
        arcs_added=int(getattr(result, "arcs_added", 0) or 0)
        + len(new_arcs) - len(old_arcs),
        total_wire_mm=float(getattr(result, "total_wire_mm", 0.0) or 0.0)
        + wire_delta,
        drc_clean=drc_clean,
        drc_violations=drc_violations,
        drc_result=drc_result,
        pcb_tree=tree,
        net_routes={**stored, **{n: new_results[n] for n in changed}},
        timings=timings,
        egress_report=dict(report),
    )
    return out
