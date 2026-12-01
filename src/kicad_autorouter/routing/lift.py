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

Span mode (opt-in via ``lift_max_spans``) attacks the sub-sharp
wiggles the joint stage cannot see: worst-first windows ranked by
cumulative sub-30-degree turning are bowed outward along their mean
exterior with a wider refit search, adopting only when the local
wiggle count strictly drops under the same gate + wire + no-new-sharps
rule.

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


# Span windows are bounded like the collapse sweep they feed: a tent
# over more than _SPAN_MAX_EDGES waypoints stops being a local repair
# (the falloff flattens into a rigid translation, which keeps kinks).
_SPAN_MIN_EDGES = 3
_SPAN_MAX_EDGES = 64


def _wiggle_waypoints(pieces, branch_cells: List[Tuple[float, float]],
                      hi_deg: float = 30.0) -> set:
    """Waypoint indices near piece-level sub-sharp joints.

    Maps each 1..hi-degree copper joint to its nearest branch
    waypoint (same idiom as the joint ranker): span windows only
    qualify where the fitted copper is actually wiggly. Without
    this, waypoint staircases the fitter already collapsed (walkable
    chord -> straight segs) rank as spans and die as
    already-smooth.
    """
    locs = []
    for a, b, ang in _iter_copper_joints(pieces):
        if ang is None or not 1.0 <= ang < hi_deg:
            continue
        loc = _piece_end(pieces[a])
        if loc is not None:
            locs.append(loc)
    cells = [(float(c), float(r)) for c, r, _l in branch_cells]
    out = set()
    for loc in locs:
        w = _nearest_wp(cells, loc)
        if w is not None:
            out.add(w)
    return out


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


def rank_spans_for_lift(
    all_results: Dict[str, NetRouteResult],
    max_spans: int,
    min_small_deg: float = 30.0,
    include_ground: bool = False,
) -> List[dict]:
    """Worst-first jagged-span ranking across all routed nets.

    Detection runs on branch waypoints (grid cells): a span is a
    same-layer window of ``_SPAN_MIN_EDGES.._SPAN_MAX_EDGES`` edges
    scored by total turning angle in the window (the hundreds-of-small-angles
    class the joint ranker is blind to, plus the sharp breaks mixed into
    the same wiggle runs — ranking sub-sharp turning alone buries mixed
    staircases below pure wiggles). Ties toward denser spans (edges per
    chord). Every window must cover a piece-level wiggle (mapped through
    :func:`_wiggle_waypoints`): waypoint staircases the fitter
    already collapsed never rank. Each (net, branch) window overlaps
    no already-kept window, so one repair owns its copper. Ground nets
    are skipped by default (pours carry ground) — opt in with
    ``include_ground`` for pour-less boards. Pure function of results.
    """
    try:
        cap = max(0, int(max_spans))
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
        pieces_all = list(getattr(result, "arc_pieces", ()) or ())
        for bi, branch in enumerate(branches):
            if len(branch) < 5:
                continue
            if bi >= len(pieces_all):
                continue  # no fitted copper: nothing to verify against
            wiggle = _wiggle_waypoints(pieces_all[bi], branch,
                                       hi_deg=min_small_deg)
            if not wiggle:
                continue  # copper already smooth here
            layers = [l for _c, _r, l in branch]
            xy = [(float(c), float(r)) for c, r, _l in branch]
            angs = _waypoint_angles(xy)
            n = len(xy)
            for i in range(n - _SPAN_MIN_EDGES):
                j_cap = min(n - 1, i + _SPAN_MAX_EDGES)
                for j in range(i + _SPAN_MIN_EDGES, j_cap + 1):
                    if any(l != layers[i] for l in layers[i:j + 1]):
                        break  # layer change pins the window
                    if not any(k in wiggle for k in range(i, j + 1)):
                        continue  # no copper wiggle in this window
                    chord = math.hypot(xy[j][0] - xy[i][0],
                                       xy[j][1] - xy[i][1])
                    if chord <= 1e-12:
                        continue
                    small = sum(a for a in angs[i:j - 1]
                                if a < min_small_deg)
                    if small <= 0.0:
                        continue
                    edges = j - i
                    cands.append({"net": net, "branch": bi,
                                  "i": i, "j": j, "edges": edges,
                                  "chord_cells": chord,
                                  "small_deg": small,
                                  "total_deg": sum(angs[i:j - 1]),
                                  "dens": edges / chord})
    cands.sort(key=lambda c: (-c["total_deg"], -c["dens"],
                              c["net"], c["branch"], c["i"]))
    # One repair per copper: suppress windows sharing a waypoint with
    # an already-kept window on the same (net, branch).
    kept: List[dict] = []
    used: Dict[Tuple[str, int], set] = {}
    for c in cands:
        key = (c["net"], c["branch"])
        taken = used.setdefault(key, set())
        if any(k in taken for k in range(c["i"], c["j"] + 1)):
            continue
        taken.update(range(c["i"], c["j"] + 1))
        kept.append(c)
        if len(kept) >= cap:
            break
    for c in kept:
        c["ext"] = _span_exterior(all_results[c["net"]], c["branch"],
                                  c["i"], c["j"])
    return kept


