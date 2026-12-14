"""Lift-style shove proposals for one net's filed copper (no commit).

Where :mod:`shove_measure` answers "what does the spark feel?", this
module answers "what would a gentle move buy?" — one net at a time,
caller-owned list, exactly like lift's contract:

- Chains are same-layer runs of copper joined at shared endpoints
  (arc spans flatten into the adjacency so tees split correctly).
  Through-joints (degree 2, same layer) ride the move; pads, vias,
  tee joints, layer hops, and dead ends landing mid-span on another
  run's copper pin it (a landing joint parts by the tent displacement
  while every gate stays blind — copper still overlaps).
- The window extends across through-joints up to one blend length past
  each run edge, so tails land on free copper instead of quitting at a
  chain cut; tails blend to exactly zero AT frozen anchors (C1, no
  shoulder cliff).
- The contiguous pressured run through the worst vertex moves as one
  (full displacement across the squeeze). Moved arc spans chop to
  track chords; unmoved spans re-emit as native sub-arcs rebuilt from
  the same moved points (never the filed objects, so track/arc joints
  cannot part — one frame, shared endpoints). A rung is scored on the
  whole section it grabs — every sample riding the window, pressured or
  not — so a move never un-fixes a neighbor site off-peak; a rung
  whose swept path crosses foreign copper is skipped (no
  rail-hopping — clean endpoints are not enough). Each independent
  pressured run gets its own attempt (worst-force first, bounded):
  chain-disjoint winners combine into one candidate, so one call can
  relieve several sites at once while an unfixable sandwich never
  starves a fixable secondary. The attempted step is measured, not
  just tried in ladder order: each run probe-walks its tent field for
  the displacement that maximizes the run's worst margin, then tries
  rungs at or below it (above only as a completeness backstop) — the
  vet still decides; measurement just aims first.
- A joint point shared by several chains displaces as one: co-located
  vertices get a single fall (a frozen copy pins them all, otherwise
  every copy rides at the run-side fall). Without this the per-chain
  rebuild parts the copies by Δfall × step while every gate stays
  blind (copper still overlaps).
- A kink that grows in free copper means the grabbed section is too
  small: the tent widens (+1mm blend) and retries the same step
  instead of shrinking. Kinks pinned at frozen anchors cannot be
  smoothed by widening — smaller steps disturb pins less, so those
  fall through the ladder. Kink maxima are reported, never vetoed;
  review reads them in the trajectory.
- Every candidate is vetted before it is reported as adopted: no new
  shorts, no new copper islands, peak margin strictly improved with
  section minimum held, clearance re-measured on both sides (moved
  net full-copper plus each nearby neighbor — a shove toward a third
  rail fails even when the window's own samples look clean), wire
  within the per-net cap (1.50: lateral relief never re-routes around
  anything, so tent shoulders may cost copper). The tree is
  never touched — the caller decides what to do with an adopted
  candidate.
"""

from __future__ import annotations

import math
import os
from dataclasses import replace
from typing import Dict, List, Tuple

from ..board_model.copper import pad_copper_polygon
from shapely.geometry import Point as SPoint

from ..board_model.model import ArcTrack, Point, Track
from .shove_measure import (
    _probe_shapes,
    _probe_point,
    _resample,
    estimate_force,
    measure_spark,
)
from .verify import net_copper_islands, net_shorts

# Blend-back length past each window end (taper 1 -> 0), lift's shape.
# This is the floor: short rungs keep tight 2.0mm tails. Longer rungs
# scale the blend with the attempted distance (ratio below, capped)
# so the tent's max kink angle stays roughly constant (~14 deg) —
# bigger steps get broader shoulders, not sharper kinks.
SHOVE_BLEND_MM = 2.0
SHOVE_BLEND_RATIO = 4.0
SHOVE_BLEND_MAX_MM = 6.0
# Displacement ladder (mm): largest first, capped by the caller.
# Micro-rungs matter: pad/tee-pinned runs kink at their anchors, and
# widening cannot move pins — so anchor-kinked rungs fall through to
# smaller steps there. A 0.1mm clean relief beats a skipped 0.5mm
# shove.
# Wire cap (multiple of pre-move wire): lateral relief displaces in
# place and never re-routes around obstacles, so tent shoulders may
# cost copper — 1.50 matches lift, the most permissive shaper.
_SHOVE_WIRE_TOLERANCE = 1.50
_SHOVE_STEPS = (1.0, 0.75, 0.5, 0.3, 0.15, 0.1, 0.05)
# Refit skeleton sagitta (mm): the tent ships its shoulder as a dense
# ~0.2 mm chord fan; the biarc refit first collapses that fan to an
# on-path skeleton no point of which sits more than this far off the
# already-vetted centerline. Kept well under the relief margin so a
# merged chord cannot open a squeeze the fan avoided (the gate re-vets
# regardless); 0.12 mm is ~1.5 grid cells at the default 0.1 mm res.
_SHOVE_REFIT_SAGITTA_MM = 0.12
# Broad-arc radius ceiling (mm) for the refit's per-corner fillets. The
# old 10-cell cap (~1 mm) rejected every broad shoulder arc, leaving a
# faceted fan; ~4 mm sweeps round a displaced run into one clean curve
# while the clearance gate still trims anything too close to a neighbor.
_SHOVE_REFIT_MAX_R_MM = 4.0
# Roughness gain (deg) a refit must clear to be adopted: the sum of the
# net's joint turns must drop by at least this much, so a refit that only
# reshuffles noise (or leaves the fan intact) keeps the vetted chords.
# A couple of collapsed shoulder steps already clear tens of degrees, so
# this floor rejects genuine no-ops without rejecting real smoothing.
_ROUGHNESS_GAIN_DEG = 8.0
# Concentration allowance divisor (deg) for the refit no-worsen guard: RDP
# can fold a distributed bend — spread across many chord joints — into one
# skeleton joint that reads sharper at the same spot while the copper is
# strictly smoother. The sharper-joint tolerance grows by one degree per
# this many degrees of roughness gain the refit earned, so a genuine
# fan-collapse cleanup is adopted while a small-gain refit that sharpens a
# joint is still vetoed.
_SHOVE_CONCENTRATION_GAIN_DIV = 8.0
# Independent pressured runs attempted per call: the worst site no
# longer has to fail before a fixable secondary is tried — every
# distinct run gets its own ladder, and chain-disjoint winners ship
# together in one combined candidate. Bounded so stuck nets stay
# cheap; a single winning run ships exactly as before.
_SHOVE_SITE_TRIES = 4
# Kink-growth tolerance (deg): a rung whose sharpest joint grows past
# this retries with a wider tent instead of shrinking. Reported kink
# maxima carry no veto — review reads them in the trajectory.
_KINK_GROWTH_TOL_DEG = 1.0
# Section no-worsen tolerance (mm): the grabbed section's minimum may
# not regress past this — probe/resample noise on near-zero-fall
# tails, not real regression.
_SECTION_TOL_MM = 0.01
# Endpoint rounding for chain joints (mm).
_NODE_ROUND = 6


def _node_key(pt: Tuple[float, float]) -> tuple:
    return (round(pt[0], _NODE_ROUND), round(pt[1], _NODE_ROUND))


def _blend_for(dist_mm: float, floor_mm: float = SHOVE_BLEND_MM) -> float:
    """Rung blend: proportional to the attempted step, floored/capped."""
    try:
        floor = max(0.0, float(floor_mm))
    except (TypeError, ValueError):
        floor = SHOVE_BLEND_MM
    try:
        return max(floor, min(SHOVE_BLEND_MAX_MM,
                              SHOVE_BLEND_RATIO * float(dist_mm)))
    except (TypeError, ValueError):
        return floor


def _turn_deg(a, b, c) -> float:
    """Turning angle (deg) at joint b; 0 for degenerate legs."""
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - b[0], c[1] - b[1]
    nu, nv = math.hypot(ux, uy), math.hypot(vx, vy)
    if nu <= 1e-12 or nv <= 1e-12:
        return 0.0
    cos_a = max(-1.0, min(1.0, (ux * vx + uy * vy) / (nu * nv)))
    return math.degrees(math.acos(cos_a))


def _landing_ends(chains: List[dict]) -> Tuple[Dict[int, set], list]:
    """Dead-end raw vertices landing on another span's copper.

    A chain end whose copper overlaps a same-layer span it shares no
    vertex with (a T landing mid-span — endpoint-only adjacency never
    sees it) is an overlap joint: riding it off the span, or sliding
    the span out from under it, parts the joint by the tent
    displacement while every gate stays blind (the copper still
    overlaps). Returns ``(marks, points)``: per-chain raw indices to
    pin plus ``(x, y, layer)`` landing sites for dense-level pinning.
    """
    marks: Dict[int, set] = {}
    points: list = []
    n = len(chains)
    for ci, chain in enumerate(chains):
        pts = chain.get("points", ())
        if len(pts) < 1:
            continue
        try:
            half = float(chain["width_mm"]) / 2.0
            layer = str(chain["layer"])
        except (TypeError, ValueError, AttributeError):
            continue
        for ei in (0, len(pts) - 1):
            try:
                ex, ey = float(pts[ei][0]), float(pts[ei][1])
            except (TypeError, ValueError, IndexError):
                continue
            for cj, other in enumerate(chains):
                if str(other.get("layer", "")) != layer:
                    continue
                try:
                    ohalf = float(other["width_mm"]) / 2.0
                except (TypeError, ValueError):
                    continue
                opts = other.get("points", ())
                for j in range(len(opts) - 1):
                    try:
                        ax, ay = float(opts[j][0]), float(opts[j][1])
                        bx, by = float(opts[j + 1][0]), float(opts[j + 1][1])
                    except (TypeError, ValueError, IndexError):
                        continue
                    # Incident spans share the endpoint — not a landing.
                    if (math.hypot(ex - ax, ey - ay) <= 1e-9
                            or math.hypot(ex - bx, ey - by) <= 1e-9):
                        continue
                    dx, dy = bx - ax, by - ay
                    dd = dx * dx + dy * dy
                    if dd <= 1e-18:
                        d = math.hypot(ex - ax, ey - ay)
                    else:
                        t = max(0.0, min(1.0, ((ex - ax) * dx
                                               + (ey - ay) * dy) / dd))
                        d = math.hypot(ex - (ax + t * dx),
                                       ey - (ay + t * dy))
                    if d <= half + ohalf + 1e-9:
                        marks.setdefault(ci, set()).add(ei)
                        points.append((ex, ey, layer))
                        break
                else:
                    continue
                break
    return marks, points


