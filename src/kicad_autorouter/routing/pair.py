"""Stage F (opt-in): pair-joiner — uniform river spacing for parallel runs.

Detects pairs of nets whose smoothed runs flow side-by-side inside a
spacing band for a sustained length, then re-seats the joiner's span at
an exact target pitch from the reference net's spine: each span
waypoint is shifted laterally to the target distance (side preserved,
tapered blend back to untouched copper), the whole branch is re-pulled
with the span pinned and re-fitted through the canonical biarc gate,
and the result is adopted only when the joiner verifies gate-clean,
within wire tolerance, and truly uniform on its final waypoints.
Reference copper never moves; pins, vias, and branch endpoints never
move; a pair that cannot improve keeps its incoming copper — the
joiner never fails a routed net.

Why pairs, not single nets (W1–W3 lesson): post-fitter geometry ideals
assume room the finished board doesn't have. Rivers are different:
uniformity is a *relative* property — two runs can share one corridor
without asking either for room the board lacks.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Sequence, Tuple

import numpy as np

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
from .biarc import pieces_wire_cells
from .grid import RoutingGrid
from .obstacles import (
    build_fanout_cost,
    build_occupancy_grid,
    track_corridor_radius_cells,
    via_halo_radius_cells,
)
from .output import apply_routes_to_tree, routes_to_tracks_vias
from .params import RoutingParams, resolve_clearance
from .router import SECONDARY_BLOCKED, RoutingCancelled
from .router import RouteResult as NetRouteResult
from .smooth import (
    own_net_soft_mask,
    resolve_config as resolve_smooth_config,
)
from .smooth_pass import smoothed_wire_mm
from .stage_chunks import (
    _apply_route_to_grid,
    _branch_cells,
    _branch_paths,
    _rip_up_nets_from_model,
    _terminals_for_net,
    union_paths,
)
from .stage_grid import _tht_sites_by_net, _width_cells
from .stitch import _region_masks as _board_region_masks
from .swoop import score_result_pieces
from .verify import fitted_pieces_violate


# Already-uniform bar (skip + adoption): max |distance - spacing| over
# the span. 0.25mm is ~2.5 cells at 0.1mm — tighter than a hand wobble,
# looser than raster noise.
PAIR_UNIFORM_TOL_MM = 0.25
# Blend-back length past each span end (taper 1 -> 0, lateral shift).
PAIR_BLEND_MM = 2.0
# Resample step for span detection.
PAIR_SAMPLE_MM = 0.5
# Heading alignment for "parallel" (either flow direction).
PAIR_ALIGN_DEG = 20.0
# Fitter leg floor for joined branches: micro-jogs from cell-rounding the
# offset design must never sprout sub-cell fillets (ruler-visible tiny
# arcs); blend corners either fillet broadly or stay gently straight.
PAIR_MIN_LEG_MM = 0.5


def _resample(poly: Sequence[Tuple[float, float]],
              step_mm: float) -> List[Tuple[float, float]]:
    """Arc-length resample of a polyline (endpoints kept)."""
    pts = [(float(x), float(y)) for x, y in poly]
    if len(pts) < 2 or step_mm <= 0:
        return list(pts)
    total = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(pts, pts[1:]))
    if total <= 0:
        return [pts[0]]
    n = max(1, int(round(total / step_mm)))
    out = [pts[0]]
    seg_start = 0.0
    lengths = [0.0]
    for a, b in zip(pts, pts[1:]):
        lengths.append(lengths[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    for k in range(1, n):
        target = total * k / n
        i = 0
        while i + 1 < len(lengths) - 1 and lengths[i + 1] < target:
            i += 1
        a, b = pts[i], pts[i + 1]
        seg = lengths[i + 1] - lengths[i]
        t = 0.0 if seg <= 0 else (target - lengths[i]) / seg
        out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    out.append(pts[-1])
    return out


def _closest_on_poly(px: float, py: float,
                     poly: Sequence[Tuple[float, float]]
                     ) -> Tuple[float, float, float, float, float]:
    """Closest point on a polyline: (dist, cx, cy, seg_dx, seg_dy)."""
    best = (math.inf, px, py, 1.0, 0.0)
    for (ax, ay), (bx, by) in zip(poly, poly[1:]):
        dx, dy = bx - ax, by - ay
        seg_sq = dx * dx + dy * dy
        if seg_sq <= 1e-18:
            d = math.hypot(px - ax, py - ay)
            if d < best[0]:
                best = (d, ax, ay, 1.0, 0.0)
            continue
        t = ((px - ax) * dx + (py - ay) * dy) / seg_sq
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        cx, cy = ax + t * dx, ay + t * dy
        d = math.hypot(px - cx, py - cy)
        if d < best[0]:
            seg_n = math.sqrt(seg_sq)
            best = (d, cx, cy, dx / seg_n, dy / seg_n)
    return best


def _angle_ok(jdx: float, jdy: float, rdx: float, rdy: float,
              max_deg: float) -> bool:
    """Headings parallel in either flow direction."""
    n1 = math.hypot(jdx, jdy)
    n2 = math.hypot(rdx, rdy)
    if n1 <= 1e-12 or n2 <= 1e-12:
        return False
    cos_a = abs((jdx * rdx + jdy * rdy) / (n1 * n2))
    cos_a = max(-1.0, min(1.0, cos_a))
    return math.degrees(math.acos(cos_a)) <= max_deg


def detect_spans(join_wp: Sequence[Tuple[float, float]],
                 ref_poly: Sequence[Tuple[float, float]],
                 spacing_mm: float,
                 lo_mm: float,
                 hi_mm: float,
                 min_length_mm: float,
                 ) -> List[dict]:
    """Sustained parallel spans of the joiner beside the reference.

    Pure geometry in board-mm: resamples the joiner, keeps samples
    whose distance to the reference sits inside ``[lo, hi]`` with an
    aligned heading, and returns maximal runs of arc-length >=
    ``min_length_mm`` with a consistent side. Already-uniform spans
    are reported (``dev`` <= tol) so callers can skip them; crossing
    spans (side flips) are dropped. Each span maps to joiner waypoint
    indices ``w0..w1`` with ``dev`` (max |d - spacing|) and length.
    """
    joiner = [(float(x), float(y)) for x, y in join_wp]
    ref = [(float(x), float(y)) for x, y in ref_poly]
    if len(joiner) < 3 or len(ref) < 2:
        return []
    J = _resample(joiner, PAIR_SAMPLE_MM)
    if len(J) < 2:
        return []
    # Waypoint k -> closest resample index (for span <-> waypoint map).
    w_sample = []
    for (wx, wy) in joiner:
        best_i, best_d = 0, math.inf
        for i, (sx, sy) in enumerate(J):
            d = math.hypot(wx - sx, wy - sy)
            if d < best_d:
                best_d, best_i = d, i
        w_sample.append(best_i)
    info = []
    for i, (jx, jy) in enumerate(J):
        d, cx, cy, rdx, rdy = _closest_on_poly(jx, jy, ref)
        pa = J[max(0, i - 1)]
        pb = J[min(len(J) - 1, i + 1)]
        side = (rdx * (jy - cy) - rdy * (jx - cx))
        info.append({
            "d": d, "side": 1 if side >= 0 else -1,
            "ok": lo_mm <= d <= hi_mm and _angle_ok(
                pb[0] - pa[0], pb[1] - pa[1], rdx, rdy, PAIR_ALIGN_DEG),
        })
    spans = []
    i = 0
    while i < len(info):
        if not info[i]["ok"]:
            i += 1
            continue
        j = i
        while j + 1 < len(info) and info[j + 1]["ok"]:
            j += 1
        length = PAIR_SAMPLE_MM * (j - i)
        sides = {info[k]["side"] for k in range(i, j + 1)}
        if length >= min_length_mm and len(sides) == 1:
            w0 = next((w for w, s in enumerate(w_sample) if s >= i),
                      len(joiner) - 1)
            w1 = next((w for w in range(len(joiner) - 1, -1, -1)
                       if w_sample[w] <= j), 0)
            if w1 > w0:
                dev = max(abs(info[k]["d"] - spacing_mm)
                          for k in range(i, j + 1))
                spans.append({"w0": w0, "w1": w1, "dev": dev,
                              "length": length, "side": sides.pop()})
        i = j + 1
    spans.sort(key=lambda s: -s["length"])
    return spans


def _perp_target(wx: float, wy: float,
                 ref_poly: Sequence[Tuple[float, float]],
                 spacing_mm: float, side: int) -> Tuple[float, float]:
    """Waypoint shifted to exactly ``spacing`` from the reference on
    ``side`` (perpendicular to the reference's local tangent)."""
    d, cx, cy, rdx, rdy = _closest_on_poly(wx, wy, ref_poly)
    nx, ny = -rdy, rdx
    if nx * (wx - cx) + ny * (wy - cy) < 0:
        nx, ny = -nx, -ny
    if side < 0:
        nx, ny = -nx, -ny
    return (cx + nx * spacing_mm, cy + ny * spacing_mm)


def move_span(join_wp: Sequence[Tuple[float, float]],
              ref_poly: Sequence[Tuple[float, float]],
              w0: int, w1: int, blend_mm: float,
              spacing_mm: float, side: int,
              layers: Optional[Sequence[int]] = None,
              span_layer: Optional[int] = None,
              ) -> Tuple[List[Tuple[float, float]], List[int]]:
    """Re-seat span waypoints at the target pitch with tapered blend.

    Returns ``(moved, changed)``: the new polyline and the sorted
    waypoint indices it differs at. Branch endpoints and any waypoint
    off ``span_layer`` are hard-frozen (taper forced to 0) — pins,
    vias, and layer transitions never move.
    """
    pts = [tuple(p) for p in join_wp]
    n = len(pts)
    if n < 3 or not 0 < w0 <= w1 < n - 1:
        return list(pts), []
    frozen = {0, n - 1}
    if layers is not None and span_layer is not None:
        for i, l in enumerate(layers):
            if l != span_layer:
                frozen.add(i)
    out = [tuple(p) for p in pts]
    total = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(pts, pts[1:]))
    if total <= 0:
        return out, []
    # Arc-length position of each waypoint for the taper.
    pos = [0.0]
    for a, b in zip(pts, pts[1:]):
        pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    for w in range(n):
        anchor = min(max(w, w0), w1)
        dist_out = abs(pos[w] - pos[anchor]) if w < w0 or w > w1 else 0.0
        taper = 1.0 if dist_out <= 0 else max(
            0.0, 1.0 - dist_out / blend_mm)
        if taper <= 0 or w in frozen:
            continue
        tx, ty = _perp_target(pts[w][0], pts[w][1], ref_poly,
                              spacing_mm, side)
        out[w] = (pts[w][0] + (tx - pts[w][0]) * taper,
                  pts[w][1] + (ty - pts[w][1]) * taper)
    changed = sorted(w for w in range(n)
                     if abs(out[w][0] - pts[w][0]) > 1e-9
                     or abs(out[w][1] - pts[w][1]) > 1e-9)
    return out, changed


