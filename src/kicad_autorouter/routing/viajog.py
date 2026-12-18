"""Stage H (standard flow): via-jog elimination against the pinned final matrix.

Mirrors the Stage-E reflow skeleton (lift one net's copper from a matrix
holding everyone else's, repair locally, keep iff gate-clean) but fixes
hidden kinks across via layer changes instead of re-smoothing shape.
The route-time smoother freezes vias by design (per-run isolation), so
touchback nubs (trace dives into a via and returns along the same line)
and via-window jogs survive to emission — invisible to the seg-joint
ruler, which skips via-adjacent pairs. Nets are ranked worst-first by
the ruler's own via-jog count; each candidate gets one repair attempt
at its worst jog:

- touchback (jog >= 170 deg): splice the out-and-back stub out of the
  branch waypoints outright (wire strictly shrinks), then refit;
- general jog: re-pull a ``viajog_window_mm`` path-distance window
  around the via with the existing branch smoother (via + ends pinned),
  then refit.

A repair is adopted only when the fitted copper is gate-clean, within
the per-net wire tolerance, removes or softens the jog, and adds no
new sharp joints. Vias/pins never move except a touchback splice, which
keeps the surviving layer transition at its cell; unimprovable nets keep
their incoming copper — the stage never fails a routed net.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Set, Tuple

import numpy as np

from ..board_model import BoardModel, board_model
from ..drc import run_drc_on_tree
from .grid import RoutingGrid
from .measure import emitted_deltas
from .obstacles import (
    build_fanout_cost,
    build_occupancy_grid,
    track_corridor_radius_cells,
    via_halo_radius_cells,
)
from .output import routes_to_tracks_vias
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
    _flood_cover,
    _group_terminals_by_region,
    _rip_up_nets_from_model,
    _terminals_for_net,
    union_paths,
)
from .stage_grid import _tht_sites_by_net, _width_cells
from .stitch import _region_masks as _board_region_masks
from .swoop import _iter_copper_joints, _joint_angle_deg, _piece_dirs
from .verify import commit_shaped_copper, fitted_pieces_violate


# Jog angle that counts as an out-and-back touchback (degrees). At 170+
# the branch reverses through the via instead of turning, so the stub
# between the window ends is pure waste and spliced outright.
_TOUCHBACK_DEG = 170.0


def _jog_spots(branch_pieces, min_deg: float = 30.0) -> List[dict]:
    """Locate via-runs with copper on both sides and their jog angle.

    One spot per maximal consecutive via run (shared neighbor pair).
    ``via_cell`` is the run's first via cell (grid-float coords).
    Angles below ``min_deg`` are not jogs (matches the ruler bar).
    """
    spots: List[dict] = []
    dirs_in, dirs_out = _piece_dirs(branch_pieces)
    copper = [m for m, p in enumerate(branch_pieces) if p[0] != "via"]
    k = 0
    n = len(branch_pieces)
    while k < n:
        if branch_pieces[k][0] != "via":
            k += 1
            continue
        m = k
        while m + 1 < n and branch_pieces[m + 1][0] == "via":
            m += 1
        prev_m = next((c for c in reversed(copper) if c < k), None)
        next_m = next((c for c in copper if c > m), None)
        if prev_m is not None and next_m is not None:
            ang = _joint_angle_deg(dirs_out[prev_m], dirs_in[next_m])
            if ang is not None and ang >= min_deg:
                v = branch_pieces[k]
                spots.append({
                    "angle_deg": ang,
                    "via_idx": k,
                    "before_idx": prev_m,
                    "after_idx": next_m,
                    "via_cell": (v[1], v[2]),
                })
        k = m + 1
    spots.sort(key=lambda s: -s["angle_deg"])
    return spots


def _branch_jogs(branch_pieces, min_deg: float = 30.0) -> Tuple[int, float]:
    """(jog count, max jog deg) over a branch's fitted pieces."""
    spots = _jog_spots(branch_pieces, min_deg=min_deg)
    if not spots:
        return 0, 0.0
    return len(spots), max(s["angle_deg"] for s in spots)


def _whole_jogs(all_pieces, min_deg: float = 30.0) -> Tuple[int, float]:
    """(jog count, max jog deg) summed over a net's branches."""
    jogs, maxjog = 0, 0.0
    for br in all_pieces or ():
        try:
            c, m = _branch_jogs(list(br or []), min_deg=min_deg)
        except Exception:
            continue
        jogs += c
        maxjog = max(maxjog, m)
    return jogs, maxjog