def _chain_tracks(model, net_name: str) -> Tuple[List[dict], bool, dict]:
    """Same-layer track chains for one net + arcs flag + joint kinds.

    Each chain carries ``layer``, ``width_mm``, ``points`` (travel
    order), ``tracks`` (member track objects), ``arc_flags``,
    ``has_arcs``, ``segs`` (per raw segment: ``track`` object or
    ``arc_obj`` plus ``arc`` flag), ``end_kind`` (joint kind at each
    end: dead/through/tee/hop), and ``end_dead``. Arc copper joins the
    adjacency as flattened segments (so tees spanning track/arc
    boundaries split correctly); arc vertices freeze only for the
    same reasons as track vertices (pads/vias/tees) — moved arc spans
    are chopped to track chords at emission while untouched spans
    re-emit as native sub-arcs. Walks start at degree-1 nodes
    (terminals/dead ends), then leftover loops; tees (degree > 2)
    and layer/width changes split chains.

    ``nodekinds`` maps ``(nodekey, layer)`` to dead/through/tee/hop
    over the whole net graph: degree 1 is a dead end, degree 2 on one
    layer a through-continuation, degree 2 across layers a hop,
    anything busier a tee.
    """
    from .shove_measure import _arc_points as _flatten_arc

    tracks = [t for t in getattr(model, "tracks", ())
              if getattr(t, "net_name", None) == net_name]
    has_arcs = any(getattr(a, "net_name", None) == net_name
                   for a in getattr(model, "arcs", ()))
    adj: Dict[tuple, list] = {}
    segs = []
    for t in tracks:
        try:
            s = (float(t.start.x_mm), float(t.start.y_mm))
            e = (float(t.end.x_mm), float(t.end.y_mm))
            layer = str(getattr(t, "layer", ""))
            w = float(getattr(t, "width_mm", 0.0))
        except (TypeError, ValueError, AttributeError):
            continue
        if math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-9:
            continue
        idx = len(segs)
        segs.append({"s": s, "e": e, "layer": layer, "width": w,
                     "track": t, "arc": False, "arc_obj": None})
        for pt in (s, e):
            adj.setdefault((_node_key(pt), layer), []).append(idx)
    for a in getattr(model, "arcs", ()):
        if getattr(a, "net_name", None) != net_name:
            continue
        try:
            layer = str(getattr(a, "layer", ""))
            w = float(getattr(a, "width_mm", 0.0))
            pts = _flatten_arc(a.start, a.mid, a.end)
        except (TypeError, ValueError, AttributeError):
            continue
        n = max(1, len(pts) - 1)
        for j, (s, e) in enumerate(zip(pts, pts[1:])):
            if math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-9:
                continue
            idx = len(segs)
            segs.append({"s": s, "e": e, "layer": layer, "width": w,
                         "track": None, "arc": True, "arc_obj": a,
                         "t0": j / n, "t1": (j + 1) / n})
            for pt in (s, e):
                adj.setdefault((_node_key(pt), layer), []).append(idx)
    used = [False] * len(segs)
    chains: List[dict] = []

    def _emit(idx: int, entry) -> Tuple[Tuple[float, float], int]:
        s, e = segs[idx]["s"], segs[idx]["e"]
        if _node_key(entry) == _node_key(s):
            return e, idx
        return s, idx

    def _walk(start_idx: int, entry) -> Optional[dict]:
        pts = [entry]
        order = []
        idx = start_idx
        cur = entry
        while True:
            used[idx] = True
            order.append(idx)
            nxt, _ = _emit(idx, cur)
            pts.append(nxt)
            cur = nxt
            key = (_node_key(cur), segs[idx]["layer"])
            cands = [c for c in adj.get(key, ()) if not used[c]
                     and segs[c]["layer"] == segs[idx]["layer"]
                     and segs[c]["width"] == segs[idx]["width"]]
            if len(cands) != 1:
                break
            # Stop at tees: entering a degree>2 node ends the chain.
            if len(adj.get(key, ())) != 2:
                break
            idx = cands[0]
        layer = segs[order[0]]["layer"]
        width = segs[order[0]]["width"]
        arc_flags = [segs[i]["arc"] for i in order]
        return {"layer": layer, "width_mm": width, "points": pts,
                "tracks": [segs[i]["track"] for i in order
                           if not segs[i]["arc"]],
                "segs": [segs[i] for i in order],
                "arc_flags": arc_flags,
                "has_arcs": any(arc_flags)}

    for key, idxs in adj.items():
        if len(idxs) != 1:
            continue
        idx = idxs[0]
        if used[idx]:
            continue
        s, e = segs[idx]["s"], segs[idx]["e"]
        entry = s if _node_key(s) == key[0] else e
        chains.append(_walk(idx, entry))
    for idx, s in enumerate(segs):
        if not used[idx]:
            chains.append(_walk(idx, s["s"]))
    chains = [c for c in chains if c is not None]
    # Joint kinds over the whole net graph (shared by the freeze rule
    # and the through-path extension): degree 1 is a dead end, degree 2
    # on one layer a through-continuation, degree 2 across layers a
    # hop, anything busier a tee.
    deg_node: Dict[tuple, int] = {}
    layers_node: Dict[tuple, set] = {}
    for s in segs:
        for pt in (s["s"], s["e"]):
            nk = _node_key(pt)
            deg_node[nk] = deg_node.get(nk, 0) + 1
            layers_node.setdefault(nk, set()).add(s["layer"])
    nodekinds: Dict[tuple, str] = {}
    for (nk, layer), lst in adj.items():
        total = deg_node.get(nk, 0)
        if total == 1:
            nodekinds[(nk, layer)] = "dead"
        elif total == 2 and layers_node.get(nk, set()) == {layer}:
            nodekinds[(nk, layer)] = "through"
        elif total == 2:
            nodekinds[(nk, layer)] = "hop"
        else:
            nodekinds[(nk, layer)] = "tee"
    for c in chains:
        c["end_dead"] = [
            nodekinds.get((_node_key(p), c["layer"]), "dead") == "dead"
            for p in (c["points"][0], c["points"][-1])]
        c["end_kind"] = [
            nodekinds.get((_node_key(p), c["layer"]), "dead")
            for p in (c["points"][0], c["points"][-1])]
    return chains, has_arcs, nodekinds


def _build_grid_ctx(model, net_name, params, clearance_mm: float = 0.5):
    """Grid + foreign-copper cost for biarc refitting one net's relief.

    The cost grid omits the net's own copper (its old centerline must
    not block the arc) but keeps footprints/pads and every foreign net,
    so ``fit_branch_runs`` gates the refit against the same obstacles
    the pipeline smooths against. Returns ``None`` when params are
    absent or the build fails — relief then ships the chord emission.
    """
    if params is None:
        return None
    try:
        from .grid import create_grid_from_model
        from .occupancy import build_occupancy_grid
        from .pair import _mm_to_cells  # noqa: F401  (shape/import guard)
        res = float(getattr(params, "grid_resolution_mm", 0.1)) or 0.1
        stripped = replace(
            model,
            tracks=tuple(t for t in getattr(model, "tracks", ())
                         if getattr(t, "net_name", None) != net_name),
            arcs=tuple(a for a in getattr(model, "arcs", ())
                       if getattr(a, "net_name", None) != net_name),
        )
        grid = create_grid_from_model(
            stripped, res, float(getattr(params, "margin_mm", 2.0)))
        cost = build_occupancy_grid(
            stripped, grid, default_clearance_mm=clearance_mm)
        layers = list(grid.layers)
        return {
            "grid": grid, "cost": cost, "res": res,
            "origin": tuple(grid.origin_mm),
            "layer_idx": {name: i for i, name in enumerate(layers)},
            "n_layers": len(layers),
            "min_radius_cells": float(
                getattr(params, "arc_min_radius_mm", 0.0) or 0.0) / res,
        }
    except Exception:
        return None


def _rdp(pts, eps):
    """Ramer-Douglas-Peucker polyline simplification, endpoints kept.

    ``pts`` are ``(x, y)``; returns the subset whose perpendicular
    deviation from the retained chords stays within ``eps`` (same units).
    Used to collapse the tent's dense 0.2 mm chord fan into a coarse
    on-path skeleton: a curve simplified within a small sagitta rides
    essentially the same centerline that was already clearance-vetted, so
    the resulting copper is smoother without opening a new squeeze (the
    refit's clearance gate still re-vets every proposed span).
    """
    if len(pts) < 3:
        return list(pts)
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i0, i1 = stack.pop()
        ax, ay = pts[i0]
        bx, by = pts[i1]
        dx, dy = bx - ax, by - ay
        seg = math.hypot(dx, dy)
        worst = -1.0
        widx = -1
        for i in range(i0 + 1, i1):
            px, py = pts[i]
            if seg < 1e-9:
                d = math.hypot(px - ax, py - ay)
            else:
                d = abs((px - ax) * dy - (py - ay) * dx) / seg
            if d > worst:
                worst = d
                widx = i
        if worst > eps and widx > i0:
            keep[widx] = True
            stack.append((i0, widx))
            stack.append((widx, i1))
    return [p for p, k in zip(pts, keep) if k]


def _refit_chain_copper(chain, moved_pts, changed, grid_ctx, width, layer,
                        net_name):
    """Biarc-refit a moved chain to (tracks, arcs); None on veto.

    Collapses the dense tent fan to a coarse on-path skeleton (RDP at a
    small mm sagitta, ADR-0025) so a smooth-but-discretized shoulder has a
    chance to become one arc, rounds it to grid cells (lossless for
    grid-authored copper), then fits one branch through the clearance gate
    (the same ``fit_branch_runs`` lift uses for tent refits,
    ``exempt_ends=False`` and ``moved=None`` because these waypoints are
    displaced, not routed, so every span pays the gate). Board-mm
    Track/ArcTrack are rebuilt from the returned pieces. None means the
    gate refused the new copper — caller keeps chords.
    """
    if grid_ctx is None or not changed or len(moved_pts) < 3:
        return None
    li = grid_ctx["layer_idx"].get(layer)
    if li is None:
        return None
    res = grid_ctx["res"]
    ox, oy = grid_ctx["origin"]
    tracks_out: List[Track] = []
    arcs_out: List[ArcTrack] = []

    def _mm(c, r):
        return (ox + (c + 0.5) * res, oy + (r + 0.5) * res)

    cells = [(int(round((x - ox) / res - 0.5)),
              int(round((y - oy) / res - 0.5))) for x, y in moved_pts]
    # Collapse the dense fan to a coarse on-path skeleton before fitting,
    # in board-mm (independent of grid resolution, so a coarse 0.5 mm grid
    # is not over-simplified by a 1-cell floor). The sagitta is tiny, so a
    # merged chord deviates from the already-vetted centerline by well
    # under the relief margin; the fit's clearance gate still re-checks
    # every span, so an over-merged chord that would open a squeeze is
    # rejected and the chords stand.
    if len(moved_pts) > 2:
        skel = _rdp([(float(x), float(y)) for x, y in moved_pts],
                    _SHOVE_REFIT_SAGITTA_MM)
        cells = [(int(round((x - ox) / res - 0.5)),
                  int(round((y - oy) / res - 0.5))) for x, y in skel]
    if len(cells) < 2:
        return None
    branch = [(float(c), float(r), li) for c, r in cells]
    try:
        from .smooth_pass import fit_branch_runs
        pieces = fit_branch_runs(
            branch, grid_ctx["cost"], 100, 1,
            pinned=set(), soft_mask=None, blocked_mask=None,
            hard_radius=None, max_radius_cells=_SHOVE_REFIT_MAX_R_MM / res,
            min_leg_cells=3.0,
            sample_spacing_cells=0.5, broad_min_radius_cells=0.0,
            end_leg_scale=1.0, exempt_ends=False, moved=None,
            min_radius_cells=grid_ctx.get("min_radius_cells", 0.0))
    except Exception:
        return None
    if not pieces:
        return None
    # The branch was rounded to cell centers, so its two ends are off
    # the exact shared through-joints by up to half a cell. Snap the
    # first emitted point back to moved_pts[0] and the last to
    # moved_pts[-1] so a refitted chain still welds to its neighbours
    # exactly (single-frame guarantee survives rounding). Interior
    # points stay on their fitted cells.
    geom: List[list] = []  # [kind, x1, y1, x2, y2, x3, y3] normalized
    for p in pieces:
        if p[0] == "via":
            continue
        if p[0] == "seg":
            x1, y1 = _mm(p[1], p[2]); x2, y2 = _mm(p[3], p[4])
            geom.append(["seg", x1, y1, 0.0, 0.0, x2, y2])
        elif p[0] == "arc":
            sx, sy = _mm(p[1], p[2]); mx, my = _mm(p[3], p[4])
            ex, ey = _mm(p[5], p[6])
            geom.append(["arc", sx, sy, mx, my, ex, ey])
    if not geom:
        return None
    ax, ay = moved_pts[0]
    bx, by = moved_pts[-1]
    head = geom[0]
    if head[0] == "seg":
        head[1], head[2] = ax, ay
    else:
        head[1], head[2] = ax, ay
    tail = geom[-1]
    if tail[0] == "seg":
        tail[5], tail[6] = bx, by
    else:
        tail[5], tail[6] = bx, by
    for g in geom:
        if g[0] == "seg":
            x1, y1, x2, y2 = g[1], g[2], g[5], g[6]
            if math.hypot(x2 - x1, y2 - y1) <= 1e-9:
                continue
            tracks_out.append(Track(start=Point(x1, y1), end=Point(x2, y2),
                                    width_mm=width, layer=layer,
                                    net_name=net_name))
        else:
            sx, sy, mx, my, ex, ey = g[1], g[2], g[3], g[4], g[5], g[6]
            if math.hypot(ex - sx, ey - sy) <= 1e-9:
                continue
            arcs_out.append(ArcTrack(start=Point(sx, sy), mid=Point(mx, my),
                                     end=Point(ex, ey), width_mm=width,
                                     layer=layer, net_name=net_name))
    return tracks_out, arcs_out


