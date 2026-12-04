"""Honest emitted-copper measurement (no gates here).

Stages score in-memory branches/pieces while shipping conversion output;
the two can disagree (a refit can lengthen emitted tracks while the
route's ``wire_mm`` stands still). This module measures what actually
ships: ordered per-net polylines rebuilt from emitted ``Track``/``Arc``
objects (or tree ``Track``/``ArcTrack``), scored with the same turn
convention as :mod:`routing.swoop` plus arc-aware curvature:

- ``wire_mm``: exact emitted length (segments + true arc lengths).
- ``sharps`` / ``traps``: straight-seg turns >= 30 / 90 deg (swoop-compatible).
- ``small_arcs``: arcs with radius below ``min_radius_mm`` (small arcs
  etch sharp no matter how tangent their joints).
- ``arc_kinks``: arc-involved joints with a G1 tangent break past
  ``arc_kink_deg`` (a discontinuity next to a circular segment reads
  sharp even when no straight joint exists).
- ``max_turn_deg`` / ``min_radius_mm``: worst offenders for reports.

Vias and layer changes are topology breaks (never joints), mirroring
``swoop._iter_copper_joints``. Zero-length segments are dropped; exact
out-and-back doublebacks score as 180-degree traps. Pure functions of
copper — adoption policy lives with callers.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

from .swoop import (
    _EPS,
    _TRAP_JOINT_DEG,
    _SHARP_JOINT_DEG,
    _arc_tangent,
    _joint_angle_deg,
    _seg_dir,
    arc_radius_mm,
)

_DEFAULT_MIN_RADIUS_MM = 1.0
_DEFAULT_ARC_KINK_DEG = 15.0


def _xy(p) -> Tuple[float, float]:
    """Board point (Point or tuple) -> ``(x_mm, y_mm)`` tuple."""
    if hasattr(p, "x_mm"):
        return (float(p.x_mm), float(p.y_mm))
    return (float(tuple(p)[0]), float(tuple(p)[1]))


def _node_key(pt: Tuple[float, float], layer) -> tuple:
    return (round(pt[0], 6), round(pt[1], 6), layer)


def _arc_center(s, m, e) -> Optional[Tuple[float, float]]:
    """Circumcenter of three on-arc points; None when degenerate."""
    (ax, ay), (bx, by), (cx, cy) = s, m, e
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < _EPS:
        return None
    a2 = ax * ax + ay * ay
    b2 = bx * bx + by * by
    c2 = cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    return (ux, uy)


def _norm_angle(a: float) -> float:
    while a <= -math.pi:
        a += 2.0 * math.pi
    while a > math.pi:
        a -= 2.0 * math.pi
    return a


def _arc_length(s, m, e) -> float:
    """Exact circular arc length through three on-arc points."""
    r = arc_radius_mm(s, m, e)
    c = _arc_center(s, m, e)
    if r is None or c is None:
        return math.hypot(e[0] - s[0], e[1] - s[1])
    a0 = math.atan2(s[1] - c[1], s[0] - c[0])
    am = math.atan2(m[1] - c[1], m[0] - c[0])
    a1 = math.atan2(e[1] - c[1], e[0] - c[0])
    sweep = _norm_angle(am - a0) + _norm_angle(a1 - am)
    if abs(sweep) < _EPS:
        return math.hypot(e[0] - s[0], e[1] - s[1])
    return r * abs(sweep)


def _chain_pieces(tracks, arcs) -> List[List[tuple]]:
    """Order emitted copper into per-layer chains of piece tuples.

    Returns lists of ``("seg", x1, y1, x2, y2)`` /
    ``("arc", xs, ys, xm, ym, xe, ye)`` in travel order (swapped when
    traversed backwards so tangent math stays oriented).
    """
    adj: Dict[tuple, List[tuple]] = {}
    pieces: List[tuple] = []
    for t in tracks:
        s, e = _xy(t.start), _xy(t.end)
        if math.hypot(e[0] - s[0], e[1] - s[1]) < _EPS:
            continue
        layer = getattr(t, "layer", None)
        pieces.append(("seg", s, e, layer))
    for a in arcs:
        s, m, e = _xy(a.start), _xy(a.mid), _xy(a.end)
        layer = getattr(a, "layer", None)
        if arc_radius_mm(s, m, e) is None:
            if math.hypot(e[0] - s[0], e[1] - s[1]) < _EPS:
                continue
            pieces.append(("seg", s, e, layer))
        else:
            pieces.append(("arc", s, m, e, layer))
    for idx, p in enumerate(pieces):
        if p[0] == "seg":
            _, s, e, layer = p
            ends = (s, e)
        else:
            _, s, _m, e, layer = p
            ends = (s, e)
        for pt in ends:
            adj.setdefault(_node_key(pt, layer), []).append(idx)
    used = [False] * len(pieces)
    chains: List[List[tuple]] = []

    def _emit(idx: int, entry) -> tuple:
        kind = pieces[idx][0]
        ekey = _node_key(entry, pieces[idx][-1])
        if kind == "seg":
            _, s, e, _layer = pieces[idx]
            if _node_key(s, _layer) == ekey:
                return ("seg",) + (s + e)
            return ("seg",) + (e + s)
        _, s, m, e, _layer = pieces[idx]
        if _node_key(s, _layer) == ekey:
            return ("arc",) + (s + m + e)
        return ("arc",) + (e + m + s)

    def _other(idx: int, entry):
        kind = pieces[idx][0]
        ekey = _node_key(entry, pieces[idx][-1])
        if kind == "seg":
            _, s, e, _layer = pieces[idx]
            return e if _node_key(s, _layer) == ekey else s
        _, s, _m, e, _layer = pieces[idx]
        return e if _node_key(s, _layer) == ekey else s

    def _walk(start_idx: int, start_entry) -> List[tuple]:
        chain: List[tuple] = []
        idx, entry = start_idx, start_entry
        while True:
            used[idx] = True
            chain.append(_emit(idx, entry))
            nxt = _other(idx, entry)
            key = _node_key(nxt, pieces[idx][-1])
            if len(adj.get(key, ())) != 2:
                return chain  # terminal, tee, or via break: end the chain
            nxt_idx = None
            for cand in adj.get(key, ()):
                if not used[cand]:
                    nxt_idx = cand
                    break
            if nxt_idx is None:
                return chain
            idx, entry = nxt_idx, nxt

    for key, idxs in adj.items():
        if len(idxs) != 1:
            continue
        idx = idxs[0]
        if used[idx]:
            continue
        kind = pieces[idx][0]
        s = pieces[idx][1]
        e = pieces[idx][2] if kind == "seg" else pieces[idx][3]
        entry = s if _node_key(s, pieces[idx][-1]) == key else e
        chains.append(_walk(idx, entry))
    for idx, p in enumerate(pieces):
        if not used[idx]:
            entry = p[1]
            chains.append(_walk(idx, entry))
    return chains


def measure_net_copper(tracks, arcs,
                       min_radius_mm: float = _DEFAULT_MIN_RADIUS_MM,
                       arc_kink_deg: float = _DEFAULT_ARC_KINK_DEG,
                       sharp_deg: float = _SHARP_JOINT_DEG,
                       trap_deg: float = _TRAP_JOINT_DEG) -> Dict[str, float]:
    """Honest geometry of one net's emitted copper.

    ``tracks``/``arcs`` are the emitted objects for a single net
    (output or tree dataclasses — anything with ``start``/``end`` and
    ``start``/``mid``/``end`` points). Thresholds are explicit args so
    stages can share the measurer with their own bars.
    """
    chains = _chain_pieces(list(tracks or ()), list(arcs or ()))
    wire_mm = 0.0
    sharps = 0
    traps = 0
    small_arcs = 0
    arc_kinks = 0
    max_turn = 0.0
    min_radius: Optional[float] = None
    n_seg = 0
    n_arc = 0
    for chain in chains:
        dirs: List[Optional[Tuple[float, float]]] = []
        for p in chain:
            if p[0] == "seg":
                n_seg += 1
                wire_mm += math.hypot(p[3] - p[1], p[4] - p[2])
                dirs.append(_seg_dir((p[1], p[2]), (p[3], p[4])))
            else:
                n_arc += 1
                s, m, e = (p[1], p[2]), (p[3], p[4]), (p[5], p[6])
                wire_mm += _arc_length(s, m, e)
                r = arc_radius_mm(s, m, e)
                if r is not None:
                    min_radius = r if min_radius is None else min(min_radius, r)
                    if r < min_radius_mm:
                        small_arcs += 1
                dirs.append(_arc_tangent(s, m, e, True))
                dirs.append(_arc_tangent(s, m, e, False))
        # Joints between consecutive chain pieces (travel-ordered).
        kinds = [p[0] for p in chain]
        outs: List[Optional[Tuple[float, float]]] = []
        ins: List[Optional[Tuple[float, float]]] = []
        di = 0
        for k, p in enumerate(chain):
            if p[0] == "seg":
                ins.append(dirs[di])
                outs.append(dirs[di])
                di += 1
            else:
                ins.append(dirs[di])
                outs.append(dirs[di + 1])
                di += 2
        for a in range(len(chain) - 1):
            ang = _joint_angle_deg(outs[a], ins[a + 1])
            if ang is None:
                continue
            max_turn = max(max_turn, ang)
            involves_arc = kinds[a] == "arc" or kinds[a + 1] == "arc"
            if involves_arc:
                if ang >= arc_kink_deg:
                    arc_kinks += 1
            else:
                if ang >= sharp_deg:
                    sharps += 1
                if ang >= trap_deg:
                    traps += 1
    return {
        "wire_mm": wire_mm,
        "n_seg": n_seg,
        "n_arc": n_arc,
        "sharps": sharps,
        "traps": traps,
        "small_arcs": small_arcs,
        "arc_kinks": arc_kinks,
        "max_turn_deg": round(max_turn, 2),
        "min_radius_mm": (None if min_radius is None
                          else round(min_radius, 3)),
    }


def measure_emitted_copper(tracks, arcs,
                           net_names=None,
                           **kwargs) -> Dict[str, Dict[str, float]]:
    """Group flat emitted ``Track``/``Arc`` lists by net and measure each.

    ``net_names`` (optional) forces zero entries for nets with no
    copper — an adopted net that emits nothing must read as zero,
    never as missing.
    """
    by_net: Dict[str, Dict[str, list]] = {}
    for t in tracks or ():
        name = getattr(t, "net_name", None)
        if name is None:
            continue
        slot = by_net.setdefault(str(name), {"tracks": [], "arcs": []})
        slot["tracks"].append(t)
    for a in arcs or ():
        name = getattr(a, "net_name", None)
        if name is None:
            continue
        slot = by_net.setdefault(str(name), {"tracks": [], "arcs": []})
        slot["arcs"].append(a)
    out = {net: measure_net_copper(slot["tracks"], slot["arcs"], **kwargs)
           for net, slot in by_net.items()}
    if net_names:
        for net in net_names:
            out.setdefault(str(net), measure_net_copper([], [], **kwargs))
    return out


def emitted_deltas(old_tracks, old_arcs, new_tracks, new_arcs,
                   changed, **kwargs) -> Dict[str, dict]:
    """Per-net emitted before/after for a writeback's converted copper.

    ``changed`` is the net list whose copper was replaced; both sides
    are the flat converted lists (already built for counts) grouped by
    net and measured with :func:`measure_net_copper`. Missing nets
    read zero — adopted-but-empty copper must never go missing.
    """
    before = measure_emitted_copper(old_tracks, old_arcs,
                                    net_names=changed, **kwargs)
    after = measure_emitted_copper(new_tracks, new_arcs,
                                   net_names=changed, **kwargs)
    return {net: {"before": before.get(net, {}),
                  "after": after.get(net, {})}
            for net in dict.fromkeys(str(n) for n in (changed or ()))}