def _branch_wire_mm(branch_waypoints, branch_pieces, res_mm: float) -> float:
    """Route-time wire convention for one branch (mirrors _smooth_result).

    Fitted-piece wire where arcs exist (emission uses them), smoothed
    waypoint chords elsewhere. Via markers are never copper.
    """
    from .smooth_pass import smoothed_wire_mm  # lazy: same cycle

    try:
        copper = [p for p in branch_pieces or () if p and p[0] in ("seg", "arc")]
    except Exception:
        copper = []
    if any(p[0] == "arc" for p in copper):
        from .biarc import pieces_wire_cells  # lazy: same cycle

        try:
            return float(pieces_wire_cells(copper)) * float(res_mm or 0.0)
        except Exception:
            return math.inf
    try:
        return float(smoothed_wire_mm(list(branch_waypoints or []),
                                      float(res_mm or 0.0)))
    except Exception:
        return math.inf


def _result_wire_mm(branches, all_pieces, res_mm: float) -> float:
    """Route-time wire convention summed over a net's branches."""
    total = 0.0
    branches = list(branches or [])
    all_pieces = list(all_pieces or [])
    for bi, branch in enumerate(branches):
        pieces = all_pieces[bi] if bi < len(all_pieces) else []
        w = _branch_wire_mm(branch, pieces, res_mm)
        if not math.isfinite(w):
            return math.inf
        total += w
    return total


def _shape_of_pieces(branch_pieces) -> Tuple[int, float, int]:
    """(via_jogs, max_jog_deg, sharp_joints) for one branch's pieces."""
    jogs, maxjog = _branch_jogs(branch_pieces)
    sharps = 0
    for _, _, ang in _iter_copper_joints(branch_pieces):
        if ang is not None and ang >= 30.0:
            sharps += 1
    return jogs, maxjog, sharps


def _find_transition(branch, via_cell) -> Optional[int]:
    """Waypoint index nearest ``via_cell`` (grid cells, int-rounded).

    Returns the closest waypoint to the jog's via cell within 2 cells,
    else None (defensive: skip the spot rather than splice blind).
    Same-layer run boundaries (pinned splits) emit via markers with no
    layer change, so callers must not assume a transition lives here —
    see ``_window_transitions``.
    """
    try:
        vc = (int(round(float(via_cell[0]))), int(round(float(via_cell[1]))))
    except (TypeError, ValueError):
        return None
    best: Optional[int] = None
    best_d = 2.0
    for t, w in enumerate(branch):
        try:
            d = math.hypot(float(w[0]) - vc[0], float(w[1]) - vc[1])
        except (TypeError, ValueError, IndexError):
            continue
        if d < best_d:
            best, best_d = t, d
    return best


def _window_transitions(branch, ws: int, we: int) -> List[int]:
    """Waypoint indices ``k`` in ``[ws, we)`` with a layer change at k."""
    out = []
    for k in range(max(0, ws), min(we, len(branch) - 1)):
        try:
            if branch[k][2] != branch[k + 1][2]:
                out.append(k)
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _window_around(branch, m: int, window_cells: float) -> Optional[Tuple[int, int]]:
    """Waypoint window ``(ws, we)`` centered on waypoint ``m``.

    Walks both directions until ``window_cells`` path distance is
    covered, so the repair sees the user-configured look distance of
    nearby copper. Clamped to branch ends; needs at least one waypoint
    on each side of ``m``.
    """
    try:
        span = max(1.0, float(window_cells))
    except (TypeError, ValueError):
        return None
    n = len(branch)
    if n < 3 or m <= 0 or m + 1 >= n:
        return None
    ws = m
    dist = 0.0
    while ws > 0 and dist < span:
        try:
            dist += math.hypot(branch[ws][0] - branch[ws - 1][0],
                               branch[ws][1] - branch[ws - 1][1])
        except (TypeError, ValueError, IndexError):
            break
        ws -= 1
    we = m
    dist = 0.0
    while we < n - 1 and dist < span:
        try:
            dist += math.hypot(branch[we + 1][0] - branch[we][0],
                               branch[we + 1][1] - branch[we][1])
        except (TypeError, ValueError, IndexError):
            break
        we += 1
    if ws >= m or we <= m or we - ws < 2:
        return None
    return ws, we