def _emit_chain_copper(chain, moved_pts, falls, span_of, net_name):
    """Copper for one moved chain: (tracks, arcs).

    Single-frame emission: every span rebuilds from the moved dense
    array, so joints shared with neighboring spans coincide by
    construction (the same ``moved_pts[k]`` tuple ends one piece and
    starts the next). Track spans emit chord tracks per moved pair
    (moved or not — same copper either way). Arc spans chop moved
    pairs to track chords; maximal unmoved runs re-emit as native
    sub-arcs (start/mid/end from the moved == original positions when
    the tent leaves them alone); sub-arc slivers under 0.3mm chord
    collapse to tracks. ``falls`` maps dense index -> tent fall
    (0 = unmoved).
    """
    tracks: List[Track] = []
    arcs: List[ArcTrack] = []
    segs = chain.get("segs", [])
    width = float(chain["width_mm"])
    layer = str(chain["layer"])
    n = len(moved_pts)
    moved = [falls[i] > 1e-9 for i in range(n)]

    def _track(a, b):
        if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-9:
            return
        tracks.append(Track(start=Point(a[0], a[1]),
                            end=Point(b[0], b[1]),
                            width_mm=width, layer=layer,
                            net_name=net_name))

    # Collapse a run of dense points to maximal straight tracks: a dense
    # resample of a filed straight track is collinear except where the
    # tent actually moved it, so maximal collinear runs merge back into
    # one track each and only the jog's real shoulder chords survive —
    # the fan-of-0.2mm-chords on the untouched tails is the visible
    # "mess" and this removes it without touching the (already smooth)
    # curved shoulder. Endpoints are shared from the moved array, so
    # joints still coincide (single-frame guarantee holds).
    def _track_run(points):
        if len(points) < 2:
            return
        start = anchor = prev = points[0]
        for p in points[1:]:
            bcx, bcy = p[0] - prev[0], p[1] - prev[1]
            if math.hypot(bcx, bcy) <= 1e-9:
                continue  # zero-length dense step: skip
            abx, aby = prev[0] - anchor[0], prev[1] - anchor[1]
            ab = math.hypot(abx, aby)
            if ab > 1e-9:
                bc = math.hypot(bcx, bcy)
                cross = abs(abx * bcy - aby * bcx) / (ab * bc)
                dot = abx * bcx + aby * bcy
                if cross <= 1e-6 and dot >= 0:
                    prev = p  # still straight from anchor: extend
                    continue
            _track(start, prev)  # run ends at prev (collinear up to here)
            start = anchor = prev
            prev = p
        _track(start, points[-1])

    def _subarc(pts):
        if len(pts) < 3:
            for a, b in zip(pts, pts[1:]):
                _track(a, b)
            return
        if math.hypot(pts[-1][0] - pts[0][0],
                       pts[-1][1] - pts[0][1]) < 0.3:
            for a, b in zip(pts, pts[1:]):
                _track(a, b)
            return
        mid = pts[len(pts) // 2]
        arcs.append(ArcTrack(
            start=Point(pts[0][0], pts[0][1]),
            mid=Point(mid[0], mid[1]),
            end=Point(pts[-1][0], pts[-1][1]),
            width_mm=width, layer=layer, net_name=net_name))

    # Walk dense pairs in order. Track spans and *moved* arc spans are
    # one dense polyline sharing the collinear-merge path (straight tails
    # collapse, the curved shoulder keeps its fine chords — already
    # smooth); an untouched native arc re-emits as its own sub-arc.
    # Every piece starts where the previous ended (shared moved point),
    # so track/arc joints can never part — no filed objects are reused.
    pending: List[tuple] = []  # unmoved positions of current sub-arc run
    pending_arc = None
    trun: List[tuple] = []  # current simplifiable polyline (tracks + moved arcs)

    def _flush():
        if pending:
            _subarc(pending)
            pending.clear()

    def _flush_track():
        if trun:
            _track_run(trun)
            del trun[:]

    # A native arc left untouched by the tent re-emits as its own
    # sub-arc (the only special case). Track spans and *moved* arc
    # spans are one dense polyline and share the straight-merge +
    # arc-fit path, so a jogged native arc ships as a clean arc rather
    # than a fan of chords.
    for k in range(n - 1):
        s = segs[span_of[k]] if span_of[k] < len(segs) else None
        ao = s.get("arc_obj") if s is not None else None
        is_arc = s is not None and s["arc"]
        pair_moved = moved[k] or moved[k + 1]
        if is_arc and not pair_moved:
            _flush_track()  # native arc breaks the polyline
            if pending_arc != id(ao):
                _flush()  # emit any prior pending run first
                pending = [moved_pts[k]]
                pending_arc = id(ao)
            pending.append(moved_pts[k + 1])
            continue
        _flush()
        pending_arc = None
        if trun and trun[-1] is not moved_pts[k]:
            _flush_track()
        if not trun:
            trun.append(moved_pts[k])
        trun.append(moved_pts[k + 1])
    _flush_track()
    _flush()
    return tracks, arcs


def _extend_path(chains, dense, frozen, start_ci, lo, hi,
                 blend_mm, layer0, direction):
    """Walk the through-path past one run edge.

    Returns entries ``(ci, di, dist, boundary)`` with ``dist`` = arc
    length from the run edge. The walk proceeds vertex by vertex:
    movable same-layer vertices join while within ``blend_mm`` of the
    edge; the first frozen anchor past the run (pad, via, tee, hop)
    is recorded as a ``boundary`` entry so the tail blends to exactly
    zero AT it (C1, no shoulder cliff). Dead ends ride (included, then
    the walk stops — nothing beyond them). Through-joints cross into
    the neighboring chain (the shared joint vertex is not duplicated);
    loops stop on re-entry. ``direction`` is -1 (left) or +1 (right).
    """
    entries = []
    visited = {start_ci}
    ci = start_ci
    # Starting vertex: just past the run edge on the apex chain (may
    # be out of range when the run touches the chain end).
    di = (lo - 1) if direction == -1 else (hi + 1)
    step = direction
    dist = 0.0  # arc length from the run edge

    def _joint_of(ci, end):
        r = chains[ci]["points"]
        pt = tuple(r[0]) if end == 0 else tuple(r[-1])
        return _node_key(pt)

    def _cross(ci, nodekey):
        """Neighbor chains sharing this node+layer (excluding ci)."""
        found = []
        for ni, ch in enumerate(chains):
            if ni == ci or ch["layer"] != layer0:
                continue
            for e, r in ((0, ch["points"][0]), (-1, ch["points"][-1])):
                if _node_key(tuple(r)) == nodekey:
                    found.append((ni, e))
        return found

    # If the run already touches the chain end, the joint beyond it
    # is the first thing to resolve (the end vertex itself rides in
    # the run entries built by the caller).
    while True:
        pts = dense[ci]
        if di < 0 or di >= len(pts):
            # Past a chain end: resolve the joint.
            end = 0 if di < 0 else -1
            nk = _joint_of(ci, end)
            kinds = chains[ci].get("end_kind", ["dead", "dead"])
            kind = kinds[0] if end == 0 else kinds[-1]
            cands = _cross(ci, nk)
            e_idx = 0 if end == 0 else len(pts) - 1
            if kind == "dead":
                # Dead end rides; nothing lies beyond it.
                break
            if kind != "through" or len(cands) != 1:
                # Anchor (tee/hop): the tail ends AT the joint vertex.
                entries.append((ci, e_idx, dist, True))
                break
            ni, e = cands[0]
            if ni in visited:
                entries.append((ci, e_idx, dist, True))
                break
            # Never cross into a frozen joint (pad/via on the other
            # side): the anchor ends the tail here instead.
            ne = 0 if e == 0 else len(dense[ni]) - 1
            if ne in frozen[ni]:
                entries.append((ni, ne, dist, True))
                break
            visited.add(ni)
            # The shared joint vertex lives on both chains: the twin
            # copy rides with the same arc length so both chains
            # displace it identically (twin unification in the caller
            # enforces one fall per geometric point). Continue just
            # inside the neighbor, heading inward.
            entries.append((ni, ne, dist, False))
            di = 1 if e == 0 else len(dense[ni]) - 2
            step = +1 if e == 0 else -1
            if di < 0 or di >= len(dense[ni]):
                entries.append((ni, 0 if e == 0 else len(dense[ni]) - 1,
                                dist, True))
                break
            ci = ni
            continue
        if di in frozen[ci]:
            entries.append((ci, di, dist, True))
            break
        if dist > blend_mm + 1e-9:
            break
        entries.append((ci, di, dist, False))
        # Advance one vertex outward.
        nxt = di + step
        if 0 <= nxt < len(dense[ci]):
            a, b = dense[ci][di], dense[ci][nxt]
            dist += math.hypot(b[0] - a[0], b[1] - a[1])
        di = nxt
    return entries


def _anchor_obstacles(model, net_name: str):
    """Own vias/pads as (discs, polygons) for freeze tests.

    Factored out so both raw-vertex freezing and dense-vertex freezing
    test against the same anchors: a via or pad in the middle of a
    long track must pin the dense vertices crossing it, not just the
    raw endpoints.
    """
    via_discs = []
    for via in getattr(model, "vias", ()):
        if getattr(via, "net_name", None) != net_name:
            continue
        try:
            pos = via.position
            via_discs.append(((float(pos.x_mm), float(pos.y_mm)),
                              float(via.size_mm) / 2.0))
        except (TypeError, ValueError, AttributeError):
            continue
    own_pads = []
    for fp in getattr(model, "footprints", ()):
        for pad in getattr(fp, "pads", ()):
            if getattr(pad, "net_name", None) != net_name:
                continue
            try:
                poly = pad_copper_polygon(pad)
            except Exception:
                continue
            if not poly.is_empty:
                own_pads.append(poly)
    return via_discs, own_pads


def _frozen_vertices(model, net_name: str, chains: List[dict],
                     nodekinds: Dict[tuple, str]) -> List[set]:
    """Per-chain frozen vertex indices: vias, pads, tees, hops.

    Dead ends and through-continuations ride along (rigid, kink-free);
    everything pins: pads, vias, tee joints, layer hops, and
    degree-2 joints whose partner lives on another layer. Mid-span
    landing dead ends pin separately (see ``_landing_ends``, merged
    by the caller). Arc vertices freeze for exactly the same reasons
    as track vertices — moved arc spans are chopped to tracks at
    emission while untouched spans re-emit as native sub-arcs.
    """
    via_discs, own_pads = _anchor_obstacles(model, net_name)
    frozen = []
    for chain in chains:
        pts = chain["points"]
        half = float(chain["width_mm"]) / 2.0
        layer = chain["layer"]
        mark = set()
        for i, (x, y) in enumerate(pts):
            if nodekinds.get((_node_key((x, y)), layer),
                             "dead") not in ("dead", "through"):
                mark.add(i)
                continue
            for (vx, vy), vr in via_discs:
                if math.hypot(x - vx, y - vy) <= vr + half + 1e-9:
                    mark.add(i)
                    break
            if i in mark:
                continue
            for poly in own_pads:
                try:
                    if poly.distance(SPoint(x, y)) <= 1e-9:
                        mark.add(i)
                        break
                except Exception:
                    continue
        frozen.append(mark)
    return frozen


def _tent_for(chains, dense, frozen, chain_idx, lo, hi, pos, run_len,
              pressured, layer0, step_mm, rule, blend, samples=()):
    """Blend-dependent relief tent for one ladder rung.

    Builds the window entries (run + through-joint extension up to
    ``blend`` past each edge), the cosine falloff, the averaged push,
    the peak-region stats, and the section eval set (every sample
    riding the window, pressured or not). Returns ``(True, tent)``
    with ``window`` / ``fall_of`` / ``touched`` / ``base_wire`` /
    ``push`` / ``peak_samples`` / ``old_min`` / ``old_force`` /
    ``section`` / ``section_min_before``, or ``(False, {"reason":
    ..., "fatal": ...})``. Failures are fatal (skip the whole net)
    except a cancelling push, which only skips the rung — windows
    shrink monotonically down the ladder, so a guard/empty failure
    on a big tent holds for every smaller one (largest-first).
    """
    # Extend the window across through-joints (same layer) up to one
    # blend length past each run edge, so tails land on free copper
    # instead of quitting at a chain cut. Stops at frozen anchors
    # (pads/vias/tees/hops); the tail then blends to exactly zero AT
    # the anchor (C1, no shoulder cliff).
    entries = []  # (ci, di, gpos, boundary); gpos from run start
    for i in range(lo, hi + 1):
        entries.append((chain_idx, i, pos[i] - pos[lo], False))
    for direction, base in ((-1, 0.0), (+1, run_len)):
        for ci, di, edist, boundary in _extend_path(
                chains, dense, frozen, chain_idx, lo, hi,
                blend, layer0, direction):
            g = base - edist if direction == -1 else base + edist
            entries.append((ci, di, g, boundary))
    entries.sort(key=lambda e: e[2])
    # Twin-copy unification: one geometric joint shared by several
    # chains must displace as one point, or the emission rebuild —
    # which draws each chain from its own moved array — parts the
    # copies by Δfall × step. Co-located entries (same node key)
    # share a single fall: a frozen copy pins them all (boundary
    # wins — dragging one side off a pinned joint would tear it),
    # otherwise every copy rides at the run-side fall (min g).
    by_key: Dict[tuple, list] = {}
    for _idx, (_ci, _di, _g, _b) in enumerate(entries):
        try:
            _key = _node_key((dense[_ci][_di][0], dense[_ci][_di][1]))
        except (IndexError, TypeError, ValueError):
            continue
        by_key.setdefault(_key, []).append(_idx)
    for _idxs in by_key.values():
        if len(_idxs) < 2:
            continue
        if any(entries[_i][3] for _i in _idxs):
            for _i in _idxs:
                _ci, _di, _g, _ = entries[_i]
                entries[_i] = (_ci, _di, _g, True)
        else:
            _gmin = min(entries[_i][2] for _i in _idxs)
            for _i in _idxs:
                _ci, _di, _, _b = entries[_i]
                entries[_i] = (_ci, _di, _gmin, _b)
    # Blend length per side: full blend, or exactly the frozen-anchor
    # distance when a pin lands inside the blend.
    def _side_blend(edge_g: float, side: str) -> float:
        best_d = blend
        for ci, di, g, boundary in entries:
            if not boundary:
                continue
            if (g < edge_g) != (side == "left"):
                continue
            best_d = min(best_d, abs(g - edge_g))
        return max(0.0, best_d)
    blend_l = _side_blend(0.0, "left")
    blend_r = _side_blend(run_len, "right")
    window = []
    fall_of: Dict[tuple, float] = {}
    for ci, di, g, boundary in entries:
        if boundary or di in frozen[ci]:
            continue
        if 0.0 <= g <= run_len:
            fall = 1.0
        elif g < 0.0:
            fall = (0.5 * (1.0 + math.cos(math.pi * -g / blend_l))
                    if blend_l > 1e-12 else 0.0)
        else:
            d = g - run_len
            fall = (0.5 * (1.0 + math.cos(math.pi * d / blend_r))
                    if blend_r > 1e-12 else 0.0)
        if fall <= 1e-12:
            continue
        window.append((ci, di))
        fall_of[(ci, di)] = fall
    if len(window) < 1:
        return False, {"reason": "window fully frozen", "fatal": True}
    # Wrong-section guard: the move must be able to touch the net's
    # worst squeeze. Relieving a secondary site while the worst
    # pressure sits on a frozen pin (or another layer) grabs the wrong
    # section and misleads the reviewer — skip instead.
    worst = min(pressured, key=lambda s: s.margin_mm)
    wb, wv = min(
        ((ci, di) for ci, di in
         ((c, i) for c in range(len(chains))
          for i in range(len(dense[c])))
         if chains[ci]["layer"] == worst.layer),
        key=lambda cd: math.hypot(
            dense[cd[0]][cd[1]][0] - worst.x_mm,
            dense[cd[0]][cd[1]][1] - worst.y_mm),
        default=(None, None))
    if (wb is None or chains[wb]["layer"] != worst.layer
        or math.hypot(dense[wb][wv][0] - worst.x_mm,
                       dense[wb][wv][1] - worst.y_mm) > step_mm + 1e-9
        or wv in frozen[wb]
            or min(math.hypot(worst.x_mm - dense[ci][di][0],
                              worst.y_mm - dense[ci][di][1])
                   for ci, di in window) > step_mm + 1e-9):
        return False, {"reason": "worst pressure outside relief window "
                                 "(secondary site only; see worst %.3fmm "
                                 "vs %s)" % (worst.margin_mm,
                                              worst.nearest_net),
                       "fatal": True}
    # Push = averaged unit push of pressured window samples (all
    # touched chains share the apex layer by construction).
    ux = uy = 0.0
    for s in pressured:
        if s.layer != layer0:
            continue
        if min(math.hypot(s.x_mm - dense[ci][di][0],
                           s.y_mm - dense[ci][di][1])
               for ci, di in window) <= step_mm:
            ux += s.push_ux
            uy += s.push_uy
    n = math.hypot(ux, uy)
    if n <= 1e-9:
        return False, {"reason": "push cancels out in window",
                       "fatal": False}
    ux, uy = ux / n, uy / n
    touched = sorted({ci for ci, _ in window})
    base_wire = sum(
        sum(math.hypot(b[0] - a[0], b[1] - a[1])
            for a, b in zip(dense[ci], dense[ci][1:]))
        for ci in touched)
    # Peak-region samples (tent fall > 0.5 at the nearest vertex):
    # the improvement bar is measured on copper that actually moves.
    peak_samples = []  # (sample, ci, di)
    for s in pressured:
        if s.layer != layer0:
            continue
        ci, di = min(window, key=lambda cd: math.hypot(
            dense[cd[0]][cd[1]][0] - s.x_mm,
            dense[cd[0]][cd[1]][1] - s.y_mm))
        if math.hypot(dense[ci][di][0] - s.x_mm,
                       dense[ci][di][1] - s.y_mm) > step_mm:
            continue
        if fall_of[(ci, di)] <= 0.5:
            continue
        peak_samples.append((s, ci, di))
    if not peak_samples:
        return False, {"reason": "no pressured samples under the tent "
                                 "peak",
                       "fatal": True}
    old_min = min(s.margin_mm for s, _, _ in peak_samples)
    old_force = sum(estimate_force(rule - s.margin_mm)
                    for s, _, _ in peak_samples)
    # Section eval set: every sample riding the window (pressured or
    # not, any fall) — the rung is scored on the whole grabbed
    # section, so a move cannot un-fix an off-peak neighbor site it
    # drags along. The apex sample always rides, so this is nonempty.
    section = []  # (sample, ci, di)
    for s in samples or ():
        if getattr(s, "layer", None) != layer0:
            continue
        ci, di = min(window, key=lambda cd: math.hypot(
            dense[cd[0]][cd[1]][0] - s.x_mm,
            dense[cd[0]][cd[1]][1] - s.y_mm))
        if math.hypot(dense[ci][di][0] - s.x_mm,
                       dense[ci][di][1] - s.y_mm) > step_mm:
            continue
        section.append((s, ci, di))
    section_min_before = (min(s.margin_mm for s, _, _ in section)
                          if section else old_min)
    return True, {"window": window, "fall_of": fall_of,
                  "touched": touched, "base_wire": base_wire,
                  "push": (ux, uy), "peak_samples": peak_samples,
                  "old_min": old_min, "old_force": old_force,
                  "section": section,
                  "section_min_before": section_min_before}


_MEASURE_GRID_MM = 0.05
_MEASURE_MAX_MM = 1.0


def _measure_room(chains, dense, frozen, ci, lo, hi, pos, run_len,
                  run_pressured, layer_r, step_mm, rule, blend_mm,
                  shapes, samples_all):
    """Probe-walk the tent field for the displacement that maximizes
    the run's worst sample margin.

    Builds one tent per grid step (blend follows the step, exactly the
    shapes the ladder would use) and displaces every run sample through
    that step's tent field, probing the worst margin. Returns
    ``(t_star, None)`` with the argmax, or ``(None, fail)`` when the
    widest tent is stillborn (same as the ladder's first rung failing)
    or when no grid step beats the filed worst past probe noise (the
    caller then runs the plain ladder). Static probes only — the vet
    still decides; measurement just orders attempts.
    """
    eval_ss = list(run_pressured)
    if not eval_ss:
        return None, {"reason": "no pressured samples under the tent peak"}
    base_min = min(s.margin_mm for s in eval_ss)
    best_t, best_m = None, base_min + _SECTION_TOL_MM
    t = _MEASURE_GRID_MM
    while t <= _MEASURE_MAX_MM + 1e-9:
        ok, tent = _tent_for(chains, dense, frozen, ci,
                             lo, hi, pos, run_len, run_pressured,
                             layer_r, step_mm, rule, _blend_for(t, blend_mm),
                             samples_all)
        if not ok:
            if tent.get("fatal", True):
                return None, {"reason": tent["reason"]}
            t += _MEASURE_GRID_MM
            continue
        window = tent["window"]
        fall_of = tent["fall_of"]
        ux, uy = tent["push"]
        worst = float("inf")
        for s in eval_ss:
            ci_, di_ = min(window, key=lambda cd: math.hypot(
                dense[cd[0]][cd[1]][0] - s.x_mm,
                dense[cd[0]][cd[1]][1] - s.y_mm))
            if math.hypot(dense[ci_][di_][0] - s.x_mm,
                          dense[ci_][di_][1] - s.y_mm) > step_mm:
                m = s.margin_mm  # not riding: static, caps the curve
            else:
                f = fall_of[(ci_, di_)]
                half = float(chains[ci_]["width_mm"]) / 2.0
                m, _, _, _, _ = _probe_point(
                    s.x_mm + ux * t * f, s.y_mm + uy * t * f,
                    layer_r, half, *shapes)
            if m < worst:
                worst = m
                if worst <= best_m:
                    break
        if worst > best_m:
            best_t, best_m = t, worst
        t += _MEASURE_GRID_MM
    if best_t is None:
        return None, None
    if os.environ.get("SHOVE_DEBUG"):
        print("shove-debug measured room t*=%.2f min %.3f->%.3f" % (
            best_t, base_min, best_m))
    return best_t, None


def _attempt_run(chains, dense, frozen, spans, model, net_name, rep,
                 rule, step_mm, wire_cap, blend_mm, shapes,
                 neighbor_before, _own_full_before, base_islands,
                 samples_all, ci, apex, lo, hi, run_len, pos,
                 run_pressured):
    """One ladder for one pressured run.

    The run's room is measured first (probe-walk optimum); the ladder
    tries rungs at or below it, then above it as a completeness
    backstop. Returns ``(payload, None)`` on the first vetted rung
    (ladder order = preference order, kink steers but never gates) or
    ``(None, fail)`` where ``fail`` carries the skip ``reason`` (plus
    ``force_before`` when a tent was evaluated). The caller tries the
    next run; per-run gates are unchanged from the single-apex ladder.
    """
    layer_r = chains[ci]["layer"]
    fallback = None
    first_eval = True
    old_force = 0.0
    t_star, meas_fail = _measure_room(
        chains, dense, frozen, ci, lo, hi, pos, run_len,
        run_pressured, layer_r, step_mm, rule, blend_mm,
        shapes, samples_all)
    if meas_fail is not None:
        return None, meas_fail
    below = [d for d in _SHOVE_STEPS if d > 0
             and (t_star is None or d <= t_star + 1e-9)]
    above = sorted(d for d in _SHOVE_STEPS if d > 0
                   and t_star is not None and d > t_star + 1e-9)
    _fallback_below = False
    _fallback_margin = float("-inf")
    for dist in below + above:
        blend = _blend_for(dist, blend_mm)
        growths = 0
        best_try = None
        best_kg = float("inf")
        while True:
            ok, tent = _tent_for(chains, dense, frozen, ci,
                                 lo, hi, pos, run_len, run_pressured,
                                 layer_r, step_mm, rule, blend,
                                 samples_all)
            if not ok:
                if (tent.get("fatal", True) and first_eval
                        and fallback is None):
                    return None, {"reason": tent["reason"]}
                break
            first_eval = False
            window = tent["window"]
            fall_of = tent["fall_of"]
            touched = tent["touched"]
            base_wire = tent["base_wire"]
            ux, uy = tent["push"]
            peak_samples = tent["peak_samples"]
            old_min = tent["old_min"]
            old_force = tent["old_force"]
            sec_before = tent["section_min_before"]
            moved = {ci_: [tuple(p) for p in dense[ci_]]
                     for ci_ in touched}
            for ci_, di in window:
                f = fall_of[(ci_, di)]
                moved[ci_][di] = (dense[ci_][di][0] + ux * dist * f,
                                  dense[ci_][di][1] + uy * dist * f)
            friction = sum(
                (moved[ci_][di][0] - dense[ci_][di][0]) ** 2
                + (moved[ci_][di][1] - dense[ci_][di][1]) ** 2
                for ci_, di in window)
            new_wire = sum(
                sum(math.hypot(b[0] - a[0], b[1] - a[1])
                    for a, b in zip(moved[ci_], moved[ci_][1:]))
                for ci_ in touched)
            if base_wire > 0 and new_wire > base_wire * wire_cap:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL wire %.3f>%.3f" % (
                        dist, blend, growths, new_wire, base_wire * wire_cap))
                break
            # Kink measurement (steers below, never gates): how much
            # the sharpest joint grows, and whether it sits at a
            # frozen anchor (pins don't move — widening cannot smooth
            # it) or in free copper (grab more section instead).
            kink_before = kink_after = 0.0
            worst_growth = 0.0
            growth_anchor = False
            for ci_ in touched:
                mpts = moved[ci_]
                bpts = dense[ci_]
                fz = frozen[ci_]
                for i in range(1, len(mpts) - 1):
                    b = _turn_deg(bpts[i - 1], bpts[i], bpts[i + 1])
                    a = _turn_deg(mpts[i - 1], mpts[i], mpts[i + 1])
                    kink_before = max(kink_before, b)
                    kink_after = max(kink_after, a)
                    if a - b > worst_growth:
                        worst_growth = a - b
                        growth_anchor = any(
                            abs(f - j) <= 1 for f in fz
                            for j in (i - 1, i, i + 1))
            # Swept-path sampling: the copper must not travel THROUGH
            # foreign copper mid-move. A rung longer than the local
            # rail pitch can otherwise hop a whole rail — endpoints
            # vet clean, but the shove is not physically a shove (a
            # sandwich squeeze would "relieve" by leapfrogging a
            # neighbor). Probe the peak samples at 1/3 and 2/3
            # displacement; touching or overlapping foreign copper
            # there skips the rung. Pre-vet probes only — nothing is
            # built and rolled back here.
            hopped = False
            for s, ci_, di in peak_samples:
                half = float(chains[ci_]["width_mm"]) / 2.0
                f = fall_of[(ci_, di)]
                for frac in (1.0 / 3.0, 2.0 / 3.0):
                    mx = s.x_mm + ux * dist * f * frac
                    my = s.y_mm + uy * dist * f * frac
                    m, _, _, _, _ = _probe_point(
                        mx, my, layer_r, half, *shapes)
                    if m <= 1e-9:
                        hopped = True
                        break
                if hopped:
                    break
            if hopped:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL swept-path" % (
                        dist, blend, growths))
                break
            # Re-probe the displaced peak samples (same sample set
            # before/after): each sample rides the tent field at its
            # nearest window vertex. Displaced positions ride along for
            # gallery dots (before/after at identical sample identity).
            moved_pts = []
            new_margins = []
            for s, ci_, di in peak_samples:
                half = float(chains[ci_]["width_mm"]) / 2.0
                mx = s.x_mm + ux * dist * fall_of[(ci_, di)]
                my = s.y_mm + uy * dist * fall_of[(ci_, di)]
                m, _, _, _, _ = _probe_point(
                    mx, my, layer_r, half, *shapes)
                moved_pts.append((mx, my))
                new_margins.append(m)
            new_min = min(new_margins)
            if not new_min > old_min:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL peak %.3f<=%.3f" % (
                        dist, blend, growths, new_min, old_min))
                break
            # Section view: every sample riding the window is
            # re-probed, not just the pressured peak — the rung must
            # not worsen anything it grabs. A later sweep un-fixing
            # an earlier one shows up here, scored in the same
            # construction that moves it.
            peak_ids = {id(s) for s, _, _ in peak_samples}
            sec_margins = list(new_margins)
            for s, ci_, di in tent["section"]:
                if id(s) in peak_ids:
                    continue
                half = float(chains[ci_]["width_mm"]) / 2.0
                mx = s.x_mm + ux * dist * fall_of[(ci_, di)]
                my = s.y_mm + uy * dist * fall_of[(ci_, di)]
                m, _, _, _, _ = _probe_point(
                    mx, my, layer_r, half, *shapes)
                sec_margins.append(m)
            sec_after = min(sec_margins)
            if sec_after < sec_before - _SECTION_TOL_MM:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL section %.3f<%.3f" % (
                        dist, blend, growths, sec_after, sec_before))
                break
            # Full-candidate vet on a scratch model — the sole
            # rollback point: legality of shipped copper, checked on
            # the construction that ships it.
            cand_tracks = []
            cand_arcs = []
            for ci_ in touched:
                t, a = _emit_chain_copper(
                    chains[ci_], moved[ci_],
                    {i: fall_of.get((ci_, i), 0.0)
                     for i in range(len(dense[ci_]))},
                    spans[ci_],
                    net_name)
                cand_tracks.extend(t)
                cand_arcs.extend(a)
            drop_t = {id(t) for ci_ in touched
                      for t in chains[ci_].get("tracks", ())}
            drop_a = set()
            for ci_ in touched:
                for s in chains[ci_].get("segs", ()):
                    if s["arc"] and s["arc_obj"] is not None:
                        drop_a.add(id(s["arc_obj"]))
            keep_tracks = [t for t in getattr(model, "tracks", ())
                           if not (getattr(t, "net_name", None) == net_name
                                   and id(t) in drop_t)]
            keep_arcs = [a for a in getattr(model, "arcs", ())
                         if not (getattr(a, "net_name", None) == net_name
                                 and id(a) in drop_a)]
            cand_model = replace(
                model,
                tracks=tuple(keep_tracks + cand_tracks),
                arcs=tuple(keep_arcs + cand_arcs))
            if net_shorts(cand_model, net_name):
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL shorts" % (
                        dist, blend, growths))
                break
            if len(net_copper_islands(cand_model, net_name)) != base_islands:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL islands %d!=%d" % (
                        dist, blend, growths,
                        len(net_copper_islands(cand_model, net_name)),
                        base_islands))
                break
            # Both-sides clearance: re-measure the full moved net plus
            # each nearby neighbor on the candidate. The window probes
            # above read the moved net against static foreign copper;
            # this reads the other side too, so a shove into a third
            # rail (or a width/pad-halo asymmetry the window misses)
            # fails here. Material regression = tighter than before
            # past probe noise AND still under the pressure rule —
            # two clean sides passing each other never veto.
            try:
                _own_after_rep = measure_spark(
                    cand_model, net_name, clearance_mm=rule,
                    step_mm=step_mm)
                _own_full_after = float(
                    _own_after_rep.get("min_margin_mm", float("inf")))
            except Exception:
                if os.environ.get("SHOVE_DEBUG"):
                    print("shove-debug dist=%.2f blend=%.1f g=%d FAIL both-sides (own remeasure)" % (
                        dist, blend, growths))
                break
            _watch = set(neighbor_before)
            try:
                _watch |= set(
                    (_own_after_rep.get("neighbors", []) or [])[:4])
            except Exception:
                pass
            _both_ok = True
            _both_detail = {}
            _own_before_cmp = (_own_full_before if _own_full_before == _own_full_before else 999.0)
            _own_after_cmp = (_own_full_after if _own_full_after == _own_full_after else 999.0)
            if _own_after_cmp < min(_own_before_cmp, rule) - _SECTION_TOL_MM:
                # Catches a new squeeze the window never rode (moved
                # copper meeting foreign copper beyond the step-mm
                # sample mapping).
                if _own_after_cmp < rule:
                    _both_ok = False
            for _nb in sorted(_watch):
                try:
                    _b = neighbor_before.get(_nb, None)
                    if _b is None:
                        _b = float(measure_spark(
                            model, _nb, clearance_mm=rule,
                            step_mm=step_mm)["min_margin_mm"])
                        neighbor_before[str(_nb)] = float(_b)
                    _a = float(measure_spark(
                        cand_model, _nb, clearance_mm=rule,
                        step_mm=step_mm)["min_margin_mm"])
                except Exception:
                    continue
                _bc = _b if _b == _b else 999.0
                _ac = _a if _a == _a else 999.0
                try:
                    _both_detail[str(_nb)] = [round(_bc, 3), round(_ac, 3)]
                except Exception:
                    pass
                if _ac < min(_bc, rule) - _SECTION_TOL_MM and _ac < rule:
                    _both_ok = False
                    if os.environ.get("SHOVE_DEBUG"):
                        print("shove-debug dist=%.2f blend=%.1f g=%d FAIL both-sides %s %.3f<%.3f" % (
                            dist, blend, growths, _nb, _ac, _bc))
                    break
            if not _both_ok:
                break
            new_force = sum(estimate_force(rule - m) for m in new_margins
                            if m < rule)
            payload = {
                "net": net_name, "adopted": True, "reason": "vetted",
                "chain": ci, "apex": apex, "window": window,
                "chains": touched,
                "push": (round(ux, 4), round(uy, 4)),
                "step_mm": dist, "friction_mm2": round(friction, 5),
                "blend_used_mm": round(blend, 3),
                "growths": growths,
                "wire_before_mm": round(base_wire, 3),
                "wire_after_mm": round(new_wire, 3),
                "margin_before_mm": round(old_min, 3),
                "margin_after_mm": round(new_min if new_min != float("inf")
                                         else 999.0, 3),
                "section_before_mm": round(sec_before, 3),
                "section_after_mm": round(sec_after
                                          if sec_after != float("inf")
                                          else 999.0, 3),
                "kink_before_deg": round(kink_before, 1),
                "kink_after_deg": round(kink_after, 1),
                "force_before": round(old_force, 5),
                "force_after": round(new_force, 5),
                "neighbors": rep["neighbors"],
                "wire_cap": round(wire_cap, 3),
                "both_sides": dict(_both_detail),
                "candidate_tracks": cand_tracks,
                "candidate_arcs": cand_arcs,
                "candidate_model": cand_model,
                "peak_before": [(s.x_mm, s.y_mm, s.margin_mm)
                                for s, _, _ in peak_samples],
                "peak_after": [(mx, my, m) for (mx, my), m
                               in zip(moved_pts, new_margins)],
                "report": rep,
                "runs_attempted": 1,
                "runs_combined": 1,
                "run_steps": [dist],
                "_moved": {ci_: list(moved[ci_]) for ci_ in touched},
                "_falls": dict(fall_of),
            }
            # Fallback (no rung cleared the kink tolerance): ship the
            # rungs at/below the measured room, preferring the most
            # relief; above-t* overshoots only backstop when nothing
            # at/below vetted. (Last-write-wins here once shipped a
            # rung *larger* than t* with a sharper apex — R40-Pad1.)
            _at_below = t_star is None or dist <= t_star + 1e-9
            _am = float(payload["margin_after_mm"])
            if (fallback is None
                    or (_at_below and not _fallback_below)
                    or (_at_below == _fallback_below and _am > _fallback_margin)):
                fallback = payload
                _fallback_below = _at_below
                _fallback_margin = _am
            # A clean construction ships at once; a kinked one widens
            # the tent while headroom remains (free copper) or cedes to
            # smaller steps (pins). At the cap the smoothest vetted
            # construction ships. The measured room t* bounds the run:
            # a rung at/below t* is max relief and ships first-clean;
            # an above-t* overshoot never preempts a below-t* fallback.
            if worst_growth <= _KINK_GROWTH_TOL_DEG and _at_below:
                return payload, None
            if os.environ.get("SHOVE_DEBUG"):
                print("shove-debug dist=%.2f blend=%.1f g=%d kink growth %.1f anchor=%s kink %.1f->%.1f" % (
                    dist, blend, growths, worst_growth, growth_anchor,
                    kink_before, kink_after))
            if worst_growth < best_kg:
                best_try = payload
                best_kg = worst_growth
            if growth_anchor:
                break
            if blend + 1.0 <= SHOVE_BLEND_MAX_MM + 1e-9:
                blend += 1.0
                growths += 1
                continue
            if os.environ.get("SHOVE_DEBUG"):
                print("shove-debug dist=%.2f at cap: ship smoothest growth %.1f" % (
                    dist, best_kg))
            shipped = best_try if best_try is not None else payload
            if not _at_below and fallback is not None:
                break  # above rung; keep the below-t* fallback instead
            return shipped, None
    if fallback is not None:
        if os.environ.get("SHOVE_DEBUG"):
            print("shove-debug exhausted: ship fallback step %s" % (
                fallback.get("step_mm")))
        return fallback, None
    return None, {"reason": "no ladder step vets clean "
                             "(shorts/islands/margin/section/both-sides/swept-path)",
                  "force_before": round(old_force, 5)}


