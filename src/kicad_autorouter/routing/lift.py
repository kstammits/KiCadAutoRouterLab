"""Stage L (standard flow): corner-lift for radius — spend copper, buy curves.

Fit-only smoothing is wire-shy by construction (shrink-biased): it
can only round corners that already have room for an arc. This stage
is wire-hungry on purpose. For each sharp
branch kink (>= 30 deg) it displaces a small waypoint window around
the joint outward along the exterior bisector — manufacturing the
room the finished board lacks — tapers back to untouched copper at
the window edge, refits through the canonical biarc gate, and adopts
only when the corner is genuinely gone (branch kink <= 15 deg),
nothing else broke (no net-wide new sharps), clearance holds
(fitted-pieces gate against the pinned matrix), and wire stays
within the per-net cap. Largest lift first: the point is the look,
the wire budget is the backstop.

Joints are ranked worst-first by kink angle across all nets; each
(net, branch, waypoint) is attempted at most once. Vias, pins, and
branch endpoints never move (frozen like every other stage); a joint
that cannot lift keeps its incoming copper — the stage never fails
a routed net.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from typing import Collection, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from ..board_model import BoardModel, board_model, is_ground_net
from ..drc import run_drc_on_tree
from ..io import rip_up_nets
from .grid import RoutingGrid
from .measure import emitted_deltas
from .obstacles import (
    build_fanout_cost,
    build_occupancy_grid,
    track_corridor_radius_cells,
    via_halo_radius_cells,
)
from .output import apply_routes_to_tree, routes_to_tracks_vias
from .pair import _cand_wire_mm, _cells_to_mm, _mm_to_cells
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
    union_paths,
)
from .stage_grid import _tht_sites_by_net, _width_cells
from .stitch import _region_masks as _board_region_masks
from .swoop import _iter_copper_joints, _TRAP_JOINT_DEG, _turn_angle_deg, score_result_pieces
from .verify import copper_clears, fitted_copper_violate, fitted_pieces_violate
from .verify import _tally as _gate_tally


# Blend-back length past each lift-window end (taper 1 -> 0).
LIFT_BLEND_MM = 2.0
# Lift distance ladder (mm): largest first, capped by the param.
_LIFT_STEPS = (2.0, 1.5, 1.0, 0.5)
# Fitter leg floor for lifted branches (same bar as the pair-joiner:
# no sub-cell micro-fillets on cell-rounded designs).
LIFT_MIN_LEG_MM = 0.5


def _nearest_wp(branch_cells: List[Tuple[float, float]],
                loc: Tuple[float, float],
                max_d_cells: float = 5.0) -> Optional[int]:
    """Nearest waypoint index to a cell-space location."""
    best, bd = None, max_d_cells + 1e-9
    for i, (x, y) in enumerate(branch_cells):
        d = math.hypot(x - loc[0], y - loc[1])
        if d < bd:
            best, bd = i, d
    return best


def rank_joints_for_lift(
    all_results: Dict[str, NetRouteResult],
    max_joints: int,
    min_deg: float = 30.0,
    include_ground: bool = False,
) -> List[dict]:
    """Worst-first joint ranking across all routed nets.

    Detection runs on fitted pieces (the ruler's own level, in grid
    cells): each sharp piece-joint maps back to its nearest branch
    waypoint, which must have same-layer neighbours and room for the
    tent (2..n-3). Each (net, branch, waypoint) appears at most once.
    Ground nets are skipped by default (pours carry ground; GND traces
    buy nothing) — opt in with ``include_ground`` for pour-less boards.
    Pure function of results.
    """
    try:
        cap = max(0, int(max_joints))
    except (TypeError, ValueError):
        cap = 0
    if cap <= 0:
        return []
    cands = []
    for net, result in all_results.items():
        if (not isinstance(net, str) or not net
                or not getattr(result, "success", False)):
            continue
        if not include_ground:
            try:
                if is_ground_net(net):
                    continue
            except Exception:
                pass
        branches = [list(b) for b in _branch_paths(result)]
        pieces = list(getattr(result, "arc_pieces", ()) or ())
        for bi, branch in enumerate(branches):
            if bi >= len(pieces):
                continue
            branch_xy = [(float(c), float(r)) for c, r, _l in branch]
            for j in _piece_joint_angles(pieces[bi], min_deg):
                w = _nearest_wp(branch_xy, j["loc"])
                if w is None or not 2 <= w <= len(branch) - 3:
                    continue
                layers = [l for _c, _r, l in branch]
                if not (layers[w - 1] == layers[w] == layers[w + 1]):
                    continue
                # Exterior bisector at the mapped waypoint.
                c0, r0, _ = branch[w - 1]
                c1, r1, _ = branch[w]
                c2, r2, _ = branch[w + 1]
                ux, uy = float(c1 - c0), float(r1 - r0)
                vx, vy = float(c2 - c1), float(r2 - r1)
                nu, nv = math.hypot(ux, uy), math.hypot(vx, vy)
                if nu <= 1e-12 or nv <= 1e-12:
                    continue
                ex, ey = ux / nu - vx / nv, uy / nu - vy / nv
                ne = math.hypot(ex, ey)
                if ne <= 1e-12:
                    continue
                cands.append({"net": net, "branch": bi, "w": w,
                              "angle_deg": j["angle_deg"],
                              "ext": (ex / ne, ey / ne)})
    cands.sort(key=lambda c: (-c["angle_deg"], c["net"], c["branch"]))
    # One attempt per waypoint: keep the worst joint per site.
    seen, ranked = set(), []
    for c in cands:
        key = (c["net"], c["branch"], c["w"])
        if key in seen:
            continue
        seen.add(key)
        ranked.append(c)
        if len(ranked) >= cap:
            break
    return ranked


def _waypoint_angles(branch_xy: List[Tuple[float, float]]) -> List[float]:
    """Turning angle (deg) at each interior waypoint (cells plane)."""
    angs = []
    for k in range(1, len(branch_xy) - 1):
        ax, ay = branch_xy[k - 1]
        bx, by = branch_xy[k]
        cx, cy = branch_xy[k + 1]
        ux, uy = bx - ax, by - ay
        vx, vy = cx - bx, cy - by
        ang = _turn_angle_deg((ux, uy), (vx, vy), eps=1e-12)
        angs.append(0.0 if ang is None else ang)
    return angs


def _hop_frozen(layers: Sequence[int]) -> Set[int]:
    """Indices that must never move: both endpoints of every via hop.

    A hop straddling a tent-window edge has one endpoint on the window
    layer; moving it stretches the hop across cells, which breaks the
    THT-barrel reuse in emission (a hop landing on its own pad drills
    nothing — one dragged off it drills a via, possibly onto a
    neighboring barrel). The stage contract is that vias never move,
    so both endpoints freeze even when only one side is off-window.
    """
    frozen: Set[int] = set()
    for k in range(len(layers) - 1):
        if layers[k] != layers[k + 1]:
            frozen.add(k)
            frozen.add(k + 1)
    return frozen


def _lift_window(branch_mm: List[Tuple[float, float]],
                 w: int, ext: Tuple[float, float], dist_mm: float,
                 peak_mm: float = LIFT_BLEND_MM,
                 frozen: Optional[Collection[int]] = None,
                 ) -> Tuple[List[Tuple[float, float]], List[int]]:
    """Displace a tent around w outward, peaked at the apex.

    Returns ``(moved, changed)``. Displacement is full ``dist_mm`` at
    the apex and falls linearly to zero at ``peak_mm`` arc distance —
    the apex moves *relative* to its neighbours, which is what opens
    the corner (a flat window would translate it rigidly and keep the
    kink). Waypoints in ``frozen`` never move.
    """
    pts = [tuple(p) for p in branch_mm]
    n = len(pts)
    if n < 5 or not 0 < w < n - 1 or dist_mm <= 0 or peak_mm <= 0:
        return list(pts), []
    frozen = set(frozen or ())
    total = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(pts, pts[1:]))
    if total <= 0:
        return list(pts), []
    pos = [0.0]
    for a, b in zip(pts, pts[1:]):
        pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    out = [tuple(p) for p in pts]
    for i in range(n):
        if i in frozen:
            continue
        fall = max(0.0, 1.0 - abs(pos[i] - pos[w]) / peak_mm)
        if fall <= 0:
            continue
        out[i] = (pts[i][0] + ext[0] * dist_mm * fall,
                  pts[i][1] + ext[1] * dist_mm * fall)
    changed = sorted(i for i in range(n)
                     if abs(out[i][0] - pts[i][0]) > 1e-9
                     or abs(out[i][1] - pts[i][1]) > 1e-9)
    return out, changed


def _piece_end(p) -> Optional[Tuple[float, float]]:
    """Emission endpoint of a fitted copper piece (None for vias)."""
    try:
        if p[0] == "seg":
            return (float(p[3]), float(p[4]))
        if p[0] == "arc":
            return (float(p[5]), float(p[6]))
    except (IndexError, TypeError, ValueError):
        return None
    return None


def _piece_joint_angles(pieces,
                        min_deg: float = 30.0) -> List[dict]:
    """Sharp joints between consecutive copper pieces.

    Returns ``{angle_deg, loc_mm}`` per joint. Pure geometry on
    emitted copper (mm) — this is the level the ruler scores, so
    detection here can never disagree with the verdict.
    """
    out = []
    for a, b, ang in _iter_copper_joints(pieces):
        if ang is None or ang < min_deg:
            continue
        loc = _piece_end(pieces[a])
        if loc is None:
            continue
        out.append({"angle_deg": ang, "loc": loc})
    return out


def _sharps_near(pieces, center_cells: Tuple[float, float],
                 radius_cells: float, min_deg: float = 30.0) -> int:
    """Count of sharp piece-joints within radius of center.

    Everything here is grid cells (fitted pieces are cell-space, as
    are branch waypoints). Piece-level verdict: displacement never
    removes waypoint kinks (mm-scale fields are locally rigid at the
    cell scale) — it gives the fitter room, and the fitter removes
    piece kinks. So the adoption check lives here, not on angles.
    """
    n = 0
    for a, b, ang in _iter_copper_joints(pieces):
        if ang is None or ang < min_deg:
            continue
        loc = _piece_end(pieces[a])
        if loc is None:
            continue
        if math.hypot(loc[0] - center_cells[0],
                      loc[1] - center_cells[1]) <= radius_cells:
            n += 1
    return n


def _build_lift_gate(
    model: BoardModel,
    routing_grid: RoutingGrid,
    net: str,
    width_mm: float,
    cur: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    params: RoutingParams,
    base: np.ndarray,
    region_masks,
    multi_region: bool,
    current: NetRouteResult,
    res_mm: float,
) -> dict:
    """Pinned-matrix gate for one net (joint attempts).

    The expensive per-attempt setup — fanout cost, region-confined
    block mask, occupancy with every *other* routed net applied, soft
    mask, pinned terminals — computed once per net per round. The
    gate is unaffected by adopting on the gated net itself (its own
    route is ripped, never applied), so callers group attempts by net
    and pass the fresh ``cur`` through as other nets change.
    """
    clearance_mm = resolve_clearance(model, params, net)
    margin_mm = max(0.0, float(getattr(params, "fanout_margin_mm", 0.0) or 0.0))
    track_half_mm = width_mm / 2.0
    secondary = build_fanout_cost(
        model, routing_grid, net,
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
    via_radius = via_halo_radius_cells(
        params.via_size_mm, clearance_mm, track_half_mm, res_mm,
        extra_mm=float(getattr(params, "via_clearance_extra_mm", 0.0) or 0.0))
    for other, result in cur.items():
        if other == net:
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
            model, routing_grid, net, params.allowed_layers)
    except Exception:
        terminals = []
    pinned = {(c, r) for c, r, _ in terminals}
    try:
        soft_mask = own_net_soft_mask(model, routing_grid,
                                      net,
                                      clearance_mm=clearance_mm,
                                      track_half_mm=track_half_mm)
    except Exception:
        soft_mask = None
    return {"clearance_mm": clearance_mm, "margin_mm": margin_mm,
            "track_half_mm": track_half_mm, "secondary": secondary,
            "blocked": blocked, "cost": cost, "corridor": corridor,
            "clearance_radius": clearance_radius,
            "via_radius": via_radius, "pinned": pinned,
            "soft_mask": soft_mask}


def _lift_attempt(
    joint: dict,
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
    tolerance: float,
    max_dist_mm: float,
) -> Tuple[str, Optional[NetRouteResult], float]:
    """One joint, largest-lift-first: ``(status, cand, sharps_near)``.

    Lifts the corner outward, refits fit-only through the canonical
    gate, and adopts only when no sharp piece-joint remains near the
    corner, the fitted copper is gate-clean and within the wire cap,
    and no net-wide new sharps appear. Vetoes feed the report.
    """
    branches = _branch_paths(current)
    bi = joint["branch"]
    if bi >= len(branches):
        return "stale-spec", None, math.inf
    branch = [tuple(p) for p in branches[bi]]
    w = joint["w"]
    if w >= len(branch):
        return "stale-spec", None, math.inf
    origin = routing_grid.origin_mm
    branch_mm = _cells_to_mm(branch, origin, res_mm)
    w_orig_cells = (float(branch[w][0]), float(branch[w][1]))
    near_cells = max_dist_mm / res_mm if res_mm > 0 else math.inf
    all_pieces = list(getattr(current, "arc_pieces", ()) or ())
    before_pieces = all_pieces[bi] if bi < len(all_pieces) else ()
    if _sharps_near(before_pieces, w_orig_cells, near_cells) < 1:
        # No piece-sharp at the corner: nothing for the lift to buy.
        return "already-smooth", None, 0.0
    layers = [l for _c, _r, l in branch]
    frozen = {0, len(branch) - 1}
    for i, l in enumerate(layers):
        if l != layers[w]:
            frozen.add(i)
    frozen |= _hop_frozen(layers)
    steps = [s for s in _LIFT_STEPS if s <= max_dist_mm + 1e-9]
    if not steps:
        return "no-op", None, math.inf
    # Gate setup mirrors the pair-joiner (same pinned-matrix scheme).
    gate = _build_lift_gate(
        model, routing_grid, joint["net"], float(width_mm), cur,
        width_map, params, base, region_masks, multi_region,
        current, res_mm)
    clearance_mm = gate["clearance_mm"]
    margin_mm = gate["margin_mm"]
    track_half_mm = gate["track_half_mm"]
    cost = gate["cost"]
    corridor = gate["corridor"]
    clearance_radius = gate["clearance_radius"]
    via_radius = gate["via_radius"]
    blocked = gate["blocked"]
    pinned = gate["pinned"]
    soft_mask = gate["soft_mask"]
    # Refit: the tent manufactures the room; the standard noisy + fillet
    # fit bridges the lifted bump and the gate verifies every arc.
    fit_params = params
    fit_cfg = resolve_smooth_config(
        float(params.smooth_effort), fit_params)
    wire_before = float(getattr(current, "wire_mm", math.inf))
    try:
        _scored_before = score_result_pieces(current, res_mm)
        sharps_before = int(_scored_before.get("sharp_joints", 0) or 0)
        traps_before = int(_scored_before.get("trap_joints", 0) or 0)
    except Exception:
        return "sharps", None, math.inf
    deepest = ("no-op", None, math.inf, -1)
    order = ["stale-spec", "no-op", "gate", "wire", "kink", "sharps",
             "trap", "error", "ok"]
    kink_before = _branch_kink_max(before_pieces)
    for dist in steps:
        moved_mm, changed = _lift_window(
            branch_mm, w, joint["ext"], dist, LIFT_BLEND_MM, frozen)
        if not changed:
            continue
        moved_cells = _mm_to_cells(moved_mm, origin, res_mm)
        new_branch = [(c, r, layers[i])
                      for i, (c, r) in enumerate(moved_cells)]
        # Pin nothing in the tent: the displaced waypoints hold the
        # manufactured room and the bridging refit below must span
        # freely (pinned cells would force seg-exact joints at every
        # tent waypoint). Terminals stay pinned; the gate verifies.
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
                LIFT_MIN_LEG_MM / res_mm if res_mm > 0 else 0.0),
            max(fit_cfg["sample_mm"] / res_mm, 0.25) if res_mm > 0 else 0.25,
            fit_cfg["keep_min_radius_mm"] / res_mm if res_mm > 0 else 0.0,
            fit_cfg.get("end_leg_scale", 1.0),
            False,
            changed,
            min_radius_cells=(fit_cfg.get("min_radius_mm", 0.0) / res_mm
                              if res_mm > 0 else 0.0),
        )
        if pieces_bi is None:
            if order.index("gate") > deepest[3]:
                deepest = ("gate", None, math.inf,
                           order.index("gate"))
            continue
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
            key = "error:%s" % type(exc).__name__
            depth = order.index("error")
            if depth > deepest[3]:
                deepest = (key, None, math.inf, depth)
            continue
        if fitted_pieces_violate(
            _branch_paths(cand),
            tuple(getattr(cand, "arc_pieces", ()) or ()),
            blocked, routing_grid,
        ):
            if order.index("gate") > deepest[3]:
                deepest = ("gate", None, math.inf,
                           order.index("gate"))
            continue
        # Cheap vetoes first: wire, kink, and sharps/trap checks run
        # before the copper-vs-copper graze second opinion below, which
        # rebuilds foreign geometry and costs ~0.8s per call. All checks
        # are independent vetoes on the same candidate, so reordering
        # changes only the reported veto label on multi-fail depths
        # (via the deepest-tracking below), never the adopt/veto outcome.
        wire = _cand_wire_mm(cand, res_mm)
        if not math.isfinite(wire):
            if order.index("wire") > deepest[3]:
                deepest = ("wire", None, math.inf,
                           order.index("wire"))
            continue
        if wire > wire_before * tolerance + 1e-9:
            if order.index("wire") > deepest[3]:
                deepest = ("wire", None, math.inf,
                           order.index("wire"))
            continue
        near_after = _sharps_near(
            old_pieces[bi], w_orig_cells, near_cells)
        if near_after > 0:
            if order.index("kink") > deepest[3]:
                deepest = ("kink", None, float(near_after),
                           order.index("kink"))
            continue
        try:
            _scored_after = score_result_pieces(cand, res_mm)
            sharps_after = int(_scored_after.get("sharp_joints", 0) or 0)
            traps_after = int(_scored_after.get("trap_joints", 0) or 0)
        except Exception:
            if order.index("sharps") > deepest[3]:
                deepest = ("sharps", None, float(near_after),
                           order.index("sharps"))
            continue
        if sharps_after > sharps_before:
            if order.index("sharps") > deepest[3]:
                deepest = ("sharps", None, float(near_after),
                           order.index("sharps"))
            continue
        if traps_after > traps_before:
            # A new acute wedge of the counted kind (seg->seg >= 90 deg)
            # vetoes even when the kink-maximum gate passes it: the kink
            # gate compares any-copper maxima, so a fresh 90-degree stub
            # joint can hide under a pre-existing arc break.
            if order.index("trap") > deepest[3]:
                deepest = ("trap", None, float(near_after),
                           order.index("trap"))
            continue
        if _branch_kink_max(old_pieces[bi]) > max(kink_before,
                                                  _TRAP_JOINT_DEG):
            # Joints buy radius, never acute wedges: a new >90-degree
            # break of any kind vetoes, even when sharps drop.
            if order.index("trap") > deepest[3]:
                deepest = ("trap", None, float(near_after),
                           order.index("trap"))
            continue
        if fitted_copper_violate(
            _branch_paths(cand),
            tuple(getattr(cand, "arc_pieces", ()) or ()),
            cost, soft_mask,
        ):
            _gate_tally("lift_gate.overlap_trip")
            # Copper-vs-copper overlap gate: the hard-exclusion check
            # above cannot see foreign tracks, so a refit that emits
            # copper on the wrong layer would sail through it (the O5
            # short). Overlap-only by design — corridor clearance belongs
            # to the refit gates and the DRC audit, and real pipeline
            # copper routinely runs inside the corridor near its own
            # pads. A hit here means emitted copper sits on foreign
            # copper: fail closed — unless exact geometry proves it is
            # only a halo graze (blocked cells carry the full clearance
            # halo, so the raster gate cannot tell 0.44mm of air from a
            # real touch; kicad-cli DRC arbitrates the final board).
            try:
                _graze_ok, _ = copper_clears(
                    _branch_paths(cand),
                    tuple(getattr(cand, "arc_pieces", None) or ()),
                    routing_grid, model, joint["net"],
                    gate["track_half_mm"], gate["clearance_mm"])
            except Exception:
                _graze_ok = False
            if _graze_ok:
                _gate_tally("lift_gate.overlap_graze_adopted")
            if not _graze_ok:
                _gate_tally("lift_gate.overlap_vetoed")
                if order.index("gate") > deepest[3]:
                    deepest = ("gate", None, math.inf,
                               order.index("gate"))
                continue
        if abs(wire - wire_before) > 1e-9:
            cand = replace(cand, wire_mm=wire)
        return "ok", cand, float(near_after)
    if deepest[0] != "no-op" or deepest[3] >= 0:
        return deepest[0], None, deepest[2]
    return "no-op", None, math.inf


def _branch_kink_max(pieces) -> float:
    """Worst direction break over consecutive copper, any kind (deg).

    Unlike the sharp/trap counters (seg->seg only), this sees arc
    joints too: a 150-degree G1 break at a sweep endpoint is an acute
    copper wedge whether or not a straight stub forms it. Via-adjacent
    pairs are topology breaks, not etch traps, and stay excluded.
    Returns 0.0 when nothing is comparable.
    """
    worst = 0.0
    for _, _, ang in _iter_copper_joints(pieces):
        if ang is not None and ang > worst:
            worst = ang
    return worst


def joint_lift(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between joints
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Lift sharp corners outward for radius (Stage L).

    Joints are attempted worst-first and adopted per joint through
    the corner-gone + gate-clean + wire-cap + no-new-sharps rule.
    Returns ``(new_results, report)``. Input nets never touched on
    failure.
    """
    report: dict = {"joints": [], "vetoed": [], "fixed": 0,
                    "skipped": 0, "wire_delta_mm": 0.0,
                    "sharps_removed": 0}
    new_results = dict(all_results)
    res_mm = routing_grid.resolution_mm
    pool = [n for n in net_names if isinstance(n, str) and n]
    try:
        tolerance = float(getattr(params, "lift_wire_tolerance", 1.50))
        max_dist = float(getattr(params, "lift_dist_mm", 2.0) or 2.0)
    except (TypeError, ValueError):
        return new_results, report
    if not math.isfinite(tolerance) or tolerance < 1.0:
        tolerance = 1.50
    if not math.isfinite(max_dist) or max_dist <= 0:
        return new_results, report
    joints = rank_joints_for_lift(
        {n: all_results[n] for n in pool if n in all_results},
        int(getattr(params, "lift_max_joints", 0) or 0),
        include_ground=bool(getattr(params, "lift_include_ground", False)))
    if (float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0
            or not joints):
        report["skipped"] = len(joints)
        return new_results, report
    try:
        ripped = _rip_up_nets_from_model(model, pool)
        base = build_occupancy_grid(
            ripped, routing_grid,
            default_clearance_mm=params.clearance_mm,
            via_extra_mm=params.via_clearance_extra_mm)
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        report["skipped"] = len(joints)
        return new_results, report
    multi_region = (bool(getattr(model, "board_regions", ()))
                    and len(region_masks) > 1)
    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    total = len(joints)
    for done, joint in enumerate(joints):
        if progress_cb is not None:
            try:
                progress_cb(joint["net"], done, total)
            except Exception:  # user callback must not break routing
                pass
        if should_cancel is not None and should_cancel():
            raise RoutingCancelled("cancelled before corner lift of "
                                   f"{joint['net']}")
        current = cur.get(joint["net"])
        width_mm = width_map.get(joint["net"])
        if current is None or width_mm is None:
            report["skipped"] += 1
            continue
        try:
            status, improved, near_after = _lift_attempt(
                joint, current, float(width_mm), model,
                routing_grid, base, cur, width_map, params,
                res_mm, region_masks, multi_region,
                extra_power_nets, tolerance, max_dist,
            )
        except RoutingCancelled:
            raise
        except Exception as exc:
            status, improved, near_after = (
                "error:%s" % type(exc).__name__, None, math.inf)
        if status != "ok" or improved is None:
            report["skipped"] += 1
            report["vetoed"].append({
                "net": joint["net"], "branch": joint["branch"],
                "stage": status,
                "angle_deg": round(joint["angle_deg"], 1)})
            continue
        try:
            s_before = int(score_result_pieces(
                current, res_mm).get("sharp_joints", 0) or 0)
            s_after = int(score_result_pieces(
                improved, res_mm).get("sharp_joints", 0) or 0)
        except Exception:
            s_before = s_after = 0
        wire_before = float(getattr(current, "wire_mm", 0.0) or 0.0)
        wire_after = _cand_wire_mm(improved, res_mm)
        new_results[joint["net"]] = improved
        cur[joint["net"]] = improved
        report["joints"].append({
            "net": joint["net"], "branch": joint["branch"],
            "angle_before_deg": round(joint["angle_deg"], 1),
            "sharps_near_after": near_after,
            "sharps_before": s_before, "sharps_after": s_after,
            "wire_before_mm": wire_before, "wire_after_mm": wire_after})
        report["fixed"] += 1
        report["wire_delta_mm"] += wire_after - wire_before
        report["sharps_removed"] += max(0, s_before - s_after)
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