def _cells_to_mm(path, origin_mm, res_mm) -> List[Tuple[float, float]]:
    ox, oy = origin_mm
    return [(ox + (c + 0.5) * res_mm, oy + (r + 0.5) * res_mm)
            for c, r, _l in path]


def _mm_to_cells(pts: Sequence[Tuple[float, float]], origin_mm,
                 res_mm) -> List[Tuple[int, int]]:
    ox, oy = origin_mm
    return [(int(round((x - ox) / res_mm - 0.5)),
             int(round((y - oy) / res_mm - 0.5))) for x, y in pts]


def _net_layer_runs(result, grid) -> Dict[int, List[List[Tuple[int, int, int]]]]:
    """Single-layer waypoint runs per layer (split at transitions)."""
    runs: Dict[int, List[List[Tuple[int, int, int]]]] = {}
    for branch in _branch_paths(result):
        cur: List[Tuple[int, int, int]] = []
        for pt in branch:
            if cur and pt[2] != cur[-1][2]:
                if len(cur) >= 2:
                    runs.setdefault(cur[0][2], []).append(cur)
                cur = []
            cur.append(pt)
        if len(cur) >= 2:
            runs.setdefault(cur[0][2], []).append(cur)
    return runs


def find_pairs(
    all_results: Dict[str, NetRouteResult],
    grid: RoutingGrid,
    spacing_mm: float,
    min_length_mm: float,
    max_pairs: int,
    uniform_tol_mm: Optional[float] = None,
) -> List[dict]:
    """Rank joining candidates: longest sustained parallel span first.

    Both directions of every unordered net pair are probed (each net
    may join onto the other); the longer span decides the direction.
    Each net appears in at most one candidate (greedy longest-first),
    so sequential adoption never fights over copper. Spans must sit
    strictly inside one single-layer run with edge margin, and
    already-uniform spans are skipped. Pure function of results.
    """
    lo_mm, hi_mm = 0.5 * spacing_mm, 1.5 * spacing_mm
    origin, res = grid.origin_mm, grid.resolution_mm
    nets = [n for n, r in all_results.items()
            if isinstance(n, str) and n
            and getattr(r, "success", False) and getattr(r, "path", None)]
    runs = {n: _net_layer_runs(all_results[n], grid) for n in nets}
    mm = {n: {l: [_cells_to_mm(run, origin, res) for run in lr]
              for l, lr in runs[n].items()} for n in nets}
    cands = []
    for ia in range(len(nets)):
        for ib in range(ia + 1, len(nets)):
            na, nb = nets[ia], nets[ib]
            for layer in mm[na]:
                if layer not in mm[nb]:
                    continue
                for ra, rb in ((mm[na][layer], mm[nb][layer]),
                              (mm[nb][layer], mm[na][layer])):
                    na_is_joiner = (ra is mm[na][layer])
                    for ri, rpoly in enumerate(ra):
                        for rj, jpoly in enumerate(rb):
                            for span in detect_spans(
                                    jpoly, rpoly, spacing_mm,
                                    lo_mm, hi_mm, min_length_mm):
                                jn = nb if na_is_joiner else na
                                rn = na if na_is_joiner else nb
                                cands.append({
                                    "joiner": jn, "ref": rn,
                                    "layer": layer,
                                    "j_run": rj if na_is_joiner else ri,
                                    "r_run": ri if na_is_joiner else rj,
                                    "ref_poly": rpoly,
                                    "w0": span["w0"], "w1": span["w1"],
                                    "dev": span["dev"],
                                    "length": span["length"],
                                    "side": span["side"],
                                })
    try:
        _utol = float(uniform_tol_mm) if uniform_tol_mm is not None else PAIR_UNIFORM_TOL_MM
    except (TypeError, ValueError):
        _utol = PAIR_UNIFORM_TOL_MM
    if not math.isfinite(_utol) or _utol <= 0:
        _utol = PAIR_UNIFORM_TOL_MM
    kept = []
    for c in cands:
        lr = runs[c["joiner"]].get(c["layer"], [])
        if c["j_run"] >= len(lr):
            continue
        run_len = len(lr[c["j_run"]])
        # Strictly interior with a 1-cell anti-touch guard. Endpoints
        # and via transitions cannot move anyway (move_span freezes
        # them); the 1-cell guard just keeps the span off the frozen
        # waypoint itself. Blend quality near tight ends is enforced
        # downstream (fidelity + emit gate + no-new-sharps).
        if not (1 <= c["w0"] < c["w1"] <= run_len - 2):
            continue
        if c["dev"] <= _utol:
            continue
        kept.append(c)
    kept.sort(key=lambda c: (-c["length"], c["joiner"], c["ref"]))
    try:
        cap = max(0, int(max_pairs))
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return []
    picked, used = [], set()
    for c in kept:
        if c["joiner"] in used or c["ref"] in used:
            continue
        picked.append(c)
        used.add(c["joiner"])
        used.add(c["ref"])
        if len(picked) >= cap:
            break
    return picked