def _polish_payload(payload, chains, dense, model, net_name, grid_ctx,
                    rule, step_mm, neighbor_before, _own_full_before,
                    base_islands):
    """Try a biarc refit of the shipped relief; keep chords unless better.

    Post-vet polish: the payload's centerline already passed every
    gate as chords. Refit each touched chain through ``fit_branch_runs``
    (grid-float, so sub-cell relief survives) and re-vet the refit
    construction with the same legality bar — shorts, islands, both-sides
    clearance, and a spark floor (the refit net minimum may not fall
    below the chord candidate's relief past noise). Only if the refit
    is strictly smoother (lower max joint turn) *and* passes every gate
    does it replace the candidate; otherwise the vetted chords stand.
    The tree is still untouched.
    """
    if grid_ctx is None:
        return False
    moved_all = payload.get("_moved") or {}
    falls_all = payload.get("_falls") or {}
    if not moved_all:
        return False
    refit_tracks: List[Track] = []
    refit_arcs: List[ArcTrack] = []
    refit_ok: List[int] = []
    for ci in sorted(moved_all):
        chain = chains[ci]
        mp = moved_all[ci]
        changed = [i for i in range(len(mp))
                   if falls_all.get((ci, i), 0.0) > 1e-9]
        refit = _refit_chain_copper(
            chain, mp, changed, grid_ctx,
            float(chain["width_mm"]), str(chain["layer"]), net_name)
        # Per-chain adoption (ADR-0028): a chain whose refit is refused the
        # arc gate keeps *its own* vetted chords; it no longer vetoes the
        # whole net, which left a smooth multi-chain shoulder fanned into
        # 0.2 mm chords because one awkward chain could not collapse.
        if refit is None:
            continue
        t, a = refit
        if t is None:
            continue
        refit_tracks.extend(t)
        refit_arcs.extend(a)
        refit_ok.append(ci)
    if not refit_ok:
        return False  # every chain refused -> chords stand
    # Rebuild the candidate replacing only the refitted chains' chords with
    # their refit copper; refused chains keep their chords untouched.
    _ok = set(refit_ok)
    drop_t = {id(tr) for ci in _ok for tr in chains[ci].get("tracks", ())}
    drop_a = set()
    for ci in _ok:
        for s in chains[ci].get("segs", ()):
            if s["arc"] and s["arc_obj"] is not None:
                drop_a.add(id(s["arc_obj"]))
    keep_tracks = [tr for tr in getattr(model, "tracks", ())
                   if not (getattr(tr, "net_name", None) == net_name
                           and id(tr) in drop_t)]
    keep_arcs = [a for a in getattr(model, "arcs", ())
                 if not (getattr(a, "net_name", None) == net_name
                         and id(a) in drop_a)]
    cand_model = replace(
        model,
        tracks=tuple(keep_tracks + refit_tracks),
        arcs=tuple(keep_arcs + refit_arcs))
    if net_shorts(cand_model, net_name):
        return False
    if len(net_copper_islands(cand_model, net_name)) != base_islands:
        return False
    # Spark floor: the refit must hold the relief the chords achieved.
    try:
        own = float(measure_spark(
            cand_model, net_name, clearance_mm=rule,
            step_mm=step_mm).get("min_margin_mm", float("inf")))
        watch = set(neighbor_before)
        _ref_rep = measure_spark(cand_model, net_name, clearance_mm=rule,
                                 step_mm=step_mm)
        watch |= set((_ref_rep.get("neighbors", []) or [])[:4])
    except Exception:
        return False
    _ob = _own_full_before if _own_full_before == _own_full_before else 999.0
    _own_cmp = own if own == own else 999.0
    if _own_cmp < min(_ob, rule) - _SECTION_TOL_MM and _own_cmp < rule:
        return False
    for nb in sorted(watch):
        try:
            _b = neighbor_before.get(nb)
            if _b is None:
                _b = float(measure_spark(
                    model, nb, clearance_mm=rule,
                    step_mm=step_mm)["min_margin_mm"])
                neighbor_before[str(nb)] = float(_b)
            _a = float(measure_spark(
                cand_model, nb, clearance_mm=rule,
                step_mm=step_mm)["min_margin_mm"])
        except Exception:
            continue
        _bc = _b if _b == _b else 999.0
        _ac = _a if _a == _a else 999.0
        if _ac < min(_bc, rule) - _SECTION_TOL_MM and _ac < rule:
            return False
    # Adoption: the refit must genuinely smooth the run and must not give
    # back the clearance the chords earned (else the next sweep sees the
    # net pressured again and re-shoves it). Roughness — the SUM of joint
    # turns — is the target, not the single worst joint: the visible mess
    # is a fan of many small shoulder steps that leave the max joint (a
    # pad-exit elbow) unchanged, so a max-turn comparison "adopts" without
    # actually cleaning anything. Require a strict roughness drop, forbid a
    # new sharper worst joint (cell rounding tolerance only), and require
    # the refit to hold the chord candidate's own margin. Pure
    # chord-reductions (no arc) now count, since they remove the fan too.
    _chord_model = payload.get("candidate_model")
    _chord_rough = _candidate_roughness(_chord_model, net_name)
    _refit_rough = _candidate_roughness(cand_model, net_name)
    _chord_turn = _candidate_max_turn(_chord_model, net_name)
    _refit_turn = _candidate_max_turn(cand_model, net_name)
    # Concentration allowance: a collapsed fan folds a distributed bend into
    # one joint that can read sharper while the copper is strictly smoother,
    # so the no-worsen tolerance widens by the roughness gain the refit earned.
    _concentration_tol = _refit_no_worsen_tol(_chord_rough, _refit_rough)
    if _refit_turn > _chord_turn + _concentration_tol:
        if os.environ.get("SHOVE_DEBUG"):
            print("shove-debug refit vetoed [%s]: sharper joint %.1f>%.1f (tol %.1f)" % (net_name,
                _refit_turn, _chord_turn, _concentration_tol))
        return False
    if _refit_rough > _chord_rough - _ROUGHNESS_GAIN_DEG:
        if os.environ.get("SHOVE_DEBUG"):
            print("shove-debug refit vetoed [%s]: roughness %.0f not < %.0f-%.0f" % (net_name,
                _refit_rough, _chord_rough, _ROUGHNESS_GAIN_DEG))
        return False
    # Re-shove guard: a refit may trade a hair of rounding margin, but it
    # must never take a net that the chords relieved to at-or-above the
    # pressure rule back BELOW it — that is what re-invites the next
    # sweep. A clear net dropping 0.04 mm toward rule, or a net already
    # corridor-bound under rule, both refit freely.
    if own == own and _chord_model is not None:
        try:
            _chord_own = float(measure_spark(
                _chord_model, net_name, clearance_mm=rule,
                step_mm=step_mm).get("min_margin_mm", float("inf")))
        except Exception:
            _chord_own = float("inf")
        # Only protect relief the chords actually *achieved*: the chord
        # minimum must be at or above the rule. A chord still under the
        # rule is a corridor-bound net that relief could only ease, not
        # clear — the arc is worth its fraction-of-a-micron margin trade.
        # Requiring only ">= rule - tol" wrongly counted a 6 um-sub-rule
        # chord as relieved and vetoed a real smoothing win (C1TubeOut
        # s25: 0.494->0.484 vs rule 0.500 shipped a 0.2 mm chord fan).
        if _chord_own >= rule and own < rule - _SECTION_TOL_MM:
            if os.environ.get("SHOVE_DEBUG"):
                print("shove-debug refit vetoed [%s]: un-relieved %.3f->%.3f under rule %.3f" % (net_name,
                    _chord_own, own, rule))
            return False
    if os.environ.get("SHOVE_DEBUG"):
        print("shove-debug refit adopted [%s]: %d arcs, rough %.0f->%.0f, max %.0f->%.0f" % (net_name,
            len(refit_arcs), _chord_rough, _refit_rough,
            _chord_turn, _refit_turn))
    payload["candidate_model"] = cand_model
    payload["candidate_tracks"] = refit_tracks
    payload["candidate_arcs"] = refit_arcs
    payload["refit"] = True
    return True


