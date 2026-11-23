"""Stage G (opt-in hot retry): re-smooth room-changed nets after pair.

After the pair-joiner moves copper, the corridors around vetoed pairs
(and their neighbours) have changed. Stage G re-smooths exactly those
nets at high effort with the hot wire budget, so a join that freed
room (or a veto that named a crowded corridor) gets a second chance
without re-searching (no A*).

Safety contract (mirrors polish/pair):
- Rip-up + apply writeback; never fails a routed net.
- Clearance gates stay hard (``fitted_pieces_violate``); only the
  wire tolerance (``hot_retry_wire_tolerance``) and the hot polish
  adoption rule (longer-but-no-new-sharps) are looser than default.
- ``hot_retry_max <= 0`` disables the stage entirely (byte-identical).
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Collection, Dict, List, Set

from ..board_model import board_model
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
from .output import apply_routes_to_tree, routes_to_tracks_vias
from .router import RoutingCancelled
from .stage_chunks import _branch_paths
from .stage_grid import _tht_sites_by_net


def _net_bbox_cells(paths) -> tuple:
    """Bounding box over branch cells: (c0, r0, c1, r1) or None."""
    try:
        pts = [(c, r) for branch in paths for (c, r, _l) in branch]
    except (TypeError, ValueError):
        return None
    if not pts:
        return None
    cs = [c for c, _ in pts]
    rs = [r for _, r in pts]
    return (min(cs), min(rs), max(cs), max(rs))


def _overlaps(a, b, pad_cells: int) -> bool:
    return not (a[2] + pad_cells < b[0] or b[2] + pad_cells < a[0]
                or a[3] + pad_cells < b[1] or b[3] + pad_cells < a[1])


def pick_hot_retry_nets(result, routing_grid, cap: int) -> List[str]:
    """Vetoed nets first, then bbox neighbours, capped.

    Vetoed order follows ``pair_report.vetoed`` (deepest-stage first is
    already the joiner's best-effort ordering); neighbours are nets
    whose branch bbox overlaps a vetoed bbox (5mm pad) and are not
    themselves vetoed. Pure function of the finished result.
    """
    stored = dict(getattr(result, "net_routes", None) or {})
    if cap <= 0 or not stored:
        return []
    report = getattr(result, "pair_report", None) or {}
    vetoed = []
    seen: Set[str] = set()
    for v in report.get("vetoed", []) or []:
        for key in ("joiner", "ref"):
            name = v.get(key)
            if isinstance(name, str) and name and name in stored and name not in seen:
                vetoed.append(name)
                seen.add(name)
    if not vetoed:
        return []
    try:
        res_mm = float(routing_grid.resolution_mm or 0.1)
    except (TypeError, ValueError, AttributeError):
        res_mm = 0.1
    pad_cells = max(1, int(round(5.0 / res_mm))) if res_mm > 0 else 50
    bboxes: Dict[str, tuple] = {}
    for name, rr in stored.items():
        try:
            bb = _net_bbox_cells(_branch_paths(rr))
        except Exception:
            bb = None
        if bb is not None:
            bboxes[name] = bb
    veto_boxes = [bboxes[n] for n in vetoed if n in bboxes]
    neighbours: List[str] = []
    for name in stored:
        if name in seen or name not in bboxes:
            continue
        try:
            if any(_overlaps(bboxes[name], vb, pad_cells) for vb in veto_boxes):
                neighbours.append(name)
        except (TypeError, ValueError):
            continue
    neighbours.sort()
    todo = list(vetoed)
    for name in neighbours:
        if len(todo) >= cap:
            break
        todo.append(name)
    return todo[:max(0, int(cap))]


def hot_retry_and_rewrite(
    result,
    routing_grid,
    params,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
):
    """Run Stage-G hot retry over a finished result and rewrite rescues.

    Same writeback idiom as pair/polish (rip-up + apply): changed nets
    are ripped from the tree and re-emitted, counts, wire, timings
    (``hot_retry_s``), and DRC fields follow the new copper. Nets that
    cannot improve keep their incoming copper. Raises
    RoutingCancelled when ``should_cancel`` fires; never raises for
    gate/rarity reasons.
    """
    from .polish import polish_routes

    t0 = time.perf_counter()
    try:
        cap = int(getattr(params, "hot_retry_max", 0) or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0 or getattr(result, "pcb_tree", None) is None:
        return result
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    if not stored:
        return result
    todo = pick_hot_retry_nets(result, routing_grid, cap)
    if not todo:
        timings = dict(getattr(result, "timings", None) or {})
        timings["hot_retry_s"] = round(time.perf_counter() - t0, 4)
        out = replace(result, timings=timings)
        out.hot_retry_report = {"nets": {}, "todo": [], "rescued": 0}  # type: ignore[attr-defined]
        for _attr in ("pair_report", "reflow_report"):
            try:
                if hasattr(result, _attr):
                    setattr(out, _attr, getattr(result, _attr))
            except Exception:
                pass
        return out
    try:
        hot_tol = float(getattr(params, "hot_retry_wire_tolerance", 1.40) or 1.40)
    except (TypeError, ValueError):
        hot_tol = 1.40
    hot_params = replace(params, polish_wire_tolerance=hot_tol)
    copper_model = board_model(result.pcb_tree)
    new_results, report = polish_routes(
        stored, widths, copper_model, routing_grid, hot_params, todo,
        effort=3.0, extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted(n for n in todo
                     if new_results.get(n) is not None
                     and new_results.get(n) is not stored.get(n))
    timings = dict(getattr(result, "timings", None) or {})
    timings["hot_retry_s"] = round(time.perf_counter() - t0, 4)
    if not changed:
        out = replace(result, timings=timings)
        out.hot_retry_report = {"nets": dict(report.get("nets", {})),  # type: ignore[attr-defined]
                                "todo": list(todo), "rescued": 0}
        # Preserve sibling stage reports (replace() drops dynamic attrs).
        for _attr in ("pair_report", "reflow_report"):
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
    out.hot_retry_report = {"nets": dict(report.get("nets", {})),  # type: ignore[attr-defined]
                            "todo": list(todo), "rescued": len(changed),
                            "changed": sorted(changed)}
    for _attr in ("pair_report", "reflow_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