def _span_exterior(result: NetRouteResult, bi: int,
                   i: int, j: int) -> Optional[Tuple[float, float]]:
    """Mean outward bisector over a span window (cells plane).

    Averages the per-joint exterior bisectors (same construction as
    the joint ranker); None when the window has no net direction
    (straight or symmetric zigzag) — the repair then tries both chord
    normals instead of a ranked exterior.
    """
    try:
        branches = [list(b) for b in _branch_paths(result)]
        branch = branches[bi]
    except (IndexError, TypeError):
        return None
    xy = [(float(c), float(r)) for c, r, _l in branch]
    ex, ey = 0.0, 0.0
    for k in range(max(1, i), min(j, len(xy) - 1)):
        ux, uy = xy[k][0] - xy[k - 1][0], xy[k][1] - xy[k - 1][1]
        vx, vy = xy[k + 1][0] - xy[k][0], xy[k + 1][1] - xy[k][1]
        nu, nv = math.hypot(ux, uy), math.hypot(vx, vy)
        if nu <= 1e-12 or nv <= 1e-12:
            continue
        bx, by = ux / nu - vx / nv, uy / nu - vy / nv
        nb = math.hypot(bx, by)
        if nb <= 1e-12:
            continue
        ex, ey = ex + bx / nb, ey + by / nb
    ne = math.hypot(ex, ey)
    if ne <= 1e-12:
        return None
    return (ex / ne, ey / ne)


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


def _span_tent(branch_mm: List[Tuple[float, float]],
               i: int, j: int, ext: Tuple[float, float], dist_mm: float,
               peak_mm: float = LIFT_BLEND_MM,
               frozen: Optional[Collection[int]] = None,
               ) -> Tuple[List[Tuple[float, float]], List[int]]:
    """Displace a span window outward, peaked at mid-span.

    Span-scale version of :func:`_lift_window`: displacement is full
    ``dist_mm`` at the window's arc-length center and falls linearly
    to zero ``peak_mm`` past the window ends, so the span bows outward
    as a unit and blends back into untouched copper. Waypoints in
    ``frozen`` (endpoints, vias, layer changes) never move.
    Returns ``(moved, changed)``.
    """
    pts = [tuple(p) for p in branch_mm]
    n = len(pts)
    if n < 5 or not 0 <= i < j < n or dist_mm <= 0 or peak_mm <= 0:
        return list(pts), []
    frozen = set(frozen or ())
    pos = [0.0]
    for a, b in zip(pts, pts[1:]):
        pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    center = (pos[i] + pos[j]) / 2.0
    half = (pos[j] - pos[i]) / 2.0 + peak_mm
    if half <= 0:
        return list(pts), []
    out = [tuple(p) for p in pts]
    for k in range(n):
        if k in frozen:
            continue
        fall = max(0.0, 1.0 - abs(pos[k] - center) / half)
        if fall <= 0:
            continue
        out[k] = (pts[k][0] + ext[0] * dist_mm * fall,
                  pts[k][1] + ext[1] * dist_mm * fall)
    changed = sorted(k for k in range(n)
                     if abs(out[k][0] - pts[k][0]) > 1e-9
                     or abs(out[k][1] - pts[k][1]) > 1e-9)
    return out, changed