class _BranchesOnly:
    """Minimal :func:`_branch_cells` input (branch list, no result)."""

    def __init__(self, branches):
        self.branches = branches


def _dedup_consecutive(waypoints):
    """Drop consecutive duplicate waypoints (same cell AND layer).

    Same-cell different-layer pairs are via hops, not duplicates:
    collapsing them fuses copper across layers and emission then drops
    a midpoint via with gaps on both sides (unconnected + dangling
    copper downstream).
    """
    out = []
    for w in waypoints:
        if (out and out[-1][0] == w[0] and out[-1][1] == w[1]
                and out[-1][2] == w[2]):
            continue
        out.append(w)
    return out


def _splice_repull(branch, ws: int, we: int, smoothed_win) -> list:
    """Splice a re-pulled window back into its branch.

    The window-start waypoint ``branch[ws]`` lives only in
    ``smoothed_win[0]`` (``branch[:ws]`` excludes it), so the head
    must run through ``ws`` — dropping it severs the branch when it
    is a via landing, and the far side then jumps layers with no via
    cell (the +12V C11–C12 open: emitted copper split with every
    other adoption check green). The window end is safe either way:
    ``branch[we:]`` retains ``branch[we]``.
    """
    mid = list(smoothed_win)
    if ws > 0:
        head = list(branch[:ws + 1])
        mid = mid[1:]
    else:
        head = list(branch[:ws])
    if we < len(branch) - 1:
        mid = mid[:-1]
    return _dedup_consecutive(head + mid + list(branch[we:]))


def _touchback_splice(branch, ws: int, we: int, transitions: List[int],
                      via_cell) -> Optional[list]:
    """Splice an out-and-back stub out of ``branch[ws..we]``.

    Returns the repaired waypoint list, or None when the splice is
    declined. One real transition: keep it at the jog's own via cell on
    the entry side (the dropped interior must not hide a different
    transition). No transition (pinned-split pseudo-via): plain chord.
    """
    try:
        vc = (int(round(float(via_cell[0]))),
              int(round(float(via_cell[1]))))
    except (TypeError, ValueError):
        return None
    if transitions:
        # The surviving transition has to sit at the jog's own via
        # cell; otherwise the dropped interior hides copper we would
        # silently erase. Keep the full same-cell hop pair: dropping
        # either side fuses copper across layers and emission then
        # drops a midpoint via with gaps on both sides.
        k0 = transitions[0]
        try:
            hop_a = tuple(branch[k0])
            hop_b = tuple(branch[k0 + 1])
            here = {(int(hop_a[0]), int(hop_a[1])),
                    (int(hop_b[0]), int(hop_b[1]))}
        except (TypeError, ValueError, IndexError):
            return None
        if vc not in here:
            return None
        new_branch = _dedup_consecutive(
            list(branch[:ws]) + [hop_a, hop_b] + list(branch[we:]))
    else:
        new_branch = _dedup_consecutive(
            list(branch[:ws]) + list(branch[we:]))
    if len(new_branch) < 2:
        return None
    return new_branch


def rank_nets_for_viajog(
    all_results: Dict[str, NetRouteResult],
    min_deg: float,
    max_nets: int,
) -> List[str]:
    """Worst-first candidate order: via-jog count, then max jog, name.

    Only nets with at least one jog at or above ``min_deg`` can improve,
    so clean nets are never touched. Bounded by ``max_nets``; unroutable
    entries skipped. Pure function of results — no board access, and
    resolution-independent (angles are unit-free).
    """
    try:
        floor = float(min_deg)
    except (TypeError, ValueError):
        floor = 30.0
    scored: List[Tuple[str, int, float]] = []
    for name, result in all_results.items():
        if not isinstance(name, str) or not name:
            continue
        if not (getattr(result, "success", False)
                and getattr(result, "path", None)):
            continue
        try:
            branches = tuple(getattr(result, "arc_pieces", ()) or ())
        except Exception:
            continue
        jogs = 0
        maxjog = 0.0
        try:
            for br in branches:
                c, m = _branch_jogs(list(br or []), min_deg=floor)
                jogs += c
                maxjog = max(maxjog, m)
        except Exception:
            continue
        if jogs <= 0:
            continue
        scored.append((name, jogs, maxjog))
    scored.sort(key=lambda t: (-t[1], -t[2], t[0]))
    try:
        cap = max(0, int(max_nets))
    except (TypeError, ValueError):
        cap = 0
    return [name for name, _, _ in scored[:cap]]


