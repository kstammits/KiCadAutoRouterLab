"""Lift-style shove proposals for one net's filed copper (no commit).

Where :mod:`shove_measure` answers "what does the spark feel?", this
module answers "what would a gentle move buy?" — one net at a time,
caller-owned list, exactly like lift's contract:

- Chains are same-layer runs of the net's ``Track`` segments joined at
  shared endpoints (tees/vias/pads split chains and freeze).
- The worst pressured interior vertex becomes the tent apex; neighbors
  fall off linearly over a blend length (lift's ``LIFT_BLEND_MM``
  shape), capped per step — the apex moves *relative* to its
  neighbours, which is what opens the squeeze.
- Vias, pads, and chain endpoints never move (frozen like every other
  stage); a window that cannot move keeps its incoming copper.
- Every candidate is vetted before it is reported as adopted: no new
  shorts, no new copper islands, margin strictly improved, wire
  within the per-net cap. The tree is never touched — the caller
  decides what to do with an adopted candidate.

ArcTrack copper is out of scope for v1 (tube111's filed copper has
none): chains with arcs report ``skipped: has_arcs`` instead of
guessing a uniform adjustment model we do not have.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Dict, List, Tuple

from ..board_model.copper import pad_copper_polygon
from ..board_model.model import Point, Track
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
_SHOVE_STEPS = (0.5, 0.3, 0.15)
# Endpoint rounding for chain joints (mm).
_NODE_ROUND = 6


def _node_key(pt: Tuple[float, float]) -> tuple:
    return (round(pt[0], _NODE_ROUND), round(pt[1], _NODE_ROUND))


def _chain_tracks(model, net_name: str) -> Tuple[List[dict], bool]:
    """Same-layer track chains for one net + whether it owns arcs.

    Each chain is ``{layer, width_mm, points, tracks, has_arcs}`` in
    travel order. Arc copper joins the adjacency as flattened segments
    (so tees spanning track/arc boundaries split correctly), but
    arc-derived vertices always freeze — v1 never adjusts arcs, it
    just routes proposal windows around them. Walks start at degree-1
    nodes (terminals/dead ends), then leftover loops; tees (degree > 2)
    and layer/width changes split chains.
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
                     "track": t, "arc": False})
    for a in getattr(model, "arcs", ()):
        if getattr(a, "net_name", None) != net_name:
            continue
        try:
            layer = str(getattr(a, "layer", ""))
            w = float(getattr(a, "width_mm", 0.0))
            pts = _flatten_arc(a.start, a.mid, a.end)
        except (TypeError, ValueError, AttributeError):
            continue
        for s, e in zip(pts, pts[1:]):
            if math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-9:
                continue
            idx = len(segs)
            segs.append({"s": s, "e": e, "layer": layer, "width": w,
                         "track": None, "arc": True})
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
    return [c for c in chains if c is not None], has_arcs