def _candidate_joint_turns(model, net_name):
    """Degree-2 track-joint turn angles (deg) over a net's copper.

    Chords and arc endpoints only; sampled arcs read near-zero, an arc's
    endpoints join as track joints. Empty when the net has no track joints.
    """
    if model is None:
        return None
    adj: Dict[tuple, list] = {}
    segs = []
    for tr in getattr(model, "tracks", ()):
        if getattr(tr, "net_name", None) != net_name:
            continue
        s = (round(float(tr.start.x_mm), 6), round(float(tr.start.y_mm), 6))
        e = (round(float(tr.end.x_mm), 6), round(float(tr.end.y_mm), 6))
        lay = str(tr.layer)
        segs.append((s, e, lay))
        adj.setdefault((s, lay), []).append(len(segs) - 1)
        adj.setdefault((e, lay), []).append(len(segs) - 1)
    turns: List[float] = []
    for (node, lay), idxs in adj.items():
        if len(idxs) != 2:
            continue
        neigh = []
        for si in idxs:
            s, e, l = segs[si]
            other = e if s == node else s
            neigh.append(other)
        turns.append(_turn_deg(neigh[0], node, neigh[1]))
    return turns


def _candidate_max_turn(model, net_name) -> float:
    """Largest joint turn (deg) over a net's copper (0 = all straight).

    Returns +inf when the model is missing (forces adopt when there is
    nothing to compare).
    """
    turns = _candidate_joint_turns(model, net_name)
    if turns is None:
        return float("inf")
    return max(turns) if turns else 0.0


