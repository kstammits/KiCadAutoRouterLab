"""Convert routing results to KiCad track/via S-expressions."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Collection, List, Tuple

from ..board_model import is_power_net_effective
from .grid import RoutingGrid, grid_segment_to_board
from .router import RouteResult


@dataclass
class Track:
    """KiCad track segment."""
    start: Tuple[float, float]  # (x_mm, y_mm)
    end: Tuple[float, float]
    width_mm: float
    layer: str
    net_name: str


@dataclass
class Via:
    """KiCad via."""
    position: Tuple[float, float]  # (x_mm, y_mm)
    size_mm: float
    drill_mm: float
    layers: Tuple[str, ...]
    net_name: str


@dataclass
class Arc:
    """KiCad track arc (start/mid/end are ON the arc)."""
    start: Tuple[float, float]  # (x_mm, y_mm)
    mid: Tuple[float, float]
    end: Tuple[float, float]
    width_mm: float
    layer: str
    net_name: str


def routes_to_tracks_vias(
    routes: dict[str, RouteResult],
    grid: RoutingGrid,
    net_class_widths: dict = None,
    default_width_mm: float = 0.25,
    power_width_mm: float = 0.5,
    via_size_mm: float = 0.8,
    via_drill_mm: float = 0.4,
    tht_sites: dict = None,
    extra_power: Collection[str] = (),
) -> Tuple[List[Track], List[Via], List[Arc]]:
    """Convert routing results to KiCad tracks, vias and track arcs.

    ``tht_sites`` maps net name -> grid ``{(col, row)}`` cells covered by
    that net's own through-hole drill holes. A layer transition on one of
    those cells reuses the existing plated barrel, so no new ``Via`` is
    emitted (drilling into a hole would be drill-on-copper). Per-net
    scoping matters: a hop onto foreign THT copper still emits a via
    (and the router's exclusion ring normally prevents such hops anyway).

    Widths come from ``net_class_widths`` (resolved upstream, including
    user-marked power membership); the fallback below only bites for
    callers that pass no map and honors effective-power membership (keyword
    OR ``extra_power``) via the shared helper.
    """
    
    tracks = []
    vias = []
    arcs_out: List[Arc] = []
    
    # Default widths per net class
    width_map = net_class_widths or {}
    
    for net_name, result in routes.items():
        if not result.success or not result.path:
            continue

        # Determine track width for this net (shared effective-power rule)
        track_width = width_map.get(net_name, default_width_mm)
        if is_power_net_effective(net_name, extra_power):
            track_width = max(track_width, power_width_mm)

        # Branch geometry: one continuous terminal-to-terminal path per
        # MST edge. The flattened ``result.path`` union is NOT a polyline
        # for multi-branch nets (emitting it would draw teleport tracks
        # between spokes) — so emit each branch separately. Legacy
        # single-path results fall back to ``[result.path]``.
        branch_paths = getattr(result, "branches", ())
        if branch_paths:
            branches = [list(b) for b in branch_paths]
        else:
            branches = [result.path]

        # Fitted arc chains replace chord emission branch by branch
        # (vias still come from the grid-path layer transitions below).
        fitted = getattr(result, "arc_pieces", ())
        use_fitted = bool(fitted) and len(fitted) == len(branches)
        ox, oy = grid.origin_mm
        res = grid.resolution_mm

        def _to_board_mm(c: float, r: float) -> Tuple[float, float]:
            return (ox + (c + 0.5) * res, oy + (r + 0.5) * res)

        for bi, path in enumerate(branches):
            if len(path) < 2:
                continue

            # Convert grid path to board coordinates
            board_path = grid_segment_to_board(grid, path)

            # Vias from layer transitions (fitter never touches these).
            for i in range(len(board_path) - 1):
                c1, r1, l1 = path[i]
                c2, r2, l2 = path[i + 1]
                if l1 == l2:
                    continue
                # Layer transition: a hop on the net's own THT drill hole
                # reuses the plated barrel — no new via drilled. (Hops
                # never move within a cell: c1 == c2 and r1 == r2 here.)
                if tht_sites and (c1, r1) in tht_sites.get(net_name, ()):
                    continue
                x1, y1 = board_path[i][0], board_path[i][1]
                x2, y2 = board_path[i + 1][0], board_path[i + 1][1]
                via_x = (x1 + x2) / 2
                via_y = (y1 + y2) / 2
                vias.append(Via(
                    position=(via_x, via_y),
                    size_mm=via_size_mm,
                    drill_mm=via_drill_mm,
                    layers=(grid.layers[0], grid.layers[-1]),
                    net_name=net_name,
                ))

            # Copper: fitted pieces when present, else chords.
            if use_fitted and fitted[bi]:
                for p in fitted[bi]:
                    if p[0] == "via":
                        continue
                    if p[0] == "seg":
                        x1, y1 = _to_board_mm(p[1], p[2])
                        x2, y2 = _to_board_mm(p[3], p[4])
                        if x1 == x2 and y1 == y2:
                            continue
                        tracks.append(Track(
                            start=(x1, y1),
                            end=(x2, y2),
                            width_mm=track_width,
                            layer=grid.layers[p[5]],
                            net_name=net_name,
                        ))
                    elif p[0] == "arc":
                        xs, ys = _to_board_mm(p[1], p[2])
                        xm, ym = _to_board_mm(p[3], p[4])
                        xe, ye = _to_board_mm(p[5], p[6])
                        if xs == xe and ys == ye:
                            continue
                        arcs_out.append(Arc(
                            start=(xs, ys),
                            mid=(xm, ym),
                            end=(xe, ye),
                            width_mm=track_width,
                            layer=grid.layers[p[7]],
                            net_name=net_name,
                        ))
                continue

            # Legacy straight-chord emission.
            for i in range(len(board_path) - 1):
                c1, r1, l1 = path[i]
                c2, r2, l2 = path[i + 1]

                x1, y1 = board_path[i][0], board_path[i][1]
                x2, y2 = board_path[i + 1][0], board_path[i + 1][1]
                layer1 = board_path[i][2]

                if l1 == l2:
                    # Same layer - track segment
                    if x1 == x2 and y1 == y2:
                        continue
                    tracks.append(Track(
                        start=(x1, y1),
                        end=(x2, y2),
                        width_mm=track_width,
                        layer=layer1,
                        net_name=net_name,
                    ))

    # Dedupe exact-duplicate vias per net (MST-merge revisit artifacts can
    # emit two layer changes at the same cell → drill-on-drill DRC).
    seen_via = set()
    unique_vias = []
    for via in vias:
        key = (via.net_name, round(via.position[0], 6), round(via.position[1], 6))
        if key in seen_via:
            continue
        seen_via.add(key)
        unique_vias.append(via)
    vias = unique_vias
    
    # Merge collinear track segments
    tracks = _merge_collinear_tracks(tracks)

    return tracks, vias, arcs_out


_STRAIGHT_ANGLE_SIN = math.sin(math.radians(3.0))  # bridge void direction tolerance
_STRAIGHT_RATIO = 0.04          # chain drift vs span: a 10 mm run may wander 0.4 mm
_STRAIGHT_SAGITTA_CAP_MM = 0.4  # absolute drift cap on any merged chain
_STRAIGHT_DEG_AMB = 1e-6        # 180° fold: no copper added


def merge_straight_tracks(tracks: List[Track], arcs=()) -> List[Track]:
    """Collapse human-scale straight runs into single chords (tree emission).

    Endpoint-sharing chains on the same layer/net/width merge while every
    constituent endpoint stays within the drift slack — 4% of the chain
    span, capped at 0.4 mm — of the proposed chord: the grid-quantized
    pull ladder (chords drifting fractions of a cell) collapses to one
    long chord, while real corners (deviation = the turn's lever arm) and
    broad sweeps (sagitta far over the slack) never qualify. Bridgeable voids (endpoint gap up to
    the track width, where round caps already overlap) are bridged by the
    merged chord; added copper is the drift sliver plus those gaps, and
    the stage/flow audits vet it on the emitted tree. An exact 180°
    reversal is folded (union of overlapping collinear copper, zero added).
    Endpoints are rounded to emission precision (3 decimals) before
    chaining, so the merged line is exactly the shipped geometry.
    T-junction spokes share a node with no qualifying direction and stay.

    ``arcs`` (model ``ArcTrack`` or output tuples): an arc's endpoints are
    barriers — a merged chord never chains through an arc endpoint, so a
    fillet that sweeps an intermediate pad keeps the pad's entry/exit legs
    as distinct chords for the redundant-loop trim (ADR 0026) to judge.
    """
    if not tracks:
        return []

    def _r(p):
        return (round(float(p[0]), 3), round(float(p[1]), 3))

    arc_nodes: set = set()
    for a in arcs:
        s = a.start if hasattr(a, "start") else a[0]
        e = a.end if hasattr(a, "end") else a[2]
        sx = (s.x_mm, s.y_mm) if hasattr(s, "x_mm") else s
        ex = (e.x_mm, e.y_mm) if hasattr(e, "x_mm") else e
        arc_nodes.add(_r(sx))
        arc_nodes.add(_r(ex))

    groups: dict = {}
    for t in tracks:
        a, b = _r(t.start), _r(t.end)
        if abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9:
            continue  # zero-length: no copper
        groups.setdefault((t.layer, t.net_name, round(float(t.width_mm), 3)),
                          []).append((a, b))

    def _dev(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(dx, dy)
        if n < 1e-12:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        return abs((p[0] - a[0]) * dy - (p[1] - a[1]) * dx) / n

    def _ang_sin(a0, a1, b0, b1):
        d0x, d0y = a1[0] - a0[0], a1[1] - a0[1]
        d1x, d1y = b1[0] - b0[0], b1[1] - b0[1]
        n0, n1 = math.hypot(d0x, d0y), math.hypot(d1x, d1y)
        if n0 < 1e-12 or n1 < 1e-12:
            return 0.0
        return abs(d0x * d1y - d0y * d1x) / (n0 * n1)

    out: List[Track] = []
    for (layer, net, w), segs in groups.items():
        n = len(segs)
        pts = [p for ab in segs for p in ab]
        npts = len(pts)
        used = [False] * n
        chain_pts: set = set()   # points claimed by the current chain only
        for start in range(n):
            if used[start]:
                continue
            used[start] = True
            chain_pts = {2 * start, 2 * start + 1}
            tail, head = segs[start][0], segs[start][1]  # chain line anchors
            for side in (0, 1):
                grow = True
                while grow:
                    grow = False
                    anchor = head if side == 0 else tail
                    best = None  # (gap, j, far, far_idx)
                    for k in range(npts):
                        if k in chain_pts:
                            continue
                        p = pts[k]
                        if p in arc_nodes:
                            continue  # arc endpoint owns the node: legs stay distinct
                        gap = math.hypot(p[0] - anchor[0], p[1] - anchor[1])
                        if gap > w:
                            continue  # caps do not overlap: not bridgeable copper
                        j = k // 2
                        if used[j]:
                            continue
                        far = segs[j][0] if segs[j][1] == p else segs[j][1]
                        far_idx = 2 * j if segs[j][1] == p else 2 * j + 1
                        line_a, line_b = (tail, far) if side == 0 else (head, far)
                        slack = min(_STRAIGHT_SAGITTA_CAP_MM,
                                    _STRAIGHT_RATIO
                                    * math.hypot(line_b[0] - line_a[0],
                                                 line_b[1] - line_a[1]))
                        ok = True
                        j_used = [m for m in chain_pts] + [far_idx]
                        if gap > 0.0:
                            # Bridge: the void vector must continue the
                            # chain's slope (a curve's quantized voids
                            # rotate per step: those are sweeps, not
                            # straightaways), and the far end must stay
                            # on the established chain line.
                            if _ang_sin(tail, head, p, far) > _STRAIGHT_ANGLE_SIN:
                                ok = False
                            if ok and _dev(far, tail, head) > _STRAIGHT_SAGITTA_CAP_MM:
                                ok = False
                        if ok:
                            for m in j_used:
                                if _dev(pts[m], line_a, line_b) > slack:
                                    ok = False
                                    break
                            if _dev(p, line_a, line_b) > slack:
                                ok = False
                        if not ok:
                            continue
                        if best is None or gap < best[0]:
                            best = (gap, j, far, far_idx)
                    if best is None:
                        break
                    gap, j, far, far_idx = best
                    used[j] = True
                    chain_pts.add(far_idx)
                    chain_pts.add(2 * j)
                    chain_pts.add(2 * j + 1)
                    if side == 0:
                        head = far
                    else:
                        tail = far
                    grow = True
            span = math.hypot(head[0] - tail[0], head[1] - tail[1])
            if span < _STRAIGHT_DEG_AMB:
                continue  # 180-degree fold: copper is the overlap union, covered
            out.append(Track(start=tail, end=head, width_mm=w,
                             layer=layer, net_name=net))
    return out


def _merge_collinear_tracks(tracks: List[Track], tolerance: float = 1e-6) -> List[Track]:
    """Merge collinear track segments sharing an endpoint (same layer/net).

    Chains head-to-tail (the normal smoother output) collapse to one
    segment; any pair sharing an endpoint on the same line merges to the
    min/max projection, which is exactly their union. Pairs sharing no
    endpoint never merge, so T-junction spokes are preserved.
    """
    if not tracks:
        return []

    # Group by (layer, net_name, width).
    groups = {}
    for t in tracks:
        key = (t.layer, t.net_name, t.width_mm)
        groups.setdefault(key, []).append(t)

    merged = []
    for key, group in groups.items():
        # Greedy chaining: merge one partner per pass, re-scan until the
        # chain collapses fully, then emit and start the next chain.
        rest = list(group)
        while rest:
            current = rest.pop(0)
            for i, other in enumerate(rest):
                if _shared_endpoint(current, other, tolerance) and _collinear(current, other, tolerance):
                    current = _union_segment(current, other)
                    rest.pop(i)
                    rest.insert(0, current)
                    break
            else:
                merged.append(current)
    return merged


def _shared_endpoint(t1: Track, t2: Track, tolerance: float) -> bool:
    """True when the segments share any endpoint (False otherwise)."""
    for p in (t1.start, t1.end):
        for q in (t2.start, t2.end):
            if abs(p[0] - q[0]) < tolerance and abs(p[1] - q[1]) < tolerance:
                return True
    return False


def _collinear(t1: Track, t2: Track, tolerance: float) -> bool:
    """True when both segments lie on the same line (normalized cross)."""
    dx1, dy1 = t1.end[0] - t1.start[0], t1.end[1] - t1.start[1]
    dx2, dy2 = t2.end[0] - t2.start[0], t2.end[1] - t2.start[1]
    n1 = math.hypot(dx1, dy1)
    n2 = math.hypot(dx2, dy2)
    if n1 == 0.0 or n2 == 0.0:
        return True  # degenerate point: union with shared endpoint is safe
    return abs(dx1 * dy2 - dy1 * dx2) / (n1 * n2) < tolerance


def _union_segment(t1: Track, t2: Track) -> Track:
    """Min/max projection of both segments' endpoints onto their line."""
    dx = t1.end[0] - t1.start[0]
    dy = t1.end[1] - t1.start[1]
    n = math.hypot(dx, dy)
    if n == 0.0:
        return t2
    ux, uy = dx / n, dy / n
    pts = (t1.start, t1.end, t2.start, t2.end)
    proj = [p[0] * ux + p[1] * uy for p in pts]
    lo, hi = min(proj), max(proj)
    base = pts[proj.index(lo)]
    return Track(
        start=(base[0], base[1]),
        end=(base[0] + ux * (hi - lo), base[1] + uy * (hi - lo)),
        width_mm=t1.width_mm,
        layer=t1.layer,
        net_name=t1.net_name,
    )


def apply_routes_to_tree(
    tree,
    tracks: List[Track],
    vias: List[Via],
    arcs=(),
):
    """Insert tracks, track arcs and vias into a PCB S-expression tree.

    ``arcs`` accepts model ``ArcTrack`` (``start``/``mid``/``end`` Points)
    or output-style tuples. Returns a new tree (SExpr is immutable).
    """
    return _emit_tree(tree, tracks, vias, arcs)


def _emit_tree(tree, tracks: List[Track], vias: List[Via], arcs=()):
    """Append track/arc/via nodes to a copy of ``tree`` (no merge, no gate)."""
    from ..sexpr import SExpr

    new_args = list(tree.args)
    
    # Add track segments
    for t in tracks:
        seg = SExpr("segment", (
            SExpr("start", (round(t.start[0], 3), round(t.start[1], 3))),
            SExpr("end", (round(t.end[0], 3), round(t.end[1], 3))),
            SExpr("width", (round(t.width_mm, 3),)),
            SExpr("layer", (t.layer,)),
            SExpr("net", (t.net_name,)),
        ))
        new_args.append(seg)
    
    # Add track arcs (KiCad start/mid/end are three points ON the arc).
    for a in arcs:
        start = a.start if hasattr(a.start, "x_mm") else a.start
        mid = a.mid if hasattr(a.mid, "x_mm") else a.mid
        end = a.end if hasattr(a.end, "x_mm") else a.end
        sx, sy = (start.x_mm, start.y_mm) if hasattr(start, "x_mm") else tuple(start)
        mx, my = (mid.x_mm, mid.y_mm) if hasattr(mid, "x_mm") else tuple(mid)
        ex, ey = (end.x_mm, end.y_mm) if hasattr(end, "x_mm") else tuple(end)
        width = a.width_mm if hasattr(a, "width_mm") else a[3]
        layer = a.layer if hasattr(a, "layer") else a[4]
        net = a.net_name if hasattr(a, "net_name") else a[5]
        arc = SExpr("arc", (
            SExpr("start", (round(sx, 3), round(sy, 3))),
            SExpr("mid", (round(mx, 3), round(my, 3))),
            SExpr("end", (round(ex, 3), round(ey, 3))),
            SExpr("width", (round(width, 3),)),
            SExpr("layer", (layer,)),
            SExpr("net", (net,)),
        ))
        new_args.append(arc)

    # Add vias
    for v in vias:
        via = SExpr("via", (
            SExpr("at", (round(v.position[0], 3), round(v.position[1], 3))),
            SExpr("size", (round(v.size_mm, 3),)),
            SExpr("drill", (round(v.drill_mm, 3),)),
            SExpr("layers", tuple(v.layers)),
            SExpr("net", (v.net_name,)),
        ))
        new_args.append(via)

    # Create new tree with updated args
    return SExpr(tree.head, tuple(new_args))
