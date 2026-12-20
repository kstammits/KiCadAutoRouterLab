"""Stage D: fine re-smoothing against the pinned final matrix (auto-runs
unless opted out).

After rough routing (low ``smooth_effort``) or order search, Polish
re-smooths already-routed nets one at a time at a higher effort: each
net's copper is lifted from a fresh matrix holding every other net's
final copper, re-smoothed through the effort ladder, and kept when the result is
gate-clean and shorter — or, within the wire tolerance, longer with
strictly fewer sharp joints (wire alone never vetoes a solution).
Between rungs the roomiest within tolerance of the shortest wins, so a
wider swoop beats a grazer when it costs almost nothing. Nothing is
re-searched (no A*), via/layer topology never moves, and a net that
cannot improve keeps its incoming copper — Polish never fails a routed
net.

Before the rung ladder, terminal exits that leave diagonally or hook
near their pad get a short orthogonal fanout stub (row-fanout repair),
so Polish also fixes exit direction — the defect class the shape scorer
cannot see. The stubbed base feeds the same rungs under the same gates;
clean exits are untouched.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Tuple

import numpy as np

from ..board_model import BoardModel
from .grid import RoutingGrid
from .measure import measure_net_copper
from .obstacles import (
    build_fanout_cost,
    build_occupancy_grid,
    own_net_hard_cells,
    static_fingerprint,
    track_corridor_radius_cells,
    via_halo_radius_cells,
)
from .output import routes_to_tracks_vias
from .pair import _cand_wire_mm
from .params import RoutingParams, resolve_clearance
from .stage_chunks import (
    _apply_route_to_grid,
    _branch_cells,
    _branch_paths,
    _rip_up_nets_from_model,
    _terminals_for_net,
    union_paths,
)
from .stage_grid import _width_cells
from .stage_smooth import _smooth_result
from .router import SECONDARY_BLOCKED, RoutingCancelled
from .router import RouteResult as NetRouteResult
from .smooth import (
    effort_rungs,
    own_net_soft_mask,
    resolve_config as resolve_smooth_config,
)
from .stitch import _region_masks as _board_region_masks
from .swoop import _SHARP_JOINT_DEG, _turn_angle_deg, score_result_pieces
from .verify import fitted_pieces_violate, gate_touch_margin, share_group_key
from .verify import _tally as _gate_tally, _record as _gate_record
from .verify import _touch_margin as _full_touch_margin
from . import verify as _verify_mod


def _emitted_sharps(route, res_mm: float) -> int:
    """Sharp joints of the copper emission would draw.

    Fitted arc-chains where present; else straight-chord branch joints
    (mirrors ``output.py``'s branch-by-branch selection). Without this,
    a net with no fitted pieces scores zero sharps no matter how hooked
    its emitted chords are, and no shape win can ever adopt.
    """
    try:
        fitted = tuple(getattr(route, "arc_pieces", ()) or ())
        branches = [list(b) for b in _branch_paths(route)]
    except (TypeError, ValueError, AttributeError):
        return 0
    if fitted and len(fitted) == len(branches) and any(fitted):
        try:
            return int(score_result_pieces(route, res_mm).get(
                "sharp_joints", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            pass
    total = 0
    for path in branches:
        if len(path) < 3:
            continue
        for a, b, c in zip(path, path[1:], path[2:]):
            try:
                v1 = (float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
                v2 = (float(c[0]) - float(b[0]), float(c[1]) - float(b[1]))
            except (TypeError, ValueError, IndexError):
                continue
            ang = _turn_angle_deg(v1, v2)
            if ang is not None and ang >= float(_SHARP_JOINT_DEG):
                total += 1
    return total


def _emitted_shape(net_name, result, routing_grid, width_map,
                   params) -> Optional[dict]:
    """Honest emitted-copper measure for one route result.

    Converts exactly as the writeback would (same branch-by-branch
    selection) and scores the emitted tracks/arcs — never the
    in-memory wire field, which a refit can leave behind while the
    shipped copper changes under it. None when conversion fails.
    """
    try:
        tracks, _vias, arcs = routes_to_tracks_vias(
            {net_name: result}, routing_grid,
            net_class_widths=dict(width_map or {}),
            default_width_mm=float(params.track_width_mm),
            power_width_mm=float(params.power_width_mm),
            via_size_mm=float(params.via_size_mm),
            via_drill_mm=float(params.via_drill_mm))
    except Exception:
        return None
    try:
        return measure_net_copper(
            [t for t in tracks if t.net_name == net_name],
            [a for a in arcs if a.net_name == net_name])
    except Exception:
        return None


def _rung_wire_mm(net_name, cand, routing_grid, width_map,
                   params, res_mm: float) -> Tuple[float, str]:
    """Shipped-wire length of one polish rung candidate.

    Returns ``(wire_mm, source)``. The emitted path converts the
    candidate exactly as the writeback would and measures that copper
    — internal piece wire (chord-sampled arcs) can disagree with what
    ships, and rung selection must compare shipped lengths.
    ``source`` is ``"emitted"``; when conversion fails the helper falls
    back to the never-stale internal recompute (``"internal-fallback"``)
    so a conversion failure can never lose a candidate.
    """
    shape = None
    try:
        shape = _emitted_shape(
            net_name, cand, routing_grid, width_map, params)
    except Exception:
        shape = None
    if shape is not None:
        try:
            wire = float(shape.get("wire_mm", math.inf))
        except (TypeError, ValueError):
            wire = math.inf
        if math.isfinite(wire):
            return wire, "emitted"
    try:
        return float(_cand_wire_mm(cand, res_mm)), "internal-fallback"
    except Exception:
        try:
            return float(getattr(cand, "wire_mm", math.inf)), "internal-fallback"
        except (TypeError, ValueError):
            return math.inf, "internal-fallback"


def _shape_no_worse(after: dict, before: dict, eps: float = 1e-9) -> bool:
    """Pareto bar on emitted shape: no curvature metric regresses."""
    for key in ("traps", "sharps", "arc_kinks"):
        if after.get(key, 0) > before.get(key, 0):
            return False
    return (after.get("max_turn_deg", 0.0)
            <= before.get("max_turn_deg", 0.0) + 1e-6)


def _shape_better_somewhere(after: dict, before: dict,
                            eps: float = 1e-9) -> bool:
    """At least one emitted-shape metric strictly improves."""
    for key in ("traps", "sharps", "arc_kinks"):
        if after.get(key, 0) < before.get(key, 0):
            return True
    return (after.get("max_turn_deg", 0.0)
            < before.get("max_turn_deg", 0.0) - 1e-6)


def _terminal_kinks(route) -> int:
    """Branch ends hugging a sharp joint (pad hooks).

    Counts ends with a >=_SHARP_JOINT_DEG joint within 4 cells — the
    hook signature (a dive-and-jog right at the copper-pad junction).
    A fanout stub's designed turn sits a full stub leg (~9 cells) out,
    so repair can only lower this count, never raise it.
    """
    from .tangent import _end_kinked
    total = 0
    try:
        branches = [list(b) for b in _branch_paths(route)]
    except (TypeError, ValueError, AttributeError):
        return 0
    for path in branches:
        if len(path) < 3:
            continue
        try:
            if _end_kinked(path, 0, span_cells=4.0):
                total += 1
            if _end_kinked(path, -1, span_cells=4.0):
                total += 1
        except (TypeError, ValueError, AttributeError, IndexError):
            continue
    return total


def _terminal_revisits(route) -> int:
    """Branch ends the copper doubles back on.

    Counts ends with a same-layer waypoint — other than the end cell
    and its immediate neighbor — within _END_MATCH_CELLS. A fanout
    stub opposing the local branch direction freezes a pad->stub->pad
    hairpin into the copper (the pull cannot remove pinned doubling,
    and the fitter chokes on it downstream as dangling dust), so such
    candidates must never adopt.
    """
    from .tangent import _END_MATCH_CELLS
    try:
        span = int(_END_MATCH_CELLS)
    except (TypeError, ValueError):
        span = 3
    total = 0
    try:
        branches = [list(b) for b in _branch_paths(route)]
    except (TypeError, ValueError, AttributeError):
        return 0
    for path in branches:
        if len(path) < 3:
            continue
        for end_idx in (0, len(path) - 1):
            try:
                ec = int(path[end_idx][0])
                er = int(path[end_idx][1])
                el = int(path[end_idx][2])
            except (TypeError, ValueError, IndexError):
                continue
            for k, w in enumerate(path):
                if k == end_idx:
                    continue
                if end_idx == 0 and k == 1:
                    continue
                if end_idx == len(path) - 1 and k == len(path) - 2:
                    continue
                try:
                    same_layer = int(w[2]) == el
                    near = (abs(int(w[0]) - ec) + abs(int(w[1]) - er)
                            <= span)
                except (TypeError, ValueError, IndexError):
                    continue
                if same_layer and near:
                    total += 1
                    break
    return total


# Tolerance band for rung selection: among gate-clean rungs within 10% of
# the shortest, keep the roomiest (largest true copper margin) instead of
# the shortest. A wider swoop wins only when it costs almost nothing;
# adoption below still requires beating the incoming copper, so polish
# never grows wire.
POLISH_WIRE_TOLERANCE = 1.10


def _crossing_veto(branches, arc_pieces) -> bool:
    """True when emitted copper self-intersects away from shared joints.

    Interior-interior crossings (``"x"``) are never legitimate routed
    geometry: a loop always contains a deletable arc, so a candidate
    that introduces one is rejected outright. Endpoint-interior
    touches (``"t"``) are joints — T-junctions, stubs meeting trunks,
    branch endpoints landing on shared copper — and are always
    allowed. Likewise any crossing within half a cell of a branch
    endpoint is treated as a near-joint, not a loop. Fitted arcs
    participate exactly as emitted (flattened by the shared helper),
    since vetoing needs no anchor surgery — only detection.
    """
    from .verify import emitted_crossings
    try:
        found = emitted_crossings(branches, arc_pieces)
    except Exception:
        return False
    if not found:
        return False
    try:
        ends = set()
        for b in branches or ():
            if not b:
                continue
            try:
                ends.add((float(b[0][0]), float(b[0][1]),
                          int(b[0][2])))
                ends.add((float(b[-1][0]), float(b[-1][1]),
                          int(b[-1][2])))
            except (TypeError, ValueError, IndexError):
                continue
    except Exception:
        ends = set()
    for px, py, lay, _pa, _pb, kind in found:
        if kind == "t":
            continue
        try:
            fx, fy = float(px), float(py)
        except (TypeError, ValueError):
            continue
        try:
            near_joint = any(
                el == lay and abs(ex - fx) <= 0.5 and abs(ey - fy) <= 0.5
                for ex, ey, el in ends)
        except Exception:
            near_joint = False
        if near_joint:
            continue
        return True
    return False


def polish_routes(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    effort: float,
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between nets
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Re-smooth routed nets at ``effort`` against the pinned matrix.

    Args:
        all_results: net -> route result (only ``success`` entries with a
            path are candidates; the dict itself is never mutated).
        width_map: net -> emitted track width (route-time resolution).
        model: current board model (holds the routed copper as tracks).
        routing_grid: grid the routes were built on.
        params: routing params (clearance/via geometry; ``smooth_effort``
            is overridden by ``effort``).
        net_names: nets to polish, in order (each sees earlier nets'
            accepted copper).
        effort: target smoother engagement (see ``smooth.resolve_config``;
            <= 0 is a no-op returning the inputs unchanged).

    Returns ``(new_results, report)`` where ``new_results`` maps every
    input net to its (possibly improved) result and ``report`` carries
    per-net ``{status, wire_before_mm, wire_after_mm}`` plus totals.
    ``status`` is ``polished`` / ``kept`` (clean but neither shorter
    nor sharper-fewer within tolerance, or nothing to gain) /
    ``reverted`` (no gate-clean rung) / ``skipped``
    (unroutable input: missing result, no path, or unknown width).
    """
    report: dict = {"nets": {}, "polished": 0, "kept": 0, "reverted": 0,
                    "skipped": 0, "wire_saved_mm": 0.0, "effort": float(effort),
                    "rung_wire_sources": {"emitted": 0,
                                          "internal-fallback": 0}}
    new_results = dict(all_results)
    if float(effort) <= 0.0:
        for name in net_names:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0}
            report["skipped"] += 1
        return new_results, report

    res_mm = routing_grid.resolution_mm
    targets = [n for n in net_names if isinstance(n, str) and n]
    ripped = _rip_up_nets_from_model(model, targets)
    try:
        base = build_occupancy_grid(ripped, routing_grid,
                                    default_clearance_mm=params.clearance_mm,
                                    via_extra_mm=params.via_clearance_extra_mm)
    except Exception:
        for name in targets:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0}
            report["skipped"] += 1
        return new_results, report
    try:
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        region_masks = []
    multi_region = bool(getattr(model, "board_regions", ())) and len(region_masks) > 1

    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    total = len(targets)
    for done, net_name in enumerate(targets):
        if progress_cb is not None:
            try:
                progress_cb(net_name, done, total)
            except Exception:  # user callback must not break routing
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before polish of "
                                   f"{net_name}")
        current = cur.get(net_name)
        width_mm = width_map.get(net_name)
        if current is None or width_mm is None:
            report["nets"][net_name] = {"status": "skipped",
                                        "wire_before_mm": 0.0,
                                        "wire_after_mm": 0.0}
            report["skipped"] += 1
            continue
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        try:
            improved, _pinfo = _polish_one(
                net_name, current, float(width_mm), model, ripped,
                routing_grid, base, cur, width_map, params,
                float(effort), res_mm, region_masks, multi_region,
                extra_power_nets,
            )
        except RoutingCancelled:
            raise
        except Exception:
            improved, _pinfo = None, {}
        if improved is None:
            report["nets"][net_name] = {"status": "reverted",
                                        "wire_before_mm": wire_before,
                                        "wire_after_mm": wire_before}
            report["reverted"] += 1
            continue
        for src, cnt in ((_pinfo or {}).get("rung_wire_sources") or {}).items():
            if src in report["rung_wire_sources"]:
                try:
                    report["rung_wire_sources"][src] += int(cnt)
                except (TypeError, ValueError):
                    pass
        wire_after = float(getattr(improved, "wire_mm", wire_before) or wire_before)
        try:
            tol = float(getattr(params, "polish_wire_tolerance", POLISH_WIRE_TOLERANCE)
                        or POLISH_WIRE_TOLERANCE)
        except (TypeError, ValueError):
            tol = POLISH_WIRE_TOLERANCE
        if not math.isfinite(tol) or tol < 1.0:
            tol = POLISH_WIRE_TOLERANCE
        # Honest keep-if-better: compare what would actually ship.
        # The route's wire field can stand still while a refit lengthens
        # the emitted copper (s2j5nt J2 +36% at identical wire_mm), so
        # the adoption compares converted + measured copper, never the
        # in-memory field. Falls back to the field comparison
        # only when conversion fails.
        eb = _emitted_shape(net_name, current, routing_grid, width_map,
                            params)
        ea = _emitted_shape(net_name, improved, routing_grid, width_map,
                            params)
        if eb is not None and ea is not None:
            ew_before, ew_after = eb["wire_mm"], ea["wire_mm"]
            adopt = ew_after < ew_before - 1e-9
            if not adopt and ew_after <= ew_before * tol + 1e-9:
                # Longer shipped copper may still win when the emitted
                # shape Pareto-improves (no metric regresses, at least
                # one gets better) — count drops alone are not enough
                # (a 134-degree hairpin is not "fewer sharps").
                adopt = (_shape_no_worse(ea, eb)
                         and _shape_better_somewhere(ea, eb))
            wire_before, wire_after = ew_before, ew_after
        else:
            adopt = wire_after < wire_before - 1e-9
            if not adopt and wire_after <= wire_before * tol + 1e-9:
                # Longer copper may still win when it removes sharp joints:
                # never veto a solution for wire alone. Equal-or-more sharps
                # with longer wire buys nothing — revert that. Joints are
                # counted on the emitted copper: fitted pieces where they
                # exist, else the straight chords (a piece-less net scores
                # zero sharps otherwise, and no shape win could ever adopt).
                try:
                    sb = _emitted_sharps(current, res_mm)
                    sa = _emitted_sharps(improved, res_mm)
                except Exception:
                    sb, sa = 0, 1
                adopt = sa < sb
                # No exit-repair fallback: a fanout stub that neither
                # shortens the copper nor removes emitted sharps is
                # reshuffling, not repair — terminal-kink/revisit tallies
                # move without the emitted shape improving (s21:
                # C1Output/C2OutCV/C2OutCVLED stubs adopted on ta<tb with
                # sa==sb and wire up or flat). The stubbed chain still
                # competes under the wire/sharps rules above, so proven
                # exit fixes (s21 C2TubeOut, sa 3->2) keep adopting.
        if adopt:
            new_results[net_name] = improved
            cur[net_name] = improved
            report["nets"][net_name] = {"status": "polished",
                                        "wire_before_mm": wire_before,
                                        "wire_after_mm": wire_after,
                                        "emitted_before": eb,
                                        "emitted_after": ea}
            report["polished"] += 1
            report["wire_saved_mm"] += wire_before - wire_after
        else:
            report["nets"][net_name] = {"status": "kept",
                                        "wire_before_mm": wire_before,
                                        "wire_after_mm": wire_before,
                                        "emitted_before": eb,
                                        "emitted_after": eb}
            report["kept"] += 1
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_saved_mm"] = round(report["wire_saved_mm"], 3)
    return new_results, report


