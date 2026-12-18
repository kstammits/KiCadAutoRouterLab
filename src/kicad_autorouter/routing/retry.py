"""Staged routing service: trial -> refine relay -> repair -> shove.

One entry point shared by the headless pipeline and the UI
worker, so both run the same failure recovery instead of drifting.
No printing here: progress flows through the callbacks, outcomes ride
the returned result plus the info dict; callers log.

Boundary: this module plus ``shove`` is the recovery layer. Recovery
may import the engine core (``pipeline``, ``route_raw``, ``output``,
``board_model``, ``sexpr``); nothing under ``routing.*`` may import
recovery back — callers enter only through ``route_with_retry`` (see
``tests/test_retry.py::TestRouteWithRetry`` import-guard test).
"""

from __future__ import annotations

from dataclasses import replace as _replace
from typing import Collection, Dict, List, Optional, Tuple

from ..board_model import BoardModel, board_model, _net_name
from ..sexpr import SExpr
from .pipeline import RoutingParams, RoutingResult, refine_routing, route_nets
from .shove import (
    ShoveReport,
    retry_failed_with_shove,
    retry_failed_with_signal_shove,
)
from .verify import _net_dangling_ends, net_shorts


def _adopt_shove_fixes(result: RoutingResult, tree: SExpr,
                       reports: Dict[str, ShoveReport],
                       new_routes: Optional[Dict[str, object]] = None
                       ) -> RoutingResult:
    """Fold routed shove fixes into the staged result (no-op when none).

    ``new_routes`` carries the adopted nets' fresh route results
    (casualty solo flights; shove retries via their reports): without
    them the copper lands in the tree while ``net_routes`` still
    misses the net, blinding shaping, census, and the connectivity
    audit (tube +12V routed but invisible downstream).
    """
    fixed = [n for n, rep in reports.items() if rep.routed]
    if not fixed:
        return result
    merged_routes = dict(getattr(result, "net_routes", None) or {})
    for net, route in (new_routes or {}).items():
        if net in fixed and route is not None:
            merged_routes[net] = route
    for net, rep in reports.items():
        route = getattr(rep, "route", None)
        if net in fixed and route is not None and net not in merged_routes:
            merged_routes[net] = route
    return _replace(
        result,
        pcb_tree=tree,
        nets_routed=result.nets_routed + len(fixed),
        nets_failed=result.nets_failed - len(fixed),
        failed_reasons={n: r for n, r in result.failed_reasons.items()
                        if n not in set(fixed)},
        failed_diagnostics={n: d for n, d in
                            (result.failed_diagnostics or {}).items()
                            if n not in set(fixed)},
        net_routes=merged_routes,
    )


def _carry_refused_copper(
    trial_result: RoutingResult,
    refine_result: RoutingResult,
    net_names: List[str],
) -> Tuple[Optional[RoutingResult], List[str], str]:
    """Fold trial-0 copper of refine-refused nets into the refine winner.

    Refine never re-routes protected or over-cap nets, so its winner tree
    ships without them even when trial 0 routed them cleanly — adopting on
    a bare routed-count win would destroy those rails (tube111: +12V routed
    in trial 0, killed by refine adoption, then reported as a cap refusal).
    A net is carried only when trial 0 routed it (no failed_reasons);
    failed nets keep their refusal and any partial copper stays display-only.

    Carried copper is vetted with the shared short predicate before it
    lands: carried tracks crossing winner copper (routed stamp-free) are a
    real short, so a dirty carry is dropped and the caller decides between
    plain adoption and keeping trial 0. Returns
    ``(merged_or_None, carried_nets, vet)`` with ``vet`` one of
    ``none`` / ``clean`` / ``dirty``.
    """
    refused = dict(getattr(refine_result, "refused", None) or {})
    if (not refused or refine_result.pcb_tree is None
            or trial_result.pcb_tree is None):
        return None, [], "none"
    trial_failed = set(trial_result.failed_reasons or {})
    carry = [n for n in net_names if n in refused and n not in trial_failed]
    if not carry:
        return None, [], "none"
    carry_set = set(carry)
    nodes = [c for c in trial_result.pcb_tree.args
             if c.head in ("segment", "arc", "via")
             and _net_name(c.find("net")) in carry_set]
    if not nodes:
        return None, [], "none"
    winner = refine_result.pcb_tree
    merged_tree = _replace(winner, args=tuple(winner.args) + tuple(nodes))
    merged_model = board_model(merged_tree)
    for net in carry:
        if net_shorts(merged_model, net):
            return None, [], "dirty"
    if _net_dangling_ends(merged_model, set(carry), {}):
        return None, [], "dirty"
    routes = dict(getattr(refine_result, "net_routes", None) or {})
    trial_routes = dict(getattr(trial_result, "net_routes", None) or {})
    widths = dict(getattr(refine_result, "width_map", None) or {})
    trial_widths = dict(getattr(trial_result, "width_map", None) or {})
    for net in carry:
        if net in trial_routes:
            routes[net] = trial_routes[net]
        if net in trial_widths:
            widths[net] = trial_widths[net]
    merged = _replace(
        refine_result,
        pcb_tree=merged_tree,
        nets_routed=refine_result.nets_routed + len(carry),
        nets_failed=refine_result.nets_failed - len(carry),
        failed_reasons={n: r for n, r in
                        (refine_result.failed_reasons or {}).items()
                        if n not in carry_set},
        failed_diagnostics={n: d for n, d in
                            (refine_result.failed_diagnostics or {}).items()
                            if n not in carry_set},
        net_routes=routes,
        width_map=widths,
        refused={n: r for n, r in refused.items() if n not in carry_set},
    )
    return merged, carry, "clean"


