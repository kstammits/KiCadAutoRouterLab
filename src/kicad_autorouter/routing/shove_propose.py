"""Lift-style shove proposals for one net's filed copper (no commit).

Where :mod:`shove_measure` answers "what does the spark feel?", this
module answers "what would a gentle move buy?" — one net at a time,
caller-owned list, exactly like lift's contract:

- Chains are same-layer runs of copper joined at shared endpoints
  (arc spans flatten into the adjacency so tees split correctly).
  Through-joints (degree 2, same layer) and dead ends ride the move;
  pads, vias, tee joints, and layer hops pin it.
- The window extends across through-joints up to one blend length past
  each run edge, so tails land on free copper instead of quitting at a
  chain cut; tails blend to exactly zero AT frozen anchors (C1, no
  shoulder cliff).
- The contiguous pressured run through the worst vertex moves as one
  (full displacement across the squeeze). Moved arc spans chop to
  track chords; untouched arc spans re-emit as native sub-arcs (slivers
  under 0.3mm collapse to tracks). A rung that would manufacture a
  brand-new sharp (>=30 deg) is skipped, as is a proposal whose worst
  pressure sits outside the window.
- Every candidate is vetted before it is reported as adopted: no new
  shorts, no new copper islands, peak margin strictly improved, wire
  within the per-net cap. The tree is never touched — the caller
  decides what to do with an adopted candidate.
"""

from __future__ import annotations

import math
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
SHOVE_BLEND_MM = 2.0
# Displacement ladder (mm): largest first, capped by the caller.
# Micro-rungs matter: pad/tee-pinned runs kink at their anchors, so
# the kink veto admits only small steps there — a 0.1mm clean relief
# beats a skipped 0.5mm shove.
_SHOVE_STEPS = (0.5, 0.3, 0.15, 0.1, 0.05)
# Endpoint rounding for chain joints (mm).
_NODE_ROUND = 6


def _node_key(pt: Tuple[float, float]) -> tuple:
    return (round(pt[0], _NODE_ROUND), round(pt[1], _NODE_ROUND))


def _turn_deg(a, b, c) -> float:
    """Turning angle (deg) at joint b; 0 for degenerate legs."""
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - b[0], c[1] - b[1]
    nu, nv = math.hypot(ux, uy), math.hypot(vx, vy)
    if nu <= 1e-12 or nv <= 1e-12:
        return 0.0
    cos_a = max(-1.0, min(1.0, (ux * vx + uy * vy) / (nu * nv)))
    return math.degrees(math.acos(cos_a))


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