def _viajog_one(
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
    """Repair the worst via-jog of one net against the pinned matrix.

    Returns ``(best, saw_clean)``: ``best`` is the repaired result (None
    when no repair beats the incoming copper); ``saw_clean`` tells
    whether any repair was gate-clean at all. Via/layer topology never
    moves except a touchback splice, which keeps the surviving layer
    transition at its cell; the     incoming copper always survives.
    """
    from .biarc import (  # lazy: same cycle as reflow (biarc gates here)
        fit_branch_arcs_with_sweeps,
    )
    from .smooth_pass import (  # lazy: same cycle
        smooth_branch_pieces,
    )
    from .stage_smooth import (  # lazy: same cycle
        smooth_cfg_kwargs as _sckw,
    )

    clearance_mm = resolve_clearance(model, params, net_name)
    margin_mm = max(0.0, float(getattr(params, "fanout_margin_mm", 0.0) or 0.0))
    track_half_mm = width_mm / 2.0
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
    cost = base.copy()
    corridor = _width_cells(width_mm, res_mm)
    clearance_radius = track_corridor_radius_cells(
        width_mm, clearance_mm + margin_mm, res_mm)
    hard_radius = max(0, corridor - 1)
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
    term_cells = {(c, r) for c, r, _ in terminals}
    try:
        soft_mask = own_net_soft_mask(model, routing_grid, net_name,
                                      clearance_mm=clearance_mm,
                                      track_half_mm=track_half_mm)
    except Exception:
        soft_mask = None

    try:
        tolerance = float(params.viajog_wire_tolerance)
    except (TypeError, ValueError):
        tolerance = 1.0
    try:
        min_deg = float(getattr(params, "viajog_min_deg", 30.0) or 30.0)
    except (TypeError, ValueError):
        min_deg = 30.0
    try:
        window_mm = float(getattr(params, "viajog_window_mm", 5.0) or 5.0)
    except (TypeError, ValueError):
        window_mm = 5.0
    window_cells = max(1.0, window_mm / res_mm) if res_mm > 0 else 5.0

    cfg = resolve_smooth_config(float(params.smooth_effort), params)
    _post = _sckw(cfg)
    max_r_cells = cfg["max_radius_mm"] / res_mm if res_mm > 0 else 0.0
    min_leg_cells = cfg["min_leg_mm"] / res_mm if res_mm > 0 else 0.0
    sample_cells = max(cfg["sample_mm"] / res_mm, 0.25) if res_mm > 0 else 0.25
    keep_cells = cfg["keep_min_radius_mm"] / res_mm if res_mm > 0 else 0.0
    min_r_cells = cfg["min_radius_mm"] / res_mm if res_mm > 0 else 0.0

    branches = [list(b) for b in (getattr(current, "branches", ()) or ())]
    old_pieces = [list(p) for p in (getattr(current, "arc_pieces", ()) or ())]
    if not branches:
        return None, False, []

    # Worst jog first across all branches of the net.
    spots = []
    for bi, br_pieces in enumerate(old_pieces):
        for s in _jog_spots(br_pieces, min_deg=min_deg):
            spots.append((bi, s))
    spots.sort(key=lambda t: -t[1]["angle_deg"])
    if not spots:
        return None, False, []

    saw_clean = False
    vetoed: List[dict] = []

    def _note(stage: str, bi: int, spot: dict, detail: str = "") -> None:
        try:
            vetoed.append({"net": net_name, "branch": int(bi),
                           "angle_deg": round(float(spot.get("angle_deg", 0.0)), 1),
                           "stage": str(stage),
                           "detail": str(detail or "")})
        except Exception:
            pass
    # Other branches' endpoints are Steiner attachments: a repair must
    # never move copper they land on.
    junction_cells: Set[Tuple[int, int]] = set()
    for ob in branches:
        if not ob:
            continue
        try:
            junction_cells.add((int(ob[0][0]), int(ob[0][1])))
            junction_cells.add((int(ob[-1][0]), int(ob[-1][1])))
        except (TypeError, ValueError, IndexError):
            continue
    for bi, spot in spots:
        branch = branches[bi]
        m = _find_transition(branch, spot["via_cell"])
        if m is None:
            _note("window", bi, spot)
            continue
        win = _window_around(branch, m, window_cells)
        if win is None:
            _note("window", bi, spot)
            continue
        ws, we = win
        transitions = _window_transitions(branch, ws, we)
        is_touchback = spot["angle_deg"] >= _TOUCHBACK_DEG
        new_branch = None
        # Touchback splice only when the window holds at most one real
        # transition and no terminal/junction the splice would erase.
        interior_anchors = set()
        for k in range(ws + 1, we):
            try:
                interior_anchors.add((int(branch[k][0]), int(branch[k][1])))
            except (TypeError, ValueError, IndexError):
                continue
        window_ends = set()
        for k in (ws, we):
            try:
                window_ends.add((int(branch[k][0]), int(branch[k][1])))
            except (TypeError, ValueError, IndexError):
                continue
        protected_inside = ((interior_anchors - window_ends)
                            & (set(term_cells) | junction_cells))
        if is_touchback and len(transitions) <= 1 and not protected_inside:
            new_branch = _touchback_splice(branch, ws, we, transitions,
                                           spot["via_cell"])
        if new_branch is None:
            # General jog (or declined splice): re-pull the window with
            # via + ends pinned, preserving the layer structure run by
            # run. Interior terminals, junctions, and real transition
            # cells stay frozen so topology never moves.
            keep_cells_pin = set(term_cells) | set(window_ends)
            keep_cells_pin |= {c for c in junction_cells
                               if c in interior_anchors}
            for t0 in transitions:
                try:
                    keep_cells_pin.add((int(branch[t0][0]),
                                        int(branch[t0][1])))
                    keep_cells_pin.add((int(branch[t0 + 1][0]),
                                        int(branch[t0 + 1][1])))
                except (TypeError, ValueError, IndexError):
                    continue
            try:
                smoothed_win, _win_pieces = smooth_branch_pieces(
                    [tuple(w) for w in branch[ws:we + 1]],
                    cost,
                    blocked_threshold=100,
                    corridor_radius=clearance_radius,
                    pinned=keep_cells_pin,
                    soft_mask=soft_mask,
                    blocked_mask=blocked,
                    hard_radius=hard_radius,
                    rank_radius_cells=max_r_cells,
                    max_radius_cells=max_r_cells,
                    min_leg_cells=min_leg_cells,
                    sample_spacing_cells=sample_cells,
                    keep_min_radius_cells=keep_cells,
                    min_radius_cells=min_r_cells,
                    end_leg_scale=_post["end_leg_scale"],
                )
            except Exception:
                _note("repull", bi, spot)
                continue
            if len(smoothed_win) < 2:
                _note("repull", bi, spot)
                continue
            # Splice the re-pulled window back (window-start kept:
            # it lives only in the repulled head — see _splice_repull).
            new_branch = _splice_repull(branch, ws, we, smoothed_win)
            if len(new_branch) < 2:
                _note("repull", bi, spot)
                continue
        # Refit the repaired branch run by run (pair-style: fit-only,
        # no re-pull — the waypoints are already the design).
        try:
            layer_of = int(new_branch[0][2])
        except (TypeError, ValueError, IndexError):
            _note("fit", bi, spot)
            continue
        run = [tuple(w) for w in [new_branch[0]]]
        runs = []
        for w in new_branch[1:]:
            try:
                lay = int(w[2])
            except (TypeError, ValueError, IndexError):
                continue
            if lay != layer_of:
                runs.append((run, layer_of))
                run = [tuple(w) for w in [w]]
                layer_of = lay
            else:
                run.append(tuple(w))
        runs.append((run, layer_of))
        new_branch_pieces: List[tuple] = []
        ok_fit = True
        prev_layer: Optional[int] = None
        for run_pts, lay in runs:
            if lay != prev_layer and prev_layer is not None:
                # Layer transition: same via-marker contract as the
                # smoother, so the ruler and the emitter see the via.
                # Single-waypoint runs emit only the marker (no copper
                # of their own); multi-waypoint runs are fitted below.
                new_branch_pieces.append(
                    ("via", float(run_pts[0][0]), float(run_pts[0][1]),
                     prev_layer, lay))
            prev_layer = lay
            if len(run_pts) < 2 or not (0 <= lay < cost.shape[0]):
                if len(run_pts) == 1 and 0 <= lay < cost.shape[0]:
                    continue  # blip: marker above already kept it
                ok_fit = False
                detail = (f"run_len={len(run_pts)} lay={lay} "
                          f"nlayers={cost.shape[0]} nruns={len(runs)}")
                _note("fit", bi, spot, detail)
                break
            try:
                rp = fit_branch_arcs_with_sweeps(
                    run_pts, cost[lay],
                    soft_mask[lay] if soft_mask is not None else None,
                    100, clearance_radius,
                    blocked[lay] if blocked is not None else None,
                    hard_radius,
                    set(term_cells),
                    max_r_cells, min_leg_cells, sample_cells,
                    keep_cells, _post["end_leg_scale"],
                    corner_min_radius_cells=min_r_cells,
                )
            except Exception:
                ok_fit = False
                _note("fit", bi, spot, "fit raised")
                break
            new_branch_pieces.extend(rp)
        if not ok_fit:
            # Already veto-noted at the failing run above.
            continue
        if not new_branch_pieces:
            _note("fit", bi, spot, "empty pieces")
            continue
        # Rebuild full branch/piece lists with the repaired branch.
        cand_branches = [list(b) for b in branches]
        cand_branches[bi] = [tuple(w) for w in new_branch]
        cand_pieces = [list(p) for p in old_pieces]
        while len(cand_pieces) <= bi:
            cand_pieces.append([])
        cand_pieces[bi] = list(new_branch_pieces)
        # Connectivity guard: a repair must never disconnect the net.
        # The +12V C11-C12 open came from a repull splice dropping a
        # via-landing waypoint — emitted copper split with the overlap
        # gate clean and every other adoption check green. Checked per
        # board region: the router confines each group to its own
        # copper, so only within-group splits veto.
        try:
            _conn_groups = [
                list(map(tuple, gt))
                for _, gt in _group_terminals_by_region(
                    model, routing_grid, net_name,
                    getattr(params, "allowed_layers", None))
                if len(gt) >= 2]
        except Exception:
            _conn_groups = []
        if _conn_groups:
            try:
                _conn_cells = set(
                    _branch_cells(_BranchesOnly(cand_branches)))
                _conn_prob = None
                for _gt in _conn_groups:
                    _conn_prob = _flood_cover(
                        _gt, _conn_cells, "viajog",
                        "candidate copper")
                    if _conn_prob is not None:
                        break
            except Exception:
                _conn_prob = None
            if _conn_prob is not None:
                _note("connectivity", bi, spot, _conn_prob)
                continue
        try:
            if fitted_pieces_violate(
                [tuple(tuple(w) for w in b) for b in cand_branches],
                tuple(tuple(p) for p in cand_pieces),
                blocked, routing_grid,
            ):
                _note("gate", bi, spot)
                continue
        except Exception:
            _note("gate", bi, spot)
            continue
        saw_clean = True
        # Adoption: the TARGET jog must be gone or softer at its own
        # via cell (matched by position, immune to marker-hygiene drift
        # elsewhere in the branch), the net as a whole must not gain
        # jogs, no new sharp joints, wire within tolerance (route-time
        # convention on both sides).
        try:
            old_j, old_m, old_s = _shape_of_pieces(old_pieces[bi] if bi < len(old_pieces) else [])
            new_j, new_m, new_s = _shape_of_pieces(new_branch_pieces)
            tot_old_j, tot_old_m = _whole_jogs(old_pieces, min_deg=min_deg)
            old_wire = _result_wire_mm(branches, old_pieces, res_mm)
            new_wire = _result_wire_mm(cand_branches, cand_pieces, res_mm)
        except Exception:
            _note("adopt", bi, spot)
            continue
        try:
            tvx = float(spot["via_cell"][0])
            tvy = float(spot["via_cell"][1])
        except (TypeError, ValueError):
            _note("adopt", bi, spot)
            continue
        target_new = [s for s in _jog_spots(new_branch_pieces, min_deg=0.0)
                      if math.hypot(s["via_cell"][0] - tvx,
                                    s["via_cell"][1] - tvy) <= 1.5]
        target_max = max([s["angle_deg"] for s in target_new], default=0.0)
        if not (target_max < spot["angle_deg"] - 1.0):
            _note("jog", bi, spot)
            continue
        tot_new_j, tot_new_m = _whole_jogs(cand_pieces, min_deg=min_deg)
        real_gain = (tot_new_j < tot_old_j or
                     (tot_new_j == tot_old_j and tot_new_m < tot_old_m - 1.0))
        if not real_gain:
            _note("jog", bi, spot, "no net-wide gain")
            continue
        if new_s > old_s:
            _note("sharps", bi, spot)
            continue
        if not math.isfinite(new_wire) or not math.isfinite(old_wire):
            _note("wire", bi, spot)
            continue
        if old_wire > 0 and new_wire > old_wire * tolerance + 1e-9:
            _note("wire", bi, spot,
                  f"ratio={new_wire / old_wire:.3f} tol={tolerance}")
            continue
        wire_new_mm = _result_wire_mm(cand_branches, cand_pieces, res_mm)
        cand = replace(
            current,
            branches=tuple(tuple(tuple(w) for w in b) for b in cand_branches),
            path=union_paths([tuple(tuple(w) for w in b)
                              for b in cand_branches],
                             coerce_int=True),
            arc_pieces=tuple(tuple(tuple(p) for p in br) for br in cand_pieces),
            wire_mm=float(wire_new_mm),
        )
        return cand, saw_clean, vetoed
    return None, saw_clean, vetoed


def viajog_routes(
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
    """Repair the worst via-jogs of the worst nets, one attempt each.

    Args match :func:`reflow_routes` (pool ranked worst-first inside;
    ``viajog_max_nets`` bounds the candidates). Returns
    ``(new_results, report)`` with per-net ``{status, wire_before_mm,
    wire_after_mm, jogs_before, jogs_after}``. ``status`` is ``fixed``
    / ``kept`` (gate-clean but no jog improvement) / ``reverted`` (no
    gate-clean repair within tolerance) / ``skipped``.
    """
    report: dict = {"nets": {}, "fixed": 0, "kept": 0, "reverted": 0,
                    "skipped": 0, "wire_delta_mm": 0.0, "jogs_removed": 0,
                    "vetoed": []}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    try:
        min_deg = float(getattr(params, "viajog_min_deg", 30.0) or 30.0)
    except (TypeError, ValueError):
        min_deg = 30.0
    pool = [n for n in net_names if isinstance(n, str) and n]
    order = rank_nets_for_viajog(
        {n: all_results[n] for n in pool if n in all_results},
        min_deg, int(getattr(params, "viajog_max_nets", 0) or 0))
    if float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0:
        for name in pool:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0,
                                    "jogs_before": 0, "jogs_after": 0}
            report["skipped"] += 1
        return new_results, report

    ripped = _rip_up_nets_from_model(model, pool)
    try:
        base = build_occupancy_grid(ripped, routing_grid,
                                    default_clearance_mm=params.clearance_mm,
                                    via_extra_mm=params.via_clearance_extra_mm)
    except Exception:
        for name in pool:
            report["nets"][name] = {"status": "skipped",
                                    "wire_before_mm": 0.0, "wire_after_mm": 0.0,
                                    "jogs_before": 0, "jogs_after": 0}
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

    def _net_jogs(result) -> Tuple[int, float]:
        try:
            branches = tuple(getattr(result, "arc_pieces", ()) or ())
        except Exception:
            return 0, 0.0
        jogs, maxjog = 0, 0.0
        for br in branches:
            c, m = _branch_jogs(list(br or []), min_deg=min_deg)
            jogs += c
            maxjog = max(maxjog, m)
        return jogs, maxjog

    for done, net_name in enumerate(order):
        if progress_cb is not None:
            try:
                progress_cb(net_name, done, total)
            except Exception:  # user callback must not break routing
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before viajog of "
                                   f"{net_name}")
        current = cur.get(net_name)
        width_mm = width_map.get(net_name)
        if current is None or width_mm is None:
            report["nets"][net_name] = {"status": "skipped",
                                        "wire_before_mm": 0.0,
                                        "wire_after_mm": 0.0,
                                        "jogs_before": 0, "jogs_after": 0}
            report["skipped"] += 1
            continue
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        jogs_before, _ = _net_jogs(current)
        try:
            improved, saw_clean, vetoed = _viajog_one(
                net_name, current, float(width_mm), model, ripped,
                routing_grid, base, cur, width_map, params,
                res_mm, region_masks, multi_region,
                extra_power_nets,
            )
        except RoutingCancelled:
            raise
        except Exception:
            improved, saw_clean, vetoed = None, False, []
        report["vetoed"].extend(vetoed or [])
        if improved is None:
            status = "kept" if saw_clean else "reverted"
            report["nets"][net_name] = {"status": status,
                                        "wire_before_mm": wire_before,
                                        "wire_after_mm": wire_before,
                                        "jogs_before": jogs_before,
                                        "jogs_after": jogs_before}
            report[status] += 1
            continue
        wire_after = float(getattr(improved, "wire_mm", wire_before) or wire_before)
        jogs_after, _ = _net_jogs(improved)
        new_results[net_name] = improved
        cur[net_name] = improved
        report["nets"][net_name] = {"status": "fixed",
                                    "wire_before_mm": wire_before,
                                    "wire_after_mm": wire_after,
                                    "jogs_before": jogs_before,
                                    "jogs_after": jogs_after}
        report["fixed"] += 1
        report["wire_delta_mm"] += wire_after - wire_before
        report["jogs_removed"] += max(0, jogs_before - jogs_after)
    for name in pool:
        if name not in ranked_set and name not in report["nets"]:
            report["nets"][name] = {"status": "kept",
                                    "wire_before_mm": 0.0,
                                    "wire_after_mm": 0.0,
                                    "jogs_before": 0, "jogs_after": 0}
            report["kept"] += 1
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


