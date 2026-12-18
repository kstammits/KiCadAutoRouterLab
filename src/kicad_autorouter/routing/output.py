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
    # Emission is tap-aware too: a merged chord (or a router segment) that
    # spans another track's tip gets split at the tip, so the shared node
    # survives into every downstream tree (ADR-0039).
    tracks = split_tracks_at_contacts(tracks, arcs_out)
    # A tip riding an arc's centerline is copper contact without a node:
    # cut the arc at the contact so the joint ships as a real vertex
    # (ADR-0043). Copper-identical; refusals keep the arc whole.
    arcs_out = cut_arcs_at_tip_contacts(tracks, arcs_out)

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
    the stage/flow audits vet it on the emitted tree. A 180° reversal
    (exact or near-collinear) never chains — a chord would skip the
    outbound leg — so the fold's segments stay distinct.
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

    def _seg_dist(q, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        n2 = dx * dx + dy * dy
        if n2 < 1e-12:
            return math.hypot(q[0] - a[0], q[1] - a[1])
        t = ((q[0] - a[0]) * dx + (q[1] - a[1]) * dy) / n2
        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
        return math.hypot(q[0] - (a[0] + t * dx), q[1] - (a[1] + t * dy))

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
                        # A chain never doubles back along its own axis:
                        # deviation is perpendicular-only, so a
                        # near-collinear fold would chain and emit a chord
                        # that skips the outbound leg — copper erosion the
                        # union-based gates cannot see. The fold's segments
                        # stay distinct.
                        cdx, cdy = head[0] - tail[0], head[1] - tail[1]
                        proj = ((far[0] - anchor[0]) * cdx
                                + (far[1] - anchor[1]) * cdy)
                        regressing = proj < 0.0 if side == 0 else proj > 0.0
                        if regressing:
                            continue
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
                            # Never bridge over unused same-net copper:
                            # the chord would pass an endpoint joint by
                            # (copper contact within the widths, no
                            # shared vertex — the tap split only cuts
                            # on-line contacts) and the dangling audit
                            # flags both of its ends. The void corridor
                            # is the copper-contact zone.
                            if ok:
                                for j2 in range(n):
                                    if used[j2] or j2 == j:
                                        continue
                                    for q in segs[j2]:
                                        if _seg_dist(q, anchor, p) <= w:
                                            ok = False
                                            break
                                    if not ok:
                                        break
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
    # Tap-aware: a chord that chains through another track's or arc's tip
    # would eat the shared node — split the chord at every interior
    # contact so each joint ships as a real vertex (copper-identical).
    return split_tracks_at_contacts(out, arcs)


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


def split_tracks_at_contacts(
    tracks: List[Track],
    arcs=(),
    eps: float = 1e-6,
) -> List[Track]:
    """Split tracks at interior same-net contact points (shared vertices).

    A track endpoint (a spoke tip or an arc tip) that lies strictly inside
    another same-net, same-layer track's span is copper contact without a
    graph node: the dangling audit and pcbnew's connectivity both read the
    resting end as an unterminated stub, because the spanned track was
    chained through the contact point. Splitting the span at the tip gives
    both tracks an exact shared vertex — copper-identical (two collinear
    halves equal the original span) and node-clean.

    Contacts are every track endpoint and arc tip of the same (layer, net)
    group, rounded to emission precision (3 decimals) like the chords they
    split. A tip that already coincides with the span's own end (within
    ``eps``) is a joint, not a rest. Arc tips are split sources only — an
    arc is never cut (its geometry is defined by start/mid/end).
    """
    if not tracks:
        return []

    def _r(p):
        return (round(float(p[0]), 3), round(float(p[1]), 3))

    def _arc_ends(a):
        s = a.start if hasattr(a, "start") else a[0]
        e = a.end if hasattr(a, "end") else a[2]
        sx = (s.x_mm, s.y_mm) if hasattr(s, "x_mm") else s
        ex = (e.x_mm, e.y_mm) if hasattr(e, "x_mm") else e
        return _r(sx), _r(ex)

    contacts: dict = {}
    for t in tracks:
        contacts.setdefault((t.layer, t.net_name), set()).update(
            (_r(t.start), _r(t.end)))
    for a in arcs:
        lay = a.layer if hasattr(a, "layer") else a[4]
        net = a.net_name if hasattr(a, "net_name") else a[5]
        s, e = _arc_ends(a)
        contacts.setdefault((lay, net), set()).update((s, e))

    out: List[Track] = []
    for t in tracks:
        a, b = _r(t.start), _r(t.end)
        span = math.hypot(b[0] - a[0], b[1] - a[1])
        if span < 1e-9:
            out.append(t)
            continue
        pts = contacts.get((t.layer, t.net_name), set())
        cuts: List[tuple] = []
        for p in pts:
            if p == a or p == b:
                continue  # already the span's own node
            dx, dy = b[0] - a[0], b[1] - a[1]
            u = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (span * span)
            if u * span <= eps or (1.0 - u) * span <= eps:
                continue  # coincides with an end within eps: a joint
            dev = abs((p[0] - a[0]) * dy - (p[1] - a[1]) * dx) / span
            if dev > eps:
                continue  # not on the span line
            cuts.append((u, p))
        if not cuts:
            out.append(t)
            continue
        cuts.sort()
        prev = a
        for _u, p in cuts:
            if p == prev:
                continue
            out.append(Track(start=prev, end=p, width_mm=t.width_mm,
                             layer=t.layer, net_name=t.net_name))
            prev = p
        if prev != b:
            out.append(Track(start=prev, end=b, width_mm=t.width_mm,
                             layer=t.layer, net_name=t.net_name))
    return out


def cut_arcs_at_tip_contacts(tracks: List[Track], arcs,
                             min_piece_mm: float = 0.02):
    """Split same-net arcs where a track tip rides the arc's centerline.

    A track tip landing on a same-net, same-layer arc is copper contact
    without a graph node: the arc passes under the tip uncut, the tip
    shares no vertex, and the dangling sign-off flags the net. Splitting
    the arc at the projected contact point yields two arcs on the same
    circumcircle — copper-identical, each piece a valid start/mid/end
    triple — and the contact becomes a real joint vertex.

    Refuses, keeping the arc whole (fail-closed): a degenerate
    (collinear) three-point circle, a projection outside the arc's span,
    or a piece shorter than ``min_piece_mm`` measured along the arc.
    Overlap tolerance is the two half-widths summed — the distance at
    which the tip's copper and the arc's copper already touch.

    Accepts output-style ``Arc`` or model ``ArcTrack`` inputs and always
    returns output-style ``Arc``. Tracks are never modified: a tip is a
    vertex already; the arc is what needed the node.
    """

    def _pts(a):
        out = []
        for p in (a.start, a.mid, a.end):
            if hasattr(p, "x_mm"):
                out.append((float(p.x_mm), float(p.y_mm)))
            else:
                out.append((float(p[0]), float(p[1])))
        return tuple(out)

    def _mk(start, mid, end, a):
        return Arc(
            start=(round(start[0], 3), round(start[1], 3)),
            mid=(round(mid[0], 3), round(mid[1], 3)),
            end=(round(end[0], 3), round(end[1], 3)),
            width_mm=float(getattr(a, "width_mm", 0.25) or 0.25),
            layer=str(getattr(a, "layer", "") or ""),
            net_name=str(getattr(a, "net_name", "") or ""),
        )

    # Tip contacts per (net, layer), each with its half-width.
    tips = {}
    for t in tracks:
        key = (str(t.net_name), str(t.layer))
        half = float(t.width_mm) / 2.0
        tips.setdefault(key, []).append(
            ((float(t.start[0]), float(t.start[1])), half))
        tips.setdefault(key, []).append(
            ((float(t.end[0]), float(t.end[1])), half))

    two_pi = 2.0 * math.pi
    out: List[Arc] = []
    for a in arcs:
        s, m, e = _pts(a)
        base = _mk(s, m, e, a)
        net = base.net_name
        layer = base.layer
        w = base.width_mm
        den = 2.0 * (s[0] * (m[1] - e[1]) + m[0] * (e[1] - s[1])
                     + e[0] * (s[1] - m[1]))
        if abs(den) < 1e-12:
            out.append(base)   # degenerate circle: refuse, keep whole
            continue
        cx = ((s[0] ** 2 + s[1] ** 2) * (m[1] - e[1])
              + (m[0] ** 2 + m[1] ** 2) * (e[1] - s[1])
              + (e[0] ** 2 + e[1] ** 2) * (s[1] - m[1])) / den
        cy = ((s[0] ** 2 + s[1] ** 2) * (e[0] - m[0])
              + (m[0] ** 2 + m[1] ** 2) * (s[0] - e[0])
              + (e[0] ** 2 + e[1] ** 2) * (m[0] - s[0])) / den
        r = math.hypot(s[0] - cx, s[1] - cy)
        if r < 1e-9:
            out.append(base)
            continue
        th_s = math.atan2(s[1] - cy, s[0] - cx)
        th_m = math.atan2(m[1] - cy, m[0] - cx)
        th_e = math.atan2(e[1] - cy, e[0] - cx)
        a_sm = (th_m - th_s) % two_pi
        a_se = (th_e - th_s) % two_pi
        ccw = a_sm <= a_se
        # Signed sweep from start to end through mid: CCW positive,
        # CW negative (KiCad start/mid/end pins the arc's side).
        total = a_se if ccw else a_se - two_pi

        cuts = []
        for (tx, ty), thalf in tips.get((net, layer), ()):
            if (math.hypot(tx - s[0], ty - s[1]) <= 1e-6
                    or math.hypot(tx - e[0], ty - e[1]) <= 1e-6):
                continue   # already an end of this arc: a joint, not a rest
            dx, dy = tx - cx, ty - cy
            dist = math.hypot(dx, dy)
            if dist < 1e-9 or abs(dist - r) > thalf + w / 2.0:
                continue   # copper does not touch the arc
            th_p = math.atan2(dy, dx)
            if ccw:
                sw = (th_p - th_s) % two_pi
                if not (1e-9 < sw < total - 1e-9):
                    continue   # projection outside the span
            else:
                sw = ((th_p - th_s) % two_pi) - two_pi
                if not (total + 1e-9 < sw < -1e-9):
                    continue
            cuts.append(sw)
        if not cuts:
            out.append(base)
            continue
        cuts.sort()
        bounds = [0.0] + cuts + [total]
        # Sliver guard: every piece must clear the minimum arc length,
        # or the whole cut is refused (fail closed — the arc keeps its
        # original single node).
        if any(abs(hi - lo) * r < min_piece_mm
               for lo, hi in zip(bounds, bounds[1:])):
            out.append(base)
            continue

        def _pt(sw):
            th = th_s + sw
            return (cx + r * math.cos(th), cy + r * math.sin(th))

        out.extend(_mk(_pt(lo), _pt((lo + hi) / 2.0), _pt(hi), a)
                   for lo, hi in zip(bounds, bounds[1:]))
    return out


def apply_routes_to_tree(
    tree,
    tracks: List[Track],
    vias: List[Via],
    arcs=(),
):
    """Insert tracks, track arcs and vias into a PCB S-expression tree.

    ``arcs`` accepts model ``ArcTrack`` (``start``/``mid``/``end`` Points)
    or output-style tuples; ``vias`` accepts model ``Via`` (``position`` a
    Point) or output-style tuples (positions a pair). Returns a new tree
    (SExpr is immutable).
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
        pos = v.position
        if hasattr(pos, "x_mm"):
            vx, vy = pos.x_mm, pos.y_mm
        else:
            vx, vy = pos[0], pos[1]
        via = SExpr("via", (
            SExpr("at", (round(vx, 3), round(vy, 3))),
            SExpr("size", (round(v.size_mm, 3),)),
            SExpr("drill", (round(v.drill_mm, 3),)),
            SExpr("layers", tuple(v.layers)),
            SExpr("net", (v.net_name,)),
        ))
        new_args.append(via)

    # Create new tree with updated args
    return SExpr(tree.head, tuple(new_args))