def _candidate_roughness(model, net_name) -> float:
    """Total turning across a net's joints (deg) — a roughness proxy.

    The refit ships a smoother track, so adoption must reward removing
    the *many* small shoulder joints, not just the single worst one: a
    fan of 16×26° steps reads identical to one straight run under the
    max-turn test, yet is exactly the "mess" the user sees. Summing every
    joint turn distinguishes the two. +inf when the model is missing.
    """
    turns = _candidate_joint_turns(model, net_name)
    if turns is None:
        return float("inf")
    return sum(turns)


def _refit_no_worsen_tol(chord_rough, refit_rough):
    """Sharper-joint tolerance (deg) for the relief-refit adoption gate.

    A collapsed fan folds a distributed bend into one joint that can read
    sharper at the same spot while the copper is strictly smoother, so the
    no-worsen tolerance widens by one degree per
    _SHOVE_CONCENTRATION_GAIN_DIV degrees of roughness gain the refit
    earned. Zero or negative gain keeps the base 1.0 deg cell-rounding
    tolerance, so a small-gain refit that sharpens a joint is still vetoed.
    """
    return 1.0 + max(0.0, chord_rough - refit_rough) / _SHOVE_CONCENTRATION_GAIN_DIV


def _combine_payloads(payloads, chains, dense, spans, model, net_name,
                      rep, rule, step_mm, wire_cap, neighbor_before,
                      _own_full_before, base_islands, attempts,
                      grid_ctx=None):
    """One candidate from chain-disjoint winning runs (or best single).

    Every payload passed its own full vet; the union still gets one:
    emission is per-chain from each run's moved points (single-frame
    guarantee holds — chains never share a moved array), then shorts,
    islands, wire cap, and the both-sides re-measure run on the
    combined construction, which is also what catches two "independent"
    moves colliding with each other. On failure the highest-force
    single (already vetted) ships instead.
    """
    for p in payloads:
        p["runs_attempted"] = attempts
    if len(payloads) == 1:
        p = payloads[0]
        p["runs_combined"] = 1
        p["run_steps"] = [p["step_mm"]]
        _polish_payload(p, chains, dense, model, net_name, grid_ctx,
                        rule, step_mm, neighbor_before, _own_full_before,
                        base_islands)
        p.pop("_moved", None)
        p.pop("_falls", None)
        return p
    moved_all = {}
    falls_all = {}
    for p in payloads:
        for ci, mp in p["_moved"].items():
            moved_all[ci] = mp
        for k, f in p["_falls"].items():
            falls_all[k] = f
    cand_tracks = []
    cand_arcs = []
    for ci in sorted(moved_all):
        t, a = _emit_chain_copper(
            chains[ci], moved_all[ci],
            {i: falls_all.get((ci, i), 0.0)
             for i in range(len(dense[ci]))},
            spans[ci], net_name)
        cand_tracks.extend(t)
        cand_arcs.extend(a)
    combined = _vet_combined(payloads, chains, dense, moved_all,
                             cand_tracks, cand_arcs, model, net_name,
                             rep, rule, step_mm, wire_cap,
                             neighbor_before, _own_full_before,
                             base_islands, attempts)
    if combined is not None:
        combined["_moved"] = moved_all
        combined["_falls"] = falls_all
        _polish_payload(combined, chains, dense, model, net_name, grid_ctx,
                        rule, step_mm, neighbor_before, _own_full_before,
                        base_islands)
    for p in payloads:
        p.pop("_moved", None)
        p.pop("_falls", None)
    if combined is None:
        if os.environ.get("SHOVE_DEBUG"):
            print("shove-debug combined vet failed: ship best single")
        p = payloads[0]
        p["runs_combined"] = 1
        p["run_steps"] = [p["step_mm"]]
        return p
    return combined


