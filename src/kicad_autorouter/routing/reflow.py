"""Stage E (opt-in): shape reflow against the pinned final matrix.

Mirrors the proven :func:`polish_routes` pattern (lift one net's copper
from a matrix holding everyone else's, re-smooth through a rung ladder,
keep iff gate-clean) but optimizes SHAPE instead of wire: nets are
ranked worst-first by the swoop scorer (``sharp_joints`` / max kink),
each candidate is re-smoothed with roomier fillet-radius rungs, and a
rung is adopted only when the fitted copper is gate-clean, within wire
tolerance, and strictly better shaped (fewer sharp joints, or a
meaningfully larger mean radius at equal sharps). Vias/pins never move;
unimprovable nets keep their incoming copper — reflow never fails a
routed net.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Tuple

import numpy as np

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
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
from .stage_chunks import (
    _apply_route_to_grid,
    _branch_cells,
    _branch_paths,
    _rip_up_nets_from_model,
    _terminals_for_net,
)
from .stage_grid import _tht_sites_by_net, _width_cells
from .stage_smooth import _smooth_result
from .stitch import _region_masks as _board_region_masks
from .swoop import score_result_pieces
from .verify import fitted_pieces_violate


# Rung ladder: fillet-radius multiples x corner-keep radii. The (1.0, 0.0)
# rung is the safe baseline (today's radius and keep against the finished
# board). Roomier radius rungs buy broader arcs where the finished board
# has air; the keep rung spares open corners from the pull-string (same
# gate the fitter uses, so kept corners always become arcs) and converts
# sharp leftovers the single route-time pass collapsed. Legs and sampling
# stay at route-time values so every rung is directly comparable.
REFLOW_RADIUS_MULTS = (1.0, 2.0, 4.0)
REFLOW_KEEP_MMS = (0.0, 0.5)

# Mean-radius improvement bar at equal sharp count: sub-1% radius
# deltas are sampler noise, not hand-made sweep.
REFLOW_MEAN_EPS = 1.01


def _shape_of(result, res_mm: float) -> Tuple[int, int, float]:
    """(sharp_joints, n_arcs, mean_radius_mm) for one net's fitted copper."""
    try:
        s = score_result_pieces(result, res_mm)
    except Exception:
        return (0, 0, 0.0)
    try:
        sharps = int(s.get("sharp_joints", 0) or 0)
    except (TypeError, ValueError):
        sharps = 0
    try:
        n_arcs = int(s.get("n_arc", 0) or 0)
    except (TypeError, ValueError):
        n_arcs = 0
    try:
        mean_r = float(s.get("mean_radius_mm", 0.0) or 0.0)
    except (TypeError, ValueError):
        mean_r = 0.0
    return (sharps, n_arcs, mean_r)


def _shape_better(after: Tuple[int, int, float],
                  before: Tuple[int, int, float],
                  mean_hold: float = 0.99,
                  mean_eps: float = REFLOW_MEAN_EPS) -> bool:
    """Strict shape improvement with a mean-radius veto.

    Fewer sharp joints wins, but never by trading broad arcs for tight
    ones: the mean radius must hold past the noise bar. The one
    exception is a perfectly straight net (no sharps, no arcs left) —
    vanishing copper cannot be tighter copper. At equal sharps the mean
    radius must grow past the noise bar.

    ``mean_hold`` / ``mean_eps`` loosen the veto under the hot preset
    (legacy 0.99 / 1.01 keep the branch behavior exactly).
    """
    try:
        hold = float(mean_hold)
    except (TypeError, ValueError):
        hold = 0.99
    try:
        eps = float(mean_eps)
    except (TypeError, ValueError):
        eps = REFLOW_MEAN_EPS
    if not (0.0 < hold <= 1.0):
        hold = 0.99
    if not (1.0 <= eps <= 2.0):
        eps = REFLOW_MEAN_EPS
    s2, a2, m2 = after
    s1, a1, m1 = before
    if s2 < s1:
        if s2 == 0 and a2 == 0:
            return True
        return m2 >= m1 * hold
    if s2 == s1:
        return m2 > m1 * eps
    return False