def lift_and_rewrite(
    result,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    extra_power_nets: Collection[str] = (),
    should_cancel=None,
) -> object:
    """Run the corner-lift and rewrite improved copper.

    Same writeback idiom as the other post-passes (rip-up + apply):
    changed nets are ripped from the tree and re-emitted, counts,
    wire, timings (``lift_s``), and DRC fields follow the new
    copper. Nets that cannot lift keep their incoming copper.
    Raises RoutingCancelled when ``should_cancel`` fires; never
    raises for gate/rarity reasons.
    """
    t0 = time.perf_counter()
    copper_model = board_model(result.pcb_tree)
    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    new_results, report = joint_lift(
        stored, widths, copper_model, routing_grid, params, todo,
        extra_power_nets=extra_power_nets,
        should_cancel=should_cancel,
    )
    changed = sorted({j["net"] for j in report.get("joints", [])})
    timings = dict(getattr(result, "timings", None) or {})
    timings["lift_s"] = round(time.perf_counter() - t0, 4)
    if not changed:
        out = replace(result, timings=timings)
        out.lift_report = dict(report)  # type: ignore[attr-defined]
        for _attr in ("pair_report", "reflow_report",
                      "hot_retry_report", "viajog_report",
                      "river_report", "polish_harness_report"):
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
    # Commit through the final-copper audit: revert any net whose new
    # copper splits or shorts (restores its incoming routes/copper).
    from .verify import commit_shaped_copper
    tree, changed, _reverted = commit_shaped_copper(
        result.pcb_tree, stored, new_results, changed, common,
        routing_grid)
    if _reverted:
        report["short_reverts"] = _reverted
    old_tracks, old_vias, old_arcs = routes_to_tracks_vias(
        {n: stored[n] for n in changed}, routing_grid, **common)
    new_tracks, new_vias, new_arcs = routes_to_tracks_vias(
        {n: new_results[n] for n in changed}, routing_grid, **common)
    try:
        report["emitted"] = emitted_deltas(
            old_tracks, old_arcs, new_tracks, new_arcs, changed)
    except Exception:
        pass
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
            drc_violations = int(drc.filtered_total_issues())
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
    out.lift_report = dict(report)  # type: ignore[attr-defined]
    for _attr in ("pair_report", "reflow_report",
                  "hot_retry_report", "viajog_report",
                  "river_report", "polish_harness_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    return out