def _vet_combined(payloads, chains, dense, moved_all, cand_tracks,
                  cand_arcs, model, net_name, rep, rule, step_mm,
                  wire_cap, neighbor_before, _own_full_before,
                  base_islands, attempts):
    """Legality vet for a union of disjoint winning runs (or None)."""
    drop_t = {id(t) for ci in moved_all
              for t in chains[ci].get("tracks", ())}
    drop_a = set()
    for ci in moved_all:
        for s in chains[ci].get("segs", ()):
            if s["arc"] and s["arc_obj"] is not None:
                drop_a.add(id(s["arc_obj"]))
    keep_tracks = [t for t in getattr(model, "tracks", ())
                   if not (getattr(t, "net_name", None) == net_name
                           and id(t) in drop_t)]
    keep_arcs = [a for a in getattr(model, "arcs", ())
                 if not (getattr(a, "net_name", None) == net_name
                         and id(a) in drop_a)]
    cand_model = replace(
        model,
        tracks=tuple(keep_tracks + cand_tracks),
        arcs=tuple(keep_arcs + cand_arcs))
    if net_shorts(cand_model, net_name):
        return None
    if len(net_copper_islands(cand_model, net_name)) != base_islands:
        return None
    base_wire = sum(p["wire_before_mm"] for p in payloads)
    new_wire = sum(
        sum(math.hypot(b[0] - a[0], b[1] - a[1])
            for a, b in zip(moved_all[ci], moved_all[ci][1:]))
        for ci in moved_all)
    if base_wire > 0 and new_wire > base_wire * wire_cap:
        return None
    try:
        _own_after_rep = measure_spark(
            cand_model, net_name, clearance_mm=rule,
            step_mm=step_mm)
        _own_full_after = float(
            _own_after_rep.get("min_margin_mm", float("inf")))
    except Exception:
        return None
    _watch = set(neighbor_before)
    try:
        _watch |= set(
            (_own_after_rep.get("neighbors", []) or [])[:4])
    except Exception:
        pass
    _both_detail = {}
    _own_before_cmp = (_own_full_before if _own_full_before == _own_full_before else 999.0)
    _own_after_cmp = (_own_full_after if _own_full_after == _own_full_after else 999.0)
    if _own_after_cmp < min(_own_before_cmp, rule) - _SECTION_TOL_MM:
        if _own_after_cmp < rule:
            return None
    for _nb in sorted(_watch):
        try:
            _b = neighbor_before.get(_nb, None)
            if _b is None:
                _b = float(measure_spark(
                    model, _nb, clearance_mm=rule,
                    step_mm=step_mm)["min_margin_mm"])
                neighbor_before[str(_nb)] = float(_b)
            _a = float(measure_spark(
                cand_model, _nb, clearance_mm=rule,
                step_mm=step_mm)["min_margin_mm"])
        except Exception:
            continue
        _bc = _b if _b == _b else 999.0
        _ac = _a if _a == _a else 999.0
        try:
            _both_detail[str(_nb)] = [round(_bc, 3), round(_ac, 3)]
        except Exception:
            pass
        if _ac < min(_bc, rule) - _SECTION_TOL_MM and _ac < rule:
            return None
    head = payloads[0]
    return {
        "net": net_name, "adopted": True, "reason": "vetted",
        "chain": head["chain"], "apex": head["apex"],
        "window": [w for p in payloads for w in p["window"]],
        "chains": sorted(moved_all),
        "push": head["push"],
        "step_mm": max(p["step_mm"] for p in payloads),
        "friction_mm2": round(
            sum(p["friction_mm2"] for p in payloads), 5),
        "blend_used_mm": max(p["blend_used_mm"] for p in payloads),
        "growths": max(p["growths"] for p in payloads),
        "wire_before_mm": round(base_wire, 3),
        "wire_after_mm": round(new_wire, 3),
        "margin_before_mm": min(p["margin_before_mm"]
                                for p in payloads),
        "margin_after_mm": min(p["margin_after_mm"] for p in payloads),
        "section_before_mm": min(p["section_before_mm"]
                                 for p in payloads),
        "section_after_mm": min(p["section_after_mm"]
                               for p in payloads),
        "kink_before_deg": max(p["kink_before_deg"] for p in payloads),
        "kink_after_deg": max(p["kink_after_deg"] for p in payloads),
        "force_before": round(
            sum(p["force_before"] for p in payloads), 5),
        "force_after": round(
            sum(p["force_after"] for p in payloads), 5),
        "neighbors": rep["neighbors"],
        "wire_cap": round(wire_cap, 3),
        "both_sides": dict(_both_detail),
        "candidate_tracks": cand_tracks,
        "candidate_arcs": cand_arcs,
        "candidate_model": cand_model,
        "peak_before": [q for p in payloads for q in p["peak_before"]],
        "peak_after": [q for p in payloads for q in p["peak_after"]],
        "report": rep,
        "runs_attempted": attempts,
        "runs_combined": len(payloads),
        "run_steps": [p["step_mm"] for p in payloads],
    }