def _polish_one(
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
    effort: float,
    res_mm: float,
    region_masks,
    multi_region: bool,
    extra_power_nets: Collection[str],
    obstacles=None,
) -> Optional[NetRouteResult]:
    """Re-smooth one net against pinned copper; None when not improvable.

    ``base`` holds every net's copper except the polish targets (ripped at
    the model level); other targets' current branches are stamped on a
    copy. Strict gate: any violation reverts, no touch-vs-graze fallback —
    the incoming copper already passed emission once.
    """
    clearance_mm = resolve_clearance(model, params, net_name)
    margin_mm = max(0.0, float(getattr(params, "fanout_margin_mm", 0.0) or 0.0))
    track_half_mm = width_mm / 2.0
    if obstacles is None:
        # Per-net scope cache: accepted copper is stamped between nets,
        # so the model mutates per _polish_one call — build fresh per
        # net and amortize over that net's whole candidate loop. The
        # ranking margin reads pads/vias only: the cheap build (no
        # track/arc resampling). _MEASURE_RANKING_MARGIN's full-margin
        # probe keeps a fresh build — it needs every kind, and the
        # flag is off by default.
        obstacles = _verify_mod._ForeignCopper(
            model, routing_grid, kinds=("pad", "via"))
    secondary = build_fanout_cost(
        model, routing_grid, net_name,
        clearance_mm=clearance_mm,
        track_half_mm=track_half_mm,
        extra_margin_mm=margin_mm,
        via_extra_mm=float(getattr(params, "via_clearance_extra_mm", 0.0) or 0.0),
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
    # Cross-net shared emit-gate index (same scheme as the route path):
    # own hard cells + a group key covering confinement identity, so
    # repeated polishes reuse one base index instead of rebuilding.
    # The unconfined case shares the route path's region tag (-1).
    try:
        _own_3d = own_net_hard_cells(
            model, routing_grid, net_name,
            clearance_mm=clearance_mm, track_half_mm=track_half_mm,
            via_extra_mm=float(getattr(params, "via_clearance_extra_mm", 0.0) or 0.0),
        )
        _vias_fp = hash(tuple(model.vias))
    except TypeError:
        _own_3d, _vias_fp = None, hash(repr(tuple(model.vias)))
    if _own_3d is None:
        _verify_share = None
    else:
        # Unconfined polishes share the route path's region tag (-1);
        # union-confined ones key on the union content.
        _tag = -1
        if multi_region and region_masks:
            try:
                _tag = ("union", hash(np.ascontiguousarray(union).tobytes()))
            except (NameError, TypeError, ValueError):
                _tag = -1
        _verify_share = (share_group_key(
            static_fingerprint(model), _vias_fp, routing_grid,
            clearance_mm, track_half_mm, margin_mm, _tag), _own_3d)
    cost = base.copy()
    corridor = _width_cells(width_mm, res_mm)
    clearance_radius = track_corridor_radius_cells(
        width_mm, clearance_mm + margin_mm, res_mm)
    via_radius = via_halo_radius_cells(
        params.via_size_mm, clearance_mm, track_half_mm, res_mm,
        extra_mm=float(getattr(params, "via_clearance_extra_mm", 0.0) or 0.0))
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
                float(other_width) / 2.0, res_mm,
                extra_mm=float(getattr(params, "via_clearance_extra_mm", 0.0) or 0.0)),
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

    # Fanout-first exits: a terminal that leaves diagonally or hooks near
    # its pad (row-fanout repair) gets a short orthogonal stub before the
    # rung loop, so Polish fixes exit direction — the failure mode the
    # shape scorer cannot see. The stubbed base feeds the same rungs and
    # the same roomiest-within-tolerance selection; a dirty or longer
    # stub pre-pass falls back to the incoming copper, so behavior is
    # unchanged when no exit needs repair. Stub ends stay pinned through
    # the rungs so the pull cannot shortcut back across the halo it
    # just left; adoption still requires beating the incoming copper.
    _start = current
    _pin_extra: set = set()
    _fanout = False
    try:
        from .tangent import tangent_exit_stubs as _fanout_stubs
        _sb, _sp = _fanout_stubs(
            current, model, net_name, routing_grid, cost,
            soft_mask, blocked, clearance_mm, track_half_mm,
            max(max(0, corridor - 1), max(0, clearance_radius)),
            max(0, corridor - 1),
            set(pinned),
        )
    except Exception:
        _sb, _sp = None, set()
    _fanout = _sb is not None
    if _sb is not None:
        try:
            from .stage_smooth import smooth_cfg_kwargs as _sckw0
            _sun = union_paths(_sb, coerce_int=True)
            _sraw = replace(
                current,
                branches=tuple(tuple(b) for b in _sb),
                path=_sun,
            )
            _scfg = resolve_smooth_config(2.0, params)
            _scand = _smooth_result(
                _sraw, cost, routing_grid, corridor,
                pinned=set(pinned) | set(_sp),
                soft_mask=soft_mask,
                blocked_mask=blocked,
                fit_arcs=_scfg["fit_arcs"],
                max_radius_mm=_scfg["max_radius_mm"],
                min_leg_mm=_scfg["min_leg_mm"],
                sample_mm=_scfg["sample_mm"],
                keep_min_radius_mm=_scfg["keep_min_radius_mm"],
                min_radius_mm=_scfg["min_radius_mm"],
                **_sckw0(_scfg),
            )
            if not fitted_pieces_violate(
                list(_branch_paths(_scand)),
                tuple(getattr(_scand, "arc_pieces", ()) or ()),
                blocked, routing_grid, share=_verify_share,
            ):
                _start = _scand
                _pin_extra = set(_sp)
        except Exception:
            pass

    best: Optional[NetRouteResult] = None
    best_wire = math.inf
    clean: List[Tuple[object, float, float]] = []  # (cand, wire, margin)
    rung_sources = {"emitted": 0, "internal-fallback": 0}
    # When a fanout stub fired, run the ladder twice: once from the
    # incoming copper (as before) and once from the stubbed base with
    # the stub ends pinned so the pull cannot shortcut the fresh ray
    # back across the halo. Both chains pool into the same roomiest-
    # within-tolerance selection, so a stub that constrains the pull
    # badly simply loses to the unpinned chain.
    _chains = [(current, set(pinned))]
    _m_full: dict = {}  # H4 measurement: full-class margin per candidate
    if _start is not current:
        _chains.append((_start, set(pinned) | _pin_extra))
    for _base, _bpins in _chains:
        best = None
        best_wire = math.inf
        for sub in effort_rungs(effort):
            cfg = resolve_smooth_config(sub, params)
            from .stage_smooth import smooth_cfg_kwargs as _sckw
            cand = _smooth_result(
                best if best is not None else _base,
                cost, routing_grid, corridor,
                pinned=set(_bpins), soft_mask=soft_mask,
                blocked_mask=blocked,
                fit_arcs=cfg["fit_arcs"],
                max_radius_mm=cfg["max_radius_mm"],
                min_leg_mm=cfg["min_leg_mm"],
                sample_mm=cfg["sample_mm"],
                keep_min_radius_mm=cfg["keep_min_radius_mm"],
                min_radius_mm=cfg["min_radius_mm"],
                **_sckw(cfg),
            )
            if fitted_pieces_violate(
                list(_branch_paths(cand)),
                tuple(getattr(cand, "arc_pieces", ()) or ()),
                blocked, routing_grid, share=_verify_share,
            ):
                continue
            # Self-intersecting copper is never the intended shape: a
            # loop always contains a deletable arc, so veto candidates
            # that introduce one (joints and T-touches are exempt —
            # see _crossing_veto).
            try:
                _vetoed = _crossing_veto(
                    list(_branch_paths(cand)),
                    tuple(getattr(cand, "arc_pieces", ()) or ()))
            except Exception:
                _vetoed = False
            if _vetoed:
                _gate_tally("polish_gate.crossing_veto")
                continue
            # Rung choice compares shipped wire (emitted conversion), not
            # the in-memory field: chord-sampled internal wire can rank
            # arc-heavy rungs differently from the copper that ships.
            wire, wsrc = _rung_wire_mm(
                net_name, cand, routing_grid, width_map, params, res_mm)
            rung_sources[wsrc] = rung_sources.get(wsrc, 0) + 1
            if best is None or wire < best_wire:
                best, best_wire = cand, wire
            try:
                _, margin = gate_touch_margin(
                    list(_branch_paths(cand)),
                    tuple(getattr(cand, "arc_pieces", ()) or ()),
                    routing_grid, model, net_name, track_half_mm,
                    obstacles=obstacles,
                )
            except Exception:
                margin = float("-inf")
            clean.append((cand, wire, margin))
            _gate_tally("polish_gate.candidates_ranked")
            if _verify_mod._MEASURE_RANKING_MARGIN:
                try:
                    _full_margin = _full_touch_margin(
                        list(_branch_paths(cand)),
                        tuple(getattr(cand, "arc_pieces", ()) or ()),
                        routing_grid, model, net_name, track_half_mm,
                    )
                except Exception:
                    _full_margin = float("-inf")
                _m_full[id(cand)] = _full_margin
    if not clean:
        return None, {"fanout": False, "rung_wire_sources": rung_sources}
    # Roomiest within tolerance of the shortest wins, so a wider swoop
    # beats a grazer when it costs almost nothing; ties (including
    # all-clear boards where every margin is inf) fall back to the
    # shortest.
    shortest = min(wire for _, wire, _ in clean)
    try:
        _tol = float(getattr(params, "polish_wire_tolerance", POLISH_WIRE_TOLERANCE)
                     or POLISH_WIRE_TOLERANCE)
    except (TypeError, ValueError):
        _tol = POLISH_WIRE_TOLERANCE
    if not math.isfinite(_tol) or _tol < 1.0:
        _tol = POLISH_WIRE_TOLERANCE
    cap = shortest * _tol + 1e-9
    band = [c for c in clean if c[1] <= cap]
    # A candidate that drops a pad-hugging kink or a doubled-back exit
    # outranks roominess: the eye reads clean exits, not margins.
    # (No stub fired, or nothing beats the incoming copper, and selection
    # is exactly the roomiest rule — so a stub that only constrains
    # the pull can never displace a better candidate.)
    pool = band
    if _fanout:
        try:
            _tk_cur = (_terminal_kinks(current),
                       _terminal_revisits(current))
            _tk = {id(c): (_terminal_kinks(c[0]),
                           _terminal_revisits(c[0])) for c in band}
            _best_tk = min(_tk.values())
        except (TypeError, ValueError):
            _best_tk, _tk_cur = None, None
        if _best_tk is not None and _best_tk < _tk_cur:
            _fixed = [c for c in band if _tk[id(c)] <= _best_tk]
            if _fixed:
                pool = _fixed
    best, best_wire, _ = min(
        pool,
        key=lambda c: (-c[2], c[1]),
    )
    _gate_tally("polish_gate.rank_rounds")
    if _verify_mod._MEASURE_RANKING_MARGIN:
        # H4: would full-class margin pick a different winner from the
        # same pool? Recorded for offline replay of the roomiest rule
        # (pool as indices into options: pool holds clean tuples, whose
        # ids are useless offline).
        try:
            _opt_index = {id(t): i for i, t in enumerate(clean)}
            _gate_record("polish_rank_round", {
                "tol": float(_tol),
                "winner_id": id(best),
                "pool_ids": [id(c) for c in pool],
                "pool_idx": [_opt_index[id(t)] for t in pool],
                "options": [(float(w), float(m),
                             float(_m_full.get(id(c), float("-inf"))),
                             id(c)) for c, w, m in clean],
            })
        except Exception:
            pass
    return best, {"fanout": bool(_fanout),
                   "rung_wire_sources": rung_sources}