def rank_nets_for_reflow(
    all_results: Dict[str, NetRouteResult],
    res_mm: float,
    max_nets: int,
) -> List[str]:
    """Worst-first candidate order: sharp joints, then max kink, then name.

    Only nets with at least one sharp joint can improve (radius-only
    gains on already-clean nets are noise-chasing), so clean nets are
    never touched. Bounded by ``max_nets``; unroutable entries skipped.
    Pure function of results — no board access.
    """
    scored: List[Tuple[str, int, float]] = []
    for name, result in all_results.items():
        if not isinstance(name, str) or not name:
            continue
        if not (getattr(result, "success", False)
                and getattr(result, "path", None)):
            continue
        try:
            s = score_result_pieces(result, float(res_mm))
        except Exception:
            continue
        try:
            sharps = int(s.get("sharp_joints", 0) or 0)
        except (TypeError, ValueError):
            continue
        if sharps <= 0:
            continue
        try:
            kink = float(s.get("max_kink_deg", 0.0) or 0.0)
        except (TypeError, ValueError):
            kink = 0.0
        scored.append((name, sharps, kink))
    scored.sort(key=lambda t: (-t[1], -t[2], t[0]))
    try:
        cap = max(0, int(max_nets))
    except (TypeError, ValueError):
        cap = 0
    return [name for name, _, _ in scored[:cap]]


def _reflow_one(
    net_name: str,
    current: NetRouteResult,
    width_mm: float,
    model: BoardModel,
    ripped: BoardModel,
    routing_grid: RoutingGrid,
    base: np.ndarray,
    cur: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    params: RoutingParams,
    res_mm: float,
    region_masks,
    multi_region: bool,
    extra_power_nets: Collection[str],
) -> Tuple[Optional[NetRouteResult], bool]:
    """Re-smooth one net through the radius ladder.

    Returns ``(best, saw_clean)``: ``best`` is the strictly-better-shaped
    rung (None when no rung beats the incoming copper); ``saw_clean``
    tells whether any rung was gate-clean at all (kept vs reverted
    verdict). Same no-A* guarantees as polish: via/layer topology never
    moves, and the incoming copper always survives.
    """
    clearance_mm = resolve_clearance(model, params, net_name)
    margin_mm = max(0.0, float(getattr(params, "fanout_margin_mm", 0.0) or 0.0))
    track_half_mm = width_mm / 2.0
    secondary = build_fanout_cost(
        model, routing_grid, net_name,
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
        if other == net_name:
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
            model, routing_grid, net_name, params.allowed_layers)
    except Exception:
        terminals = []
    pinned = {(c, r) for c, r, _ in terminals}
    try:
        soft_mask = own_net_soft_mask(model, routing_grid, net_name,
                                      clearance_mm=clearance_mm,
                                      track_half_mm=track_half_mm)
    except Exception:
        soft_mask = None

    try:
        tolerance = float(params.reflow_wire_tolerance)
    except (TypeError, ValueError):
        tolerance = 1.10
    try:
        mean_hold = float(getattr(params, "reflow_mean_hold", 0.99) or 0.99)
    except (TypeError, ValueError):
        mean_hold = 0.99
    try:
        mean_eps = float(getattr(params, "reflow_mean_eps", REFLOW_MEAN_EPS)
                         or REFLOW_MEAN_EPS)
    except (TypeError, ValueError):
        mean_eps = REFLOW_MEAN_EPS
    wire_before = float(getattr(current, "wire_mm", math.inf))
    shape_before = _shape_of(current, res_mm)
    cfg = resolve_smooth_config(float(params.smooth_effort), params)
    from .stage_smooth import smooth_cfg_kwargs as _sckw
    _post = _sckw(cfg)
    best: Optional[NetRouteResult] = None
    best_key: Optional[Tuple[int, float]] = None
    saw_clean = False
    for mult in REFLOW_RADIUS_MULTS:
        for keep_mm in REFLOW_KEEP_MMS:
            cand = _smooth_result(
                current,
                cost, routing_grid, corridor,
                pinned=pinned, soft_mask=soft_mask,
                clearance_radius=clearance_radius,
                blocked_mask=blocked,
                fit_arcs=cfg["fit_arcs"],
                max_radius_mm=cfg["max_radius_mm"] * mult,
                min_leg_mm=cfg["min_leg_mm"],
                sample_mm=cfg["sample_mm"],
                keep_min_radius_mm=keep_mm,
                spline_pass=_post["spline_pass"],
                spline_iters=_post["spline_iters"],
                spline_step=_post["spline_step"],
                end_leg_scale=_post["end_leg_scale"],
                chain_span_edges=_post["chain_span_edges"],
                chain_max_deg=_post["chain_max_deg"],
                g1_sweeps=_post["g1_sweeps"],
                g1_max_wire_factor=_post["g1_max_wire_factor"],
                g1_max_wire_extra_cells=_post["g1_max_wire_extra_cells"],
                octilinear_snap=_post["octilinear_snap"],
                snap_max_wire_growth=_post["snap_max_wire_growth"],
                snap_max_drift_cells=_post["snap_max_drift_cells"],
                splfit_span_edges=_post["splfit_span_edges"],
                splfit_max_deg=_post["splfit_max_deg"],
                splfit_max_wire_factor=_post["splfit_max_wire_factor"],
                splfit_max_wire_extra_cells=_post["splfit_max_wire_extra_cells"],
            )
            if fitted_pieces_violate(
                list(_branch_paths(cand)),
                tuple(getattr(cand, "arc_pieces", ()) or ()),
                blocked, routing_grid,
            ):
                continue
            saw_clean = True
            wire = float(getattr(cand, "wire_mm", math.inf))
            if not math.isfinite(wire):
                continue
            if wire > wire_before * tolerance + 1e-9:
                continue
            shape = _shape_of(cand, res_mm)
            if not _shape_better(shape, shape_before, mean_hold, mean_eps):
                continue
            # Fewest sharps wins; ties break toward the broadest mean.
            rank = (shape[0], -shape[2])
            if best_key is None or rank < best_key:
                best, best_key = cand, rank
    return best, saw_clean


