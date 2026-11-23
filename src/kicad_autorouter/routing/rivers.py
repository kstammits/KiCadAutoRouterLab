"""Stage R (opt-in): regional river redraw through shared windows.

Net-based repair (Stage H) and pair joining (Stage F) both assume a
precondition real boards rarely provide: sustained side-by-side flow.
This stage relaxes it to what boards actually have — runs that enter
and leave the same small window at the same places. A window is a
disc in which >= 2 same-layer runs of distinct nets share entry and
exit zones (either flow direction); no parallelism is required, so
bends, fanouts, and approaches qualify, not just straightaways.

Inside a window the runs are redrawn jointly as a concentric bundle:
the most central run holds still as the reference spine and every
other run is re-seated laterally at an exact pitch multiple of the
reference (outermost runs at k * spacing), tapered back to untouched
copper at the window boundary. On a curved spine a lateral offset is
a concentric arc by construction — the hand-board river look falls
out of the geometry instead of being negotiated pair by pair.

Each joiner goes through the canonical Stage-F attempt
(``pair._join_attempt``: fit-only refit, pinned-matrix gate,
uniformity on final copper, per-net wire cap, no-new-sharps), so a
window may adopt partially: joiners that verify keep improved
copper, the rest keep incoming copper. The whole window is
region-level safe — a failed joint redraw never touches copper
outside its span, and routed counts cannot regress.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Sequence, Tuple

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
from .grid import RoutingGrid
from .obstacles import build_occupancy_grid
from .output import apply_routes_to_tree, routes_to_tracks_vias
from .pair import (
    PAIR_SAMPLE_MM,
    _cand_wire_mm,
    _cells_to_mm,
    _closest_on_poly,
    _join_attempt,
    _net_layer_runs,
    _resample,
)
from .params import RoutingParams, resolve_clearance
from .router import RoutingCancelled
from .router import RouteResult as NetRouteResult
from .stage_chunks import _rip_up_nets_from_model
from .stage_grid import _tht_sites_by_net
from .stitch import _region_masks as _board_region_masks


def _circle_segment_entry(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, radius: float,
) -> Optional[Tuple[float, float]]:
    """First crossing of segment a->b entering the disc (None if none)."""
    dx, dy = bx - ax, by - ay
    fx, fy = ax - cx, ay - cy
    a = dx * dx + dy * dy
    if a <= 1e-18:
        return None
    b = 2.0 * (fx * dx + fy * dy)
    c = fx * fx + fy * fy - radius * radius
    disc = b * b - 4.0 * a * c
    if disc < 0:
        return None
    sq = math.sqrt(disc)
    for t in ((-b - sq) / (2.0 * a), (-b + sq) / (2.0 * a)):
        if 0.0 <= t <= 1.0:
            return (ax + dx * t, ay + dy * t)
    return None


def _disc_crossing(
    poly: Sequence[Tuple[float, float]],
    center: Tuple[float, float],
    radius: float,
) -> Optional[dict]:
    """Longest contiguous in-disc stretch of a polyline.

    Returns ``{i0, i1, entry, exit, length}`` with waypoint indices
    and interpolated boundary points, or None when the polyline never
    meaningfully crosses the disc.
    """
    pts = [(float(x), float(y)) for x, y in poly]
    if len(pts) < 2 or radius <= 0:
        return None
    cx, cy = center
    inside = [math.hypot(x - cx, y - cy) <= radius for x, y in pts]
    best = None
    i = 0
    n = len(pts)
    while i < n:
        if not inside[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and inside[j + 1]:
            j += 1
        if j > i:
            entry = pts[i]
            if i > 0:
                hit = _circle_segment_entry(
                    pts[i - 1][0], pts[i - 1][1],
                    pts[i][0], pts[i][1], cx, cy, radius)
                if hit is not None:
                    entry = hit
            exit = pts[j]
            if j + 1 < n:
                hit = _circle_segment_entry(
                    pts[j + 1][0], pts[j + 1][1],
                    pts[j][0], pts[j][1], cx, cy, radius)
                if hit is not None:
                    exit = hit
            # In-disc segments only: pairs (i,i+1)..(j-1,j).
            length = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                         for a, b in zip(pts[i:j + 1], pts[i + 1:j + 1]))
            if best is None or length > best["length"]:
                best = {"i0": i, "i1": j, "entry": entry,
                        "exit": exit, "length": length}
        i = j + 1
    return best


def _entries_match(e1, x1, e2, x2, tol: float) -> bool:
    """Shared entry/exit zones, either flow direction."""
    def _d(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])
    return ((_d(e1, e2) <= tol and _d(x1, x2) <= tol)
            or (_d(e1, x2) <= tol and _d(x1, e2) <= tol))


def _window_side(join_poly, ref_poly) -> int:
    """Dominant side of the joiner relative to the reference."""
    votes = 0
    for wx, wy in _resample(join_poly, PAIR_SAMPLE_MM):
        d, cx, cy, rdx, rdy = _closest_on_poly(wx, wy, ref_poly)
        if d <= 1e-9:
            continue
        votes += 1 if (rdx * (wy - cy) - rdy * (wx - cx)) >= 0 else -1
    return 1 if votes >= 0 else -1


def _mean_dist(poly_a, poly_b) -> float:
    """Mean closest-distance from samples of A to polyline B."""
    s = _resample(poly_a, PAIR_SAMPLE_MM)
    if not s:
        return math.inf
    return sum(_closest_on_poly(x, y, poly_b)[0] for x, y in s) / len(s)


def find_windows(
    all_results: Dict[str, NetRouteResult],
    grid: RoutingGrid,
    window_mm: float,
    entry_tol_mm: float,
    min_length_mm: float,
    spacing_mm: float,
    max_windows: int,
    uniform_tol_mm: float,
) -> List[dict]:
    """Detect shared-entry/exit windows, most-non-uniform first.

    Anchor discs at every run waypoint; a window forms when >= 2
    same-layer runs of distinct nets cross one disc with matching
    entry/exit zones. The most central run is the reference spine;
    the rest are joiners at pitch multiples ordered by distance.
    Each (net, run) appears in at most one window (greedy
    most-non-uniform-first), so sequential adoption never fights over
    copper. Pure function of results.
    """
    try:
        cap = max(0, int(max_windows))
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0 or window_mm <= 0 or entry_tol_mm < 0:
        return []
    origin, res = grid.origin_mm, grid.resolution_mm
    nets = [n for n, r in all_results.items()
            if isinstance(n, str) and n
            and getattr(r, "success", False) and getattr(r, "path", None)]
    runs = {n: _net_layer_runs(all_results[n], grid) for n in nets}
    mm = {n: {l: [_cells_to_mm(run, origin, res) for run in lr]
              for l, lr in runs[n].items()} for n in nets}
    # Spatial index: cell -> [(net, layer, run_idx, wp_idx)].
    cell = max(window_mm, 1e-9)
    index: Dict[Tuple[int, int], list] = {}
    for n in nets:
        for layer, lr in mm[n].items():
            for ri, poly in enumerate(lr):
                for wi, (x, y) in enumerate(poly):
                    key = (int(math.floor(x / cell)),
                           int(math.floor(y / cell)))
                    index.setdefault(key, []).append((n, layer, ri, wi))
    cands = []
    for n in nets:
        for layer, lr in mm[n].items():
            for ri, poly in enumerate(lr):
                for wi, anchor in enumerate(poly):
                    cross_a = _disc_crossing(poly, anchor, window_mm)
                    if (cross_a is None
                            or cross_a["length"] < min_length_mm):
                        continue
                    members = [{
                        "net": n, "run": ri,
                        "poly": [tuple(p) for p in poly],
                        "i0": cross_a["i0"], "i1": cross_a["i1"],
                        "entry": cross_a["entry"],
                        "exit": cross_a["exit"],
                    }]
                    seen = {(n, ri)}
                    akx = int(math.floor(anchor[0] / cell))
                    aky = int(math.floor(anchor[1] / cell))
                    nearby = set()
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            nearby.update(
                                index.get((akx + dx, aky + dy), ()))
                    for on, olayer, ori, _owi in nearby:
                        if olayer != layer or (on, ori) in seen:
                            continue
                        opoly = mm[on][olayer][ori]
                        cross_o = _disc_crossing(opoly, anchor, window_mm)
                        if (cross_o is None
                                or cross_o["length"] < min_length_mm):
                            continue
                        if not _entries_match(
                                cross_a["entry"], cross_a["exit"],
                                cross_o["entry"], cross_o["exit"],
                                entry_tol_mm):
                            continue
                        seen.add((on, ori))
                        members.append({
                            "net": on, "run": ori,
                            "poly": [tuple(p) for p in opoly],
                            "i0": cross_o["i0"], "i1": cross_o["i1"],
                            "entry": cross_o["entry"],
                            "exit": cross_o["exit"],
                        })
                    if len(members) < 2:
                        continue
                    # Reference = most central run (min mean distance to
                    # the other in-window members).
                    def _centrality(m):
                        segs = [o["poly"][o["i0"]:o["i1"] + 1]
                                for o in members if o is not m]
                        ds = [_mean_dist(m["poly"][m["i0"]:m["i1"] + 1], s)
                              for s in segs]
                        return (sum(ds) / len(ds) if ds else math.inf)
                    members.sort(key=_centrality)
                    ref = members[0]
                    ref_seg = ref["poly"][ref["i0"]:ref["i1"] + 1]
                    joiners = []
                    for k, m in enumerate(members[1:], start=1):
                        seg = m["poly"][m["i0"]:m["i1"] + 1]
                        pitch = k * spacing_mm
                        dev = max(
                            abs(_closest_on_poly(x, y, ref_seg)[0] - pitch)
                            for x, y in _resample(seg, PAIR_SAMPLE_MM))
                        run_len = len(runs[m["net"]][layer][m["run"]])
                        w0, w1 = m["i0"], m["i1"]
                        # Strictly interior with the Stage-F 1-cell
                        # anti-touch guard (endpoints/vias frozen anyway).
                        if not (1 <= w0 < w1 <= run_len - 2):
                            continue
                        joiners.append({
                            "joiner": m["net"], "ref": ref["net"],
                            "layer": layer,
                            "j_run": m["run"], "r_run": ref["run"],
                            "ref_poly": [tuple(p) for p in ref_seg],
                            "w0": w0, "w1": w1,
                            "dev": dev, "pitch": pitch,
                            "length": cross_a["length"],
                            "side": _window_side(seg, ref_seg),
                        })
                    joiners = [j for j in joiners
                               if j["dev"] > uniform_tol_mm]
                    if not joiners:
                        continue
                    cands.append({
                        "center": (round(anchor[0], 3),
                                   round(anchor[1], 3)),
                        "radius": window_mm,
                        "layer": layer,
                        "ref": ref["net"],
                        "nets": sorted({m["net"] for m in members}),
                        "joiners": joiners,
                        "score": sum(j["dev"] for j in joiners),
                    })
    cands.sort(key=lambda c: (-c["score"], c["ref"]))
    picked, used = [], set()
    for c in cands:
        ref_run = next((j["r_run"] for j in c["joiners"]), None)
        flat = {(c["ref"], ref_run)}
        flat.update((j["joiner"], j["j_run"]) for j in c["joiners"])
        if any(k in used for k in flat):
            continue
        picked.append(c)
        used.update(flat)
        if len(picked) >= cap:
            break
    return picked


def join_rivers(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between windows
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Redraw shared windows as concentric bundles (opt-in Stage R).

    Windows are detected with the relaxed entry/exit precondition,
    attempted most-non-uniform-first, and adopted per joiner through
    the canonical Stage-F gate. Returns ``(new_results, report)``
    with per-window joiner outcomes plus totals. Input nets never
    touched on failure.
    """
    report: dict = {"windows": [], "vetoed": [], "fixed": 0,
                    "skipped": 0, "wire_delta_mm": 0.0}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    pool = [n for n in net_names if isinstance(n, str) and n]
    try:
        window_mm = max(0.0, float(
            getattr(params, "river_window_mm", 5.0) or 5.0))
        entry_tol = max(0.0, float(
            getattr(params, "river_entry_tol_mm", 2.0) or 2.0))
        min_len = max(0.0, float(
            getattr(params, "river_min_length_mm", 3.0) or 3.0))
        spacing = max(0.0, float(
            getattr(params, "river_spacing_mm", 1.0) or 1.0))
        wire_tol = float(getattr(params, "river_wire_tolerance", 1.20))
        uniform_tol = float(
            getattr(params, "river_uniform_tol_mm", 0.25) or 0.25)
        sharp_gain = int(
            getattr(params, "river_max_sharp_gain", 0) or 0)
    except (TypeError, ValueError):
        return new_results, report
    if not math.isfinite(wire_tol) or wire_tol < 1.0:
        wire_tol = 1.20
    if not math.isfinite(uniform_tol) or uniform_tol <= 0:
        uniform_tol = 0.25
    if sharp_gain < 0:
        sharp_gain = 0
    attempt_params = replace(
        params,
        pair_wire_tolerance=wire_tol,
        pair_uniform_tol_mm=uniform_tol,
        pair_max_sharp_gain=sharp_gain,
    )
    cands = find_windows(
        {n: all_results[n] for n in pool if n in all_results},
        routing_grid, window_mm, entry_tol, min_len, spacing,
        int(getattr(params, "river_max_windows", 0) or 0),
        uniform_tol)
    if (float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0
            or not cands):
        report["skipped"] = sum(len(c["joiners"]) for c in cands)
        return new_results, report
    try:
        ripped = _rip_up_nets_from_model(model, pool)
        base = build_occupancy_grid(
            ripped, routing_grid,
            default_clearance_mm=params.clearance_mm)
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        report["skipped"] = sum(len(c["joiners"]) for c in cands)
        return new_results, report
    multi_region = (bool(getattr(model, "board_regions", ()))
                    and len(region_masks) > 1)
    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    total = sum(len(c["joiners"]) for c in cands)
    done = 0
    order = ["stale-spec", "no-branch", "no-op", "gate-joiner",
             "uniformity", "wire", "sharps", "error", "ok"]
    for spec_win in cands:
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before river window at "
                                   f"{spec_win['center']}")
        adopted = []
        for spec in spec_win["joiners"]:
            if progress_cb is not None:
                try:
                    progress_cb(spec["joiner"], done, total)
                except Exception:  # user callback must not break routing
                    pass
            done += 1
            current = cur.get(spec["joiner"])
            width_mm = width_map.get(spec["joiner"])
            if current is None or width_mm is None:
                report["skipped"] += 1
                report["vetoed"].append({
                    "joiner": spec["joiner"], "ref": spec["ref"],
                    "stage": "stale-spec",
                    "window": list(spec_win["center"])})
                continue
            try:
                j_clear = resolve_clearance(model, attempt_params,
                                            spec["joiner"])
            except Exception:
                j_clear = 0.21
            ref_width = width_map.get(spec["ref"]) or width_mm
            pitch_floor = (float(j_clear)
                           + (float(width_mm) + float(ref_width)) / 2.0
                           + 0.05)
            rungs = []
            for side in (spec["side"], -spec["side"]):
                for mult in (1.0, 0.7, 1.5):
                    rungs.append((side, spec["pitch"] * mult))
            best = ("no-op", None, 0.0, -1)
            for side, sp in rungs:
                if sp < pitch_floor:
                    continue
                try:
                    out = _join_attempt(
                        spec, current, float(width_mm), model,
                        routing_grid, base, cur, width_map,
                        attempt_params, res_mm, region_masks,
                        multi_region, extra_power_nets, side, sp,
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
                    "stage": status,
                    "window": list(spec_win["center"])})
                continue
            wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
            wire_after = _cand_wire_mm(improved, res_mm)
            new_results[spec["joiner"]] = improved
            cur[spec["joiner"]] = improved
            adopted.append({
                "joiner": spec["joiner"], "ref": spec["ref"],
                "pitch_mm": round(spec["pitch"], 3),
                "dev_before_mm": round(spec["dev"], 3),
                "dev_after_mm": round(dev_after, 3),
                "wire_before_mm": wire_before,
                "wire_after_mm": wire_after})
            report["fixed"] += 1
            report["wire_delta_mm"] += wire_after - wire_before
        if adopted:
            report["windows"].append({
                "center": list(spec_win["center"]),
                "radius": spec_win["radius"],
                "ref": spec_win["ref"],
                "adopted": adopted})
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


def river_and_rewrite(
    result,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
) -> object:
    """Run the regional river redraw and rewrite improved copper.

    Same writeback idiom as the other post-passes (rip-up + apply):
    changed nets are ripped from the tree and re-emitted, counts,
    wire, timings (``river_s``), and DRC fields follow the new
    copper. Nets that cannot improve keep their incoming copper.
    Raises RoutingCancelled when ``should_cancel`` fires; never
    raises for gate/rarity reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = join_rivers(
        stored, widths, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted({a["joiner"]
                      for w in report.get("windows", [])
                      for a in w.get("adopted", [])})
    timings = dict(getattr(result, "timings", None) or {})
    timings["river_s"] = round(time.perf_counter() - t0, 4)
    if not changed:
        out = replace(result, timings=timings)
        out.river_report = dict(report)  # type: ignore[attr-defined]
        for _attr in ("pair_report", "reflow_report",
                      "hot_retry_report", "viajog_report",
                      "polish_harness_report"):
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
    out.river_report = dict(report)  # type: ignore[attr-defined]
    for _attr in ("pair_report", "reflow_report",
                  "hot_retry_report", "viajog_report",
                  "polish_harness_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