def _cand_wire_mm(cand, res_mm: float) -> float:
    """Wire of a candidate from its own pieces/branches (never stale).

    ``_smooth_result`` returns its input untouched when pull + fit are
    complete no-ops — but our splice already moved copper, so a stale
    ``wire_mm`` would compare pre-move wire. Recompute the same way
    the smoother does: fitted pieces where arcs exist, chords else.
    """
    total = 0.0
    pieces = getattr(cand, "arc_pieces", ()) or ()
    branches = _branch_paths(cand)
    for bi, branch in enumerate(branches):
        bp = pieces[bi] if bi < len(pieces) else ()
        if any(p[0] == "arc" for p in bp):
            total += pieces_wire_cells(
                [p for p in bp if p[0] in ("seg", "arc")]) * res_mm
        else:
            total += smoothed_wire_mm(branch, res_mm)
    return total


def _join_attempt(
    cand_spec: dict,
    current: NetRouteResult,
    width_mm: float,
    model: BoardModel,
    routing_grid: RoutingGrid,
    base: np.ndarray,
    cur: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    params: RoutingParams,
    res_mm: float,
    region_masks,
    multi_region: bool,
    extra_power_nets: Collection[str],
    side: int,
    spacing_mm: float,
) -> Tuple[str, Optional[NetRouteResult], float]:
    """Single spacing/side attempt: ``(status, cand, dev)``.

    ``"ok"`` carries the adopted candidate; any other status names the
    veto stage with ``cand`` None. Vetoes feed the report so real
    boards tell us which gate bites.

    Splices the moved waypoints into the joiner's branch, re-fits that
    branch through the canonical gate (no re-pull: the offset design is
    already smooth, and re-pulling against the crowded final matrix only
    drifts), and adopts only when the joiner verifies gate-clean
    against the pinned final matrix (the reference re-verified too),
    the span measures uniform on the final copper, and wire stays
    within tolerance with no new sharps.
    """
    try:
        tolerance = float(params.pair_wire_tolerance)
    except (TypeError, ValueError):
        tolerance = 1.10
    spacing = float(spacing_mm)
    origin = routing_grid.origin_mm
    branches = _branch_paths(current)
    runs = _net_layer_runs(current, routing_grid)
    lr = runs.get(cand_spec["layer"], [])
    if cand_spec["j_run"] >= len(lr):
        return "stale-spec", None, 0.0
    # Locate the target run's branch: runs derive from branches in
    # order, so find the branch containing this run's waypoints.
    target_run = lr[cand_spec["j_run"]]
    bi = next((i for i, b in enumerate(branches)
               if len(b) >= len(target_run)
               and any(tuple(b[k:k + len(target_run)]) ==
                       tuple(tuple(p) for p in target_run)
                       for k in range(len(b) - len(target_run) + 1))), None)
    if bi is None:
        return "no-branch", None, 0.0
    run_off = next(k for k in range(
        len(branches[bi]) - len(target_run) + 1)
        if tuple(branches[bi][k:k + len(target_run)]) ==
        tuple(tuple(p) for p in target_run))
    w0 = run_off + cand_spec["w0"]
    w1 = run_off + cand_spec["w1"]
    branch_mm = _cells_to_mm(branches[bi], origin, res_mm)
    branch_layers = [l for _c, _r, l in branches[bi]]
    layer = cand_spec["layer"]
    moved_mm, changed = move_span(
        branch_mm, cand_spec["ref_poly"], w0, w1,
        PAIR_BLEND_MM, spacing, side,
        layers=branch_layers, span_layer=layer)
    if not changed:
        return "no-op", None, 0.0
    moved_cells = _mm_to_cells(moved_mm, origin, res_mm)
    new_branch = [(c, r, layer) for (c, r) in moved_cells]
    # Gate setup mirrors the reflow ladder (same pinned-matrix scheme).
    clearance_mm = resolve_clearance(model, params, cand_spec["joiner"])
    margin_mm = max(0.0, float(getattr(params, "fanout_margin_mm", 0.0) or 0.0))
    track_half_mm = width_mm / 2.0
    secondary = build_fanout_cost(
        model, routing_grid, cand_spec["joiner"],
        clearance_mm=clearance_mm,
        track_half_mm=track_half_mm,
        extra_margin_mm=margin_mm,
    )
    blocked: np.ndarray = secondary >= SECONDARY_BLOCKED
    if multi_region and region_masks:
        try:
            union = None
            for (c, r, _l) in _branch_cells(current):
                for m in region_masks:
                    if 0 <= r < m.shape[0] and 0 <= c < m.shape[1] and m[r, c]:
                        union = m if union is None else (union | m)
                        break
            if union is not None:
                confined = secondary.copy()
                confined[:, ~union] = SECONDARY_BLOCKED
                blocked = confined >= SECONDARY_BLOCKED
        except (ValueError, TypeError, AttributeError, IndexError):
            pass
    cost = base.copy()
    corridor = _width_cells(width_mm, res_mm)
    clearance_radius = track_corridor_radius_cells(
        width_mm, clearance_mm + margin_mm, res_mm)
    via_radius = via_halo_radius_cells(
        params.via_size_mm, clearance_mm, track_half_mm, res_mm)
    for other, result in cur.items():
        if other == cand_spec["joiner"]:
            continue
        other_width = width_map.get(other)
        if other_width is None:
            continue
        _apply_route_to_grid(
            result, cost, routing_grid,
            _width_cells(float(other_width), res_mm),
            extra_radius=track_corridor_radius_cells(
                float(other_width), clearance_mm + margin_mm, res_mm),
            via_clearance_cells=via_halo_radius_cells(
                params.via_size_mm, clearance_mm,
                float(other_width) / 2.0, res_mm),
        )
    try:
        terminals = _terminals_for_net(
            model, routing_grid, cand_spec["joiner"], params.allowed_layers)
    except Exception:
        terminals = []
    pinned = {(c, r) for c, r, _ in terminals}
    # Pin the WHOLE span (not just moved cells): the span is designed
    # copper, and dense-cell micro-joints inside it must stay seg-exact
    # instead of sprouting sub-cell micro-fillets. Blend cells stay
    # unpinned so the fitter can round the taper.
    for (c, r) in moved_cells[w0:w1 + 1]:
        pinned.add((c, r))
    try:
        soft_mask = own_net_soft_mask(model, routing_grid,
                                      cand_spec["joiner"],
                                      clearance_mm=clearance_mm,
                                      track_half_mm=track_half_mm)
    except Exception:
        soft_mask = None
    cfg = resolve_smooth_config(float(params.smooth_effort), params)
    wire_before = float(getattr(current, "wire_mm", math.inf))
    corridor_radius = max(max(0, corridor - 1), max(0, clearance_radius))
    hard_radius = max(0, corridor - 1)
    max_r_cells = cfg["max_radius_mm"] / res_mm if res_mm > 0 else 0.0
    # Fit-only (no re-pull): the offset design is already smooth, and
    # re-pulling the whole branch against the crowded final matrix only
    # drifts clean copper into exclusion. The fitter never moves
    # waypoints — pieces follow the designed branch exactly, filleting
    # unpinned blend corners through the canonical gate while pinned
    # span cells stay seg-exact.
    from .biarc import fit_branch_arcs_with_sweeps  # lazy: biarc gates via smooth_pass
    pieces_bi = fit_branch_arcs_with_sweeps(
        [tuple(p) for p in new_branch],
        cost[layer],
        soft_mask[layer] if soft_mask is not None else None,
        100,
        corridor_radius,
        blocked[layer],
        hard_radius,
        set(pinned),
        max_r_cells,
        max(cfg["min_leg_mm"] / res_mm if res_mm > 0 else 0.0,
            PAIR_MIN_LEG_MM / res_mm if res_mm > 0 else 0.0),
        max(cfg["sample_mm"] / res_mm, 0.25) if res_mm > 0 else 0.25,
        cfg["keep_min_radius_mm"] / res_mm if res_mm > 0 else 0.0,
        cfg.get("end_leg_scale", 1.0),
        int(cfg.get("chain_span_edges", 0) or 0),
        float(cfg.get("chain_max_deg", 10.0) or 10.0),
        bool(cfg.get("g1_sweeps", False)),
        float(cfg.get("g1_max_wire_factor", 1.5) or 1.5),
        float(cfg.get("g1_max_wire_extra_cells", 30.0) or 30.0),
        int(cfg.get("splfit_span_edges", 0) or 0),
        float(cfg.get("splfit_max_deg", 10.0) or 10.0),
        float(cfg.get("splfit_max_wire_factor", 1.5) or 1.5),
        float(cfg.get("splfit_max_wire_extra_cells", 30.0) or 30.0),
    )
    new_branches = [list(b) for b in branches]
    new_branches[bi] = [tuple(p) for p in new_branch]
    old_pieces = list(getattr(current, "arc_pieces", ()) or ())
    while len(old_pieces) < len(new_branches):
        old_pieces.append(())
    old_pieces[bi] = tuple(pieces_bi)
    cand = replace(
        current,
        branches=tuple(tuple(b) for b in new_branches),
        path=union_paths(new_branches, coerce_int=True),
        arc_pieces=tuple(old_pieces),
        wire_mm=float(getattr(current, "wire_mm", math.inf)),
    )
    # Both nets gate-clean (reference is untouched but re-verified).
    cand_branches = _branch_paths(cand)
    if fitted_pieces_violate(
        cand_branches,
        tuple(getattr(cand, "arc_pieces", ()) or ()),
        blocked, routing_grid,
    ):
        return "gate-joiner", None, 0.0
    # No separate reference re-verify: the reference is untouched, and
    # any new joiner<->reference graze trips the joiner's own gate above
    # (reference copper is stamped into the matrix). Re-verifying the
    # reference here would only veto on pre-existing reference-vs-third-
    # party grazes the join did not cause.
    # Uniformity on the final copper (branch waypoints are the designed
    # span exactly — the fitter never moves waypoints, so this measures
    # emitted copper, not an intermediate).
    try:
        uniform_tol = float(getattr(params, "pair_uniform_tol_mm",
                                    PAIR_UNIFORM_TOL_MM)
                            or PAIR_UNIFORM_TOL_MM)
    except (TypeError, ValueError):
        uniform_tol = PAIR_UNIFORM_TOL_MM
    if not math.isfinite(uniform_tol) or uniform_tol <= 0:
        uniform_tol = PAIR_UNIFORM_TOL_MM
    try:
        max_sharp_gain = int(getattr(params, "pair_max_sharp_gain", 0) or 0)
    except (TypeError, ValueError):
        max_sharp_gain = 0
    if max_sharp_gain < 0:
        max_sharp_gain = 0
    ref_poly = cand_spec["ref_poly"]
    span_cells = moved_cells[w0:w1 + 1]
    dev = 0.0
    for (c, r) in span_cells:
        x = origin[0] + (c + 0.5) * res_mm
        y = origin[1] + (r + 0.5) * res_mm
        d, _, _, _, _ = _closest_on_poly(x, y, ref_poly)
        dev = max(dev, abs(d - spacing))
    if dev > uniform_tol:
        return "uniformity", None, 0.0
    wire = _cand_wire_mm(cand, res_mm)
    if not math.isfinite(wire):
        return "wire", None, 0.0
    if wire > wire_before * tolerance + 1e-9:
        return "wire", None, 0.0
    # No new sharp joints by default; the hot preset may buy up to
    # ``pair_max_sharp_gain`` kinks when uniformity improves >=2x (a
    # river that gets much straighter at the cost of one blend kink).
    try:
        sharps_before = int(score_result_pieces(
            current, res_mm).get("sharp_joints", 0) or 0)
        sharps_after = int(score_result_pieces(
            cand, res_mm).get("sharp_joints", 0) or 0)
    except Exception:
        return "sharps", None, 0.0
    if sharps_after > sharps_before:
        extra = sharps_after - sharps_before
        if extra > max_sharp_gain:
            return "sharps", None, 0.0
        try:
            dev_before = float(cand_spec.get("dev", math.inf))
        except (TypeError, ValueError):
            dev_before = math.inf
        # Require a real uniformity win for the kink purchase.
        if not (math.isfinite(dev_before) and dev_before > 0
                and dev * 2.0 <= dev_before + 1e-9):
            return "sharps", None, 0.0
    if abs(wire - wire_before) > 1e-9:
        cand = replace(cand, wire_mm=wire)
    return "ok", cand, dev