def reflow_routes(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Re-smooth the worst-shaped routed nets against the pinned matrix.

    Args:
        all_results: net -> route result (only ``success`` entries with a
            path are candidates; the dict itself is never mutated).
        width_map: net -> emitted track width (route-time resolution).
        model: current board model (holds the routed copper as tracks).
        routing_grid: grid the routes were built on.
        params: routing params (``reflow_max_nets`` bounds the ranked
            candidates; ``reflow_wire_tolerance`` caps per-net wire
            growth; ``smooth_effort`` configures the non-radius knobs).
        net_names: pool of nets to consider (ranked worst-first inside).

    Returns ``(new_results, report)`` where ``new_results`` maps every
    input net to its (possibly improved) result and ``report`` carries
    per-net ``{status, wire_before_mm, wire_after_mm, sharps_before,
    sharps_after}`` plus totals. ``status`` is ``reflowed`` /
    ``kept`` (clean rungs but none better shaped) / ``reverted`` (no
    gate-clean rung within tolerance) / ``skipped`` (unroutable input
    or smoothing disabled).
    """
    report: dict = {"nets": {}, "reflowed": 0, "kept": 0, "reverted": 0,
                    "skipped": 0, "wire_delta_mm": 0.0, "sharps_removed": 0}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    pool = [n for n in net_names if isinstance(n, str) and n]
    order = rank_nets_for_reflow(
        {n: all_results[n] for n in pool if n in all_results},
        res_mm, int(getattr(params, "reflow_max_nets", 0) or 0))
    if float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0:
        for name in pool:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0,
                                    "sharps_before": 0, "sharps_after": 0}
            report["skipped"] += 1
        return new_results, report

    ripped = _rip_up_nets_from_model(model, pool)
    try:
        base = build_occupancy_grid(ripped, routing_grid,
                                    default_clearance_mm=params.clearance_mm)
    except Exception:
        for name in pool:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0,
                                    "sharps_before": 0, "sharps_after": 0}
            report["skipped"] += 1
        return new_results, report
    try:
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        region_masks = []
    multi_region = bool(getattr(model, "board_regions", ())) and len(region_masks) > 1

    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    ranked_set = set(order)
    total = len(order)
    for done, net_name in enumerate(order):
        if progress_cb is not None:
            try:
                progress_cb(net_name, done, total)
            except Exception:  # user callback must not break routing
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before reflow of "
                                   f"{net_name}")
        current = cur.get(net_name)
        width_mm = width_map.get(net_name)
        if current is None or width_mm is None:
            report["nets"][net_name] = {"status": "skipped",
                                        "wire_before_mm": 0.0,
                                        "wire_after_mm": 0.0,
                                        "sharps_before": 0, "sharps_after": 0}
            report["skipped"] += 1
            continue
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        sharps_before = _shape_of(current, res_mm)[0]
        try:
            improved, saw_clean = _reflow_one(
                net_name, current, float(width_mm), model, ripped,
                routing_grid, base, cur, width_map, params,
                res_mm, region_masks, multi_region,
                extra_power_nets,
            )
        except RoutingCancelled:
            raise
        except Exception:
            improved, saw_clean = None, False
        if improved is None:
            # "kept" = clean rungs existed but none beat the incoming
            # shape; "reverted" = no gate-clean rung at all.
            status = "kept" if saw_clean else "reverted"
            report["nets"][net_name] = {"status": status,
                                        "wire_before_mm": wire_before,
                                        "wire_after_mm": wire_before,
                                        "sharps_before": sharps_before,
                                        "sharps_after": sharps_before}
            report[status] += 1
            continue
        wire_after = float(getattr(improved, "wire_mm", wire_before) or wire_before)
        sharps_after = _shape_of(improved, res_mm)[0]
        new_results[net_name] = improved
        cur[net_name] = improved
        report["nets"][net_name] = {"status": "reflowed",
                                    "wire_before_mm": wire_before,
                                    "wire_after_mm": wire_after,
                                    "sharps_before": sharps_before,
                                    "sharps_after": sharps_after}
        report["reflowed"] += 1
        report["wire_delta_mm"] += wire_after - wire_before
        report["sharps_removed"] += max(0, sharps_before - sharps_after)
    for name in pool:
        if name not in ranked_set and name not in report["nets"]:
            report["nets"][name] = {"status": "kept",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0,
                                    "sharps_before": 0, "sharps_after": 0}
            report["kept"] += 1
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


def reflow_and_rewrite(
    result,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
) -> object:
    """Run shape reflow over a finished result and rewrite changed copper.

    Rebuilds the copper model from ``result.pcb_tree``, reflows the
    ranked nets, and splices improved copper back into the tree
    (rip-up + apply, the server auto-polish writeback idiom). Counts,
    wire, timings, and DRC fields follow the new copper. Nets that
    cannot improve keep their incoming copper — the input result is
    returned untouched when nothing changes.     Raises RoutingCancelled
    when ``should_cancel`` fires; never raises for gate/rarity reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = reflow_routes(
        stored, widths, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted(
        n for n, r in report.get("nets", {}).items()
        if r.get("status") == "reflowed")
    if not changed:
        timings = dict(getattr(result, "timings", None) or {})
        timings["reflow_s"] = round(time.perf_counter() - t0, 4)
        out = replace(result, timings=timings)
        out.reflow_report = dict(report)  # type: ignore[attr-defined]
        for _attr in ("pair_report", "hot_retry_report"):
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
    timings["reflow_s"] = round(time.perf_counter() - t0, 4)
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
    out.reflow_report = dict(report)  # type: ignore[attr-defined]
    for _attr in ("pair_report", "hot_retry_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