def propose_shove(model, net_name: str, clearance_mm: float = 0.5,
                  step_mm: float = 0.2, wire_tolerance: float = None,
                  blend_mm: float = SHOVE_BLEND_MM, params=None) -> dict:
    """Propose one lift-style relief move for a net (board untouched).

    When ``params`` is supplied the shipped relief is biarc-refit
    (post-vet polish, ADR-0023): the vetted chord centerline is re-fit
    through the smoother's grid-float clearance gate and adopted only
    if it is strictly smoother *and* holds every legality/clearance
    bar — otherwise the chords stand. ``params=None`` skips the refit
    (pure continuous proposal, as the unit tests use).

    Returns ``{adopted, reason, ...}`` with the winning candidate's
    copper (``candidate_model``) and the per-sweep numbers the gallery
    plots, or ``{adopted: False, reason, ...}``. Independent pressured
    runs are each attempted (worst-force first, bounded); chain-disjoint
    winners combine into one candidate so one call can relieve several
    sites at once. A lone winner ships exactly as a single-apex call
    did; ``runs_combined`` says how many runs shipped.
    Also returns the apex vertex, chain, and window of the
    moved chain, friction cost (Σd²), wire before/after, margin
    before/after (peak and section), and the vetted candidate tracks.
    ``adopted`` means every gate passed — the tree is still untouched;
    the caller owns writeback. Each ladder rung builds its own tent:
    bigger steps get broader blends (``_blend_for``), largest first.
    A rung that kinks in free copper retries the same step with a
    wider tent (+1mm to the cap) instead of shrinking; anchor-pinned
    kinks fall through to smaller steps. First vetted rung wins.
    """
    rep = measure_spark(model, net_name, clearance_mm=clearance_mm,
                        step_mm=step_mm)
    try:
        rule = float(clearance_mm)
    except (TypeError, ValueError):
        rule = 0.5
    try:
        wire_cap = float(wire_tolerance)
    except (TypeError, ValueError):
        wire_cap = _SHOVE_WIRE_TOLERANCE
    if not (wire_cap >= 1.0 and wire_cap == wire_cap):
        wire_cap = _SHOVE_WIRE_TOLERANCE
    # Both-sides baseline: full-copper minima for the moved net plus
    # each nearby neighbor, measured once on the incoming board. The
    # per-rung vet re-measures the same set on the candidate so a
    # shove toward a third rail fails from the other side even when
    # the window's own samples look clean (width/pad-halo asymmetry).
    neighbor_before: Dict[str, float] = {}
    for _nb in (rep.get("neighbors", []) or [])[:8]:
        try:
            _m = measure_spark(model, _nb, clearance_mm=rule,
                               step_mm=step_mm)["min_margin_mm"]
        except Exception:
            continue
        try:
            neighbor_before[str(_nb)] = float(_m)
        except (TypeError, ValueError):
            continue
    try:
        _own_full_before = float(rep.get("min_margin_mm", float("inf")))
    except (TypeError, ValueError):
        _own_full_before = float("inf")
    chains, _, nodekinds = _chain_tracks(model, net_name)
    if not chains:
        return {"net": net_name, "adopted": False,
                "reason": "no track chains", "report": rep}
    pressured = [s for s in rep["samples"]
                  if s.margin_mm < rule and (s.push_ux or s.push_uy)]
    if not pressured:
        return {"net": net_name, "adopted": False,
                "reason": "no pressured samples with push direction",
                "report": rep}
    frozen = _frozen_vertices(model, net_name, chains, nodekinds)
    # Mid-span landing joints pin both sides: a dead end riding off
    # its landing span (or the span sliding out from under it) parts
    # the overlap joint while every gate stays blind. Raw landing
    # ends join the frozen set; span-side dense vertices near a
    # landing site pin at dense level (same anchor treatment as
    # vias/pads/tees — the tail blends to zero at them).
    _land_marks, _land_pts = _landing_ends(chains)
    for _lci, _lms in _land_marks.items():
        try:
            frozen[_lci] |= set(_lms)
        except (IndexError, TypeError, AttributeError):
            continue
    via_discs, own_pads = _anchor_obstacles(model, net_name)
    shapes = _probe_shapes(model, net_name)
    base_islands = len(net_copper_islands(model, net_name))
    base_shorts = net_shorts(model, net_name)

    # Densify chains at spark step (filed tracks are sparse single
    # segments — without this straight runs have no interior vertices
    # to move). Dense points near a frozen raw vertex inherit the
    # freeze; dense vertices sitting on an own via/pad freeze directly
    # (a via in the middle of a long track must pin the dense vertices
    # crossing it, not just the raw endpoints); arc spans densify like
    # track spans (moved arc vertices chop to track chords at emission,
    # untouched spans re-emit as native sub-arcs); collinear splits add
    # zero-degree joints, never sharps.
    dense = []
    spans = []
    for ci, chain in enumerate(chains):
        raw = [tuple(p) for p in chain["points"]]
        pts = _resample(raw, step_mm)
        # Raw-segment index per dense point (nearest raw *segment*:
        # nearest-vertex attribution mislabels points near joints onto
        # the wrong side, silently dropping the span between them).
        span_of = []
        for q in pts:
            best, bj = float("inf"), 0
            for j in range(len(raw) - 1):
                ax, ay = raw[j]
                bx, by = raw[j + 1]
                dx, dy = bx - ax, by - ay
                dd = dx * dx + dy * dy
                if dd <= 1e-18:
                    d = math.hypot(q[0] - ax, q[1] - ay)
                else:
                    t = max(0.0, min(1.0, ((q[0] - ax) * dx
                                           + (q[1] - ay) * dy) / dd))
                    d = math.hypot(q[0] - (ax + t * dx),
                                   q[1] - (ay + t * dy))
                if d < best:
                    best, bj = d, j
            span_of.append(bj)
        mark = set()
        raw_frozen = set(frozen[ci])
        half = float(chain["width_mm"]) / 2.0
        for i, q in enumerate(pts):
            if i == 0:
                if 0 in raw_frozen:
                    mark.add(i)
                continue
            if i == len(pts) - 1:
                if len(raw) - 1 in raw_frozen:
                    mark.add(i)
                continue
            for j in raw_frozen:
                if math.hypot(q[0] - raw[j][0], q[1] - raw[j][1]) <= 1e-6:
                    mark.add(i)
                    break
            if i in mark:
                continue
            # Landing-zone pin: span copper under a dead-end landing
            # stays put so the overlap joint cannot part. Radius is
            # the resample step — both bracketing dense points pin,
            # so the emitted chord through the site is static.
            for lx, ly, llayer in _land_pts:
                if llayer != str(chain.get("layer", "")):
                    continue
                if math.hypot(q[0] - lx, q[1] - ly) <= step_mm + 1e-9:
                    mark.add(i)
                    break
            if i in mark:
                continue
            for (vx, vy), vr in via_discs:
                if math.hypot(q[0] - vx, q[1] - vy) <= vr + half + 1e-9:
                    mark.add(i)
                    break
            if i in mark:
                continue
            for poly in own_pads:
                try:
                    if poly.distance(SPoint(q[0], q[1])) <= 1e-9:
                        mark.add(i)
                        break
                except Exception:
                    continue
        dense.append(pts)
        spans.append(span_of)
        frozen[ci] = mark
    # Group pressured samples into contiguous per-chain runs: each
    # independent squeeze gets its own ladder, worst-force first, so
    # an unfixable worst site neither blocks nor delays a fixable
    # secondary. Bounded by _SHOVE_SITE_TRIES; same-chain losers wait
    # for the next sweep.
    chain_pos = {}

    def _poslist(ci: int) -> list:
        if ci not in chain_pos:
            pts = dense[ci]
            pos = [0.0]
            for a, b in zip(pts, pts[1:]):
                pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
            chain_pos[ci] = pos
        return chain_pos[ci]

    seed_of = {}
    for s in pressured:
        bk, bv, bd = None, None, float("inf")
        for ci, chain in enumerate(chains):
            if s.layer != chain["layer"]:
                continue
            for vi in range(len(dense[ci])):
                if vi in frozen[ci]:
                    continue
                d = math.hypot(dense[ci][vi][0] - s.x_mm,
                               dense[ci][vi][1] - s.y_mm)
                if d < bd and d <= step_mm:
                    bk, bv, bd = ci, vi, d
        if bk is not None:
            seed_of.setdefault((bk, bv), []).append(s)
    runs = []  # (force, ci, lo, hi, apex_vi, samples)
    for ci in sorted({c for c, _ in seed_of}):
        vmap = {vi: ss for (c, vi), ss in seed_of.items() if c == ci}
        vis = sorted(vmap)
        lo_r = hi_r = vis[0]
        blocks = []
        for vi in vis[1:]:
            if vi == hi_r + 1:
                hi_r = vi
            else:
                blocks.append((lo_r, hi_r))
                lo_r = hi_r = vi
        blocks.append((lo_r, hi_r))
        for lo_r, hi_r in blocks:
            ss = [s for vi in range(lo_r, hi_r + 1) for s in vmap[vi]]
            force = sum(estimate_force(rule - s.margin_mm) for s in ss)
            apex_r = max(
                range(lo_r, hi_r + 1),
                key=lambda vi: max(estimate_force(rule - s.margin_mm)
                                   for s in vmap[vi]))
            runs.append((force, ci, lo_r, hi_r, apex_r, ss))
    if not runs:
        return {"net": net_name, "adopted": False,
                "reason": "no movable pressured vertex "
                          "(frozen: vias/pads/tees/endpoints)",
                "report": rep}
    runs.sort(key=lambda r: (-r[0], r[1], r[2]))
    samples_all = rep.get("samples", ())
    payloads = []
    fail_first = None
    attempts = 0
    adopted_chains = set()
    for _force, ci_r, lo_r, hi_r, apex_r, run_ss in runs:
        if attempts >= _SHOVE_SITE_TRIES:
            break
        if ci_r in adopted_chains:
            continue  # same chain already moving; next sweep
        pos_r = _poslist(ci_r)
        payload, fail = _attempt_run(
            chains, dense, frozen, spans, model, net_name, rep, rule,
            step_mm, wire_cap, blend_mm, shapes, neighbor_before,
            _own_full_before, base_islands, samples_all,
            ci_r, apex_r, lo_r, hi_r, pos_r[hi_r] - pos_r[lo_r],
            pos_r, run_ss)
        attempts += 1
        if payload is None:
            if fail_first is None:
                fail_first = fail
            continue
        if set(payload["chains"]) & adopted_chains:
            continue  # window spilled onto an adopted chain; next sweep
        payloads.append(payload)
        adopted_chains |= set(payload["chains"])
    if not payloads:
        skip = {"net": net_name, "adopted": False,
                "reason": (fail_first or {}).get(
                    "reason", "no ladder step vets clean"),
                "report": rep}
        if fail_first and "force_before" in fail_first:
            skip["force_before"] = fail_first["force_before"]
        return skip
    grid_ctx = _build_grid_ctx(model, net_name, params, rule) if params \
        is not None else None
    return _combine_payloads(
        payloads, chains, dense, spans, model, net_name, rep, rule,
        step_mm, wire_cap, neighbor_before, _own_full_before,
        base_islands, attempts, grid_ctx=grid_ctx)