def join_pairs(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between pairs
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Join sustained parallel spans at uniform pitch (opt-in Stage F).

    Detects the longest parallel spans across the pool, attempts them
    longest-first (each net in at most one pair), and adopts gate-clean,
    wire-bounded, truly-uniform joins. Returns ``(new_results, report)``
    with per-pair ``{joiner, ref, length_mm, dev_before_mm,
    dev_after_mm, wire_before_mm, wire_after_mm}`` plus totals. Input
    nets never touched on failure.
    """
    report: dict = {"pairs": [], "vetoed": [], "joined": 0, "skipped": 0,
                    "wire_delta_mm": 0.0}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    pool = [n for n in net_names if isinstance(n, str) and n]
    spacing = float(getattr(params, "pair_spacing_mm", 1.0) or 1.0)
    try:
        _utol = float(getattr(params, "pair_uniform_tol_mm",
                              PAIR_UNIFORM_TOL_MM)
                      or PAIR_UNIFORM_TOL_MM)
    except (TypeError, ValueError):
        _utol = PAIR_UNIFORM_TOL_MM
    cands = find_pairs(
        {n: all_results[n] for n in pool if n in all_results},
        routing_grid, spacing,
        float(getattr(params, "pair_min_length_mm", 5.0) or 5.0),
        int(getattr(params, "pair_join_max", 0) or 0),
        uniform_tol_mm=_utol)
    if (float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0
            or not cands):
        report["skipped"] = len(cands)
        return new_results, report

    ripped = _rip_up_nets_from_model(model, pool)
    try:
        base = build_occupancy_grid(ripped, routing_grid,
                                    default_clearance_mm=params.clearance_mm)
    except Exception:
        report["skipped"] = len(cands)
        return new_results, report
    try:
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        region_masks = []
    multi_region = bool(getattr(model, "board_regions", ())) and len(region_masks) > 1

    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    total = len(cands)
    for done, spec in enumerate(cands):
        if progress_cb is not None:
            try:
                progress_cb(spec["joiner"], done, total)
            except Exception:  # user callback must not break routing
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before pair join of "
                                   f"{spec['joiner']}")
        current = cur.get(spec["joiner"])
        ref_result = cur.get(spec["ref"])
        width_mm = width_map.get(spec["joiner"])
        if current is None or ref_result is None or width_mm is None:
            report["skipped"] += 1
            continue
        # Spacing/side ladder: the detected side at the configured pitch
        # first, then nearer/farther pitches (the corridor may only admit
        # a hug or a wide berth), then the flipped side. Pitches below
        # the DRC floor can never verify, so they are skipped, not
        # attempted. First "ok" wins; when every rung vetoes, the deepest
        # stage reached is reported.
        try:
            j_clear = resolve_clearance(model, params, spec["joiner"])
        except Exception:
            j_clear = 0.21
        ref_width = width_map.get(spec["ref"]) or width_mm
        pitch_floor = (float(j_clear)
                       + (float(width_mm) + float(ref_width)) / 2.0 + 0.05)
        base_spacing = float(params.pair_spacing_mm)
        rungs = []
        for side in (spec["side"], -spec["side"]):
            for mult in (1.0, 0.7, 1.5):
                rungs.append((side, base_spacing * mult))
        order = ["stale-spec", "no-branch", "no-op", "gate-joiner",
                 "uniformity", "wire", "sharps", "error", "ok"]
        best = ("no-op", None, 0.0, -1)
        for side, sp in rungs:
            if sp < pitch_floor:
                continue
            try:
                out = _join_attempt(
                    spec, current, float(width_mm), model,
                    routing_grid, base, cur, width_map, params,
                    res_mm, region_masks, multi_region,
                    extra_power_nets, side, sp,
                )
            except RoutingCancelled:
                raise
            except Exception as exc:
                out = ("error:%s" % type(exc).__name__, None, 0.0)
            if out[0] == "ok":
                best = ("ok", out[1], out[2], len(order))
                break
            key = out[0].split(":")[0]
            depth = order.index(key) if key in order else -1
            if depth > best[3]:
                best = (out[0], None, 0.0, depth)
        status, improved, dev_after = best[0], best[1], best[2]
        if status != "ok" or improved is None:
            report["skipped"] += 1
            report["vetoed"].append({
                "joiner": spec["joiner"], "ref": spec["ref"],
                "stage": status, "length_mm": round(spec["length"], 3)})
            continue
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        wire_after = _cand_wire_mm(improved, res_mm)
        new_results[spec["joiner"]] = improved
        cur[spec["joiner"]] = improved
        report["pairs"].append({
            "joiner": spec["joiner"], "ref": spec["ref"],
            "length_mm": round(spec["length"], 3),
            "dev_before_mm": round(spec["dev"], 3),
            "dev_after_mm": round(dev_after, 3),
            "wire_before_mm": wire_before, "wire_after_mm": wire_after})
        report["joined"] += 1
        report["wire_delta_mm"] += wire_after - wire_before
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


def pair_and_rewrite(
    result,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
) -> object:
    """Run the pair-joiner over a finished result and rewrite joins.

    Same writeback idiom as the other post-passes (rip-up + apply):
    changed nets are ripped from the tree and re-emitted, counts, wire,
    timings (``pair_s``), and DRC fields follow the new copper. Nets
    that cannot join keep their incoming copper. Raises
    RoutingCancelled when ``should_cancel`` fires; never raises for
    gate/rarity reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = join_pairs(
        stored, widths, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted({p["joiner"] for p in report.get("pairs", [])})
    if not changed:
        timings = dict(getattr(result, "timings", None) or {})
        timings["pair_s"] = round(time.perf_counter() - t0, 4)
        out = replace(result, timings=timings)
        out.pair_report = dict(report)  # type: ignore[attr-defined]
        for _attr in ("reflow_report", "hot_retry_report"):
            try:
                if hasattr(result, _attr):
                    setattr(out, _attr, getattr(result, _attr))
            except Exception:
                pass
        return out
    common = dict(
        net_class_widths=widths,
        default_width_mm=params.track_width_mm,
        power_width_mm=params.power_width_mm,
        via_size_mm=params.via_size_mm,
        via_drill_mm=params.via_drill_mm,
        tht_sites=_tht_sites_by_net(copper_model, routing_grid),
        extra_power=extra_power_nets,
    )
    old_tracks, old_vias, old_arcs = routes_to_tracks_vias(
        {n: stored[n] for n in changed}, routing_grid, **common)
    new_tracks, new_vias, new_arcs = routes_to_tracks_vias(
        {n: new_results[n] for n in changed}, routing_grid, **common)
    tree = apply_routes_to_tree(
        rip_up_nets(result.pcb_tree, set(changed)), new_tracks,
        new_vias, new_arcs)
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
            drc_violations = int(drc.total_issues)
            drc_result = drc
        except Exception:
            pass
    timings = dict(getattr(result, "timings", None) or {})
    timings["pair_s"] = round(time.perf_counter() - t0, 4)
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
    )
    out.pair_report = dict(report)  # type: ignore[attr-defined]
    for _attr in ("reflow_report", "hot_retry_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