def _frozen_vertices(model, net_name: str, chains: List[dict]) -> List[set]:
    """Per-chain frozen vertex indices: vias, pads, tees, endpoints.

    Chain endpoints always freeze (terminals or tee cuts); interior
    vertices freeze when they sit on copper that must not move — the
    net's own vias/pads, or a tee node shared with another chain.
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
    # Tee nodes: endpoints shared by more than one chain on a layer.
    ends: Dict[tuple, int] = {}
    for chain in chains:
        pts = chain["points"]
        for pt in (pts[0], pts[-1]):
            ends[(_node_key(pt), chain["layer"])] = \
                ends.get((_node_key(pt), chain["layer"]), 0) + 1
    frozen = []
    for chain in chains:
        pts = chain["points"]
        half = float(chain["width_mm"]) / 2.0
        layer = chain["layer"]
        arc_flags = list(chain.get("arc_flags", ()))
        mark = set()
        for i, (x, y) in enumerate(pts):
            if i == 0 or i == len(pts) - 1:
                mark.add(i)
                continue
            # Arc-derived joints never move (v1 adjusts tracks only).
            if (i - 1 < len(arc_flags) and arc_flags[i - 1]) or (
                    i < len(arc_flags) and arc_flags[i]):
                mark.add(i)
                continue
            if ends.get((_node_key((x, y)), layer), 0) > 1:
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
                    if poly.distance(Point(x, y)) <= 1e-9:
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
    chains, has_arcs = _chain_tracks(model, net_name)
    if not chains:
        return {"net": net_name, "adopted": False,
                "reason": "no track chains", "report": rep}
    pressured = [s for s in rep["samples"]
                 if s.margin_mm < rule and (s.push_ux or s.push_uy)]
    if not pressured:
        return {"net": net_name, "adopted": False,
                "reason": "no pressured samples with push direction",
                "report": rep}
    frozen = _frozen_vertices(model, net_name, chains)
    shapes = _probe_shapes(model, net_name)
    base_islands = len(net_copper_islands(model, net_name))
    base_shorts = net_shorts(model, net_name)

    # Densify chains at spark step (filed tracks are sparse single
    # segments — without this straight runs have no interior vertices
    # to move). Dense points near a frozen raw vertex inherit the
    # freeze; points interpolating an arc segment freeze outright
    # (v1 adjusts tracks only); collinear splits add zero-degree
    # joints, never sharps.
    dense = []
    for ci, chain in enumerate(chains):
        raw = [tuple(p) for p in chain["points"]]
        arc_flags = list(chain.get("arc_flags", ()))
        pts = _resample(raw, step_mm)
        # Raw-segment index per dense point (nearest raw vertex's span).
        span_of = []
        for q in pts:
            j = min(range(len(raw)),
                    key=lambda k: math.hypot(raw[k][0] - q[0],
                                             raw[k][1] - q[1]))
            span_of.append(min(j, len(raw) - 2) if len(raw) > 1 else 0)
        mark = set()
        for i, q in enumerate(pts):
            if i == 0 or i == len(pts) - 1:
                mark.add(i)
                continue
            seg = span_of[i]
            if seg < len(arc_flags) and arc_flags[seg]:
                mark.add(i)
                continue
            for j in frozen[ci]:
                if math.hypot(q[0] - raw[j][0], q[1] - raw[j][1]) <= 1e-6:
                    mark.add(i)
                    break
        dense.append(pts)
        frozen[ci] = mark
    # Map samples to nearest dense vertex (same layer only).
    # Mixed track/arc chains are out of scope: emission rebuilds the
    # whole chain as tracks, which would silently convert arcs. V1
    # adopts on pure-track chains only.
    best = None
    arc_pressured = False
    for ci, chain in enumerate(chains):
        if chain.get("has_arcs"):
            arc_pressured = arc_pressured or any(
                s.layer == chain["layer"] and min(
                    math.hypot(s.x_mm - q[0], s.y_mm - q[1])
                    for q in dense[ci]) <= step_mm
                for s in pressured)
            continue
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
        if arc_pressured or (has_arcs and not chains):
            return {"net": net_name, "adopted": False,
                    "reason": "has_arcs: pressure sits on arc copper "
                              "(track-only chains in v1)",
                    "report": rep}
        return {"net": net_name, "adopted": False,
                "reason": "no movable pressured vertex "
                          "(frozen: vias/pads/tees/endpoints)",
                "report": rep}

    chain = chains[best["chain"]]
    pts = dense[best["chain"]]
    dense_frozen = frozen[best["chain"]]
    apex = best["vertex"]
    # Window: vertices within blend_mm arc distance of the apex.
    pos = [0.0]
    for a, b in zip(pts, pts[1:]):
        pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    window = [i for i in range(len(pts))
              if abs(pos[i] - pos[apex]) <= blend_mm
              and i not in dense_frozen]
    if len(window) < 1:
        return {"net": net_name, "adopted": False,
                "reason": "window fully frozen", "report": rep}
    # Push = averaged unit push of pressured window samples.
    ux = uy = 0.0
    for s in pressured:
        if s.layer != chain["layer"]:
            continue
        if min(math.hypot(s.x_mm - pts[i][0], s.y_mm - pts[i][1])
               for i in window) <= step_mm:
            ux += s.push_ux
            uy += s.push_uy
    n = math.hypot(ux, uy)
    if n <= 1e-9:
        return {"net": net_name, "adopted": False,
                "reason": "push cancels out in window", "report": rep}
    ux, uy = ux / n, uy / n

    half = float(chain["width_mm"]) / 2.0
    base_wire = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                    for a, b in zip(pts, pts[1:]))
    # Peak-region samples (tent fall > 0.5 at the nearest vertex):
    # the improvement bar is measured on copper that actually moves.
    pos = [0.0]
    for a, b in zip(pts, pts[1:]):
        pos.append(pos[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    _fall = [0.0] * len(pts)
    for i in range(len(pts)):
        if i in dense_frozen:
            continue
        _fall[i] = max(0.0, 1.0 - abs(pos[i] - pos[apex]) / blend_mm)
    peak_samples = []
    for s in pressured:
        if s.layer != chain["layer"]:
            continue
        k = min(range(len(pts)),
                  key=lambda i: math.hypot(pts[i][0] - s.x_mm,
                                           pts[i][1] - s.y_mm))
        if math.hypot(pts[k][0] - s.x_mm, pts[k][1] - s.y_mm) > step_mm:
            continue
        if _fall[k] <= 0.5:
            continue
        peak_samples.append(s)
    if not peak_samples:
        return {"net": net_name, "adopted": False,
                "reason": "no pressured samples under the tent peak",
                "report": rep}
    old_min = min(s.margin_mm for s in peak_samples)
    old_force = sum(estimate_force(rule - s.margin_mm)
                    for s in peak_samples)

    for dist in [d for d in _SHOVE_STEPS if d > 0]:
        moved = [tuple(p) for p in pts]
        for i in window:
            moved[i] = (pts[i][0] + ux * dist * _fall[i],
                        pts[i][1] + uy * dist * _fall[i])
        friction = sum((moved[i][0] - pts[i][0]) ** 2
                       + (moved[i][1] - pts[i][1]) ** 2
                       for i in window)
        new_wire = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                       for a, b in zip(moved, moved[1:]))
        if base_wire > 0 and new_wire > base_wire * wire_tolerance:
            continue
        # Re-probe the displaced peak samples (same sample set
        # before/after): each sample rides the tent field at its
        # nearest dense vertex. Displaced positions ride along for
        # gallery dots (before/after at identical sample identity).
        moved_pts = []
        new_margins = []
        for s in peak_samples:
            k = min(range(len(pts)),
                      key=lambda i: math.hypot(pts[i][0] - s.x_mm,
                                               pts[i][1] - s.y_mm))
            mx = s.x_mm + ux * dist * _fall[k]
            my = s.y_mm + uy * dist * _fall[k]
            m, _, _, _, _ = _probe_point(
                mx, my, chain["layer"], half, *shapes)
            moved_pts.append((mx, my))
            new_margins.append(m)
        new_min = min(new_margins)
        if not new_min > old_min:
            continue
        # Full-candidate vet on a scratch model.
        cand_tracks = []
        for a, b in zip(moved, moved[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-9:
                continue
            cand_tracks.append(Track(start=Point(a[0], a[1]),
                                     end=Point(b[0], b[1]),
                                     width_mm=float(chain["width_mm"]),
                                     layer=chain["layer"],
                                     net_name=net_name))
        keep = [t for t in getattr(model, "tracks", ())
                if not (getattr(t, "net_name", None) == net_name
                        and t in chain["tracks"])]
        cand_model = replace(model, tracks=tuple(keep + cand_tracks))
        if net_shorts(cand_model, net_name):
            continue
        if len(net_copper_islands(cand_model, net_name)) != base_islands:
            continue
        new_force = sum(estimate_force(rule - m) for m in new_margins
                        if m < rule)
        return {
            "net": net_name, "adopted": True, "reason": "vetted",
            "chain": best["chain"], "apex": apex, "window": window,
            "push": (round(ux, 4), round(uy, 4)),
            "step_mm": dist, "friction_mm2": round(friction, 5),
            "wire_before_mm": round(base_wire, 3),
            "wire_after_mm": round(new_wire, 3),
            "margin_before_mm": round(old_min, 3),
            "margin_after_mm": round(new_min if new_min != float("inf")
                                     else 999.0, 3),
            "force_before": round(old_force, 5),
            "force_after": round(new_force, 5),
            "neighbors": rep["neighbors"],
            "candidate_tracks": cand_tracks,
            "candidate_model": cand_model,
            "peak_before": [(s.x_mm, s.y_mm, s.margin_mm)
                            for s in peak_samples],
            "peak_after": [(mx, my, m) for (mx, my), m
                           in zip(moved_pts, new_margins)],
            "report": rep,
        }
    return {"net": net_name, "adopted": False,
            "reason": "no ladder step vets clean (shorts/islands/margin)",
            "report": rep,
            "force_before": round(old_force, 5)}