def _repair_casualties(
    result: RoutingResult,
    net_names: List[str],
    trial_result: RoutingResult,
    protected_nets: Collection[str],
    params: RoutingParams,
    *,
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net, done, total, expansions) — best-effort
    should_cancel=None,  # fn() -> bool — cooperative cancel
) -> Tuple[RoutingResult, Dict[str, ShoveReport]]:
    """Re-route refine casualties solo on the adopted board.

    Whole-board refine adoption can break nets trial 0 routed (order
    effects). Each casualty gets one bounded solo ``route_nets`` pass on
    the winner board; success folds through ``_adopt_shove_fixes``,
    failure keeps the winner untouched, so repair never regresses.
    Returns ``(result, reports)`` with a ``ShoveReport`` per casualty.
    """
    reports: Dict[str, ShoveReport] = {}
    trial_ok = set(net_names) - set(trial_result.failed_reasons or {})
    casualties = [n for n in net_names
                  if n in trial_ok and n in (result.failed_reasons or {})]
    for net in casualties:
        if result.pcb_tree is None:
            break
        solo, _, _ = route_nets(
            model=board_model(result.pcb_tree),
            net_names=[net],
            protected_nets=set(protected_nets),
            params=params,
            original_pcb_tree=result.pcb_tree,
            extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb,
            should_cancel=should_cancel,
        )
        if net not in (solo.failed_reasons or {}) and solo.pcb_tree is not None:
            reports[net] = ShoveReport(
                net=net, routed=True, reason="casualty repair adopted")
            solo_routes = dict(getattr(solo, "net_routes", None) or {})
            result = _adopt_shove_fixes(
                result, solo.pcb_tree, {net: reports[net]},
                new_routes={net: solo_routes[net]} if net in solo_routes
                else None)
        else:
            reason = (solo.failed_reasons or {}).get(net, "no path")
            reports[net] = ShoveReport(
                net=net, routed=False,
                reason=f"casualty repair failed: {reason}")
    return result, reports