def viajog_and_rewrite(
    result,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
) -> object:
    """Run via-jog elimination over a finished result and rewrite copper.

    Same writeback idiom as Stage E (rip-up + apply, counts/wire/DRC
    follow). Nets that cannot improve keep their incoming copper — the
    input result is returned untouched when nothing changes. Raises
    RoutingCancelled when ``should_cancel`` fires; never raises for
    gate/rarity reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = viajog_routes(
        stored, widths, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted(
        n for n, r in report.get("nets", {}).items()
        if r.get("status") == "fixed")

    def _passthrough(rep: dict) -> object:
        """Input result unchanged; only the stage timing and report move."""
        timings = dict(getattr(result, "timings", None) or {})
        timings["viajog_s"] = round(time.perf_counter() - t0, 4)
        out = replace(result, timings=timings)
        out.viajog_report = dict(rep)  # type: ignore[attr-defined]
        for _attr in ("reflow_report", "pair_report", "hot_retry_report"):
            try:
                if hasattr(result, _attr):
                    setattr(out, _attr, getattr(result, _attr))
            except Exception:
                pass
        return out

    if not changed:
        return _passthrough(report)
    common = dict(
        net_class_widths=widths,
        default_width_mm=params.track_width_mm,
        power_width_mm=params.power_width_mm,
        via_size_mm=params.via_size_mm,
        via_drill_mm=params.via_drill_mm,
        tht_sites=_tht_sites_by_net(copper_model, routing_grid),
        extra_power=extra_power_nets,
    )
    # Writeback goes through the shared commit gate — the same contract
    # reflow/egress/lift/groom use: build the trial tree, audit it, and
    # revert any net whose repair copper splits, shorts, or edges. The
    # in-loop guards in _viajog_one walk branch waypoints, not emitted
    # copper, so a fitted chain can bypass a via landing the re-pulled
    # window kept as a waypoint; this gate measures the copper that
    # would actually ship.
    tree, kept, reverted = commit_shaped_copper(
        result.pcb_tree, stored, new_results, changed, common,
        routing_grid)
    if reverted:
        report["commit_reverted"] = list(reverted)
        _nets = report.get("nets") or {}
        for n in reverted:
            entry = _nets.get(n)
            if entry is not None:
                entry["status"] = "commit_reverted"
        _fixed = [e for e in _nets.values() if e.get("status") == "fixed"]
        report["fixed"] = len(_fixed)
        report["jogs_removed"] = sum(
            max(0, int(e.get("jogs_before", 0) or 0)
                - int(e.get("jogs_after", 0) or 0))
            for e in _fixed)
        report["wire_delta_mm"] = round(sum(
            float(e.get("wire_after_mm", 0) or 0)
            - float(e.get("wire_before_mm", 0) or 0)
            for e in _fixed), 3)
    changed = kept
    if not changed:
        return _passthrough(report)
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
    timings["viajog_s"] = round(time.perf_counter() - t0, 4)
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
    out.viajog_report = dict(report)  # type: ignore[attr-defined]
    for _attr in ("reflow_report", "pair_report", "hot_retry_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