def _emit_chain_copper(chain, moved_pts, falls, span_of, net_name):
    """Copper for one moved chain: (tracks, arcs).

    Track spans emit chord tracks per moved pair (moved or not — same
    copper either way). Arc spans split at the moved boundary: fully
    unmoved arcs re-emit the original ``ArcTrack`` untouched; moved
    spans chop to track chords; maximal unmoved runs inside a touched
    arc re-emit as native sub-arcs (start/mid/end from the moved ==
    original positions); sub-arc slivers under 0.3mm chord collapse to
    tracks. ``falls`` maps dense index -> tent fall (0 = unmoved).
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

    arc_by_id: Dict[int, object] = {}
    for s in segs:
        if s["arc"] and s.get("arc_obj") is not None:
            arc_by_id.setdefault(id(s["arc_obj"]), s["arc_obj"])
    # Arc objs with any moved vertex get split; the rest re-emit
    # whole (exact filed copper).
    touched = set()
    for i in range(n):
        s = segs[span_of[i]] if span_of[i] < len(segs) else None
        if (s is not None and s["arc"] and moved[i]
                and s.get("arc_obj") is not None):
            touched.add(id(s["arc_obj"]))
    for oid, ao in arc_by_id.items():
        if oid not in touched:
            arcs.append(ao)
    # Walk dense pairs in order. Track segs always chop to chords;
    # touched arc spans chop moved pairs and sub-arc unmoved runs;
    # untouched arc spans are skipped here (re-emitted whole above).
    pending: List[tuple] = []  # unmoved positions of current sub-arc run
    pending_arc = None

    def _flush():
        if pending:
            _subarc(pending)
            pending.clear()

    for k in range(n - 1):
        s = segs[span_of[k]] if span_of[k] < len(segs) else None
        ao = s.get("arc_obj") if s is not None else None
        if s is None or not s["arc"]:
            _flush()
            pending_arc = None
            _track(moved_pts[k], moved_pts[k + 1])
            continue
        if id(ao) not in touched:
            _flush()
            pending_arc = None
            continue  # untouched arc: re-emitted whole above
        pair_moved = moved[k] or moved[k + 1]
        if pair_moved:
            _flush()
            pending_arc = None
            _track(moved_pts[k], moved_pts[k + 1])
            continue
        if pending_arc != id(ao):
            _flush()
            pending = [moved_pts[k]]
            pending_arc = id(ao)
        pending.append(moved_pts[k + 1])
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
            # Shared joint vertex lives on both chains: continue just
            # inside the neighbor (no duplicate point), heading inward.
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
    degree-2 joints whose partner lives on another layer. Arc vertices
    freeze for exactly the same reasons as track vertices — moved arc
    spans are chopped to tracks at emission while untouched spans
    re-emit as native sub-arcs.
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


def propose_shove(model, net_name: str, clearance_mm: float = 0.5,
                  step_mm: float = 0.2, wire_tolerance: float = 1.10,
                  blend_mm: float = SHOVE_BLEND_MM) -> dict:
    """Propose one lift-style relief move for a net (board untouched).

    Returns ``{adopted, reason, ...}`` with the winning candidate's
    moved chain, friction cost (Σd²), wire before/after, margin
    before/after, and the vetted candidate tracks. ``adopted`` means
    every gate passed — the tree is still untouched; the caller owns
    writeback.
    """
    rep = measure_spark(model, net_name, clearance_mm=clearance_mm,
                        step_mm=step_mm)
    try:
        rule = float(clearance_mm)
    except (TypeError, ValueError):
        rule = 0.5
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
    # Map samples to nearest dense vertex (same layer only). Arc
    # chains participate fully: the window may start on arc copper,
    # chopping only what it moves.
    best = None
    for ci, chain in enumerate(chains):
        pts = dense[ci]
        for vi in range(len(pts)):
            if vi in frozen[ci]:
                continue
            x, y = pts[vi]
            for s in pressured:
                if s.layer != chain["layer"]:
                    continue
                if math.hypot(s.x_mm - x, s.y_mm - y) > step_mm:
                    continue
                deficit = rule - s.margin_mm
                force = estimate_force(deficit)
                if best is None or force > best["force"]:
                    best = {"chain": ci, "vertex": vi, "force": force,
                            "deficit": deficit, "sample": s}
    if best is None:
        return {"net": net_name, "adopted": False,
                "reason": "no movable pressured vertex "
                          "(frozen: vias/pads/tees/endpoints)",
                "report": rep}

    chain = chains[best["chain"]]
    layer0 = chain["layer"]
    # Per-chain arc positions (extended across through-joints below).
    chain_pos: Dict[int, list] = {}

    def _poslist(ci: int) -> list:
        if ci not in chain_pos:
            pts = dense[ci]
            pos = [0.0]
            for a, b in zip(pts, pts[1:]):
                pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
            chain_pos[ci] = pos
        return chain_pos[ci]

    pos = _poslist(best["chain"])
    pts = dense[best["chain"]]
    apex = best["vertex"]
    # Run = the full contiguous pressured run through the apex: the
    # whole squeeze moves as one instead of tenting a sub-window (a
    # narrow tent quits inside pressured copper and leaves kinks at
    # its shoulders).
    pv_all = set()
    for s in pressured:
        if s.layer != layer0:
            continue
        k = min(range(len(pts)),
                key=lambda i: math.hypot(pts[i][0] - s.x_mm,
                                         pts[i][1] - s.y_mm))
        if math.hypot(pts[k][0] - s.x_mm, pts[k][1] - s.y_mm) <= step_mm:
            pv_all.add(k)
    lo = hi = apex
    while lo - 1 in pv_all:
        lo -= 1
    while hi + 1 in pv_all:
        hi += 1
    run_lo, run_hi = pos[lo], pos[hi]
    # Extend the window across through-joints (same layer) up to one
    # blend length past each run edge, so tails land on free copper
    # instead of quitting at a chain cut. Stops at frozen anchors
    # (pads/vias/tees/hops); the tail then blends to exactly zero AT
    # the anchor (C1, no shoulder cliff).
    entries = []  # (ci, di, gpos, boundary); gpos from run start
    for i in range(lo, hi + 1):
        entries.append((best["chain"], i, pos[i] - pos[lo], False))
    run_len = run_hi - run_lo
    for direction, base in ((-1, 0.0), (+1, run_len)):
        for ci, di, dist, boundary in _extend_path(
                chains, dense, frozen, best["chain"], lo, hi,
                blend_mm, layer0, direction):
            g = base - dist if direction == -1 else base + dist
            entries.append((ci, di, g, boundary))
    entries.sort(key=lambda e: e[2])
    # Blend length per side: full blend, or exactly the frozen-anchor
    # distance when a pin lands inside the blend.
    def _side_blend(edge_g: float, side: str) -> float:
        best_d = blend_mm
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
        return {"net": net_name, "adopted": False,
                "reason": "window fully frozen", "report": rep}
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
        return {"net": net_name, "adopted": False,
                "reason": "worst pressure outside relief window "
                          "(secondary site only; see worst %.3fmm vs %s)" % (
                              worst.margin_mm, worst.nearest_net),
                "report": rep}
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
        return {"net": net_name, "adopted": False,
                "reason": "push cancels out in window", "report": rep}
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
        return {"net": net_name, "adopted": False,
                "reason": "no pressured samples under the tent peak",
                "report": rep}
    old_min = min(s.margin_mm for s, _, _ in peak_samples)
    old_force = sum(estimate_force(rule - s.margin_mm)
                    for s, _, _ in peak_samples)

    for dist in [d for d in _SHOVE_STEPS if d > 0]:
        moved = {ci: [tuple(p) for p in dense[ci]] for ci in touched}
        for ci, di in window:
            f = fall_of[(ci, di)]
            moved[ci][di] = (dense[ci][di][0] + ux * dist * f,
                             dense[ci][di][1] + uy * dist * f)
        friction = sum(
            (moved[ci][di][0] - dense[ci][di][0]) ** 2
            + (moved[ci][di][1] - dense[ci][di][1]) ** 2
            for ci, di in window)
        new_wire = sum(
            sum(math.hypot(b[0] - a[0], b[1] - a[1])
                for a, b in zip(moved[ci], moved[ci][1:]))
            for ci in touched)
        if base_wire > 0 and new_wire > base_wire * wire_tolerance:
            continue
        # Backstop: no brand-new sharp joints. A move that trades a
        # squeeze for a >=30 deg kink (the swoop sharp bar) is not
        # relief — skip the rung, don't ship the kink.
        kinked = False
        for ci in touched:
            mpts = moved[ci]
            bpts = dense[ci]
            for i in range(1, len(mpts) - 1):
                if (_turn_deg(mpts[i - 1], mpts[i], mpts[i + 1]) >= 30.0
                        > _turn_deg(bpts[i - 1], bpts[i], bpts[i + 1])):
                    kinked = True
                    break
            if kinked:
                break
        if kinked:
            continue
        # Re-probe the displaced peak samples (same sample set
        # before/after): each sample rides the tent field at its
        # nearest window vertex. Displaced positions ride along for
        # gallery dots (before/after at identical sample identity).
        moved_pts = []
        new_margins = []
        for s, ci, di in peak_samples:
            half = float(chains[ci]["width_mm"]) / 2.0
            mx = s.x_mm + ux * dist * fall_of[(ci, di)]
            my = s.y_mm + uy * dist * fall_of[(ci, di)]
            m, _, _, _, _ = _probe_point(
                mx, my, layer0, half, *shapes)
            moved_pts.append((mx, my))
            new_margins.append(m)
        new_min = min(new_margins)
        if not new_min > old_min:
            continue
        # Full-candidate vet on a scratch model.
        cand_tracks: List[Track] = []
        cand_arcs: List[ArcTrack] = []
        for ci in touched:
            t, a = _emit_chain_copper(
                chains[ci], moved[ci],
                {i: fall_of.get((ci, i), 0.0)
                 for i in range(len(dense[ci]))},
                spans[ci],
                net_name)
            cand_tracks.extend(t)
            cand_arcs.extend(a)
        drop_t = {id(t) for ci in touched
                  for t in chains[ci].get("tracks", ())}
        drop_a = set()
        for ci in touched:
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
            continue
        if len(net_copper_islands(cand_model, net_name)) != base_islands:
            continue
        new_force = sum(estimate_force(rule - m) for m in new_margins
                        if m < rule)
        kink_before = kink_after = 0.0
        for ci in touched:
            mpts = moved[ci]
            bpts = dense[ci]
            for i in range(1, len(mpts) - 1):
                kink_before = max(kink_before, _turn_deg(
                    bpts[i - 1], bpts[i], bpts[i + 1]))
                kink_after = max(kink_after, _turn_deg(
                    mpts[i - 1], mpts[i], mpts[i + 1]))
        return {
            "net": net_name, "adopted": True, "reason": "vetted",
            "chain": best["chain"], "apex": apex, "window": window,
            "chains": touched,
            "push": (round(ux, 4), round(uy, 4)),
            "step_mm": dist, "friction_mm2": round(friction, 5),
            "wire_before_mm": round(base_wire, 3),
            "wire_after_mm": round(new_wire, 3),
            "margin_before_mm": round(old_min, 3),
            "margin_after_mm": round(new_min if new_min != float("inf")
                                     else 999.0, 3),
            "kink_before_deg": round(kink_before, 1),
            "kink_after_deg": round(kink_after, 1),
            "force_before": round(old_force, 5),
            "force_after": round(new_force, 5),
            "neighbors": rep["neighbors"],
            "candidate_tracks": cand_tracks,
            "candidate_arcs": cand_arcs,
            "candidate_model": cand_model,
            "peak_before": [(s.x_mm, s.y_mm, s.margin_mm)
                            for s, _, _ in peak_samples],
            "peak_after": [(mx, my, m) for (mx, my), m
                           in zip(moved_pts, new_margins)],
            "report": rep,
        }
    return {"net": net_name, "adopted": False,
            "reason": "no ladder step vets clean (shorts/islands/margin)",
            "report": rep,
            "force_before": round(old_force, 5)}
