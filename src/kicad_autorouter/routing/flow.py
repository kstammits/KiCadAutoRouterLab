"""Product flow: one route -> polish -> write pipeline for every caller.

The single shared post-route tail (grid rebuild over final copper,
auto-polish, polish writeback): the server route jobs, the Polish button, ``scripts/route_board.py``, and the
sweep/benchmark harnesses all run this code, so headless and GUI results
cannot drift.

Placement: this is recovery-layer orchestration, like :mod:`routing.retry`
— it may import the retry service, and nothing in the engine core
(``pipeline``, ``route_raw``, ``router``, ``refine``, ``finish_routes``,
``output``) may import it back. Callers enter only through
:func:`run_product_flow` (route the board, end to end),
:func:`polish_board` (re-smooth already-routed copper, e.g. the UI
Polish button), or :func:`shove_relax_board` (gentle clearance relief
over filed copper, e.g. the UI Shove button). The shaping stages
(reflow, viajog, lift, polish writeback) are private to this module
and the pipeline — never user entry points. No printing here:
progress flows through the callbacks, outcomes ride the returned
result plus the info dict; callers log.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from typing import Collection, Dict, List, Optional, Tuple

import numpy as np
import tempfile
import time
from pathlib import Path

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
from ..sexpr import parse_file, to_sexpr
from ..validate import refill_zones
from .grid import RoutingGrid, create_grid_from_model
from .groom import groom_routes
from .obstacles import build_occupancy_grid
from .output import Arc as _OutArc
from .output import Track as _OutTrack
from .output import Via as _OutVia
from .output import apply_routes_to_tree, routes_to_tracks_vias
from .output import cut_arcs_at_tip_contacts, split_tracks_at_contacts
from .params import RoutingParams
from .pipeline import RoutingResult, refine_routing, route_nets
from .polish import polish_routes
from .retry import route_with_retry
from .stage_grid import _resolve_grid_layers, _tht_sites_by_net

# Minimum track length (mm) the loop trim will consider removing. Shorter
# copper is a pad-entry connector, not the redundant chord the trim is for.
_TRIM_MIN_LEN_MM = 0.5


@dataclass
class PolishWriteback:
    """Polished copper spliced back into the board tree.

    ``tree`` is the input tree with changed nets ripped and re-emitted
    (the input tree itself when nothing changed); ``tracks``/``vias``/
    ``arcs`` are the converted replacement copper, so callers sharing
    mutable state (the GUI server) can rebase onto a newer tree under
    lock instead of assigning ``tree`` wholesale; ``results`` maps every
    input net to its (possibly improved) route result; ``report`` is the
    :func:`polish_routes` report; ``changed`` lists adopted nets.
    ``result`` is the input :class:`RoutingResult` with tallies, wire,
    tree, and route map updated to the polished copper.
    """

    tree: object
    tracks: list
    vias: list
    arcs: list
    results: Dict[str, object]
    report: dict
    changed: List[str]
    result: RoutingResult = field(default=None)  # type: ignore[assignment]


def rebuild_product_grids(
    model: BoardModel,
    params: RoutingParams,
) -> Tuple[np.ndarray, RoutingGrid]:
    """Rebuild occupancy + routing grids over final copper.

    Recovery builds its own grids per trial and discards them; the
    product flow needs one grid over the adopted copper for polish,
    debug, and the next run. Pure rebuild (raises on failure — callers
    decide whether grids are advisory).
    """
    routing_grid = create_grid_from_model(
        model,
        params.grid_resolution_mm,
        params.margin_mm,
        layers=_resolve_grid_layers(model, params),
    )
    cost_grid = build_occupancy_grid(
        model, routing_grid,
        default_clearance_mm=params.clearance_mm)
    return cost_grid, routing_grid


def apply_groom_tail(
    out,
    fixed_results,
    changed,
    new_tracks,
    new_vias,
    new_arcs,
    report,
    widths,
    routing_grid,
    params,
    groom_targets,
    result=None,
    *,
    protected_nets=(),
    extra_power_nets=(),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets
):
    """Finishing trim after smoothing (shared tail of polish).

    Drops pad-buried runs, pad re-entries and hairpins from the
    smoothed winners, then commits again through the final-copper
    audit. Same keep-only-if-better plus revert-dirty gate as polish,
    so trimming never worsens the board; on error the incoming result
    stands. ``report`` is mutated in place (trim keys); returns
    ``(out, fixed_results, changed, new_tracks, new_vias, new_arcs)``.
    """
    if groom_targets and out is not None and getattr(
            out, "pcb_tree", None) is not None:
        try:
            groom_model = board_model(out.pcb_tree)
            groomed_results, groom_report = groom_routes(
                fixed_results, widths, groom_model, routing_grid, params,
                groom_targets,
                tuple(extra_power_nets),
                progress_cb=progress_cb,
                should_cancel=should_cancel,
            )
            groom_changed = sorted(
                n for n, r in groom_report.get("nets", {}).items()
                if r.get("status") == "groomed")
            if groom_changed:
                groom_common = dict(
                    net_class_widths=widths,
                    default_width_mm=params.track_width_mm,
                    power_width_mm=params.power_width_mm,
                    via_size_mm=params.via_size_mm,
                    via_drill_mm=params.via_drill_mm,
                    tht_sites=_tht_sites_by_net(groom_model, routing_grid),
                    extra_power=tuple(extra_power_nets),
                )
                gtree, groom_changed, _g_reverted = commit_shaped_copper(
                    out.pcb_tree, fixed_results, groomed_results,
                    groom_changed, groom_common, routing_grid,
                    protected=set(protected_nets or ()))
                if _g_reverted:
                    try:
                        groom_report["short_reverts"] = _g_reverted
                    except Exception:
                        pass
                g_old_tracks, g_old_vias, g_old_arcs = routes_to_tracks_vias(
                    {n: fixed_results[n] for n in groom_changed},
                    routing_grid, **groom_common)
                g_new_tracks, g_new_vias, g_new_arcs = routes_to_tracks_vias(
                    {n: groomed_results[n] for n in groom_changed},
                    routing_grid, **groom_common)
                gtree = apply_routes_to_tree(
                    rip_up_nets(out.pcb_tree, set(groom_changed),
                                set(protected_nets or ())),
                    g_new_tracks, g_new_vias, g_new_arcs)
                g_wire_delta = sum(
                    float(getattr(groomed_results[n], "wire_mm", 0.0)
                          or 0.0)
                    - float(getattr(fixed_results[n], "wire_mm", 0.0)
                            or 0.0)
                    for n in groom_changed)
                fixed_results2 = dict(groomed_results)
                for n in _g_reverted:
                    if n in fixed_results:
                        fixed_results2[n] = fixed_results[n]
                out = replace(
                    out,
                    tracks_added=int(getattr(out, "tracks_added", 0) or 0)
                    + len(g_new_tracks) - len(g_old_tracks),
                    vias_added=int(getattr(out, "vias_added", 0) or 0)
                    + len(g_new_vias) - len(g_old_vias),
                    arcs_added=int(getattr(out, "arcs_added", 0) or 0)
                    + len(g_new_arcs) - len(g_old_arcs),
                    total_wire_mm=float(
                        getattr(out, "total_wire_mm", 0.0) or 0.0)
                    + g_wire_delta,
                    pcb_tree=gtree,
                    net_routes=fixed_results2,
                )
                # Carry non-field stage reports across the second
                # replace (same helper shape as above).
                try:
                    _fields2 = {f.name for f in fields(result)}
                    for _k, _v in vars(result).items():
                        if _k not in _fields2:
                            try:
                                setattr(out, _k, _v)
                            except Exception:
                                pass
                except Exception:
                    pass
                # Trimmed copper supersedes polished copper on
                # groom-changed nets; polish copper still applies
                # elsewhere.
                gchanged = set(groom_changed)
                new_tracks = ([t for t in new_tracks
                               if getattr(t, "net_name", None) not in gchanged]
                              + list(g_new_tracks))
                new_vias = ([v for v in new_vias
                             if getattr(v, "net_name", None) not in gchanged]
                            + list(g_new_vias))
                new_arcs = ([a for a in new_arcs
                             if getattr(a, "net_name", None) not in gchanged]
                            + list(g_new_arcs))
                changed = sorted(set(changed) | gchanged)
                fixed_results = fixed_results2
                for n in groom_changed:
                    try:
                        report["nets"][n]["trimmed"] = True
                    except Exception:
                        pass
                trim_saved_mm = float(
                    groom_report.get("wire_saved_mm", 0.0) or 0.0)
                trim_segs_saved = int(
                    groom_report.get("segs_saved", 0) or 0)
                try:
                    report["trimmed"] = len(groom_changed)
                    report["trim_saved_mm"] = trim_saved_mm
                    report["trim_segs_saved"] = trim_segs_saved
                except Exception:
                    pass
        except Exception:
            pass
    return (out, fixed_results, changed,
            new_tracks, new_vias, new_arcs)


def apply_polished(
    result: RoutingResult,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    todo: List[str],
    *,
    protected_nets: Collection[str] = (),
    extra_power_nets: Collection[str] = (),
    effort: Optional[float] = None,
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets
    trim: bool = True,  # False: skip the groom tail (caller trims later)
) -> PolishWriteback:
    """Re-smooth routed nets and splice winners back (shared writeback).

    Runs :func:`polish_routes` at ``effort`` (default
    ``params.smooth_effort``) over ``todo``, converts adopted nets, rips
    their old copper (never touching ``protected_nets``), and applies the
    improved copper. A private finishing trim then drops pad-buried
    runs, pad re-entries and hairpins from the polished winners
    (:func:`apply_groom_tail`, same keep-only-if-better plus
    revert-dirty gate) and splices the trimmed copper back the same way.
    Keep-only-if-better: nets that cannot improve keep their incoming
    copper, so a polish pass never fails a routed net.
    Raises on conversion failure (callers decide: the server keeps the
    route and reports polish-skipped; harnesses record and continue).
    """
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    targets = [n for n in (todo or []) if n in stored]

    def _unchanged(report: dict) -> PolishWriteback:
        try:
            report.setdefault("trimmed", 0)
            report.setdefault("trim_saved_mm", 0.0)
            report.setdefault("trim_segs_saved", 0)
        except Exception:
            pass
        return PolishWriteback(
            tree=result.pcb_tree, tracks=[], vias=[], arcs=[],
            results=dict(stored),
            report=report, changed=[], result=result,
        )

    if not targets or result.pcb_tree is None:
        return _unchanged(
            {"nets": {}, "polished": 0, "kept": 0, "reverted": 0,
             "skipped": len(targets),
             "wire_saved_mm": 0.0, "effort": float(effort or 0.0)})
    run_effort = params.smooth_effort if effort is None else float(effort)
    if run_effort <= 0:
        return _unchanged(
            {"nets": {}, "polished": 0, "kept": 0, "reverted": 0,
             "skipped": len(targets),
             "wire_saved_mm": 0.0, "effort": float(run_effort)})
    model = board_model(result.pcb_tree)
    new_results, report = polish_routes(
        stored, widths, model, routing_grid, params, targets,
        run_effort,
        extra_power_nets=tuple(extra_power_nets),
        progress_cb=progress_cb,
        should_cancel=should_cancel,
    )
    changed = sorted(
        n for n, r in report.get("nets", {}).items()
        if r.get("status") == "polished")
    # No early return when nothing polished: the finishing trim below
    # still runs (it trims routed copper polish could not improve).
    # The commit/rip/apply below are no-ops on an empty changed set.
    common = dict(
        net_class_widths=widths,
        default_width_mm=params.track_width_mm,
        power_width_mm=params.power_width_mm,
        via_size_mm=params.via_size_mm,
        via_drill_mm=params.via_drill_mm,
        tht_sites=_tht_sites_by_net(model, routing_grid),
        extra_power=tuple(extra_power_nets),
    )
    # Commit through the final-copper audit: revert any net whose new
    # copper splits or shorts (restores its incoming routes/copper).
    from .verify import commit_shaped_copper
    tree, changed, _reverted = commit_shaped_copper(
        result.pcb_tree, stored, new_results, changed, common,
        routing_grid, protected=set(protected_nets or ()))
    if _reverted:
        try:
            report["short_reverts"] = _reverted
        except Exception:
            pass
    old_tracks, old_vias, old_arcs = routes_to_tracks_vias(
        {n: stored[n] for n in changed}, routing_grid, **common)
    new_tracks, new_vias, new_arcs = routes_to_tracks_vias(
        {n: new_results[n] for n in changed}, routing_grid, **common)
    tree = apply_routes_to_tree(
        rip_up_nets(result.pcb_tree, set(changed),
                    set(protected_nets or ())),
        new_tracks, new_vias, new_arcs)
    wire_delta = sum(
        float(getattr(new_results[n], "wire_mm", 0.0) or 0.0)
        - float(getattr(stored[n], "wire_mm", 0.0) or 0.0)
        for n in changed)
    fixed_results = dict(new_results)
    for n in _reverted:
        if n in stored:
            fixed_results[n] = stored[n]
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
        pcb_tree=tree,
        net_routes=fixed_results,
    )
    # Carry non-field stage reports (reflow_report et al.) across the
    # replace — harnesses read them for feature capture.
    try:
        _fields = {f.name for f in fields(result)}
        for _k, _v in vars(result).items():
            if _k not in _fields:
                try:
                    setattr(out, _k, _v)
                except Exception:
                    pass
    except Exception:
        pass
    # Finishing trim (private tail of polish, not a stage): drop
    # pad-buried runs, pad re-entries and hairpins from the polished
    # winners, then commit again through the final-copper audit.
    # Same keep-only-if-better plus revert-dirty gate as above, so
    # trimming never worsens the board; on error the polished result
    # stands and the trim is recorded as skipped.
    groom_targets = [n for n in targets
                     if n in fixed_results
                     and n not in set(protected_nets or ())]
    trim_saved_mm = 0.0
    trim_segs_saved = 0
    try:
        report["trimmed"] = 0
        report["trim_saved_mm"] = 0.0
        report["trim_segs_saved"] = 0
    except Exception:
        pass
    if trim and groom_targets and out.pcb_tree is not None:
        (out, fixed_results, changed,
         new_tracks, new_vias, new_arcs) = apply_groom_tail(
            out, fixed_results, changed,
            new_tracks, new_vias, new_arcs,
            report, widths, routing_grid, params,
            groom_targets, result,
            protected_nets=protected_nets,
            extra_power_nets=extra_power_nets,
            progress_cb=progress_cb,
            should_cancel=should_cancel,
        )
    return PolishWriteback(
        tree=out.pcb_tree, tracks=new_tracks, vias=new_vias, arcs=new_arcs,
        results=fixed_results, report=report,
        changed=changed, result=out,
    )


def polish_board(
    tree,
    net_routes: dict,
    width_map: dict,
    params: RoutingParams,
    todo,
    *,
    protected_nets: Collection[str] = (),
    extra_power_nets: Collection[str] = (),
    effort: Optional[float] = None,
    progress_cb=None,  # fn(net, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — cooperative cancel
) -> Tuple[object, dict]:
    """Re-smooth already-routed copper (e.g. the UI Polish button).

    The single entry point for standalone polishing: never call the
    shaping stages directly. Runs the shared writeback over ``todo``
    (smoothing plus the finishing trim of pad-buried runs, pad
    re-entries and hairpins), then the final-copper audit
    (splits/shorts fail loudly); keep-only-if-better plus revert-dirty
    mean the input copper is never worsened. Returns ``(result, info)``
    where ``result`` is a minimal :class:`RoutingResult`-shaped carrier
    (tallies unused) and ``info`` carries ``polish_report`` /
    ``polish_changed`` / ``polish_joint_report`` /
    ``connectivity_splits`` / ``copper_shorts`` / ``failed_reasons``.
    """
    info: dict = {
        "polish_report": None,
        "polish_changed": [],
        "polish_writeback": None,
        "connectivity_splits": {},
        "copper_shorts": {},
    }
    synth = RoutingResult(
        tracks_added=0, vias_added=0, arcs_added=0,
        total_wire_mm=0.0,
        nets_routed=0, nets_failed=0, drc_clean=True,
        drc_violations=0,
        pcb_tree=tree, net_routes=dict(net_routes),
        width_map=dict(width_map or {}),
    )
    model = board_model(tree)
    routing_grid = create_grid_from_model(model)
    run_effort = (params.smooth_effort if effort is None
                  else float(effort))
    wb = apply_polished(
        synth, routing_grid, params, list(todo or []),
        protected_nets=tuple(protected_nets or ()),
        extra_power_nets=tuple(extra_power_nets or ()),
        effort=run_effort, progress_cb=progress_cb,
        should_cancel=should_cancel,
    )
    info["polish_report"] = wb.report
    info["polish_writeback"] = wb
    # Joint hygiene on the polished copper (ADR-0043): re-smoothing can
    # leave rests or free dangling tips on copper that already shipped,
    # so the polished nets get the pipeline's terminal joint pass too.
    # Hygiene never fails the polish: any exception keeps the pre-hygiene
    # writeback intact.
    try:
        _jt, _jnets, _jrep = align_copper_joints(
            wb.result.pcb_tree, params,
            board_model(wb.result.pcb_tree),
            list(todo or []),
            extra_power=tuple(extra_power_nets or ()))
        info["polish_joint_report"] = _jrep
        if _jnets:
            wb.tree = _jt
            wb.result = replace(wb.result, pcb_tree=_jt)
            wb.changed = sorted(set(wb.changed or ()) | set(_jnets))
            try:
                wb.tracks, wb.vias, wb.arcs = model_copper_for_nets(
                    board_model(_jt), wb.changed)
            except Exception:
                pass
    except Exception:
        pass  # joint hygiene never fails the polish
    info["polish_changed"] = list(wb.changed)
    try:
        from .verify import audit_routed_tree
        _audit = audit_routed_tree(
            wb.result.pcb_tree, wb.result.net_routes or {})
        info["connectivity_splits"] = dict(
            _audit.get("connectivity_splits", {}))
        info["copper_shorts"] = dict(_audit.get("copper_shorts", {}))
        info["copper_edge"] = dict(_audit.get("copper_edge", {}))
        info["failed_reasons"] = dict(_audit.get("failed_reasons", {}))
    except Exception:
        pass
    return wb.result, info


def model_copper_for_nets(model, nets: Collection[str]):
    """Output copper (tracks, vias, arcs) for ``nets`` read from a model.

    The tree/model is the source of truth for replacement copper: any
    stage that rewrote copper at the model level (relief shove) leaves
    ``net_routes`` stale, so callers sharing mutable state (the GUI
    server, which rebases onto the polish writeback) must convert the
    *final* copper per net, never re-derive it from stale routes. The
    input is a :class:`BoardModel` (has ``tracks``/``vias``/``arcs``).
    """
    wanted = set(nets or ())
    tracks: list = []
    vias: list = []
    arcs: list = []
    for t in getattr(model, "tracks", ()):
        if getattr(t, "net_name", None) not in wanted:
            continue
        try:
            tracks.append(_OutTrack(
                start=(float(t.start.x_mm), float(t.start.y_mm)),
                end=(float(t.end.x_mm), float(t.end.y_mm)),
                width_mm=float(t.width_mm), layer=str(t.layer),
                net_name=str(t.net_name)))
        except (TypeError, ValueError, AttributeError):
            continue
    for v in getattr(model, "vias", ()):
        if getattr(v, "net_name", None) not in wanted:
            continue
        try:
            pos = v.position
            vias.append(_OutVia(
                position=(float(pos.x_mm), float(pos.y_mm)),
                size_mm=float(v.size_mm),
                drill_mm=float(getattr(v, "drill_mm", 0.0) or 0.0),
                layers=tuple(getattr(v, "layers", ()) or ()),
                net_name=str(v.net_name)))
        except (TypeError, ValueError, AttributeError):
            continue
    for a in getattr(model, "arcs", ()):
        if getattr(a, "net_name", None) not in wanted:
            continue
        try:
            arcs.append(_OutArc(
                start=(float(a.start.x_mm), float(a.start.y_mm)),
                mid=(float(a.mid.x_mm), float(a.mid.y_mm)),
                end=(float(a.end.x_mm), float(a.end.y_mm)),
                width_mm=float(a.width_mm), layer=str(a.layer),
                net_name=str(a.net_name)))
        except (TypeError, ValueError, AttributeError):
            continue
    return tracks, vias, arcs


def trim_redundant_signal_loops(tree, params, model, nets, extra_power=()):
    """Post-emit tree-level cycle-break on signal nets (ADR-0026).

    A fillet arc that sweeps through an intermediate pad already carries
    that pad along its curve, so a separate straight chord to the pad is
    a duplicate edge of the same pad pair — a loop, not needed for
    connectivity. The route-object groom cannot reach it (the leg is a
    via/fitted branch its anchor guards never cut), so this runs on the
    FINAL copper: for each signal net that owns an arc, greedily drop the
    longest tracks whose removal leaves the net's island count (the exact
    copper connectivity the audit uses) unchanged. Arcs are never dropped
    — they are the connection. Tracks shorter than ``_TRIM_MIN_LEN_MM``
    are kept: sub-half-millimetre stubs are pad-entry connectors, cheap in
    copper and not the "redundant connection" the trim targets. Removing
    copper can only widen clearance, so no margin/short re-check is
    needed; island-count equality is the whole guarantee, checked per
    trial against the shipped island helper so the trim can never split.

    Ground/power are skipped: their loops are intentional pour/stitch
    redundancy. Returns ``(tree, changed_nets, saved_mm)``.
    """
    import math

    from ..board_model import board_model, is_ground_net, is_power_net_effective
    from ..io import rip_up_nets
    from .verify import net_copper_islands

    def _len(t):
        return math.hypot(float(t.end.x_mm) - float(t.start.x_mm),
                          float(t.end.y_mm) - float(t.start.y_mm))

    arc_nets = {getattr(a, "net_name", None) for a in getattr(model, "arcs", ())}
    changed: List[str] = []
    saved = 0.0
    for net in sorted(n or "" for n in nets):
        if not net or net not in arc_nets:
            continue
        try:
            if (is_ground_net(net)
                    or is_power_net_effective(net, tuple(extra_power or ()))):
                continue
        except Exception:
            pass
        try:
            base = len(net_copper_islands(model, net))
        except Exception:
            continue
        if base == 0:
            continue
        all_net_tracks = [t for t in getattr(model, "tracks", ())
                          if getattr(t, "net_name", None) == net]
        # Only long tracks are drop candidates; short ones are pad-entry
        # connectors kept regardless (they are not the redundant chord).
        candidates = sorted([t for t in all_net_tracks
                             if _len(t) >= _TRIM_MIN_LEN_MM],
                            key=_len, reverse=True)
        drop_ids: set = set()
        for t in candidates:
            keep = [x for x in all_net_tracks
                    if id(x) not in drop_ids and id(x) != id(t)]
            trial = replace(
                model,
                tracks=tuple([x for x in model.tracks
                              if getattr(x, "net_name", None) != net] + keep))
            try:
                if len(net_copper_islands(trial, net)) == base:
                    drop_ids.add(id(t))
                    saved += _len(t)
            except Exception:
                continue
        if not drop_ids:
            continue
        kept_tracks = [t for t in all_net_tracks if id(t) not in drop_ids]
        kept_arcs = [a for a in getattr(model, "arcs", ())
                     if getattr(a, "net_name", None) == net]
        kept_vias = [v for v in getattr(model, "vias", ())
                     if getattr(v, "net_name", None) == net]
        out_tracks, out_vias, out_arcs = [], [], []
        for t in kept_tracks:
            try:
                out_tracks.append(_OutTrack(
                    start=(float(t.start.x_mm), float(t.start.y_mm)),
                    end=(float(t.end.x_mm), float(t.end.y_mm)),
                    width_mm=float(t.width_mm), layer=str(t.layer),
                    net_name=str(t.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        for a in kept_arcs:
            try:
                out_arcs.append(_OutArc(
                    start=(float(a.start.x_mm), float(a.start.y_mm)),
                    mid=(float(a.mid.x_mm), float(a.mid.y_mm)),
                    end=(float(a.end.x_mm), float(a.end.y_mm)),
                    width_mm=float(a.width_mm), layer=str(a.layer),
                    net_name=str(a.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        for v in kept_vias:
            try:
                pos = v.position
                out_vias.append(_OutVia(
                    position=(float(pos.x_mm), float(pos.y_mm)),
                    size_mm=float(v.size_mm),
                    drill_mm=float(getattr(v, "drill_mm", 0.0) or 0.0),
                    layers=tuple(getattr(v, "layers", ()) or ()),
                    net_name=str(v.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        tree = apply_routes_to_tree(
            rip_up_nets(tree, {net}, set()), out_tracks, out_vias, out_arcs)
        model = board_model(tree)
        changed.append(net)
    return tree, changed, round(saved, 3)


_STUB_MAX_MM = 0.5  # prune dead spurs at most this long: below the trim's
# chord floor, so a sub-half-millimetre piece here is a spur or a connector,
# never the redundant chord the trim owns. Connectors are excluded separately.


def prune_floating_stubs(tree, params, model, nets, extra_power=()):
    """Drop signal nets' floating stubs — short tracks that are dead spurs.

    A complement to the redundant-loop trim (ADR-0026), which keeps every
    sub-``_STUB_MAX_MM`` piece because such stubs are usually pad-entry
    connectors. A short track that touches NO pad or via of its own net at
    either end is not a connector: it is a dead spur filleting or relief
    leaves behind (a 0.1 mm nub grazing a fillet arc mid-board). This drops
    exactly those: for each signal net, greedily drop a short track when
    (a) neither endpoint lies on the net's own pad or via copper, and
    (b) removal leaves the island count unchanged (the shipped-copper
    connectivity helper), so a prune can never disconnect a terminal. The
    same strict-contact rule that gates shipping (ADR-0027) makes the
    island test honest. Ground/power are skipped: their stubs are
    pour/stitch intent. Returns ``(tree, changed_nets, saved_mm)``.
    """
    import math

    from shapely.geometry import Point

    from ..board_model import board_model, is_ground_net, is_power_net_effective
    from ..board_model.copper import pad_copper_polygon
    from .verify import _CONTACT_EPS_MM, net_copper_islands

    def _len(t):
        return math.hypot(float(t.end.x_mm) - float(t.start.x_mm),
                          float(t.end.y_mm) - float(t.start.y_mm))

    def _term_polys(net):
        polys = []
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                try:
                    g = pad_copper_polygon(pad)
                except Exception:
                    continue
                if g is not None and not g.is_empty:
                    polys.append(g)
        for v in getattr(model, "vias", ()):
            if getattr(v, "net_name", None) != net:
                continue
            try:
                pos = v.position
                polys.append(Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                    float(v.size_mm) / 2.0))
            except (TypeError, ValueError, AttributeError):
                continue
        return polys

    def _touches_terminal(t, polys):
        for e in ((float(t.start.x_mm), float(t.start.y_mm)),
                  (float(t.end.x_mm), float(t.end.y_mm))):
            p = Point(*e)
            for g in polys:
                try:
                    if g.distance(p) <= _CONTACT_EPS_MM:
                        return True
                except Exception:
                    continue
        return False

    def _endpoint_shared(pt: Tuple[float, float], net: str,
                         excluded: set) -> bool:
        """True if ``pt`` coincides with another track/arc endpoint of net
        (within contact epsilon), excluding tracks/arcs in ``excluded``."""
        px, py = pt
        for tr in getattr(model, "tracks", ()):
            if getattr(tr, "net_name", None) != net:
                continue
            if id(tr) in excluded:
                continue
            if (math.hypot(px - float(tr.start.x_mm),
                           py - float(tr.start.y_mm)) <= _CONTACT_EPS_MM or
                    math.hypot(px - float(tr.end.x_mm),
                               py - float(tr.end.y_mm)) <= _CONTACT_EPS_MM):
                return True
        for ar in getattr(model, "arcs", ()):
            if getattr(ar, "net_name", None) != net:
                continue
            if id(ar) in excluded:
                continue
            if (math.hypot(px - float(ar.start.x_mm),
                           py - float(ar.start.y_mm)) <= _CONTACT_EPS_MM or
                    math.hypot(px - float(ar.end.x_mm),
                               py - float(ar.end.y_mm)) <= _CONTACT_EPS_MM):
                return True
        return False

    changed: List[str] = []
    saved = 0.0
    for net in sorted(n or "" for n in nets):
        if not net:
            continue
        try:
            if (is_ground_net(net)
                    or is_power_net_effective(net, tuple(extra_power or ()))):
                continue
        except Exception:
            pass
        all_net_tracks = [t for t in getattr(model, "tracks", ())
                          if getattr(t, "net_name", None) == net]
        short = [t for t in all_net_tracks if _len(t) < _STUB_MAX_MM]
        if not short:
            continue
        try:
            base = len(net_copper_islands(model, net))
        except Exception:
            continue
        if base == 0:
            continue
        polys = _term_polys(net)
        drop_ids: set = set()
        for t in sorted(short, key=_len):
            if _touches_terminal(t, polys):
                continue  # pad/via connector, not a dead spur: keep
            s = (float(t.start.x_mm), float(t.start.y_mm))
            e = (float(t.end.x_mm), float(t.end.y_mm))
            excluded = drop_ids | {id(t)}
            if _endpoint_shared(s, net, excluded) and _endpoint_shared(e, net,
                                                                       excluded):
                continue  # both ends terminated: removing t would create gaps
            keep = [x for x in all_net_tracks
                    if id(x) not in drop_ids and id(x) != id(t)]
            trial = replace(
                model,
                tracks=tuple([x for x in model.tracks
                              if getattr(x, "net_name", None) != net] + keep))
            try:
                if len(net_copper_islands(trial, net)) == base:
                    drop_ids.add(id(t))
                    saved += _len(t)
            except Exception:
                continue
        if not drop_ids:
            continue
        kept_tracks = [t for t in all_net_tracks if id(t) not in drop_ids]
        kept_arcs = [a for a in getattr(model, "arcs", ())
                     if getattr(a, "net_name", None) == net]
        kept_vias = [v for v in getattr(model, "vias", ())
                     if getattr(v, "net_name", None) == net]
        o_t, o_a, o_v = [], [], []
        for t in kept_tracks:
            try:
                o_t.append(_OutTrack(
                    start=(float(t.start.x_mm), float(t.start.y_mm)),
                    end=(float(t.end.x_mm), float(t.end.y_mm)),
                    width_mm=float(t.width_mm), layer=str(t.layer),
                    net_name=str(t.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        for a in kept_arcs:
            try:
                o_a.append(_OutArc(
                    start=(float(a.start.x_mm), float(a.start.y_mm)),
                    mid=(float(a.mid.x_mm), float(a.mid.y_mm)),
                    end=(float(a.end.x_mm), float(a.end.y_mm)),
                    width_mm=float(a.width_mm), layer=str(a.layer),
                    net_name=str(a.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        for v in kept_vias:
            try:
                pos = v.position
                o_v.append(_OutVia(
                    position=(float(pos.x_mm), float(pos.y_mm)),
                    size_mm=float(v.size_mm),
                    drill_mm=float(getattr(v, "drill_mm", 0.0) or 0.0),
                    layers=tuple(getattr(v, "layers", ()) or ()),
                    net_name=str(v.net_name)))
            except (TypeError, ValueError, AttributeError):
                continue
        tree = apply_routes_to_tree(
            rip_up_nets(tree, {net}, set()), o_t, o_v, o_a)
        model = board_model(tree)
        changed.append(net)
    return tree, changed, round(saved, 3)


_THt_SNAP_MM = 0.15        # a through-hole already has net copper within
#                             this of its center — it reads as landed in the
#                             barrel, so no feed is added. Below the pad
#                             radius on every THT here, so it stays inside
#                             the copper; only genuinely short terminals
#                             (relief orphans stopping at the boundary) get
#                             driven to center.
_THt_ATTACH_MAX_MM = 0.6   # a terminal leg's free end counts as belonging
#                             to a THT pad only when it is at most this far
#                             from the pad copper; farther means the copper
#                             never reached the pad (a split the audit owns,
#                             not something to fake with a feed).
_GRAZE_BAND_MM = 0.8       # an endpoint the dangling audit (ADR 0032) flags
#                             stops at most this far from the copper it was
#                             routed to reach — a pad, a via, or a same-net
#                             joint — so it is a grid-quantization graze worth
#                             closing with a feed, not a genuine air gap.
_JOINT_CENTER_TOL_MM = 0.02  # a THT landing within this of the pad center
#                             reads as aligned; the joint census counts landings
#                             farther off as remaining (report-only).
_JOINT_SNAP_MM = 0.15      # sub-grid nudge (ADR-0039): two same-net track
#                             ends on one layer closer than this but not
#                             coincident coalesce onto a single vertex, so
#                             near-touching copper ships a real node instead
#                             of a sub-cell overlap.


def attach_tht_terminals_to_center(tree, params, model, nets, extra_power=()):
    """Drive through-hole terminals to their pad center (ADR-0028).

    The base router ends a net's copper at the pad center (the plated
    barrel); relief, which displaces copper along a vector, can leave a
    terminal leg stopping at the pad *boundary* — a THT feed that only
    grazes the annulus and overlaps by the trace half-width. Electrically
    that is a connection, but it looks and reads like a pin that was
    missed, and a Gerber-independent solid join is what we want for a
    through-hole. This terminal stage adds a short radial feed from every
    same-net free endpoint that is attached to the pad but short of the
    barrel into the pad's center, on that endpoint's layer.

    Scope is deliberate: only pads ``is_through_hole`` (a plated barrel
    has a true center to land on; SMD/edge pads keep their copper-only
    attachment), only free endpoints already attached to the pad (within
    ``_THt_ATTACH_MAX_MM`` of its copper) but short of the barrel, and
    never for a pad the net's copper never reached (that is a split,
    the audit's job). The feed overlaps the net's own pad copper, so it
    can neither split nor short the board. Returns ``(tree, changed,
    added)``.
    """
    import math

    from shapely.geometry import Point

    from ..board_model import board_model
    from ..board_model.copper import pad_copper_polygon
    from .verify import _CONTACT_EPS_MM

    added_total = 0
    changed: List[str] = []
    out_extra: List[object] = []   # new feed tracks (net, layer, coords)
    for net in sorted(n or "" for n in nets):
        if not net:
            continue
        # Own THT pads: center + copper polygon.
        ht_pads = []
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                if not getattr(pad, "is_through_hole", False):
                    continue
                try:
                    poly = pad_copper_polygon(pad)
                except Exception:
                    continue
                if poly is None or poly.is_empty:
                    continue
                ht_pads.append((float(pad.position.x_mm),
                                float(pad.position.y_mm), poly))
        if not ht_pads:
            continue
        # Net free endpoints with layer + width (tracks both ends, arcs tips).
        ends: List[tuple] = []   # (x, y, layer, width)
        for t in getattr(model, "tracks", ()):
            if getattr(t, "net_name", None) != net:
                continue
            w = float(t.width_mm)
            lay = str(t.layer)
            ends.append((float(t.start.x_mm), float(t.start.y_mm), lay, w))
            ends.append((float(t.end.x_mm), float(t.end.y_mm), lay, w))
        for a in getattr(model, "arcs", ()):
            if getattr(a, "net_name", None) != net:
                continue
            w = float(a.width_mm)
            lay = str(a.layer)
            for ep in ((a.start.x_mm, a.start.y_mm), (a.end.x_mm, a.end.y_mm)):
                ends.append((float(ep[0]), float(ep[1]), lay, w))
        if not ends:
            continue
        used: set = set()
        for cx, cy, poly in ht_pads:
            # Every free leg attached to THIS pad but short of the barrel
            # gets a radial feed to the center (ADR-0035): a pad can carry
            # legs on several layers, or two on one, and feeding only the
            # nearest leaves the others reading as a missed pin -- copper
            # that stops inside the pad or grazes its boundary without
            # reaching the barrel. Chain-internal joints are already
            # connected through the chain, so they are not terminals.
            # Nearest-first keeps the order deterministic; `used` still
            # stops one endpoint feeding two pads.
            cands: List[tuple] = []
            for i, (x, y, lay, w) in enumerate(ends):
                if any(j != i
                       and math.hypot(x - ends[j][0], y - ends[j][1])
                       <= _CONTACT_EPS_MM
                       for j in range(len(ends))):
                    continue   # chain-internal joint, not a free terminal
                try:
                    d_pad = poly.distance(Point(x, y))
                except Exception:
                    continue
                if d_pad > _THt_ATTACH_MAX_MM:
                    continue   # copper never reached this pad: a split, not ours
                d_c = math.hypot(x - cx, y - cy)
                if d_c <= _THt_SNAP_MM:
                    continue   # this leg already lands in the barrel: nothing to add
                cands.append((d_c, x, y, lay, w))
            for _d, ex, ey, lay, w in sorted(cands):
                key = (round(ex, 4), round(ey, 4), lay)
                if key in used:
                    continue
                used.add(key)
                out_extra.append(_OutTrack(
                    start=(ex, ey), end=(cx, cy),
                    width_mm=w, layer=lay, net_name=net))
                added_total += 1
                if net not in changed:
                    changed.append(net)
    if not out_extra:
        return tree, [], 0
    tree = apply_routes_to_tree(rip_up_nets(tree, set(), set()),
                                out_extra, [], [])
    return tree, changed, added_total


def close_terminal_gaps(tree, params, model, nets, extra_power=()):
    """Close graze-level dangling endpoints on the final copper (terminal).

    The dangling audit (ADR 0032) flags track/arc endpoints that land on
    neither own terminal copper nor a shared same-net joint. Most are grid
    quantization grazes: a leg stopping a fraction of a cell short of the
    pad, via, or joint it was routed to reach. This terminal pass adds a
    short feed from each such endpoint into its terminal — the same
    additive mechanism as :func:`attach_tht_terminals_to_center`, extended
    past THT to SMD pads and via discs, and past pads to same-net joint
    voids. Unlike the THT stage, one feed per leg is allowed (Karl, 2026-12-14):
    a pad carrying two graze legs gets both fed. Every feed overlaps the
    net's own copper, so it can neither split nor short the board. Returns
    ``(tree, changed, added)``.
    """
    import math

    from shapely.geometry import Point
    from shapely.ops import nearest_points

    from ..board_model.copper import pad_copper_polygon
    from .verify import _CONTACT_EPS_MM

    added_total = 0
    changed: List[str] = []
    out_extra: List[object] = []
    for net in sorted(n or "" for n in nets):
        if not net:
            continue
        # Own terminal polygons: every pad (SMD + THT) and every via disc.
        terms: List[object] = []
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                try:
                    poly = pad_copper_polygon(pad)
                except Exception:
                    continue
                if poly is None or poly.is_empty:
                    continue
                terms.append(poly)
        for v in getattr(model, "vias", ()):
            if getattr(v, "net_name", None) != net:
                continue
            try:
                pos = v.position
                terms.append(Point(float(pos.x_mm), float(pos.y_mm)).buffer(
                    float(v.size_mm) / 2.0))
            except (TypeError, ValueError, AttributeError):
                continue
        # Net endpoints with layer + width (tracks both ends, arc tips).
        ends: List[tuple] = []   # (x, y, lay, w)
        for t in getattr(model, "tracks", ()):
            if getattr(t, "net_name", None) != net:
                continue
            w = float(t.width_mm)
            lay = str(t.layer)
            ends.append((float(t.start.x_mm), float(t.start.y_mm), lay, w))
            ends.append((float(t.end.x_mm), float(t.end.y_mm), lay, w))
        for a in getattr(model, "arcs", ()):
            if getattr(a, "net_name", None) != net:
                continue
            w = float(a.width_mm)
            lay = str(a.layer)
            for ep in ((a.start.x_mm, a.start.y_mm),
                       (a.end.x_mm, a.end.y_mm)):
                ends.append((float(ep[0]), float(ep[1]), lay, w))
        if not ends:
            continue
        eps = _CONTACT_EPS_MM
        fed: set = set()   # endpoint indices that already received a bridge
        for i, (x, y, lay, w) in enumerate(ends):
            p = Point(x, y)
            # Already terminated on own copper, or sharing a joint with
            # another same-net endpoint? Not a graze — leave it alone.
            if any(g.distance(p) <= eps for g in terms):
                continue
            if any(j != i
                   and math.hypot(x - ends[j][0], y - ends[j][1]) <= eps
                   for j in range(len(ends))):
                continue
            # A graze: feed it to the nearest terminal it was routed to
            # reach, within the band; else bridge the nearest joint void.
            best_term = None   # (d, poly)
            for poly in terms:
                try:
                    d = float(poly.distance(p))
                except Exception:
                    continue
                if d > _GRAZE_BAND_MM:
                    continue
                if best_term is None or d < best_term[0]:
                    best_term = (d, poly)
            if best_term is not None:
                _d, poly = best_term
                # Target: nearest pad point pushed strictly inside (groom's
                # construction), not a center — ADR 0028 rejected SMD
                # centers, and a via disc's "inside" is its own center.
                try:
                    _pa, pb = nearest_points(p, poly)
                    bx, by = float(pb.x), float(pb.y)
                    cx, cy = float(poly.centroid.x), float(poly.centroid.y)
                    dx, dy = cx - bx, cy - by
                    n = math.hypot(dx, dy)
                    if n <= 1e-12:
                        continue
                    step = w / 2.0 + 0.1
                    qx, qy = bx + dx / n * step, by + dy / n * step
                    qpt = Point(qx, qy)
                    if not bool(poly.contains(qpt)):
                        continue
                    out_extra.append(_OutTrack(
                        start=(x, y), end=(qx, qy),
                        width_mm=w, layer=lay, net_name=net))
                    added_total += 1
                    if net not in changed:
                        changed.append(net)
                except Exception:
                    continue
                continue
            # No terminal in reach: bridge a joint void to the nearest
            # same-net endpoint so the leg stops reading as a miss.
            best_joint = None   # (d, x2, y2)
            for j in range(len(ends)):
                if j == i or j in fed:
                    continue
                x2, y2 = ends[j][0], ends[j][1]
                d = math.hypot(x - x2, y - y2)
                if d <= eps or d > _GRAZE_BAND_MM:
                    continue
                if best_joint is None or d < best_joint[0]:
                    best_joint = (d, x2, y2)
            if best_joint is not None:
                _d, x2, y2 = best_joint
                out_extra.append(_OutTrack(
                    start=(x, y), end=(x2, y2),
                    width_mm=w, layer=lay, net_name=net))
                added_total += 1
                fed.add(i)
                if net not in changed:
                    changed.append(net)
    if not out_extra:
        return tree, [], 0
    tree = apply_routes_to_tree(rip_up_nets(tree, set(), set()),
                                out_extra, [], [])
    return tree, changed, added_total


def apply_straight_merges(tree, params, model, nets, extra_power=()):
    """Collapse grid-quantized straightaways into long chords (terminal).

    The router + smoother leave a straight run as a ladder of grid-cell
    chords drifting fractions of a cell and meeting at sub-width voids
    (round caps overlap, centers do not touch — electrically one wire).
    :func:`merge_straight_tracks` chains endpoint-sharing chords on the
    same layer/net/width into a single chord, bridging those voids. This
    runs on the FINAL copper, after trim/prune/attach, so no shaping
    stage re-splits the result (the emission-point merge was undone by
    polish/lift/trim).

    A merged chord adds the drift sliver plus any bridged void: copper,
    so it commits only audit-clean copper (ADR 0003/0022). Each merged
    net is kept only if its copper stays short-free, single-island, and
    its spark margins clear ``shove_pressure_mm`` on the emitted tree; a
    net that would squeeze reverts to its unmerged ladder. Arc endpoints
    are merge barriers, so a fillet that sweeps a pad keeps its entry/exit
    legs distinct for the trim (which already ran). Returns ``(tree,
    changed_nets, added_mm)``.
    """
    import math

    from collections import defaultdict

    from ..board_model import board_model
    from .output import merge_straight_tracks
    from .shove_measure import measure_spark
    from .verify import net_copper_islands, net_shorts

    tracks = [
        _OutTrack(start=(t.start.x_mm, t.start.y_mm),
                  end=(t.end.x_mm, t.end.y_mm), width_mm=float(t.width_mm),
                  layer=str(t.layer), net_name=str(t.net_name))
        for t in getattr(model, "tracks", ())
    ]
    if len(tracks) < 2:
        return tree, [], 0.0
    merged = merge_straight_tracks(tracks, getattr(model, "arcs", ()))
    if len(merged) >= len(tracks):
        return tree, [], 0.0

    m_by_net: dict = defaultdict(list)
    o_by_net: dict = defaultdict(list)
    for t in merged:
        m_by_net[t.net_name].append(t)
    for t in tracks:
        o_by_net[t.net_name].append(t)
    merged_nets = {n for n in m_by_net if len(m_by_net[n]) < len(o_by_net[n])}
    if not merged_nets:
        return tree, [], 0.0

    rule = float(getattr(params, "shove_pressure_mm", 0.5) or 0.5)
    cand = apply_routes_to_tree(rip_up_nets(tree, set(), set()), merged,
                                [], list(getattr(model, "arcs", ())))
    cmodel = board_model(cand)
    clean_nets = set()
    for net in merged_nets:
        if measure_spark(cmodel, net, clearance_mm=rule)["n_pressured"]:
            continue
        if net_shorts(cmodel, net):
            continue
        if len(net_copper_islands(cmodel, net)) != 1:
            continue
        clean_nets.add(net)

    chosen: List[_OutTrack] = []
    keep_arcs, keep_vias = [], []
    for net in clean_nets:
        chosen.extend(m_by_net[net])
    for a in getattr(model, "arcs", ()):
        if str(a.net_name) in clean_nets:
            keep_arcs.append(a)
    for v in getattr(model, "vias", ()):
        if str(v.net_name) in clean_nets:
            # Model vias carry Point positions; the emit boundary consumes
            # output copper (the model_copper_for_nets shape).
            keep_vias.append(_OutVia(
                position=(float(v.position.x_mm), float(v.position.y_mm)),
                size_mm=float(v.size_mm),
                drill_mm=float(getattr(v, "drill_mm", 0.0) or 0.0),
                layers=tuple(getattr(v, "layers", ()) or ()),
                net_name=str(v.net_name)))
    if not clean_nets:
        return tree, [], 0.0
    old_len = sum(len(o_by_net[n]) for n in clean_nets)
    if len(chosen) >= old_len:
        return tree, [], 0.0   # no net actually collapsed

    out_tree = apply_routes_to_tree(
        rip_up_nets(tree, clean_nets, set()),
        chosen, keep_vias, keep_arcs)
    changed = sorted(clean_nets)
    added = sum(math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])
                for t in chosen) \
        - sum(math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])
              for n in clean_nets for t in o_by_net[n])
    return out_tree, changed, round(added, 3)


def align_copper_joints(tree, params, model, nets, extra_power=()):
    """Joint hygiene on the final copper (ADR-0039): every same-net joint
    ships as a real graph node.

    Three terminal defects, fixed after every shaping/merge stage so
    nothing downstream re-splits or re-merges the result:

    1. Rests — a track or arc tip lying strictly inside another same-net,
       same-layer track's span is copper contact without a node (the span
       was chained through the tip). The spanned track splits at the tip:
       copper-identical, node-clean. A tip the shaper left off the
       centerline but still within copper overlap of the span (a near-miss
       rest) splits the span at the tip's projection and drives the tip
       onto it, gated like every other move.

    2. Off-center THT landings — a track end landing inside a through-hole
       pad's copper but not at its center is driven to the exact pad
       center, cluster-coherent: every end of the proximity cluster on
       that pad moves together, so the pad's legs coalesce onto the
       barrel. Clusters are skipped when an arc tip is coincident with a
       member (arcs never move) or when the pad already carries a
       centered end on the member's layer (the terminal-attach stage owns
       that landing; moving more ends there would only duplicate the
       feed's copper).

    3. Sub-grid unaligned ends — same-net, same-layer track ends closer
       than ``_JOINT_SNAP_MM`` but not coincident coalesce onto one
       vertex (the cluster's deterministic representative), so
       near-touching copper ships a shared node instead of a sub-cell
       overlap. Clusters anchored by a coincident arc tip are skipped.

    Every changed net is audited before it ships — short-free, no new
    copper islands, and a *delta* gate on the net's own state: the move
    may not increase sub-clearance pressure, island count, or outline
    overhang relative to the input copper (the board's pre-existing
    splits and tight margins are its accepted state; a new squeeze is
    this step's failure), so a dirty net keeps its input copper. The
    assembled tree is re-audited the same way, since per-net probes
    cannot see changed nets interacting. The pass never fails the route.
    Returns ``(tree, changed, report)``; the report is the joint census
    (operations shipped + what remains unaligned, report-only).
    """
    import math
    from collections import defaultdict

    from shapely.geometry import Point

    from ..board_model import board_model
    from ..board_model.copper import pad_copper_polygon
    from .shove_measure import measure_spark
    from .verify import (_CONTACT_EPS_MM, _audit_board_edge_overhang,
                         _net_dangling_ends, net_copper_islands,
                         net_shorts)

    snap_max = _JOINT_SNAP_MM
    center_tol = _JOINT_CENTER_TOL_MM
    from collections import Counter
    # The ship clearance rule (RoutingParams.clearance_mm), not the
    # shove-planning knob: a joint move must not tighten the board
    # below its routing clearance, whatever pressure the board already
    # carries legally.
    rule = float(getattr(params, "clearance_mm", 0.21) or 0.21)

    # Per-net copper as output tracks; arcs and vias stay untouched
    # originals that ride along on every rip-and-splice.
    net_tracks = defaultdict(list)
    for t in getattr(model, "tracks", ()):
        net = str(t.net_name or "")
        if not net:
            continue
        net_tracks[net].append(_OutTrack(
            start=(float(t.start.x_mm), float(t.start.y_mm)),
            end=(float(t.end.x_mm), float(t.end.y_mm)),
            width_mm=float(t.width_mm), layer=str(t.layer), net_name=net))
    arcs_by_net = defaultdict(list)
    for a in getattr(model, "arcs", ()):
        arcs_by_net[str(a.net_name or "")].append(a)
    vias_by_net = defaultdict(list)
    for v in getattr(model, "vias", ()):
        net = str(v.net_name or "")
        if not net:
            continue
        # _emit_tree subscripts position as a tuple; the model's is a
        # Point — convert exactly like model_copper_for_nets.
        try:
            pos = v.position
            vias_by_net[net].append(_OutVia(
                position=(float(pos.x_mm), float(pos.y_mm)),
                size_mm=float(v.size_mm),
                drill_mm=float(getattr(v, "drill_mm", 0.0) or 0.0),
                layers=tuple(getattr(v, "layers", ()) or ()),
                net_name=net))
        except (TypeError, ValueError, AttributeError):
            continue

    # Delta gate: a candidate ships only when the move left the net's own
    # state at least as good as the input copper. Shorts are absolute (a
    # moved end may never short); island count, spark pressure count and
    # outline overhang are deltas — the board's pre-existing splits,
    # pressure and edge state are its accepted state (poured GND counts
    # as many track islands; a rail legally rides at 0.209mm), and this
    # step may not add to any of them. The spark delta only applies to
    # nets whose ends actually moved: a copper-identical rest split
    # cannot squeeze, and resampling a split run can flip the pressured
    # count by one — noise, not a squeeze. Input-side measurements are
    # cached per net and shared by the probe and assembled phases. An
    # unmeasurable net fails closed.
    orig_edge_gate = {}
    orig_spark_gate = {}
    orig_isl_gate = {}

    def _gate_dirty(cmodel, net, use_spark=True):
        o_edge = orig_edge_gate.get(net)
        if o_edge is None:
            try:
                o_edge = _audit_board_edge_overhang(model, {net})
            except Exception:
                return True
            orig_edge_gate[net] = o_edge
        if net_shorts(cmodel, net):
            return True
        o_isl = orig_isl_gate.get(net)
        if o_isl is None:
            try:
                o_isl = len(net_copper_islands(model, net))
            except Exception:
                return True
            orig_isl_gate[net] = o_isl
        try:
            if len(net_copper_islands(cmodel, net)) > o_isl:
                return True
            if use_spark:
                o_spark = orig_spark_gate.get(net)
                if o_spark is None:
                    o_spark = measure_spark(model, net, clearance_mm=rule)
                    orig_spark_gate[net] = o_spark
                c_spark = measure_spark(cmodel, net, clearance_mm=rule)
                if c_spark["n_pressured"] > o_spark["n_pressured"]:
                    return True
            c_edge = _audit_board_edge_overhang(cmodel, {net})
            o_worst = float((o_edge or {}).get(net, {}).get("worst_mm", 0.0))
            c_worst = float((c_edge or {}).get(net, {}).get("worst_mm", 0.0))
            return c_worst > o_worst + 1e-9
        except Exception:
            return True

    report = {"splits": 0, "driven": 0, "snapped": 0, "dropped": 0,
              "arc_cuts": 0, "tip_snaps": 0,
              "rejected": [], "rests_remaining": 0,
              "tht_off_center_remaining": 0, "smd_off_center": 0,
              "near_pairs_remaining": 0}
    replacement = {}       # net -> List[_OutTrack]
    arcs_replacement = {}  # net -> cut arcs (ADR-0043)
    net_ops = {}        # net -> (splits, driven, snapped, dropped, cuts, snaps)
    net_moved = {}      # net -> bool (ends moved: spark delta applies)

    for net in sorted(n for n in nets if n):
        tracks = net_tracks.get(net)
        if not tracks:
            continue
        # (0) Arc-tip contacts (ADR-0043): a track tip riding a same-net
        # arc's centerline is copper contact without a node — cut the arc
        # at the projection so the tip's contact ships as a real vertex.
        arcs_in = arcs_by_net.get(net, ())
        arcs_net = cut_arcs_at_tip_contacts(tracks, arcs_in)
        n_cuts = len(arcs_net) - len(arcs_in)
        tips_net = defaultdict(list)   # (net, layer) -> [(x, y)]
        for a in arcs_net:
            lay = str(a.layer)
            tips_net[(net, lay)].append(
                (float(a.start[0]), float(a.start[1])))
            tips_net[(net, lay)].append(
                (float(a.end[0]), float(a.end[1])))
        # (1) Rests: split spanned tracks at interior tips (copper-identical).
        split = split_tracks_at_contacts(tracks, arcs_net)
        n_splits = max(0, len(split) - len(tracks))

        # Ends with (track index, slot); proximity clusters per layer.
        ends = []
        for i, t in enumerate(split):
            ends.append((t.start[0], t.start[1], t.layer, i, 0))
            ends.append((t.end[0], t.end[1], t.layer, i, 1))
        n_ends = len(ends)
        parent = list(range(n_ends))

        def _find(a, _p=parent):
            while _p[a] != a:
                _p[a] = _p[_p[a]]
                a = _p[a]
            return a

        for i in range(n_ends):
            xi, yi, li = ends[i][0], ends[i][1], ends[i][2]
            for j in range(i + 1, n_ends):
                if ends[j][2] != li:
                    continue
                if math.hypot(xi - ends[j][0], yi - ends[j][1]) <= snap_max:
                    ri, rj = _find(i), _find(j)
                    if ri != rj:
                        parent[max(ri, rj)] = min(ri, rj)
        clusters = defaultdict(list)
        for i in range(n_ends):
            clusters[_find(i)].append(i)

        moves = {}   # (track_idx, slot) -> (x, y)
        n_driven = n_snapped = 0
        driven_roots = set()

        # Own THT pads with copper polygons.
        ht_pads = []
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                if not getattr(pad, "is_through_hole", False):
                    continue
                try:
                    poly = pad_copper_polygon(pad)
                except Exception:
                    continue
                if poly is None or poly.is_empty:
                    continue
                ht_pads.append((float(pad.position.x_mm),
                                float(pad.position.y_mm), poly))

        def _arc_anchored(members, layer, tips):
            for (x, y, _l, _i, _s) in members:
                for (ax, ay) in tips.get((net, layer), ()):
                    if math.hypot(x - ax, y - ay) <= _CONTACT_EPS_MM:
                        return True
            return False

        # (2) THT center-drive: every cluster fully landing on one pad's
        # copper, unanchored by an arc tip and not already fed there,
        # moves to the exact center together.
        for cx, cy, poly in ht_pads:
            on_pad = []
            for idx in range(n_ends):
                try:
                    if poly.distance(Point(ends[idx][0], ends[idx][1])) <= 1e-3:
                        on_pad.append(idx)
                except Exception:
                    continue
            if not on_pad:
                continue
            by_root = defaultdict(list)
            for idx in on_pad:
                by_root[_find(idx)].append(idx)
            for root, members in sorted(by_root.items()):
                if root in driven_roots:
                    continue
                # Cluster-coherent: every end of the cluster must land on
                # this pad (a member off the pad means the cluster is a
                # pad-to-copper joint, not a landing).
                if any(_find(k) == root and k not in members
                       for k in range(n_ends)):
                    continue
                layer = ends[members[0]][2]
                if _arc_anchored([ends[i] for i in members], layer,
                                 tips_net):
                    continue
                # Feed guard: a centered end already on this layer means
                # the attach stage owns this landing.
                if any(k not in members and ends[k][2] == layer
                       and math.hypot(ends[k][0] - cx, ends[k][1] - cy)
                       <= 1e-6
                       for k in range(n_ends)):
                    continue
                moved = False
                for idx in members:
                    x, y = ends[idx][0], ends[idx][1]
                    if math.hypot(x - cx, y - cy) > 1e-6:
                        moves[(ends[idx][3], ends[idx][4])] = (cx, cy)
                        moved = True
                if moved:
                    n_driven += 1
                    driven_roots.add(root)

        # (3) Sub-grid snap: clusters with more than one distinct position
        # coalesce onto their deterministic representative.
        for root, members in sorted(clusters.items()):
            if root in driven_roots:
                continue
            positions = {(round(ends[i][0], 4), round(ends[i][1], 4))
                         for i in members}
            if len(positions) < 2:
                continue   # coincident already: a node, nothing to do
            layer = ends[members[0]][2]
            if _arc_anchored([ends[i] for i in members], layer, tips_net):
                continue   # an arc tip anchors the cluster: it never moves
            rep = min(positions)
            # Star-only: every member must already sit within the snap
            # band of the representative. A chained cluster (A-B 0.14,
            # B-C 0.14) would move an end farther than a sub-grid nudge
            # allows — that is fan collapse, deliberately out of scope.
            if any(math.hypot(ends[i][0] - rep[0], ends[i][1] - rep[1])
                   > snap_max + 1e-9 for i in members):
                continue
            for idx in members:
                if (round(ends[idx][0], 4), round(ends[idx][1], 4)) != rep:
                    moves[(ends[idx][3], ends[idx][4])] = rep
                    n_snapped += 1

        # (3.5) Dangling-tip snap (ADR-0043): a free tip — sharing no
        # vertex and landing on no own-terminal copper — that already
        # overlaps same-net copper at a shared vertex retargets onto it,
        # formalizing an existing contact as a real node. A free tip with
        # no shared vertex in reach but overlapping a same-net span's
        # interior ((3.6) near-miss rest) splits that span at the tip's
        # projection — copper-identical — and is driven onto it, so the
        # contact ships as a node instead of a dangling stub. Only tips
        # that would otherwise dangle move; arcs never move; the per-net
        # gate requires the dangling set to shrink strictly.
        n_tip_snaps = 0
        rest_splits = {}   # spanned track idx -> rounded projection vertex
        ends_all = []   # (x, y, layer, move_slot, width, own_other)
        for i, t in enumerate(split):
            s_ = moves.get((i, 0), t.start)
            e_ = moves.get((i, 1), t.end)
            ends_all.append((s_[0], s_[1], t.layer, (i, 0), t.width_mm, e_))
            ends_all.append((e_[0], e_[1], t.layer, (i, 1), t.width_mm, s_))
        for a in arcs_net:
            ends_all.append((float(a.start[0]), float(a.start[1]),
                             str(a.layer), None, float(a.width_mm), None))
            ends_all.append((float(a.end[0]), float(a.end[1]),
                             str(a.layer), None, float(a.width_mm), None))
        pos_count = Counter((round(x, 3), round(y, 3), lay)
                            for x, y, lay, _slot, _w, _own in ends_all)
        verts = {}   # (x, y, layer) -> (x, y, width) of a shared vertex
        for x, y, lay, _slot, w, _own in ends_all:
            key = (round(x, 3), round(y, 3), lay)
            if pos_count[key] >= 2 and key not in verts:
                verts[key] = (x, y, float(w))
        term_polys = []
        for fp in getattr(model, "footprints", ()):
            for pad in fp.pads:
                if getattr(pad, "net_name", None) != net:
                    continue
                try:
                    g = pad_copper_polygon(pad)
                except Exception:
                    continue
                if g is not None and not g.is_empty:
                    term_polys.append(g)
        for v in vias_by_net.get(net, ()):
            try:
                term_polys.append(
                    Point(v.position[0], v.position[1]).buffer(
                        float(v.size_mm) / 2.0))
            except Exception:
                continue
        for x, y, lay, slot, w, own in ends_all:
            if slot is None:
                continue   # arcs never move
            if pos_count[(round(x, 3), round(y, 3), lay)] >= 2:
                continue   # already a shared vertex: not dangling
            p = Point(x, y)
            if any(g.distance(p) <= _CONTACT_EPS_MM for g in term_polys):
                continue   # terminated on own copper: not dangling
            best = None
            for key, (vx, vy, vw) in verts.items():
                if key[2] != lay:
                    continue
                if own is not None and (round(vx, 3), round(vy, 3)) \
                        == (round(own[0], 3), round(own[1], 3)):
                    continue   # snapping onto the track's own other end
                               # only collapses it — pruning owns drops
                d = math.hypot(x - vx, y - vy)
                if d > (w + vw) / 2.0 + 1e-9:
                    continue   # copper does not overlap at the vertex
                if best is None or d < best[0]:
                    best = (d, vx, vy)
            if best is not None:
                moves[slot] = (round(best[1], 3), round(best[2], 3))
                n_tip_snaps += 1
                continue
            # (3.6) Near-miss rest: no shared vertex in reach, but this
            # free tip overlaps a same-net span's interior — copper in
            # contact, yet the span was chained through the tip so no node
            # exists and _net_dangling_ends reads the tip as a stub. Split
            # the span at the tip's projection (copper-identical) and drive
            # the tip onto it. A sliver guard keeps both halves real; one
            # rest per span. In-flux spans ARE valid targets: the
            # projection uses the span's post-move ends (see below), and
            # the rebuild applies moves and splits together, so the driven
            # tip lands exactly on the shipped chord.
            # Near-joint guard: a tip within the snap band of another
            # same-net endpoint is a sub-grid/joint configuration the
            # coalesce passes own (or deliberately leave) — (3.6) is for
            # true rests far from any joint, so skip and never
            # double-process a near-joint tip.
            if any(e[2] == lay and e[3] != slot
                   and math.hypot(e[0] - x, e[1] - y) <= snap_max
                   for e in ends_all):
                continue
            tip_i = slot[0]
            best_rest = None   # (dev, j, px, py)
            for j, st in enumerate(split):
                if j == tip_i or j in rest_splits:
                    continue
                if st.layer != lay:
                    continue
                # Project onto the span's POST-MOVE geometry: the coalesce
                # and THT-drive sub-passes of this same pass may have moved
                # the span's ends already (s40: straight_merge built a rest
                # whose target chord coalesce then nudged 0.14/0.10 mm — a
                # raw-geometry projection would drive the tip onto a point
                # off the moved chord, contact inexact, still dangling).
                sa = moves.get((j, 0), st.start)
                ea = moves.get((j, 1), st.end)
                ax, ay = sa[0], sa[1]
                bx, by = ea[0], ea[1]
                span2 = (bx - ax) ** 2 + (by - ay) ** 2
                if span2 < 1e-12:
                    continue
                u = ((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / span2
                if u <= 0.0 or u >= 1.0:
                    continue   # projection lands on an end: a joint
                span_len = math.sqrt(span2)
                if u * span_len < 0.05 or (1.0 - u) * span_len < 0.05:
                    continue   # sliver guard: both halves stay real
                px = ax + u * (bx - ax)
                py = ay + u * (by - ay)
                dev = math.hypot(x - px, y - py)
                if dev > (w + st.width_mm) / 2.0 + 1e-9:
                    continue   # copper does not overlap the span
                if best_rest is None or dev < best_rest[0]:
                    best_rest = (dev, j, px, py)
            if best_rest is not None:
                _dev, j, px, py = best_rest
                pr = (round(px, 3), round(py, 3))
                moves[slot] = pr
                rest_splits[j] = pr
                n_tip_snaps += 1

        # Rebuild: apply moves, split near-miss-rest spans at the vertex
        # their driven tip landed on, drop tracks collapsed to a point.
        new_tracks = []
        n_dropped = 0
        for i, t in enumerate(split):
            s = moves.get((i, 0), t.start)
            e = moves.get((i, 1), t.end)
            if i in rest_splits:
                px, py = rest_splits[i]
                # Two collinear halves sharing the rounded vertex the tip
                # was driven onto — exact contact, real node.
                for a, b in ((s, (px, py)), ((px, py), e)):
                    if (round(a[0], 3), round(a[1], 3)) == (round(b[0], 3),
                                                            round(b[1], 3)):
                        n_dropped += 1
                        continue
                    new_tracks.append(_OutTrack(
                        start=a, end=b, width_mm=t.width_mm,
                        layer=t.layer, net_name=net))
                continue
            if (round(s[0], 3), round(s[1], 3)) == (round(e[0], 3),
                                                    round(e[1], 3)):
                n_dropped += 1
                continue
            new_tracks.append(_OutTrack(start=s, end=e, width_mm=t.width_mm,
                                        layer=t.layer, net_name=net))
        if not moves and not n_dropped and not n_splits and not n_cuts:
            continue   # nothing happened to this net

        # Audit gate on the net's own rip-and-splice candidate.
        dirty = True
        try:
            cand = apply_routes_to_tree(
                rip_up_nets(tree, {net}, set()),
                new_tracks,
                vias_by_net.get(net, []),
                arcs_net)
            cmodel = board_model(cand)
            dirty = _gate_dirty(cmodel, net, use_spark=bool(moves))
            if not dirty and n_tip_snaps:
                # Strict improvement: a snap must actually clear the
                # dangling tips it targeted (fail closed).
                dirty = (len(_net_dangling_ends(cmodel, {net}, {})
                             .get(net, ()))
                         >= len(_net_dangling_ends(model, {net}, {})
                             .get(net, ())))
        except Exception:
            dirty = True   # fail closed (ADR-0038)
        if dirty:
            report["rejected"].append(net)
            continue
        replacement[net] = new_tracks
        if n_cuts:
            arcs_replacement[net] = arcs_net
        net_ops[net] = (n_splits, n_driven, n_snapped, n_dropped,
                        n_cuts, n_tip_snaps)
        net_moved[net] = bool(moves)

    if not replacement:
        _joint_census(model, report, snap_max, center_tol)
        return tree, [], report

    # Assemble the shipped tree and re-audit it as a whole: the per-net
    # probes cannot see a changed net interacting with another changed
    # net's new copper. A net failing the assembled gate keeps its input
    # copper; the rest ship.
    try:
        whole = apply_routes_to_tree(
            rip_up_nets(tree, set(replacement), set()),
            [t for n in sorted(replacement) for t in replacement[n]],
            [v for n in sorted(replacement) for v in vias_by_net.get(n, [])],
            [a for n in sorted(replacement)
             for a in arcs_replacement.get(n, arcs_by_net.get(n, ()))])
        fmodel = board_model(whole)
    except Exception:
        _joint_census(model, report, snap_max, center_tol)
        return tree, [], report
    clean = []
    for n in sorted(replacement):
        if _gate_dirty(fmodel, n, use_spark=net_moved.get(n, False)):
            report["rejected"].append(n)
            continue
        clean.append(n)
    if not clean:
        _joint_census(model, report, snap_max, center_tol)
        return tree, [], report

    out_tree = apply_routes_to_tree(
        rip_up_nets(tree, set(clean), set()),
        [t for n in clean for t in replacement[n]],
        [v for n in clean for v in vias_by_net.get(n, [])],
        [a for n in clean
         for a in arcs_replacement.get(n, arcs_by_net.get(n, []))])
    for n in clean:
        s_, d_, sn_, dr_, ac_, ts_ = net_ops[n]
        report["splits"] += s_
        report["driven"] += d_
        report["snapped"] += sn_
        report["dropped"] += dr_
        report["arc_cuts"] += ac_
        report["tip_snaps"] += ts_
    _joint_census(board_model(out_tree), report, snap_max, center_tol)
    return out_tree, sorted(clean), report


def _joint_census(model, report, snap_max, center_tol):
    """Report-only joint census over a model (ADR-0039).

    Counts what the hygiene pass left standing: rests still resting on a
    span, THT landings off-center, SMD landings off-center (never moved —
    standard practice), and same-net end pairs still inside the snap
    band. O(ends^2) per net; board-scale boards are trivial.
    """
    import math
    from collections import defaultdict

    from shapely.geometry import Point

    from ..board_model.copper import pad_copper_polygon
    from .verify import _CONTACT_EPS_MM

    tracks_by_net = defaultdict(list)
    for t in getattr(model, "tracks", ()):
        tracks_by_net[str(t.net_name or "")].append(t)
    arcs_by_net = defaultdict(list)
    for a in getattr(model, "arcs", ()):
        arcs_by_net[str(a.net_name or "")].append(a)

    rests = tht_off = smd_off = near = 0
    for net in sorted(tracks_by_net):
        tracks = tracks_by_net[net]
        ot = [_OutTrack(
            start=(float(t.start.x_mm), float(t.start.y_mm)),
            end=(float(t.end.x_mm), float(t.end.y_mm)),
            width_mm=float(t.width_mm), layer=str(t.layer), net_name=net)
            for t in tracks]
        rests += max(0, len(split_tracks_at_contacts(
            ot, arcs_by_net.get(net, ()))) - len(ot))
        ends = [(float(t.start.x_mm), float(t.start.y_mm), str(t.layer))
                for t in tracks]
        ends += [(float(t.end.x_mm), float(t.end.y_mm), str(t.layer))
                 for t in tracks]
        for i in range(len(ends)):
            for j in range(i + 1, len(ends)):
                if ends[i][2] != ends[j][2]:
                    continue
                d = math.hypot(ends[i][0] - ends[j][0],
                               ends[i][1] - ends[j][1])
                if _CONTACT_EPS_MM < d <= snap_max:
                    near += 1
        # Pad landings off center (own pads, any type).
        for fp in getattr(model, "footprints", ()):
            for pad in getattr(fp, "pads", ()):
                if getattr(pad, "net_name", None) != net:
                    continue
                try:
                    poly = pad_copper_polygon(pad)
                except Exception:
                    continue
                if poly is None or poly.is_empty:
                    continue
                cx = float(pad.position.x_mm)
                cy = float(pad.position.y_mm)
                for (x, y, _lay) in ends:
                    try:
                        on = poly.distance(Point(x, y)) <= 1e-3
                    except Exception:
                        continue
                    if not on:
                        continue
                    if math.hypot(x - cx, y - cy) <= center_tol:
                        continue
                    if getattr(pad, "is_through_hole", False):
                        tht_off += 1
                    else:
                        smd_off += 1
    report["rests_remaining"] = rests
    report["tht_off_center_remaining"] = tht_off
    report["smd_off_center"] = smd_off
    report["near_pairs_remaining"] = near


def shove_relax_board(
    tree,
    params: RoutingParams,
    todo,
    *,
    passes: int = 2,
    pressure_mm: Optional[float] = None,
    scope: str = "selected",
    protected_nets: Collection[str] = (),
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — cooperative cancel
    record_sweeps: bool = False,  # keep per-sweep scratch boards
) -> Tuple[object, dict]:
    """Gentle clearance relief over filed copper (e.g. the UI Shove button).

    The single entry point for standalone shove-relax: never call the
    proposal machinery directly. Up to ``passes`` sweeps (1-4): each
    pass re-measures every todo net, runs worst-pressure-first
    :func:`propose_shove`, and applies adopted candidates to a scratch
    model with sequential adopt-or-rollback (each application re-vets
    all previously changed nets, so interacting candidates stay clean).
    A pass that adopts nothing ends the sweep early. Protected nets
    never move; power/ground nets move only when ``scope`` explicitly
    includes them (``"power"`` or ``"all"``).

    Returns ``(result, info)`` where ``result`` is a minimal
    :class:`RoutingResult`-shaped carrier (tallies unused) and ``info``
    carries ``shove_report`` / ``shove_changed`` / ``shove_writeback``
    / audits. With ``record_sweeps`` (study path only — full board
    copies per sweep), ``info["sweep_trees"]`` holds the scratch board
    after each completed sweep, and each ``report["nets"][net]`` gains
    a ``sweeps`` trail (per-adoption step/margin/kink/wire) so the
    repeated-smoothing trajectory reads sweep by sweep. The tree is
    converted, not assigned: callers sharing mutable state rebase
    under lock (same contract as polish).
    """
    from ..board_model import is_ground_net, is_power_net_effective
    from .shove_measure import measure_spark, order_by_pressure
    from .shove_propose import propose_shove

    info: dict = {
        "shove_report": None,
        "shove_changed": [],
        "shove_writeback": None,
        "connectivity_splits": {},
        "copper_shorts": {},
        "copper_edge": {},
        "failed_reasons": {},
    }
    try:
        n_passes = max(1, min(4, int(passes)))
    except (TypeError, ValueError):
        n_passes = 2
    try:
        rule = (float(params.clearance_mm) if pressure_mm is None
                else float(pressure_mm))
    except (TypeError, ValueError):
        rule = float(params.clearance_mm)
    protected = set(protected_nets or ())
    extra_power = tuple(extra_power_nets or ())
    power_ok = str(scope or "selected") in ("power", "all")

    def _eligible(net: str) -> bool:
        if not net or net in protected:
            return False
        try:
            if is_ground_net(net):
                return power_ok
            if is_power_net_effective(net, extra_power):
                return power_ok
        except Exception:
            pass
        return True

    requested = [n for n in (todo or []) if isinstance(n, str) and n]
    model = board_model(tree)
    present = {t.net_name for t in model.tracks if t.net_name}
    present |= {a.net_name for a in model.arcs if a.net_name}
    missing = sorted({n for n in requested if n not in present})
    skipped_protected = sorted({n for n in requested if n in protected})
    skipped_power = sorted(
        {n for n in requested if n not in protected and not _eligible(n)})
    todo_nets = [n for n in requested
                 if n in present and n not in protected and _eligible(n)]

    report: dict = {"passes": [], "adopted": 0, "skipped": 0,
                    "wire_delta_mm": 0.0, "pressure_mm": rule,
                    "scope": str(scope or "selected")}
    changed: List[str] = []
    wire_delta = 0.0
    scratch = model
    total_units = max(1, n_passes * max(1, len(todo_nets)))
    done_units = 0

    def _cancelled() -> bool:
        try:
            return bool(should_cancel and should_cancel())
        except Exception:
            return False

    for sweep in range(n_passes):
        if _cancelled():
            report["cancelled"] = True
            break
        try:
            reps = [measure_spark(scratch, n, clearance_mm=rule)
                    for n in todo_nets]
            reps = [r for r in reps if r["n_pressured"]]
        except Exception:
            reps = []
        if not reps:
            report["passes"].append({"sweep": sweep, "adopted": [],
                                     "skipped": sorted(todo_nets)})
            if record_sweeps:
                try:
                    info.setdefault("sweep_trees", []).append(scratch)
                except Exception:
                    pass
            break
        order = order_by_pressure(reps)
        sweep_adopted: List[str] = []
        sweep_skipped: Dict[str, str] = {}
        for net in order:
            if _cancelled():
                report["cancelled"] = True
                break
            # Churn guard: a net already relieved this run is not
            # re-proposed on a later sweep. Re-shoving a smoothed shoulder
            # re-fans it (observed: C2InCVLED 22->58 tracks on sweep 2)
            # for no clearance gain the corridor already denies. Prior
            # winners are still re-vetted for dirtiness below when other
            # nets move, so a neighbor never quietly undoes this one.
            if net in changed:
                sweep_skipped[net] = "already relieved this run"
                continue
            done_units += 1
            try:
                if progress_cb:
                    progress_cb(net, done_units, total_units)
            except Exception:
                pass
            try:
                p = propose_shove(scratch, net, clearance_mm=rule,
                                  params=params)
            except Exception as exc:  # noqa: BLE001 — one net never fails the sweep
                sweep_skipped[net] = f"propose error: {exc}"
                continue
            if not p.get("adopted"):
                sweep_skipped[net] = str(p.get("reason", "skipped"))
                continue
            cand = p["candidate_model"]
            # Re-vet previously changed nets against the newly applied
            # copper: a later move must not dirty an earlier winner.
            dirty = False
            try:
                from .verify import net_copper_islands, net_shorts
                for prior in changed + [net]:
                    if net_shorts(cand, prior):
                        dirty = True
                        break
            except Exception:
                dirty = True
            if dirty:
                sweep_skipped[net] = "revet failed after apply"
                continue
            # Outline containment: relief moves must not push the net's
            # copper past the board outline. Sign-off audits edges but
            # only reports, and propose/adopt are outline-blind
            # (shove_propose carries no board knowledge) — without this
            # check a pressured edge-hug net ships copper the final
            # audit rejects, failing the net anyway (0003/0022: shaping
            # commits only audit-clean copper). Fail closed like the
            # shorts revet: a pressured net keeps its pressure rather
            # than shipping dirty copper.
            edge_dirty = False
            try:
                from .verify import _audit_board_edge_overhang
                edge_dirty = bool(_audit_board_edge_overhang(cand, {net}))
            except Exception:
                edge_dirty = True
            if edge_dirty:
                sweep_skipped[net] = (
                    "shove would move copper past the board outline")
                continue
            scratch = cand
            if net not in changed:
                changed.append(net)
            sweep_adopted.append(net)
            wire_delta += (float(p.get("wire_after_mm", 0.0) or 0.0)
                           - float(p.get("wire_before_mm", 0.0) or 0.0))
            try:
                entry = report.setdefault("nets", {}).setdefault(
                    net, {"sweeps": []})
                entry.update({
                    "margin_before_mm": p.get("margin_before_mm"),
                    "margin_after_mm": p.get("margin_after_mm"),
                    "force_before": p.get("force_before"),
                    "force_after": p.get("force_after"),
                    "wire_delta_mm": round(
                        float(p.get("wire_after_mm", 0.0) or 0.0)
                        - float(p.get("wire_before_mm", 0.0) or 0.0), 4),
                    "sweep": sweep,
                })
                entry["sweeps"].append({
                    "sweep": sweep,
                    "step_mm": p.get("step_mm"),
                    "blend_used_mm": p.get("blend_used_mm"),
                    "growths": p.get("growths"),
                    "runs_combined": p.get("runs_combined", 1),
                    "margin_before_mm": p.get("margin_before_mm"),
                    "margin_after_mm": p.get("margin_after_mm"),
                    "section_before_mm": p.get("section_before_mm"),
                    "section_after_mm": p.get("section_after_mm"),
                    "kink_before_deg": p.get("kink_before_deg"),
                    "kink_after_deg": p.get("kink_after_deg"),
                    "wire_delta_mm": round(
                        float(p.get("wire_after_mm", 0.0) or 0.0)
                        - float(p.get("wire_before_mm", 0.0) or 0.0), 4),
                })
            except Exception:
                pass
        report["passes"].append({"sweep": sweep, "adopted": sweep_adopted,
                                 "skipped": sweep_skipped})
        report["adopted"] += len(sweep_adopted)
        if record_sweeps:
            try:
                info.setdefault("sweep_trees", []).append(scratch)
            except Exception:
                pass
        if not sweep_adopted:
            break
    report["skipped"] = sum(len(p.get("skipped", {}))
                            if isinstance(p.get("skipped"), dict)
                            else (0 if p.get("adopted") else 0)
                            for p in report["passes"])
    report["wire_delta_mm"] = round(wire_delta, 4)

    # Convert changed nets' scratch copper to output copper (the scratch
    # model is the source of truth for the relieved tracks).
    changed_set = set(changed)
    new_tracks, new_vias, new_arcs = model_copper_for_nets(
        scratch, changed_set)
    out_tree = tree
    if changed_set:
        out_tree = apply_routes_to_tree(
            rip_up_nets(tree, changed_set, protected),
            new_tracks, new_vias, new_arcs)
    synth = RoutingResult(
        tracks_added=0, vias_added=0, arcs_added=0,
        total_wire_mm=0.0,
        nets_routed=0, nets_failed=0, drc_clean=True,
        drc_violations=0,
        pcb_tree=out_tree, net_routes={},
        width_map={},
    )
    wb = PolishWriteback(
        tree=out_tree, tracks=new_tracks, vias=new_vias, arcs=new_arcs,
        results={}, report=report, changed=sorted(changed_set),
        result=synth,
    )
    info["shove_report"] = report
    info["shove_changed"] = sorted(changed_set)
    info["shove_writeback"] = wb
    info["missing"] = missing
    info["skipped_protected"] = skipped_protected
    info["skipped_power"] = skipped_power
    try:
        from .verify import audit_routed_tree
        _audit = audit_routed_tree(
            out_tree, {n: object() for n in present})
        info["connectivity_splits"] = dict(
            _audit.get("connectivity_splits", {}))
        info["copper_shorts"] = dict(_audit.get("copper_shorts", {}))
        info["copper_edge"] = dict(_audit.get("copper_edge", {}))
        info["failed_reasons"] = dict(_audit.get("failed_reasons", {}))
    except Exception:
        pass
    return synth, info


def _refill_and_drc_shipped(tree, params: RoutingParams):
    """Refill copper pours via the kicad engine, then run kicad-cli DRC,
    on a shipped tree. Returns ``(tree, refill_done, drc_result)`` where
    ``tree`` is the kicad-cli-saved, re-parsed board when refill succeeded
    (else the input tree unchanged). Pours go stale the moment copper moves,
    so this re-anchors GND pours around the final copper before DRC."""
    refill_done = False
    drc_result = None
    out_tree = tree
    if bool(getattr(params, "refill_zones", False)):
        with tempfile.TemporaryDirectory(prefix="refill_") as tmpdir:
            tmp_path = Path(tmpdir) / "route_refill.kicad_pcb"
            tmp_path.write_text(to_sexpr(out_tree) + "\n", encoding="utf-8")
            report = refill_zones(tmp_path)
            refill_done = report.loaded and not report.error
            if refill_done:
                out_tree = parse_file(tmp_path)
    if bool(getattr(params, "run_drc", False)) and out_tree is not None:
        drc_result = run_drc_on_tree(out_tree, prefix="route_")
    return out_tree, refill_done, drc_result


def run_product_flow(
    model: BoardModel,
    tree,
    net_names: List[str],
    protected_nets: Collection[str],
    params: RoutingParams,
    *,
    extra_power_nets: Collection[str] = (),
    cost_grid: Optional[np.ndarray] = None,
    routing_grid: Optional[RoutingGrid] = None,
    obstacle_cache=None,
    use_recovery: Optional[bool] = None,  # None -> params.retry_stages
    refine: bool = False,  # Refine action: order-space search phase
    polish: bool = True,  # caller opt-out (route stands, polish skipped)
    polish_effort: Optional[float] = None,  # None -> params.smooth_effort
    progress_cb=None,  # fn(net, done, total, expansions) — best-effort
    polish_progress_cb=None,  # fn(net, done, total) — best-effort
    stage_cb=None,  # fn(idx, total) — refine candidate progress
    should_cancel=None,  # fn() -> bool — cooperative cancel
) -> Tuple[RoutingResult, Optional[np.ndarray], Optional[RoutingGrid], dict]:
    """Route a net list through the full product pipeline.

    Trial 0 is always a single ``route_nets`` pass. With recovery enabled
    (``use_recovery``, defaulting to ``params.retry_stages``) the full
    staged chain runs on failure (refine relay — whose winner now passes
    the same reflow/viajog finishing stack as a single trial —
    casualty repair, GND/signal shove, each adopt-or-rollback), and grids
    are rebuilt over the final copper. With recovery off, the single
    pass runs on the caller's grids (incremental reuse preserved).

    ``refine=True`` replaces the routing phase with the order-space
    refine search (the Refine action): trials compare pre-lift copper
    and the winner passes the same finishing stack as a single trial,
    then the same shaping tail as every routed board — the winner never
    ships raw copper. The recovery chain does not apply (refine
    subsumes it; its relay already re-routes failed nets).

    Auto-polish (opt out with ``polish=False`` or ``smooth_effort=0``)
    re-smooths just-routed nets in-thread and splices winners back;
    keep-only-if-better, so a polish pass never fails the route. Stage L
    (lift) runs after polish on the polished copper, then the finishing
    trim, so lift's smoothing survives to the shipped tree. On polish
    error the route stands and ``info`` records the skip.

    Returns ``(result, cost_grid, routing_grid, info)`` where
    ``result.pcb_tree`` is the final copper (post-polish when adopted)
    and ``info`` carries the trial/refine/repair/shove records (recovery
    path) or the trial record (direct path), plus ``polish_report`` /
    ``polish_changed`` / ``polish_writeback`` (the latter only when
    polish adopted copper) / ``grid_rebuild`` in both paths.
    """
    _flow_t0 = time.perf_counter()
    _stage_t0 = _flow_t0
    _stage_times: Dict[str, float] = {}

    def _mark(name: str) -> None:
        """Accumulate seconds since the previous mark under ``name``.

        Marks sit at unconditional block boundaries, so gated-off
        stages record ~0.0 instead of leaking their span into a
        neighbour. Routing-core internals stay in ``result.timings``.
        ``_flow_t0`` is never reset — it anchors ``stage_total_s``.
        """
        nonlocal _stage_t0
        now = time.perf_counter()
        _stage_times[name] = round(
            _stage_times.get(name, 0.0) + (now - _stage_t0), 3)
        _stage_t0 = now

    recovery = params.retry_stages if use_recovery is None else bool(use_recovery)
    protected = set(protected_nets or ())
    if refine:
        # Refine action: order-space search over the ripped nets. Trials
        # compare pre-lift copper; the winner takes the same finishing
        # stack as a single trial and then this flow's shaping tail, so
        # the shipped copper is shaped exactly like a normal route's.
        result, cost_grid, routing_grid = refine_routing(
            model=model,
            net_names=list(net_names),
            protected_nets=protected,
            cost_grid=cost_grid,
            routing_grid=routing_grid,
            obstacle_cache=obstacle_cache,
            params=params,
            original_pcb_tree=tree,
            extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb,
            should_cancel=should_cancel,
            stage_cb=stage_cb,
        )
        info = {
            "trial_result": result,
            "refine_result": result,
            "refine_adopted": result.winner_seed != -1,
            "repair_reports": {},
            "shove_reports": {},
            "signal_shove_reports": {},
            "grid_rebuild": "refine grids",
        }
    elif recovery:
        # Recovery builds its own grids per trial and discards them;
        # rebuild one grid over the adopted copper for polish/debug/next.
        result, info = route_with_retry(
            model, tree, list(net_names), protected, params,
            extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb,
            stage_cb=stage_cb,
            should_cancel=should_cancel,
        )
        grid_note = "ok"
        try:
            if result.pcb_tree is not None:
                cost_grid, routing_grid = rebuild_product_grids(
                    board_model(result.pcb_tree), params)
            else:
                cost_grid, routing_grid = None, None
        except Exception as exc:  # noqa: BLE001 — grids are advisory
            grid_note = f"skipped: {exc}"
            cost_grid, routing_grid = None, None
        info = dict(info)
        info["grid_rebuild"] = grid_note
    else:
        result, cost_grid, routing_grid = route_nets(
            model=model,
            net_names=list(net_names),
            protected_nets=protected,
            cost_grid=cost_grid,
            routing_grid=routing_grid,
            obstacle_cache=obstacle_cache,
            params=params,
            original_pcb_tree=tree,
            extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb,
            should_cancel=should_cancel,
        )
        info = {
            "trial_result": result,
            "refine_result": None,
            "refine_adopted": False,
            "repair_reports": {},
            "shove_reports": {},
            "signal_shove_reports": {},
            "grid_rebuild": "caller grids",
        }
    _mark("route")

    def _file_stage_tree(res, name):
        """Opt-in snapshot of one stage's copper (in-place, no replaces).

        ``res.stage_trees`` dicts are built fresh per snapshot upstream,
        so adding a key mutates only this result lineage — and, unlike
        ``replace``, drops no non-field stage reports (lift/etc.).
        """
        try:
            if not bool(getattr(params, "record_stage_trees", False)):
                return
            if res is None or getattr(res, "pcb_tree", None) is None:
                return
            _st = getattr(res, "stage_trees", None)
            if _st is None:
                return
            _st[name] = res.pcb_tree
        except Exception:
            pass

    _todo = []
    _wb = None
    _ran_polish = False
    if (polish
            and (polish_effort if polish_effort is not None
                 else params.smooth_effort) > 0
            and getattr(result, "net_routes", None)
            and routing_grid is not None
            and result.pcb_tree is not None):
        _todo = [n for n in net_names
                 if n in (getattr(result, "net_routes", None) or {})
                 and n not in protected]
        if _todo:
            try:
                _wb = apply_polished(
                    result, routing_grid, params, _todo,
                    protected_nets=protected,
                    extra_power_nets=tuple(extra_power_nets),
                    effort=polish_effort,
                    progress_cb=(polish_progress_cb if polish_progress_cb
                                 is not None else progress_cb),
                    should_cancel=should_cancel,
                    trim=False,
                )
                result = _wb.result
                info["polish_report"] = _wb.report
                info["polish_changed"] = list(_wb.changed)
                _ran_polish = True
                # Post-polish copper before lift rewrites it.
                _file_stage_tree(result, "polish_routes")
                # Converted copper for callers sharing mutable state
                # (the server rebases onto the current tree under lock
                # instead of assigning result.pcb_tree wholesale).
                # Provisional: rebuilt to cover lift+groom below.
                info["polish_writeback"] = _wb
            except Exception as exc:  # noqa: BLE001 — route stands
                info["polish_report"] = {"skipped": True,
                                         "error": str(exc)}
                info["polish_changed"] = []
        else:
            # Nothing routed to polish: same as gated off (no payload key).
            info["polish_report"] = None
            info["polish_changed"] = []
    else:
        info["polish_report"] = None
        info["polish_changed"] = []
    _mark("polish")
    # Stage L runs after polish, on polished copper: lift's smoothing
    # is preserved (polish no longer runs after it). Same
    # gate as the finishing stack (lift_max_joints), independent of
    # the polish gate, so polish=False still lifts.
    _lifted_nets: List[str] = []
    if (int(getattr(params, "lift_max_joints", 0) or 0) > 0
            and result is not None
            and getattr(result, "pcb_tree", None) is not None
            and getattr(result, "net_routes", None)):
        try:
            from .lift import lift_and_rewrite
            from .router import RoutingCancelled
        except ImportError:
            lift_and_rewrite = None  # type: ignore[assignment]
            RoutingCancelled = Exception  # type: ignore[assignment]
        if lift_and_rewrite is not None:
            try:
                _pre_lift = result
                result = lift_and_rewrite(
                    result, routing_grid, params,
                    tuple(extra_power_nets),
                    should_cancel=should_cancel,
                )
                _lrep = getattr(result, "lift_report", None) or {}
                info["lift_report"] = dict(_lrep)
                try:
                    _lifted_nets = sorted(
                        {j.get("net") for j in _lrep.get("joints", [])
                         if isinstance(j, dict)}
                        - {None})
                except Exception:
                    _lifted_nets = []
                info["lift_changed"] = list(_lifted_nets)
                _file_stage_tree(result, "lifted")
            except RoutingCancelled:
                try:
                    result = replace(_pre_lift, cancelled=True)
                except Exception:
                    result = _pre_lift
            except Exception:
                pass  # lift never fails the route; keep incoming copper
    _mark("lift")
    if _ran_polish and _wb is not None:
        # Finishing trim after lift (the same shared tail polish used
        # to run privately): dead copper removed last, so nothing
        # unpicks lift's smoothing except the keep-only-if-better trim.
        try:
            _widths = dict(getattr(result, "width_map", None) or {})
            _gtargets = [n for n in _todo
                         if n in (getattr(result, "net_routes", None) or {})
                         and n not in protected]
            (_tresult, _gres, _gchanged,
             _gt, _gv, _ga) = apply_groom_tail(
                result, dict(getattr(result, "net_routes", None) or {}),
                list(info.get("polish_changed") or []),
                list(_wb.tracks), list(_wb.vias), list(_wb.arcs),
                _wb.report, _widths, routing_grid, params,
                _gtargets, result,
                protected_nets=protected,
                extra_power_nets=tuple(extra_power_nets),
                progress_cb=(polish_progress_cb if polish_progress_cb
                             is not None else progress_cb),
                should_cancel=should_cancel,
            )
            result = _tresult
            # Rebuild the converted copper over the union of changed
            # nets: the tail's conversions predate lift, so convert
            # final copper fresh (same deterministic helper, same
            # inputs the tail used per net).
            _final_results = dict(
                getattr(result, "net_routes", None) or {})
            _union = sorted(
                set(info.get("polish_changed") or [])
                | set(_lifted_nets) | set(_gchanged or []))
            _gmodel = board_model(result.pcb_tree)
            _gcommon = dict(
                net_class_widths=_widths,
                default_width_mm=params.track_width_mm,
                power_width_mm=params.power_width_mm,
                via_size_mm=params.via_size_mm,
                via_drill_mm=params.via_drill_mm,
                tht_sites=_tht_sites_by_net(_gmodel, routing_grid),
                extra_power=tuple(extra_power_nets),
            )
            _ft, _fv, _fa = routes_to_tracks_vias(
                {n: _final_results[n] for n in _union
                 if n in _final_results},
                routing_grid, **_gcommon)
            info["polish_changed"] = _union
            info["polish_writeback"] = PolishWriteback(
                tree=result.pcb_tree, tracks=_ft, vias=_fv, arcs=_fa,
                results=_final_results, report=_wb.report,
                changed=_union, result=result)
        except Exception:
            pass  # trim never fails the route; keep lifted copper
    _mark("groom_tail")
    # Stage R: spark-relief shove on fully-shaped copper. Runs LAST, after
    # polish+lift+groom, so the biarc refit inside each adopted proposal is
    # its own smoothing and nothing downstream rebuilds copper from the
    # now-stale net_routes. Gated on the param alone (independent of the
    # polish gate), so base routing without smoothing still gets relief.
    _shoved_nets: List[str] = []
    if (params.shove_relief and params.shove_passes > 0
            and result is not None
            and getattr(result, "pcb_tree", None) is not None
            and getattr(result, "net_routes", None)):
        _relief_todo = [n for n in (getattr(result, "net_routes", None) or {})
                        if n not in protected]
        if _relief_todo:
            try:
                _sresult, _sinfo = shove_relax_board(
                    result.pcb_tree, params, _relief_todo,
                    passes=params.shove_passes,
                    pressure_mm=params.shove_pressure_mm,
                    scope="all",
                    protected_nets=protected,
                    extra_power_nets=tuple(extra_power_nets),
                    progress_cb=(polish_progress_cb if polish_progress_cb
                                 is not None else progress_cb),
                    should_cancel=should_cancel,
                )
                _shoved_nets = list(_sinfo.get("shove_changed") or [])
                info["shove_report"] = _sinfo.get("shove_report")
                info["shove_changed"] = _shoved_nets
                if _shoved_nets:
                    result = replace(result, pcb_tree=_sresult.pcb_tree)
                    _file_stage_tree(result, "shoved")
                    # The polish writeback is re-derived from stale-route
                    # coords, so a shared-state caller (the server rebase)
                    # would revert relief copper. Fold the relieved nets
                    # into a single writeback converted from the FINAL
                    # tree — the one true shipped state for every changed
                    # net. Only needed when polish built a writeback to
                    # overwrite; without it the tree ships directly.
                    if info.get("polish_writeback") is not None:
                        try:
                            _relief_union = sorted(
                                set(info.get("polish_changed") or [])
                                | set(_shoved_nets))
                            _rt, _rv, _ra = model_copper_for_nets(
                                board_model(result.pcb_tree), _relief_union)
                            _prev_report = info.get("polish_report")
                            info["polish_changed"] = _relief_union
                            info["polish_writeback"] = PolishWriteback(
                                tree=result.pcb_tree, tracks=_rt, vias=_rv,
                                arcs=_ra,
                                results=dict(
                                    getattr(result, "net_routes", None) or {}),
                                report=(_prev_report
                                        if isinstance(_prev_report, dict)
                                        else {}),
                                changed=_relief_union, result=result)
                        except Exception:
                            pass
            except Exception:
                pass  # relief never fails the route; keep shaped copper
    _mark("relief_shove")
    # Loop trim (post-emit, signal only): drop straight tracks that
    # duplicate a connection a fillet arc already makes (arc sweeps
    # through an intermediate pad). Tree-level and island-verified, so it
    # runs after relief and cleans any redundant leg regardless of whether
    # relief, polish or the base router created it.
    _trimmed_nets: List[str] = []
    if (params.trim_redundant_loops
            and result is not None
            and getattr(result, "pcb_tree", None) is not None):
        try:
            _tt, _trimmed_nets, _trim_saved = trim_redundant_signal_loops(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            if _trimmed_nets:
                result = replace(result, pcb_tree=_tt)
                info["trim_report"] = {"changed": _trimmed_nets,
                                       "saved_mm": _trim_saved}
                _file_stage_tree(result, "trimmed")
                # Fold trimmed nets into the writeback from the final tree
                # (same ADR-0024 contract: the server rebases onto copper,
                # and the trimmed nets' net_routes are now stale).
                if info.get("polish_writeback") is not None:
                    try:
                        _trim_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_trimmed_nets))
                        _tt2, _tv2, _ta2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _trim_union)
                        _prev_rep = info.get("polish_report")
                        info["polish_changed"] = _trim_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_tt2, vias=_tv2,
                            arcs=_ta2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep
                                    if isinstance(_prev_rep, dict) else {}),
                            changed=_trim_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # trim never fails the route; keep shaped copper
    _mark("trim")
    # Floating-stub prune (ADR-0027): drop dead spurs that touch no
    # terminal (short signal tracks with neither end on pad/via copper),
    # island-gated so a prune never disconnects a terminal. Runs last, on
    # the FINAL copper, after trim and relief, regardless of which stage
    # created the spur. Never fails the route.
    _stub_pruned_nets: List[str] = []
    if result is not None and getattr(result, "pcb_tree", None) is not None:
        try:
            _pt, _stub_pruned_nets, _stub_saved = prune_floating_stubs(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            if _stub_pruned_nets:
                result = replace(result, pcb_tree=_pt)
                info["stub_prune_report"] = {
                    "changed": _stub_pruned_nets, "saved_mm": _stub_saved}
                _file_stage_tree(result, "stub_pruned")
                if info.get("polish_writeback") is not None:
                    try:
                        _prune_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_stub_pruned_nets))
                        _pt2, _pv2, _pa2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _prune_union)
                        _prev_rep2 = info.get("polish_report")
                        info["polish_changed"] = _prune_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_pt2, vias=_pv2,
                            arcs=_pa2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep2
                                    if isinstance(_prev_rep2, dict) else {}),
                            changed=_prune_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # prune never fails the route; keep shaped copper
    _mark("stub_prune")
    # THT-terminal-to-center (ADR-0028): drive through-hole feeds that
    # relief (or any shaper) left at the pad boundary into the pad center,
    # so a plated barrel reads as landed. Runs last, after the stub prune
    # (so its own feeds are never pruned). Never fails the route.
    _attach_nets: List[str] = []
    if result is not None and getattr(result, "pcb_tree", None) is not None:
        try:
            _at, _attach_nets, _attach_added = attach_tht_terminals_to_center(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            if _attach_nets:
                result = replace(result, pcb_tree=_at)
                info["terminal_attach_report"] = {
                    "changed": _attach_nets, "feeds": _attach_added}
                _file_stage_tree(result, "terminal_attached")
                if info.get("polish_writeback") is not None:
                    try:
                        _att_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_attach_nets))
                        _at2, _av2, _aa2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _att_union)
                        _prev_rep3 = info.get("polish_report")
                        info["polish_changed"] = _att_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_at2, vias=_av2,
                            arcs=_aa2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep3
                                    if isinstance(_prev_rep3, dict) else {}),
                            changed=_att_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # terminal attach never fails the route; keep shaped copper
    _mark("tht_attach")
    # Close graze-level dangling endpoints (terminal): feed SMD/via grazes
    # into their pad/via copper and bridge same-net joint voids on the final
    # copper. Runs after the THT attach (those feeds are already in) and
    # before the straight merges (a collinear feed can be absorbed). Never
    # fails the route.
    _graze_nets: List[str] = []
    if result is not None and getattr(result, "pcb_tree", None) is not None:
        try:
            _gct, _graze_nets, _graze_added = close_terminal_gaps(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            if _graze_nets:
                result = replace(result, pcb_tree=_gct)
                info["terminal_graze_report"] = {
                    "changed": _graze_nets, "feeds": _graze_added}
                _file_stage_tree(result, "grazes_closed")
                if info.get("polish_writeback") is not None:
                    try:
                        _gz_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_graze_nets))
                        _gz2, _gv2, _ga2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _gz_union)
                        _prev_rep_g = info.get("polish_report")
                        info["polish_changed"] = _gz_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_gz2, vias=_gv2,
                            arcs=_ga2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep_g
                                    if isinstance(_prev_rep_g, dict) else {}),
                            changed=_gz_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # graze close never fails the route; keep shaped copper
    _mark("graze")
    # Straightaway merge (ADR-0031, terminal): collapse grid-quantized
    # straight runs into long chords on the FINAL copper, after every
    # shaping stage, so nothing downstream re-splits them. Audit-gated per
    # net (short-free, single-island, spark clear) so a merge never ships
    # a squeeze. Never fails the route.
    _merged_nets: List[str] = []
    if (params.merge_straightaways
            and result is not None
            and getattr(result, "pcb_tree", None) is not None):
        try:
            _mt, _merged_nets, _merge_added = apply_straight_merges(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            if _merged_nets:
                result = replace(result, pcb_tree=_mt)
                info["straight_merge_report"] = {
                    "changed": _merged_nets, "added_mm": _merge_added}
                _file_stage_tree(result, "straight_merged")
                if info.get("polish_writeback") is not None:
                    try:
                        _mg_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_merged_nets))
                        _mt2, _mv2, _ma2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _mg_union)
                        _prev_rep4 = info.get("polish_report")
                        info["polish_changed"] = _mg_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_mt2, vias=_mv2,
                            arcs=_ma2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep4
                                    if isinstance(_prev_rep4, dict) else {}),
                            changed=_mg_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # merge never fails the route; keep shaped copper
    _mark("straight_merge")
    # Joint hygiene (ADR-0039, terminal): every same-net joint on the
    # shipped copper is a real graph node — rests split at their tip,
    # off-center THT landings driven to the pad center, sub-grid ends
    # coalesced. Runs after the straight merges (the last copper-shaping
    # stage), so nothing downstream re-merges or re-splits the result.
    # Audit-gated per net (short-free, single island, spark clear, inside
    # the board outline); a dirty net reverts. Never fails the route.
    _joint_nets: List[str] = []
    if result is not None and getattr(result, "pcb_tree", None) is not None:
        try:
            _jt, _joint_nets, _joint_report = align_copper_joints(
                result.pcb_tree, params, board_model(result.pcb_tree),
                list(net_names), extra_power=tuple(extra_power_nets))
            info["joint_report"] = _joint_report
            if _joint_nets:
                result = replace(result, pcb_tree=_jt)
                _file_stage_tree(result, "joint_hygiene")
                if info.get("polish_writeback") is not None:
                    try:
                        _jt_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_joint_nets))
                        _jt2, _jv2, _ja2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _jt_union)
                        _prev_rep5 = info.get("polish_report")
                        info["polish_changed"] = _jt_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_jt2, vias=_jv2,
                            arcs=_ja2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep5
                                    if isinstance(_prev_rep5, dict) else {}),
                            changed=_jt_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # joint hygiene never fails the route; keep shaped copper
    _mark("joint_hygiene")
    # Terminal clearance audit + lateral refit (ADR 0045): true-geometry
    # scan of the shipped copper; a pressured net is nudged away from the
    # offending foreign pad (pivot about terminal welds, moved ends
    # snapped at shared junctions, standing neighbours extended to meet
    # them exactly) and adopted only when the re-scan, the connectivity
    # predicates, and endpoint continuity all pass — else the pre-refit
    # copper stands and the net is flagged. Always-on gate; never fails
    # the route.
    _clr_nets: List[str] = []
    if result is not None and getattr(result, "pcb_tree", None) is not None:
        try:
            from .clearance_refit import run_terminal_clearance
            _ctree, _clr_nets, _clr_failed, _clr_report = (
                run_terminal_clearance(
                    result.pcb_tree, board_model(result.pcb_tree),
                    list(net_names), params))
            info["clearance_report"] = _clr_report
            info["clearance_clean"] = not _clr_failed
            if _clr_nets:
                result = replace(result, pcb_tree=_ctree)
                _file_stage_tree(result, "clearance_refit")
                # The refit nudges are tree-level (never in net_routes),
                # so a shared-state caller (the server rebase) would
                # revert them: fold the nudged nets into the writeback
                # converted from the final tree — same contract as every
                # other terminal stage. Only when polish built a
                # writeback to rebase.
                if info.get("polish_writeback") is not None:
                    try:
                        _clr_union = sorted(
                            set(info.get("polish_changed") or [])
                            | set(_clr_nets))
                        _ct2, _cv2, _ca2 = model_copper_for_nets(
                            board_model(result.pcb_tree), _clr_union)
                        _prev_rep6 = info.get("polish_report")
                        info["polish_changed"] = _clr_union
                        info["polish_writeback"] = PolishWriteback(
                            tree=result.pcb_tree, tracks=_ct2, vias=_cv2,
                            arcs=_ca2,
                            results=dict(
                                getattr(result, "net_routes", None) or {}),
                            report=(_prev_rep6
                                    if isinstance(_prev_rep6, dict) else {}),
                            changed=_clr_union, result=result)
                    except Exception:
                        pass
        except Exception:
            pass  # clearance refit never fails the route; keep shaped copper
    _mark("clearance_refit")
    # Post-merge pour refill + kicad-cli DRC on the final shipped tree.
    # The terminal merge re-emits copper, and the attach/graze terminal
    # stages append feeds, so pours go stale and the finish_routes DRC
    # (pre-merge) no longer covers them. Refill via the kicad engine, then
    # DRC, so shipped copper is kicad-clean before sign-off. Only re-run
    # when a terminal stage actually changed copper.
    if (_merged_nets or _graze_nets or _attach_nets or _joint_nets
            or _clr_nets) \
            and result is not None \
            and getattr(result, "pcb_tree", None) is not None:
        _final_tree, _refill_done, _drc_result = _refill_and_drc_shipped(
            result.pcb_tree, params)
        _kw = {"pcb_tree": _final_tree}
        if bool(getattr(params, "refill_zones", False)):
            _kw["refill_zones_done"] = _refill_done
        if _drc_result is not None:
            _kw["drc_clean"] = _drc_result.clean
            _kw["drc_violations"] = _drc_result.filtered_total_issues()
            _kw["drc_result"] = _drc_result
        result = replace(result, **_kw)
    _mark("refill_drc")
    # Final-copper sign-off: per-region connectivity + shorts over the
    # shipped tree (one shared helper, also used after shaping stages),
    # then enforcement — a failed net's copper never ships. The attempt
    # stays on record through failed_reasons / info["stripped_nets"] /
    # the routed stage snapshot, never through invalid copper.
    info["connectivity_splits"] = {}
    info["copper_shorts"] = {}
    info["copper_edge"] = {}
    info["egress_report"] = dict(getattr(result, "egress_report", None) or {})
    # Recorded stage snapshots (opt-in via record_stage_trees), plus the
    # final tree, for before/after review without re-running.
    if bool(getattr(params, "record_stage_trees", False)):
        try:
            _snaps = dict(getattr(result, "stage_trees", None) or {})
        except Exception:
            _snaps = {}
        if result is not None and getattr(result, "pcb_tree", None) is not None:
            # The polish writeback already includes the finishing trim;
            # sign-off strip refreshes this snapshot to the tree that
            # actually ships (see signoff_strip_failed).
            _snaps["polished"] = result.pcb_tree
        info["stage_trees"] = _snaps
    try:
        if (result is not None and getattr(result, "pcb_tree", None)
                is not None and getattr(result, "net_routes", None)):
            from .verify import audit_routed_tree, signoff_strip_failed
            _audit = audit_routed_tree(result.pcb_tree,
                                       result.net_routes)
            result = signoff_strip_failed(result, info, _audit)
    except Exception:
        pass
    _mark("signoff")
    info["stage_times"] = _stage_times
    info["stage_total_s"] = round(time.perf_counter() - _flow_t0, 3)
    return result, cost_grid, routing_grid, info