def _subsharp_near(pieces, center_cells: Tuple[float, float],
                   radius_cells: float, hi_deg: float = 30.0) -> int:
    """Count of sub-sharp copper joints near center (1..hi deg).

    The span verdict level: straight stubs (angle ~0) are not defects
    and sharp joints (>= hi) belong to the joint stage — this counts
    only the small-angle wiggles the span tent must remove. Everything
    is grid cells, like :func:`_sharps_near`.
    """
    n = 0
    for a, b, ang in _iter_copper_joints(pieces):
        if ang is None or not 1.0 <= ang < hi_deg:
            continue
        loc = _piece_end(pieces[a])
        if loc is None:
            continue
        if math.hypot(loc[0] - center_cells[0],
                      loc[1] - center_cells[1]) <= radius_cells:
            n += 1
    return n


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
    """Pinned-matrix gate for one net (shared by joint/span attempts).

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
        # manufactured room and the spanning refit below must bridge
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
        if fitted_copper_violate(
            _branch_paths(cand),
            tuple(getattr(cand, "arc_pieces", ()) or ()),
            cost, soft_mask,
        ):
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
            if not _graze_ok:
                if order.index("gate") > deepest[3]:
                    deepest = ("gate", None, math.inf,
                              order.index("gate"))
                continue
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
        if abs(wire - wire_before) > 1e-9:
            cand = replace(cand, wire_mm=wire)
        return "ok", cand, float(near_after)
    if deepest[0] != "no-op" or deepest[3] >= 0:
        return deepest[0], None, deepest[2]
    return "no-op", None, math.inf


_SPAN_RADIUS_MULT = 2.0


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


def _pieces_grew(before, after) -> bool:
    """True when a refit leaves more copper pieces than it found.

    Span bunch-collapse must not multiply segments: trading N segs
    for an arc plus more stubs than N is a veto, even when the wiggle
    count drops. Joint corner-lifts are exempt by design (a fillet is
    an arc plus two stubs by construction) — this gate is span-only.
    """
    try:
        return len(list(after or ())) > len(list(before or ()))
    except TypeError:
        return False


def _span_attempt(
    span: dict,
    current: NetRouteResult,
    model: BoardModel,
    width_mm: float,
    gate: dict,
    params: RoutingParams,
    res_mm: float,
    routing_grid: RoutingGrid,
    tolerance: float,
    max_dist_mm: float,
) -> Tuple[str, Optional[NetRouteResult], float]:
    """One span, untented-collapse-first: ``(status, cand, subsharp_near)``.

    Tries the window as routed first (dust runs collapse without the
    room a tent needs), then bows the window outward along its mean
    exterior (both chord normals when the window has no net
    direction). Each candidate refits through the biarc gate and
    adopts only when the local sub-sharp wiggle count strictly drops,
    the refit leaves no more pieces than it found, the fitted copper
    is gate-clean and within the wire cap, and no net-wide new sharps
    appear. Returns ``(status, cand, subsharp_near, subsharp_before)``.
    """
    branches = _branch_paths(current)
    bi = span["branch"]
    if bi >= len(branches):
        return "stale-spec", None, math.inf, math.inf
    branch = [tuple(p) for p in branches[bi]]
    i, j = span["i"], span["j"]
    if not 0 <= i < j < len(branch):
        return "stale-spec", None, math.inf, math.inf
    layers = [l for _c, _r, l in branch]
    if any(l != layers[i] for l in layers[i:j + 1]):
        return "stale-spec", None, math.inf, math.inf
    origin = routing_grid.origin_mm
    branch_mm = _cells_to_mm(branch, origin, res_mm)
    win_xy = [(float(branch[k][0]), float(branch[k][1]))
              for k in range(i, j + 1)]
    cx = sum(p[0] for p in win_xy) / len(win_xy)
    cy = sum(p[1] for p in win_xy) / len(win_xy)
    chord_cells = math.hypot(win_xy[-1][0] - win_xy[0][0],
                             win_xy[-1][1] - win_xy[0][1])
    near_cells = (chord_cells / 2.0 + max_dist_mm / res_mm
                  if res_mm > 0 else math.inf)
    all_pieces = list(getattr(current, "arc_pieces", ()) or ())
    before_pieces = all_pieces[bi] if bi < len(all_pieces) else ()
    sub_before = _subsharp_near(before_pieces, (cx, cy), near_cells)
    kink_before = _branch_kink_max(before_pieces)
    if sub_before < 1:
        # No sub-sharp wiggle in the window: nothing to buy.
        return "already-smooth", None, 0.0, float(sub_before)
    frozen = {0, len(branch) - 1}
    for k, l in enumerate(layers):
        if l != layers[i]:
            frozen.add(k)
    frozen |= _hop_frozen(layers)
    steps = [s for s in _LIFT_STEPS if s <= max_dist_mm + 1e-9]
    if not steps:
        return "no-op", None, math.inf, float(sub_before)
    # Direction shortlist: the ranked exterior first, chord normals as
    # fallback (a long span's mean exterior can average opposing
    # kinks into a wall). No room pre-probe: the refit bridges freely
    # from the tented waypoints, so a tented-chord check predicts
    # nothing — the adoption gate is the verdict, and spans cost
    # seconds, not minutes.
    dx, dy = win_xy[-1][0] - win_xy[0][0], win_xy[-1][1] - win_xy[0][1]
    chord_len = math.hypot(dx, dy)
    directions = []
    ext = span.get("ext")
    if ext is not None:
        directions.append(ext)
    if chord_len > 1e-12:
        directions.append((-dy / chord_len, dx / chord_len))
        directions.append((dy / chord_len, -dx / chord_len))
    if not directions:
        return "no-op", None, math.inf, float(sub_before)
    cost, blocked = gate["cost"], gate["blocked"]
    via_radius, pinned, soft_mask = (gate["via_radius"], gate["pinned"],
                                    gate["soft_mask"])
    fit_cfg = resolve_smooth_config(
        float(params.smooth_effort), params)
    # Untented collapse first for dusty windows: tenting stretches
    # sub-floor legs past the refit floor (killing the dust the
    # collapse would eat) and spends room the chord does not need.
    # Same adoption bar as the tented attempts below; tenting follows
    # on veto. Non-dusty windows skip this: the route-time smoother
    # already refit that exact copper.
    leg_floor = (max(float(fit_cfg["min_leg_mm"]),
                     float(LIFT_MIN_LEG_MM)) / res_mm
                 if res_mm > 0 else 0.0)
    dusty = any(
        math.hypot(win_xy[k + 1][0] - win_xy[k][0],
                   win_xy[k + 1][1] - win_xy[k][1]) < leg_floor
        for k in range(len(win_xy) - 1))
    attempt_dirs = ([None] if dusty else []) + directions
    wire_before = float(getattr(current, "wire_mm", math.inf))
    try:
        _scored_before = score_result_pieces(current, res_mm)
        sharps_before = int(_scored_before.get("sharp_joints", 0) or 0)
        traps_before = int(_scored_before.get("trap_joints", 0) or 0)
    except Exception:
        return "sharps", None, math.inf, float(sub_before)
    deepest = ("no-op", None, math.inf, -1)
    order = ["stale-spec", "no-op", "already-smooth", "gate", "wire",
             "wiggle", "pieces", "sharps", "trap", "error", "ok"]
    corridor, clearance_radius = gate["corridor"], gate["clearance_radius"]
    # Refit corridor covers the emitted track's own half-width plus raster
    # guard only: clearance to foreign copper already lives in the blocked
    # grid, so counting clearance_radius again here double-charges every
    # refit and vetoes DRC-legal copper in dense pockets. kicad-cli DRC
    # remains the final arbiter.
    refit_corridor = max(0, corridor)
    for direction in attempt_dirs:
        for dist in ([0.0] if direction is None else steps):
            if direction is None:
                # Untented collapse: refit the window as routed (the
                # dust collapse needs no tented room).
                moved_mm, changed = branch_mm, set(range(i, j + 1))
            else:
                moved_mm, changed = _span_tent(
                    branch_mm, i, j, direction, dist, LIFT_BLEND_MM, frozen)
            if not changed:
                continue
            moved_cells = _mm_to_cells(moved_mm, origin, res_mm)
            new_branch = [(c, r, layers[k])
                          for k, (c, r) in enumerate(moved_cells)]
            from .smooth_pass import fit_branch_runs  # lazy: single layer-split refit entry
            via_nodes = {(b[0], b[1]) for k, b in enumerate(new_branch)
                         if (k > 0 and new_branch[k - 1][2] != b[2])
                         or (k < len(new_branch) - 1 and new_branch[k + 1][2] != b[2])}
            pieces_bi = fit_branch_runs(
                [tuple(p) for p in new_branch],
                cost,
                100,
                refit_corridor,
                set(pinned) | via_nodes,
                soft_mask,
                blocked,
                max(0, corridor - 1),
                _SPAN_RADIUS_MULT * fit_cfg["max_radius_mm"] / res_mm
                if res_mm > 0 else 0.0,
                max(fit_cfg["min_leg_mm"] / res_mm if res_mm > 0 else 0.0,
                    LIFT_MIN_LEG_MM / res_mm if res_mm > 0 else 0.0),
                max(fit_cfg["sample_mm"] / res_mm, 0.25) if res_mm > 0 else 0.25,
                fit_cfg["keep_min_radius_mm"] / res_mm if res_mm > 0 else 0.0,
                fit_cfg.get("end_leg_scale", 1.0),
                False,
                changed,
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
            if fitted_copper_violate(
                _branch_paths(cand),
                tuple(getattr(cand, "arc_pieces", ()) or ()),
                cost, soft_mask,
            ):
                # Same overlap gate as the joint path (see above):
                # blocked cells carry the full clearance halo, so exact
                # geometry arbitrates halo graze vs real copper touch.
                try:
                    _graze_ok, _ = copper_clears(
                        _branch_paths(cand),
                        tuple(getattr(cand, "arc_pieces", None) or ()),
                        routing_grid, model, span["net"],
                        gate["track_half_mm"], gate["clearance_mm"])
                except Exception:
                    _graze_ok = False
                if not _graze_ok:
                    if order.index("gate") > deepest[3]:
                        deepest = ("gate", None, math.inf,
                                  order.index("gate"))
                    continue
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
            near_after = _subsharp_near(
                old_pieces[bi], (cx, cy), near_cells)
            if near_after >= sub_before:
                if order.index("wiggle") > deepest[3]:
                    deepest = ("wiggle", None, float(near_after),
                               order.index("wiggle"))
                continue
            if _pieces_grew(before_pieces, pieces_bi):
                # Bunch-collapse must not multiply copper: joints buy
                # curves with extra stubs, spans must leave no more
                # pieces than they found.
                if order.index("pieces") > deepest[3]:
                    deepest = ("pieces", None, float(near_after),
                               order.index("pieces"))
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
                # Same hole as the joint path: a fresh counted trap can
                # hide under a pre-existing arc break in the kink-maximum
                # comparison, so the count itself is gated too.
                if order.index("trap") > deepest[3]:
                    deepest = ("trap", None, float(near_after),
                               order.index("trap"))
                continue
            kink_after = _branch_kink_max(old_pieces[bi])
            if kink_after > max(kink_before, _TRAP_JOINT_DEG):
                # Never manufacture an acute wedge: a new >90-degree
                # break of any kind (seg or arc joint) vetoes, even
                # when the sharp count drops elsewhere on the net.
                if order.index("trap") > deepest[3]:
                    deepest = ("trap", None, float(near_after),
                               order.index("trap"))
                continue
            if abs(wire - wire_before) > 1e-9:
                cand = replace(cand, wire_mm=wire)
            return "ok", cand, float(near_after), float(sub_before)
    if deepest[0] != "no-op" or deepest[3] >= 0:
        return deepest[0], None, deepest[2], float(sub_before)
    return "no-op", None, math.inf, float(sub_before)


def span_lift(
    all_results: Dict[str, NetRouteResult],
    width_map: Dict[str, float],
    model: BoardModel,
    routing_grid: RoutingGrid,
    params: RoutingParams,
    net_names: List[str],
    extra_power_nets: Collection[str] = (),
    progress_cb=None,  # fn(net_name, done, total) — best-effort
    should_cancel=None,  # fn() -> bool — checked between spans
) -> Tuple[Dict[str, NetRouteResult], dict]:
    """Bow jagged spans outward for smoothness (Stage L span mode).

    Spans are attempted worst-first by sub-sharp wiggle and adopted
    per span through the wiggle-down + gate-clean + wire-cap rule.
    The pinned-matrix gate is built once per net (it is unaffected by
    adopting on the gated net itself), so spans group by net ordered
    by their worst span. Returns ``(new_results, report)``. Input nets
    never touched on failure.
    """
    report: dict = {"spans": [], "vetoed": [], "fixed": 0,
                    "skipped": 0, "wire_delta_mm": 0.0,
                    "subsharp_removed": 0}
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
    spans = rank_spans_for_lift(
        {n: all_results[n] for n in pool if n in all_results},
        int(getattr(params, "lift_max_spans", 0) or 0),
        include_ground=bool(getattr(params, "lift_include_ground", False)))
    if (float(getattr(params, "smooth_effort", 0.0) or 0.0) <= 0.0
            or not spans):
        report["skipped"] = len(spans)
        return new_results, report
    try:
        ripped = _rip_up_nets_from_model(model, pool)
        base = build_occupancy_grid(
            ripped, routing_grid,
            default_clearance_mm=params.clearance_mm,
            via_extra_mm=params.via_clearance_extra_mm)
        region_masks = _board_region_masks(ripped, routing_grid)
    except Exception:
        report["skipped"] = len(spans)
        return new_results, report
    multi_region = (bool(getattr(model, "board_regions", ()))
                    and len(region_masks) > 1)
    cur = {n: r for n, r in all_results.items()
           if getattr(r, "success", False) and getattr(r, "path", None)}
    by_net: Dict[str, list] = {}
    for span in spans:
        by_net.setdefault(span["net"], []).append(span)
    ordered_nets = sorted(by_net, key=lambda n: -by_net[n][0]["small_deg"])
    total = len(spans)
    done = 0
    for net in ordered_nets:
        current = cur.get(net)
        width_mm = width_map.get(net)
        if current is None or width_mm is None:
            report["skipped"] += len(by_net[net])
            done += len(by_net[net])
            continue
        try:
            gate = _build_lift_gate(
                model, routing_grid, net, float(width_mm), cur,
                width_map, params, base, region_masks, multi_region,
                current, res_mm)
        except Exception:
            report["skipped"] += len(by_net[net])
            done += len(by_net[net])
            continue
        for span in by_net[net]:
            if progress_cb is not None:
                try:
                    progress_cb(net, done, total)
                except Exception:  # user callback must not break routing
                    pass
            if should_cancel is not None and should_cancel():
                raise RoutingCancelled("cancelled before span lift of "
                                       f"{net}")
            current = cur.get(net)
            width_mm = width_map.get(net)
            if current is None or width_mm is None:
                report["skipped"] += 1
                done += 1
                continue
            try:
                status, improved, near_after, sub_before = _span_attempt(
                    span, current, model, float(width_mm), gate, params,
                    res_mm, routing_grid, tolerance, max_dist,
                )
            except RoutingCancelled:
                raise
            except Exception as exc:
                status, improved, near_after, sub_before = (
                    "error:%s" % type(exc).__name__, None, math.inf,
                    math.inf)
            done += 1
            if status != "ok" or improved is None:
                report["skipped"] += 1
                report["vetoed"].append({
                    "net": net, "branch": span["branch"],
                    "stage": status,
                    "small_deg": round(span["small_deg"], 1)})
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
            new_results[net] = improved
            cur[net] = improved
            report["spans"].append({
                "net": net, "branch": span["branch"],
                "window": [span["i"], span["j"]],
                "small_deg_before": round(span["small_deg"], 1),
                "subsharp_near_after": near_after,
                "sharps_before": s_before, "sharps_after": s_after,
                "wire_before_mm": wire_before, "wire_after_mm": wire_after})
            report["fixed"] += 1
            report["wire_delta_mm"] += wire_after - wire_before
            report["subsharp_removed"] += max(
                0, int(round(sub_before)) - int(round(near_after)))
    if progress_cb is not None:
        try:
            progress_cb("", total, total)
        except Exception:  # user callback must not break routing
            pass
    report["wire_delta_mm"] = round(report["wire_delta_mm"], 3)
    return new_results, report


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
    span_report: Optional[dict] = None
    if int(getattr(params, "lift_max_spans", 0) or 0) > 0:
        # Span mode: bow the worst jagged spans (opt-in, default off).
        # Runs on the joint-improved copper; its fixes join the same
        # rip-up + apply writeback below.
        new_results, span_report = span_lift(
            new_results, widths, copper_model, routing_grid, params,
            todo, extra_power_nets=extra_power_nets,
            should_cancel=should_cancel,
        )
    changed = sorted({j["net"] for j in report.get("joints", [])}
                     | {s["net"] for s in (span_report or {}).get("spans", [])})
    timings = dict(getattr(result, "timings", None) or {})
    timings["lift_s"] = round(time.perf_counter() - t0, 4)
    if not changed:
        out = replace(result, timings=timings)
        out.lift_report = dict(report)  # type: ignore[attr-defined]
        for _attr in ("pair_report", "reflow_report",
                      "hot_retry_report", "viajog_report",
                      "river_report", "polish_harness_report",
                      "span_report"):
            try:
                if hasattr(result, _attr):
                    setattr(out, _attr, getattr(result, _attr))
            except Exception:
                pass
        if span_report is not None:
            out.span_report = dict(span_report)  # type: ignore[attr-defined]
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
        if span_report is not None:
            span_report["short_reverts"] = _reverted
        else:
            report["short_reverts"] = _reverted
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
                  "river_report", "polish_harness_report",
                  "span_report"):
        try:
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
        except Exception:
            pass
    if span_report is not None:
        out.span_report = dict(span_report)  # type: ignore[attr-defined]
    return out
