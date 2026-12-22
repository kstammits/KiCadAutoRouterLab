"""Terminal clearance audit + lateral refit (ADR 0045/0048).

Every upstream clearance gate is cell-grid based (0.1 mm), so a
sub-cell encroachment into foreign-pad clearance — below the cell
half-diagonal — passes every stage gate and ships. This module is the
terminal true-geometry gate over the final copper:

1. ``audit_clearance`` scans every routed net with ``measure_spark`` at
   the engine clearance rule (true pad-polygon / via-disc / foreign-line
   distances; zones are excluded — pour clearance is parked as a
   KiCad-refill question).
2. A pressured net gets a **lateral refit**: each violating run is nudged
   away from the offending foreign shape by ``deficit + margin`` along the
   spark push vector. A run end welded to a same-net pad or via pivots
   about the weld (the terminal stays landed, 0028); a mid-chain end
   translates and its same-net neighbour is extended to meet the moved
   end exactly. Refit pieces that shared a junction snap to one mean
   point. Endpoint coincidence is the joint predicate (0027) — a
   residual gap is not a joint however the round caps overlap, and the
   terminal audit's dangling check fails it. Arcs translate rigidly
   when they are the violator; a standing arc partner is extended by
   end replacement (midpoint untouched). An arc at a terminal weld is
   not refit — it flags. The refit is an **escalation ladder** (ADR
   0048): further rungs retry the same rebuild from the original
   geometry with a wider / gentler clearance buffer, and the first
   rung that passes the adoption gate wins.
3. The refitted net is **adopted only when clean**: the re-scan shows no
   pressured sample left (the nudge must not encroach on the other side),
   the shared connectivity predicates pass (single island, no shorts),
   and no shipped endpoint dangles — the same endpoint-continuity rule
   the final audit enforces. Otherwise the net's pre-refit copper stands
   and the net is flagged — failures are visible, not silent, and never
   fatal to the route.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

from ..board_model import board_model
from ..io import rip_up_nets
from .output import Arc as _OutArc
from .output import Track as _OutTrack
from .output import apply_routes_to_tree
from .shove_measure import measure_spark, order_by_pressure
from .verify import _net_dangling_ends, net_copper_islands, net_shorts

_REFIT_MARGIN_MM = 0.02     # clearance buffer above the rule after the nudge
# Nudge-buffer multipliers the escalation ladder tries, in order (ADR
# 0048): the classic buffer, then progressively gentler ones (hair's
# deficits where the classic buffer's travel overshoots into a
# neighbour). The violator clears by margin × mult on every rung; what
# varies is the collateral travel. Every rung rebuilds from the
# original geometry and faces the identical adoption gate; the first
# clean candidate wins. The report's per-net ``tried`` list records
# the winning rung, so the sweep can be pruned against measured
# adoption data.
# Pruned 2026-12-20 on the 57-net corpus measurement: every adoption
# (18) won on 0.75x/0.5x; the wider rungs (1.5x, 2.0x) won zero and
# failed identically to 1x everywhere. Re-add a wider rung only with
# board evidence of the snap-residual class it was meant for.
_ESCALATION_STEPS = (1.0, 0.75, 0.5)
_MAX_PIVOT_MM = 0.5         # free-end displacement cap for a pivot refit
_MIN_PIVOT_FRACTION = 0.2   # violator this close to the weld: unreliable pivot
_WELD_EPS_MM = 0.01         # terminal-landing / junction-sharing tolerance
_ARC_SAMPLE_N = 9           # points sampled along an arc for sample mapping


def _xy(p) -> Tuple[float, float]:
    """(x, y) from a model Point or an output-style pair."""
    if hasattr(p, "x_mm"):
        return float(p.x_mm), float(p.y_mm)
    return float(p[0]), float(p[1])


def _proj(px: float, py: float, ax: float, ay: float,
          bx: float, by: float) -> Tuple[float, float]:
    """Fraction along A->B of the closest point, and its distance to P."""
    dx, dy = bx - ax, by - ay
    span2 = dx * dx + dy * dy
    if span2 <= 1e-12:
        return 0.0, math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / span2
    t = max(0.0, min(1.0, t))
    return t, math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _arc_points(arc) -> List[Tuple[float, float]]:
    """Sample points along an arc (start/mid are ON it, KiCad semantics)."""
    s = _xy(arc.start)
    m = _xy(arc.mid)
    e = _xy(arc.end)
    pts = [s]
    for i in range(1, _ARC_SAMPLE_N):
        t = i / _ARC_SAMPLE_N
        # quadratic Bézier through the three on-arc points (approximation
        # good enough for sample->piece assignment, not for emission)
        x = (1 - t) ** 2 * s[0] + 2 * (1 - t) * t * m[0] + t ** 2 * e[0]
        y = (1 - t) ** 2 * s[1] + 2 * (1 - t) * t * m[1] + t ** 2 * e[1]
        pts.append((x, y))
    pts.append(e)
    return pts


def _lands_on_fixed(model, net: str, pt: Tuple[float, float]) -> bool:
    """True when ``pt`` lands on same-net pad copper or a via (terminal)."""
    x, y = pt
    for fp in getattr(model, "footprints", ()):
        for pad in getattr(fp, "pads", ()):
            if getattr(pad, "net_name", None) != net:
                continue
            try:
                px, py = _xy(pad.position)
            except Exception:
                continue
            if math.hypot(px - x, py - y) <= _WELD_EPS_MM:
                return True
            # SMD attachment: the end may land anywhere on the pad face,
            # not only the center — treat pad-extent proximity as welded.
            try:
                half = float(getattr(pad, "size_mm", 0.0) or 0.0) / 2.0
            except Exception:
                half = 0.0
            if half > 0.0 and abs(px - x) <= half + _WELD_EPS_MM \
                    and abs(py - y) <= half + _WELD_EPS_MM:
                return True
    for via in getattr(model, "vias", ()):
        if getattr(via, "net_name", None) != net:
            continue
        vx, vy = _xy(via.position)
        # A track end anywhere on the via disc is welded to it.
        radius = float(getattr(via, "size_mm", 0.0) or 0.0) / 2.0
        if math.hypot(vx - x, vy - y) <= radius + _WELD_EPS_MM:
            return True
    return False


def _push_direction(samples: Sequence) -> Optional[Tuple[float, float]]:
    """Mean unit push away from foreign copper; None when ambiguous."""
    dx = sum(float(getattr(s, "push_ux", 0.0) or 0.0) for s in samples)
    dy = sum(float(getattr(s, "push_uy", 0.0) or 0.0) for s in samples)
    n = math.hypot(dx, dy)
    if n < 1e-9:
        worst = min(samples, key=lambda s: float(s.margin_mm))
        dx, dy = float(worst.push_ux), float(worst.push_uy)
        n = math.hypot(dx, dy)
    if n < 1e-9:
        return None
    return dx / n, dy / n


class _Piece:
    """One copper piece of a net, refit state carried by index."""

    __slots__ = ("kind", "ref", "layer", "width", "geom", "new_geom",
                 "samples")

    def __init__(self, kind: str, ref, layer: str, width: float, geom):
        self.kind = kind      # "track" | "arc"
        self.ref = ref        # model Track / ArcTrack
        self.layer = layer
        self.width = width
        self.geom = geom      # current endpoints (track: (a, b); arc: (s, m, e))
        self.new_geom = None  # set when refit
        self.samples = []     # pressured samples assigned to this piece


def _collect_pieces(model, net: str) -> List[_Piece]:
    pieces: List[_Piece] = []
    for t in getattr(model, "tracks", ()):
        if str(getattr(t, "net_name", None)) != net:
            continue
        layer = str(t.layer)
        pieces.append(_Piece("track", t, layer, float(t.width_mm),
                             (_xy(t.start), _xy(t.end))))
    for a in getattr(model, "arcs", ()):
        if str(getattr(a, "net_name", None)) != net:
            continue
        layer = str(a.layer)
        pieces.append(_Piece("arc", a, layer, float(a.width_mm),
                             (_xy(a.start), _xy(a.mid), _xy(a.end))))
    return pieces


def _width_guard(p: "_Piece") -> float:
    """A centerline sample sits on its own piece within ~one track width."""
    return p.width + 0.15


def _assign_samples(pieces: List[_Piece],
                    samples: Sequence) -> Dict[int, List]:
    """Map pressured samples to the nearest same-layer piece of the net."""
    by_piece: Dict[int, List] = {i: [] for i in range(len(pieces))}
    for s in samples:
        sx, sy = float(s.x_mm), float(s.y_mm)
        layer = str(s.layer)
        best_i, best_d = None, float("inf")
        for i, p in enumerate(pieces):
            if p.layer != layer:
                continue
            if p.kind == "track":
                (ax, ay), (bx, by) = p.geom
                _t, d = _proj(sx, sy, ax, ay, bx, by)
            else:
                d = min(math.hypot(sx - qx, sy - qy)
                        for qx, qy in _arc_points(p.ref))
            if d < best_d:
                best_d, best_i = d, i
        if best_i is not None and best_d <= _width_guard(pieces[best_i]):
            by_piece[best_i].append(s)
    return by_piece


def _set_end(kind: str, geom: tuple, end: int, pt: Tuple[float, float]) -> tuple:
    """Geometry ``geom`` with endpoint ``end`` (0=first, 1=last) replaced.

    Arcs carry three points; only the two ends are junction-capable, so
    ``end`` indexes ends (0/1), never the arc midpoint.
    """
    if kind == "track":
        a, b = geom
        return (pt, b) if end == 0 else (a, pt)
    s, m, e = geom
    return (pt, m, e) if end == 0 else (s, m, pt)


def _junction_groups(pieces: List[_Piece],
                     moved_ends: List[Tuple[int, int, Tuple, Tuple]],
                     ) -> List[List[int]]:
    """Moved ends sharing an original junction point, grouped.

    A junction is same-layer endpoint coincidence. Grouping by the
    *original* point means every piece that was welded together before
    the refit is snapped back together after it, so the nudge can never
    pull a joint apart.
    """
    groups: List[List[int]] = []
    for idx, (pi, _end, pt, _moved) in enumerate(moved_ends):
        layer = pieces[pi].layer
        for g in groups:
            if pieces[moved_ends[g[0]][0]].layer != layer:
                continue
            other = moved_ends[g[0]][2]
            if math.hypot(pt[0] - other[0], pt[1] - other[1]) <= _WELD_EPS_MM:
                g.append(idx)
                break
        else:
            groups.append([idx])
    return groups


def _junction_neighbours(pieces: List[_Piece], pt: Tuple[float, float],
                         exclude: int) -> List[Tuple[int, str]]:
    """Same-net pieces sharing endpoint ``pt`` (tracks and arc ends).

    Same-layer only: a junction is endpoint coincidence on one face; a
    same-net piece on the other layer merely sharing the (x, y) is not a
    joint and must never be extended across faces. An arc's midpoint is
    never junction-capable — only its two ends.
    """
    out = []
    layer = pieces[exclude].layer
    for i, p in enumerate(pieces):
        if i == exclude or p.layer != layer:
            continue
        if p.kind == "arc":
            (sx, sy), (_mx, _my), (ex, ey) = p.geom
            if math.hypot(sx - pt[0], sy - pt[1]) <= _WELD_EPS_MM:
                out.append((i, "start"))
            elif math.hypot(ex - pt[0], ey - pt[1]) <= _WELD_EPS_MM:
                out.append((i, "end"))
            continue
        (ax, ay), (bx, by) = p.geom
        if math.hypot(ax - pt[0], ay - pt[1]) <= _WELD_EPS_MM:
            out.append((i, "start"))
        elif math.hypot(bx - pt[0], by - pt[1]) <= _WELD_EPS_MM:
            out.append((i, "end"))
    return out


def refit_net(tree, model, net: str, rep: dict, params) -> Tuple[Optional[object], str, dict]:
    """Escalation ladder over one pressured net (ADR 0045/0048).

    Rung 1 is the classic lateral refit; rungs 2-3 rebuild the same
    candidate from the original geometry with a wider / gentler
    clearance buffer and face the identical adoption gate. The first
    clean candidate wins; when every rung reverts, the pre-refit copper
    stands, the net is flagged (keep+report), and ``detail['tried']``
    records what each rung did. Returns ``(candidate_tree | None,
    status, detail)`` with status ``adopted`` / ``reverted`` / ``clean``.
    """
    last: Optional[dict] = None
    tried: List[str] = []
    for mult in _ESCALATION_STEPS:
        cand, status, d = _refit_attempt(tree, model, net, rep, params,
                                         margin_mult=mult)
        d = dict(d or {})
        d["margin_mult"] = mult
        tried.append("%gx: %s" % (mult, d.get("reason") or d.get("status")
                                  or "?"))
        if status == "adopted":
            d["tried"] = tried
            return cand, status, d
        if status == "clean":
            return None, status, d
        last = d
    if last is None:  # defensive: the ladder constant is never empty
        last = {"reason": "no escalation steps"}
    last["tried"] = tried
    return None, "reverted", last


def _refit_attempt(tree, model, net: str, rep: dict, params, *,
                   margin_mult: float) -> Tuple[Optional[object], str, dict]:
    """One lateral refit rung (ADR 0045): buffer = deficit + margin × mult.

    Returns ``(candidate_tree | None, status, detail)`` where status is
    ``adopted`` (candidate tree replaces the net's copper), ``reverted``
    (pre-refit copper stands; ``detail['reason']`` says why), or
    ``clean`` (the net was never pressured).
    """
    rule = float(rep.get("clearance_mm", 0.21))
    pieces = _collect_pieces(model, net)
    if not pieces:
        return None, "clean", {"reason": "no copper"}
    samples = [s for s in (rep.get("samples") or [])
               if float(s.margin_mm) < rule]
    by_piece = _assign_samples(pieces, samples)

    refit_ids = {i for i, s in by_piece.items() if s}
    if not refit_ids:
        # Pressured but no sample mapped onto a piece: nothing to nudge.
        return None, "reverted", {"reason": "no assignable violator pieces"}

    # Compute every nudge against the ORIGINAL geometry (simultaneous).
    # moves[i] holds the new geometry of refit piece i; moved_ends records
    # every end that leaves its original spot — (piece, end, orig, nudged)
    # — so junctions can be re-matched afterwards: refit pieces that
    # shared a junction snap to one mean point, and the neighbours that
    # stand are extended to meet the moved ends exactly. Endpoint
    # coincidence is the joint predicate (0027); a residual gap is not a
    # joint however the round caps overlap, and the terminal audit's
    # dangling check fails it.
    moves: Dict[int, Tuple] = {}
    moved_ends: List[Tuple[int, int, Tuple[float, float],
                           Tuple[float, float]]] = []
    flags: List[str] = []
    for i in sorted(refit_ids):
        p = pieces[i]
        worst = min(by_piece[i], key=lambda s: float(s.margin_mm))
        deficit = rule - float(worst.margin_mm)
        direction = _push_direction(by_piece[i])
        if direction is None:
            flags.append(f"piece {i}: ambiguous push direction")
            continue
        nudge = deficit + _REFIT_MARGIN_MM * margin_mult
        if p.kind == "arc":
            s_end, m_end, e_end = p.geom
            if _lands_on_fixed(model, net, s_end) or _lands_on_fixed(model, net, e_end):
                flags.append(f"arc piece {i}: terminal-welded")
                continue
            vx, vy = direction[0] * nudge, direction[1] * nudge
            moves[i] = tuple((q[0] + vx, q[1] + vy) for q in p.geom)
            moved_ends.append((i, 0, s_end, (s_end[0] + vx, s_end[1] + vy)))
            moved_ends.append((i, 1, e_end, (e_end[0] + vx, e_end[1] + vy)))
            continue
        (ax, ay), (bx, by) = p.geom
        weld_a = _lands_on_fixed(model, net, p.geom[0])
        weld_b = _lands_on_fixed(model, net, p.geom[1])
        if weld_a and weld_b:
            flags.append(f"track piece {i}: both ends terminal-welded")
            continue
        if weld_a or weld_b:
            # Pivot about the welded end; the free end takes the nudge,
            # scaled so the violator point moves by the full nudge.
            if weld_a:
                wx, wy = p.geom[0]
                fx, fy = p.geom[1]
                free_end, free_idx = p.geom[1], 1
            else:
                wx, wy = p.geom[1]
                fx, fy = p.geom[0]
                free_end, free_idx = p.geom[0], 0
            frac, _d = _proj(float(worst.x_mm), float(worst.y_mm), wx, wy, fx, fy)
            if frac < _MIN_PIVOT_FRACTION:
                flags.append(f"track piece {i}: violator too close to weld")
                continue
            mag = nudge / frac
            if mag > _MAX_PIVOT_MM:
                flags.append(f"track piece {i}: pivot exceeds cap ({mag:.3f} mm)")
                continue
            vx, vy = direction[0] * mag, direction[1] * mag
            moved_to = (fx + vx, fy + vy)
            moves[i] = ((wx, wy), moved_to) if weld_a \
                else (moved_to, (wx, wy))
            moved_ends.append((i, free_idx, free_end, moved_to))
        else:
            # Mid-chain both ends: translate the whole run.
            vx, vy = direction[0] * nudge, direction[1] * nudge
            moves[i] = ((ax + vx, ay + vy), (bx + vx, by + vy))
            moved_ends.append((i, 0, (ax, ay), (ax + vx, ay + vy)))
            moved_ends.append((i, 1, (bx, by), (bx + vx, by + vy)))

    if flags and not moves:
        return None, "reverted", {"reason": "; ".join(flags),
                                  "worst_deficit_mm": rule - float(
                                      min(float(s.margin_mm) for s in samples))}

    # Snap: refit pieces that shared a junction (same layer, coincident
    # original ends) land their moved ends on one mean point, so a joint
    # the nudge pulled apart is put back together before anything else
    # is measured against it.
    for group in _junction_groups(pieces, moved_ends):
        if len(group) < 2:
            continue
        mx = sum(moved_ends[k][3][0] for k in group) / len(group)
        my = sum(moved_ends[k][3][1] for k in group) / len(group)
        for k in group:
            pi, end, orig, _np = moved_ends[k]
            moves[pi] = _set_end(pieces[pi].kind, moves[pi], end, (mx, my))
            moved_ends[k] = (pi, end, orig, (mx, my))

    # Extend the neighbours that stand: every same-net end sharing a
    # moved end's original junction moves to meet it exactly — full
    # coincidence, never a capped residual. Refit partners are already
    # snapped together above. An arc partner is extended by end
    # replacement (midpoint untouched); the dangling gate stays as the
    # final safety net.
    extensions: Dict[Tuple[int, str], Tuple[float, float]] = {}
    for (pi, _end, orig, moved_to) in moved_ends:
        for (j, which) in _junction_neighbours(pieces, orig, pi):
            if j in refit_ids or j in moves:
                continue
            key = (j, which)
            if key in extensions:
                # Two moved ends can pull one neighbour end; the midpoint
                # is the deterministic compromise and the gate verifies.
                prev = extensions[key]
                moved_to = ((prev[0] + moved_to[0]) / 2.0,
                            (prev[1] + moved_to[1]) / 2.0)
            extensions[key] = moved_to

    # Rebuild the net's copper: refit pieces use moved geometry,
    # neighbours carry extensions, everything else stands.
    out_tracks: List[_OutTrack] = []
    out_arcs: List[_OutArc] = []
    for i, p in enumerate(pieces):
        geom = moves.get(i, p.geom)
        if p.kind == "arc":
            if i not in moves:
                for which, idx in (("start", 0), ("end", 1)):
                    key = (i, which)
                    if key in extensions:
                        geom = _set_end("arc", geom, idx, extensions[key])
            (sx, sy), (mx, my), (ex, ey) = geom
            out_arcs.append(_OutArc(start=(sx, sy), mid=(mx, my), end=(ex, ey),
                                    width_mm=p.width, layer=p.layer, net_name=net))
            continue
        (ax, ay), (bx, by) = geom
        for which, idx in (("start", 0), ("end", 1)):
            key = (i, which)
            if key in extensions and i not in moves:
                pt = extensions[key]
                if idx == 0:
                    ax, ay = pt
                else:
                    bx, by = pt
        out_tracks.append(_OutTrack(start=(ax, ay), end=(bx, by),
                                    width_mm=p.width, layer=p.layer,
                                    net_name=net))
    net_vias = [v for v in getattr(model, "vias", ())
                if str(getattr(v, "net_name", None)) == net]

    cand = apply_routes_to_tree(rip_up_nets(tree, {net}, set()),
                                out_tracks, net_vias, out_arcs)
    cmodel = board_model(cand)

    # Adopt gate: re-scan clean on the other side + connectivity.
    rep2 = measure_spark(cmodel, net, clearance_mm=rule)
    if int(rep2.get("n_pressured", 0)) > 0:
        return None, "reverted", {
            "reason": "re-scan still pressured",
            "min_margin_mm": rep2.get("min_margin_mm"),
            "flags": flags}
    if net_shorts(cmodel, net):
        return None, "reverted", {"reason": "shorts", "flags": flags}
    if len(net_copper_islands(cmodel, net)) != 1:
        return None, "reverted", {"reason": "islands", "flags": flags}
    # Endpoint continuity: the final sign-off (audit_routed_tree ->
    # _net_dangling_ends) fails a net whose shipped endpoint lands on
    # neither a terminal nor a coincident same-net end (1 µm contact
    # epsilon). The refit must not ship what the sign-off rejects.
    _zo: Dict[str, list] = {}
    for _z in getattr(cmodel, "zones", ()):
        _zn = getattr(_z, "net_name", None)
        if _zn:
            _zo.setdefault(str(_zn), []).append(
                [(p.x_mm, p.y_mm)
                 for p in (getattr(_z, "polygon", ()) or ())])
    _dang = _net_dangling_ends(cmodel, [net], _zo).get(net)
    if _dang:
        return None, "reverted", {
            "reason": "dangling ends at %s" % (_dang[:2],),
            "flags": flags}
    detail = {
        "status": "adopted",
        "refit_pieces": sorted(moves.keys()),
        "extensions": len(extensions),
        "worst_deficit_mm": rule - float(
            min(float(s.margin_mm) for s in samples)),
        "flags": flags,
    }
    return cand, "adopted", detail


def audit_clearance(model, nets: Sequence[str],
                    rule_mm: float) -> Dict[str, dict]:
    """True-geometry clearance scan of every routed net's shipped copper."""
    reports: Dict[str, dict] = {}
    for net in nets:
        net = str(net)
        if not (any(str(getattr(t, "net_name", None)) == net
                    for t in getattr(model, "tracks", ()))
                or any(str(getattr(a, "net_name", None)) == net
                       for a in getattr(model, "arcs", ()))):
            continue
        reports[net] = measure_spark(model, net, clearance_mm=rule_mm)
    return reports


def run_terminal_clearance(tree, model, nets: Sequence[str],
                           params) -> Tuple[object, List[str], List[str], dict]:
    """Terminal clearance gate over the shipped tree (ADR 0045).

    Audits every routed net, laterally refits the pressured ones
    (worst-first), adopts only on a clean re-scan + connectivity, and
    flags whatever cannot be fixed. Returns
    ``(tree, changed_nets, failed_nets, report)``; the tree is replaced
    per adopted net (model rebuilt between nets so later refits see the
    updated board).
    """
    rule = float(getattr(params, "clearance_mm", 0.21) or 0.21)
    reports = audit_clearance(model, nets, rule)
    pressured = [n for n, r in reports.items()
                 if int(r.get("n_pressured", 0)) > 0]
    order = order_by_pressure([reports[n] for n in pressured])
    changed: List[str] = []
    failed: List[str] = []
    detail: Dict[str, dict] = {}
    cur_tree, cur_model = tree, model
    for net in order:
        rep = reports[net]
        cand, status, d = refit_net(cur_tree, cur_model, net, rep, params)
        d = dict(d or {})
        d["min_margin_mm"] = rep.get("min_margin_mm")
        d["n_pressured"] = rep.get("n_pressured")
        if status == "adopted" and cand is not None:
            cur_tree = cand
            cur_model = board_model(cand)
            changed.append(net)
        elif status == "reverted":
            failed.append(net)
        detail[net] = d
    report = {"rule_mm": rule, "scanned": len(reports),
              "pressured": sorted(pressured), "nets": detail,
              "changed": list(changed), "failed": list(failed)}
    return cur_tree, changed, failed, report