def route_with_retry(
    model: BoardModel,
    tree: SExpr,
    net_names: List[str],
    protected_nets: Collection[str],
    params: RoutingParams,
    *,
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net, done, total, expansions) — best-effort
    stage_cb=None,  # fn(idx, total) — refine candidate progress
    should_cancel=None,  # fn() -> bool — cooperative cancel
) -> Tuple[RoutingResult, dict]:
    """Route a net list with failure-gated retries.

    Trial 0 is always a single ``route_nets`` pass. When it leaves
    failures and ``params.retry_stages`` is set (plus
    ``params.refine_seeds > 1`` for the relay), a ``refine_routing``
    retry follows (trial 0 redone plus failure-first relay trials);
    the retry wins on a strict routed-count win, or on a merged win:
    copper trial 0 routed for nets refine refuses (protected or over
    ``max_terminals_per_net``) is carried into the winner tree, vetted
    with the shared short predicate, so adoption never destroys cleanly
    routed rails. Clean runs cost one pass and ties keep trial 0. Nets the
    adoption broke (routed in trial 0, failed in the winner) get one solo
    repair pass each on the adopted board. Remaining failures then go
    through ``retry_failed_with_shove`` (GND sever plus partial-tolerant
    restore, strict-improvement-or-rollback per net) and finally
    ``retry_failed_with_signal_shove`` (signal sever plus restore or
    gap reconnect, rollback per net otherwise). With
    ``retry_stages=False`` the trial-0 result returns untouched, so a
    clean board provably costs one pass. Returns ``(result, info)``
    where ``info``
    carries the trial-0 result (``info["trial_result"]``), the refine
    run (``info["refine_result"]``, None when skipped), whether the
    refine run was adopted (``info["refine_adopted"]``), the carry
    outcome (``info["refine_carry"]`` — carried nets plus
    ``none``/``clean``/``dirty`` vet), the per-net
    ``info["repair_reports"]`` for adoption casualties, and the per-net
    ``info["shove_reports"]`` / ``info["signal_shove_reports"]`` for
    caller logging.
    """
    result, _, _ = route_nets(
        model=model,
        net_names=list(net_names),
        protected_nets=set(protected_nets),
        params=params,
        original_pcb_tree=tree,
        extra_power_nets=tuple(extra_power_nets),
        progress_cb=progress_cb,
        should_cancel=should_cancel,
    )
    trial_result = result
    refine_result: Optional[RoutingResult] = None
    refine_adopted = False
    carry_report: Dict[str, object] = {"carried": [], "vet": "none"}
    repair_reports: Dict[str, ShoveReport] = {}
    shove_reports: Dict[str, ShoveReport] = {}
    signal_shove_reports: Dict[str, ShoveReport] = {}
    if not params.retry_stages:
        return result, {"trial_result": trial_result,
                        "refine_result": refine_result,
                        "refine_adopted": refine_adopted,
                        "refine_carry": carry_report,
                        "repair_reports": repair_reports,
                        "shove_reports": shove_reports,
                        "signal_shove_reports": signal_shove_reports}
    if result.nets_failed and params.refine_seeds > 1:
        refine_result, _, _ = refine_routing(
            model=model,
            net_names=list(net_names),
            protected_nets=set(protected_nets),
            params=params,
            original_pcb_tree=tree,
            extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb,
            should_cancel=should_cancel,
            stage_cb=stage_cb,
        )
        if refine_result.nets_routed > result.nets_routed:
            # Routing-alone win: carry the refused nets' trial-0 copper
            # when it vetted clean; a dirty carry adopts the winner as-is
            # (still a strict win over trial 0).
            merged, carried, vet = _carry_refused_copper(
                result, refine_result, net_names)
            carry_report = {"carried": list(carried), "vet": vet}
            result = merged if merged is not None else refine_result
            refine_adopted = True
        else:
            # No routing-alone win, but the merged board (winner + carried
            # copper) can still beat trial 0 — ties on stamps-free trials
            # otherwise strand clean rails while the loser stands.
            merged, carried, vet = _carry_refused_copper(
                result, refine_result, net_names)
            carry_report = {"carried": list(carried), "vet": vet}
            if merged is not None and merged.nets_routed > result.nets_routed:
                result = merged
                refine_adopted = True
    if result.nets_failed and result.pcb_tree is not None:
        result, repair_reports = _repair_casualties(
            result, list(net_names), trial_result, set(protected_nets),
            params, extra_power_nets=tuple(extra_power_nets),
            progress_cb=progress_cb, should_cancel=should_cancel,
        )
    if result.nets_failed and result.pcb_tree is not None:
        shove_model = board_model(result.pcb_tree)
        still_failed = [n for n in net_names if n in result.failed_reasons]
        shove_model, shove_tree, shove_reports = retry_failed_with_shove(
            shove_model, result.pcb_tree, still_failed, set(protected_nets),
            params, progress_cb=progress_cb, should_cancel=should_cancel,
        )
        result = _adopt_shove_fixes(result, shove_tree, shove_reports)
    if result.nets_failed and result.pcb_tree is not None:
        sig_model = board_model(result.pcb_tree)
        still_failed = [n for n in net_names if n in result.failed_reasons]
        sig_model, sig_tree, signal_shove_reports = (
            retry_failed_with_signal_shove(
                sig_model, result.pcb_tree, still_failed,
                set(protected_nets), params,
                extra_power=tuple(extra_power_nets),
                progress_cb=progress_cb, should_cancel=should_cancel,
            )
        )
        result = _adopt_shove_fixes(result, sig_tree, signal_shove_reports)
    return result, {"trial_result": trial_result,
                     "refine_result": refine_result,
                     "refine_adopted": refine_adopted,
                     "refine_carry": carry_report,
                     "repair_reports": repair_reports,
                     "shove_reports": shove_reports,
                     "signal_shove_reports": signal_shove_reports}
