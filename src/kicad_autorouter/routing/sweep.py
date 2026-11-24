"""Sweep feature capture: raw per-attempt dimensions for post-hoc scoring.

Every candidate evaluation records the full raw feature set so any
weighted score is a pure post-hoc function over saved JSON — no
re-routing needed to try new weights. This module is read-only over
results (board rebuilds, scorer calls, report dict copies); it never
changes routing behavior.

Record layout (see ``collect_features``)::

    {
      "counts": {...},     # nets/tracks/vias/arcs/wire/expansions
      "shape_unordered": {...},  # score_tracks_arcs over emitted copper
      "shape_ordered": {...},    # pooled score_result_pieces (joints/kinks)
      "shape_per_net": {...},    # per-net ordered shape + wire
      "stages": {...},     # pair / reflow / hot_retry reports + veto histograms
      "timings": {...},    # full numeric timings dict
      "failed": {...},     # failed_reasons + unrouted net list
      "top_nets": [...],   # slowest nets with wall/expansions/ok
    }
"""

from __future__ import annotations

import math
from typing import Dict, List, Tuple


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def pooled_ordered_shape(result, res_mm: float) -> Dict[str, float]:
    """Pooled ordered-copper shape over routed nets (joints/kinks included).

    Sums per-net :func:`swoop.score_result_pieces` (ordered ``arc_pieces``,
    grid cells -> mm); kink/radius stats take worst/mean across nets the
    same way the scorer does across branches. Empty when nothing routed.
    """
    from .swoop import score_result_pieces

    agg = {
        "n_seg": 0.0, "n_arc": 0.0, "n_joints": 0.0, "sharp_joints": 0.0,
        "via_jogs": 0.0,
        "max_kink_deg": 0.0, "max_arc_kink_deg": 0.0, "max_via_jog_deg": 0.0,
        "min_radius_mm": math.inf, "mean_radius_mm": 0.0,
        "mean_radius_clipped_mm": 0.0, "n_clipped_radii": 0.0,
        "arc_fraction": 0.0, "wire_mm": 0.0, "n_nets": 0,
    }
    radii_sum = 0.0
    radii_n = 0
    clipped_sum = 0.0
    clipped_n = 0
    arc_wire = 0.0
    routes = dict(getattr(result, "net_routes", None) or {})
    for name, rr in routes.items():
        if not (getattr(rr, "success", False) and getattr(rr, "path", None)):
            continue
        s = _safe(lambda: score_result_pieces(rr, res_mm), None)
        if not s:
            continue
        agg["n_nets"] += 1
        for k in ("n_seg", "n_arc", "n_joints", "sharp_joints", "wire_mm",
                  "via_jogs", "n_clipped_radii"):
            agg[k] += float(s.get(k, 0.0) or 0.0)
        agg["max_kink_deg"] = max(agg["max_kink_deg"],
                                  float(s.get("max_kink_deg", 0.0) or 0.0))
        agg["max_arc_kink_deg"] = max(agg["max_arc_kink_deg"],
                                      float(s.get("max_arc_kink_deg", 0.0) or 0.0))
        agg["max_via_jog_deg"] = max(agg["max_via_jog_deg"],
                                     float(s.get("max_via_jog_deg", 0.0) or 0.0))
        _mn = float(s.get("min_radius_mm", 0.0) or 0.0)
        if _mn:
            agg["min_radius_mm"] = min(agg["min_radius_mm"], _mn)
        arc_wire += float(s.get("arc_fraction", 0.0) or 0.0) * float(s.get("wire_mm", 0.0) or 0.0)
        if float(s.get("n_arc", 0.0) or 0.0):
            radii_sum += float(s.get("mean_radius_mm", 0.0) or 0.0) * float(s.get("n_arc", 0.0) or 0.0)
            radii_n += float(s.get("n_arc", 0.0) or 0.0)
            kept = float(s.get("n_arc", 0.0) or 0.0) - float(s.get("n_clipped_radii", 0.0) or 0.0)
            clipped_sum += float(s.get("mean_radius_clipped_mm", 0.0) or 0.0) * kept
            clipped_n += kept
    if agg["min_radius_mm"] is math.inf:
        agg["min_radius_mm"] = 0.0
    agg["mean_radius_mm"] = (radii_sum / radii_n) if radii_n else 0.0
    agg["mean_radius_clipped_mm"] = (clipped_sum / clipped_n) if clipped_n else 0.0
    agg["arc_fraction"] = (arc_wire / agg["wire_mm"]) if agg["wire_mm"] else 0.0
    agg["pieces_absent"] = 1.0 if agg["n_nets"] > 0 and (agg["n_seg"] + agg["n_arc"]) == 0 else 0.0
    return agg


def per_net_shape(result, res_mm: float) -> Dict[str, dict]:
    """Per-net ordered shape + wire for routed nets (keyed by net name)."""
    from .swoop import score_result_pieces

    out: Dict[str, dict] = {}
    routes = dict(getattr(result, "net_routes", None) or {})
    stats = dict(getattr(result, "net_stats", None) or {})
    for name, rr in routes.items():
        if not (getattr(rr, "success", False) and getattr(rr, "path", None)):
            continue
        s = _safe(lambda: score_result_pieces(rr, res_mm), {})
        st = stats.get(name, {}) if isinstance(stats, dict) else {}
        out[name] = {
            "wire_mm": round(float(getattr(rr, "wire_mm", 0.0) or 0.0), 4),
            "shape": {k: (round(float(v), 4) if isinstance(v, (int, float))
                             and v == v and abs(v) != math.inf else 0.0)
                      for k, v in (s or {}).items()},
            "wall_s": round(float(st.get("wall_s", 0.0) or 0.0), 4),
            "expansions": int(st.get("expansions", 0) or 0),
        }
    return out


def _veto_histogram(vetoed: List[dict]) -> Dict[str, int]:
    hist: Dict[str, int] = {}
    for v in vetoed or []:
        try:
            stage = str((v or {}).get("stage", "unknown")).split(":")[0]
        except Exception:
            stage = "unknown"
        hist[stage] = hist.get(stage, 0) + 1
    return hist


def stage_features(result) -> Dict[str, dict]:
    """Stage-report features: pair / reflow / hot_retry (+ veto histograms)."""
    pair = getattr(result, "pair_report", None) or {}
    reflow = getattr(result, "reflow_report", None) or {}
    hot = getattr(result, "hot_retry_report", None) or {}
    viajog = getattr(result, "viajog_report", None) or {}
    rivers = getattr(result, "river_report", None) or {}
    lift = getattr(result, "lift_report", None) or {}
    polish = getattr(result, "polish_harness_report", None) or {}
    try:
        pair_pairs = list(pair.get("pairs", []) or [])
    except Exception:
        pair_pairs = []
    try:
        pair_vetoed = list(pair.get("vetoed", []) or [])
    except Exception:
        pair_vetoed = []
    try:
        reflow_nets = dict(reflow.get("nets", {}) or {})
    except Exception:
        reflow_nets = {}
    try:
        hot_nets = dict(hot.get("nets", {}) or {})
    except Exception:
        hot_nets = {}
    reflow_status = {"reflowed": 0, "kept": 0, "reverted": 0, "skipped": 0}
    for r in reflow_nets.values():
        try:
            reflow_status[str((r or {}).get("status", "skipped"))] += 1
        except (KeyError, TypeError):
            reflow_status["skipped"] += 1
    hot_status: Dict[str, int] = {}
    for r in hot_nets.values():
        try:
            s = str((r or {}).get("status", "skipped"))
        except Exception:
            s = "skipped"
        hot_status[s] = hot_status.get(s, 0) + 1
    try:
        viajog_nets = dict(viajog.get("nets", {}) or {})
    except Exception:
        viajog_nets = {}
    viajog_status: Dict[str, int] = {}
    for r in viajog_nets.values():
        try:
            s = str((r or {}).get("status", "skipped"))
        except Exception:
            s = "skipped"
        viajog_status[s] = viajog_status.get(s, 0) + 1
    try:
        river_vetoed = list(rivers.get("vetoed", []) or [])
    except Exception:
        river_vetoed = []
    try:
        river_windows = list(rivers.get("windows", []) or [])
    except Exception:
        river_windows = []
    try:
        lift_vetoed = list(lift.get("vetoed", []) or [])
    except Exception:
        lift_vetoed = []
    try:
        lift_joints = list(lift.get("joints", []) or [])
    except Exception:
        lift_joints = []
    try:
        polish_nets = dict(polish.get("nets", {}) or {})
    except Exception:
        polish_nets = {}
    polish_status: Dict[str, int] = {}
    for r in polish_nets.values():
        try:
            s = str((r or {}).get("status", "skipped"))
        except Exception:
            s = "skipped"
        polish_status[s] = polish_status.get(s, 0) + 1
    return {
        "pair": {
            "joined": int(pair.get("joined", 0) or 0),
            "skipped": int(pair.get("skipped", 0) or 0),
            "wire_delta_mm": float(pair.get("wire_delta_mm", 0.0) or 0.0),
            "n_pairs": len(pair_pairs),
            "n_vetoed": len(pair_vetoed),
            "veto_histogram": _veto_histogram(pair_vetoed),
            "pairs": pair_pairs,
            "vetoed": pair_vetoed,
        },
        "reflow": {
            "reflowed": int(reflow.get("reflowed", 0) or 0),
            "wire_delta_mm": float(reflow.get("wire_delta_mm", 0.0) or 0.0),
            "sharps_removed": int(reflow.get("sharps_removed", 0) or 0),
            "status_histogram": reflow_status,
            "nets": reflow_nets,
        },
        "hot_retry": {
            "todo": list(hot.get("todo", []) or []),
            "changed": list(hot.get("changed", []) or []),
            "rescued": int(hot.get("rescued", 0) or 0),
            "status_histogram": hot_status,
            "nets": hot_nets,
        },
        "viajog": {
            "fixed": int(viajog.get("fixed", 0) or 0),
            "wire_delta_mm": float(viajog.get("wire_delta_mm", 0.0) or 0.0),
            "jogs_removed": int(viajog.get("jogs_removed", 0) or 0),
            "status_histogram": viajog_status,
            "nets": viajog_nets,
            "vetoed": list(viajog.get("vetoed", []) or []),
        },
        "rivers": {
            "fixed": int(rivers.get("fixed", 0) or 0),
            "wire_delta_mm": float(rivers.get("wire_delta_mm", 0.0) or 0.0),
            "n_windows": len(river_windows),
            "n_vetoed": len(river_vetoed),
            "veto_histogram": _veto_histogram(river_vetoed),
            "windows": river_windows,
            "vetoed": river_vetoed,
        },
        "lift": {
            "fixed": int(lift.get("fixed", 0) or 0),
            "wire_delta_mm": float(lift.get("wire_delta_mm", 0.0) or 0.0),
            "sharps_removed": int(lift.get("sharps_removed", 0) or 0),
            "n_joints": len(lift_joints),
            "n_vetoed": len(lift_vetoed),
            "veto_histogram": _veto_histogram(lift_vetoed),
            "joints": lift_joints,
            "vetoed": lift_vetoed,
        },
        "polish": {
            "polished": int(polish.get("polished", 0) or 0),
            "kept": int(polish.get("kept", 0) or 0),
            "reverted": int(polish.get("reverted", 0) or 0),
            "skipped": int(polish.get("skipped", 0) or 0),
            "wire_saved_mm": float(polish.get("wire_saved_mm", 0.0) or 0.0),
            "effort": polish.get("effort"),
            "status_histogram": polish_status,
            "nets": polish_nets,
        },
    }


def collect_features(result, net_names, wall_s: float,
                     res_mm: float = 0.1) -> Dict[str, dict]:
    """Full raw feature record for one route attempt (JSON-safe)."""
    from ..board_model import board_model
    from .swoop import score_tracks_arcs

    timings = {
        k: round(float(v), 4)
        for k, v in (getattr(result, "timings", None) or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
        and v == v and abs(v) != math.inf
    }
    try:
        res_mm = float(res_mm or 0.1)
    except Exception:
        res_mm = 0.1

    def _unordered():
        try:
            if result.pcb_tree is None:
                return {}
            wanted = set(net_names)
            back = board_model(result.pcb_tree)
            tracks = [t for t in back.tracks if t.net_name in wanted]
            arcs = [a for a in back.arcs if a.net_name in wanted]
            if not tracks and not arcs:
                return {}
            return score_tracks_arcs(tracks, arcs)
        except Exception:
            return {}

    shape_unordered = _safe(_unordered, {})
    shape_ordered = _safe(lambda: pooled_ordered_shape(result, res_mm), {})
    shape_per_net = _safe(lambda: per_net_shape(result, res_mm), {})
    stages = _safe(lambda: stage_features(result), {})
    top = sorted(
        (getattr(result, "net_stats", None) or {}).items(),
        key=lambda kv: (kv[1] or {}).get("wall_s", 0.0) if isinstance(kv[1], dict) else 0.0,
        reverse=True,
    )[:10]
    counts = {
        "wall_s": round(float(wall_s or 0.0), 3),
        "nets_routed": int(getattr(result, "nets_routed", 0) or 0),
        "nets_failed": int(getattr(result, "nets_failed", 0) or 0),
        "expansions": int(getattr(result, "expansions", 0) or 0),
        "tracks_added": int(getattr(result, "tracks_added", 0) or 0),
        "vias_added": int(getattr(result, "vias_added", 0) or 0),
        "arcs_added": int(getattr(result, "arcs_added", 0) or 0),
        "total_wire_mm": round(float(getattr(result, "total_wire_mm", 0.0) or 0.0), 3),
        "stitch_vias_added": int(getattr(result, "stitch_vias_added", 0) or 0),
        "astar_ms_per_kexp": (
            round(1000.0 * (getattr(result, "timings", None) or {}).get("astar_s", 0.0)
                  / max(int(getattr(result, "expansions", 0) or 0), 1), 3)
            if int(getattr(result, "expansions", 0) or 0) else None
        ),
    }
    failed = {
        "failed_reasons": dict(getattr(result, "failed_reasons", None) or {}),
        "unrouted": sorted(set(net_names or []) - {
            n for n, rr in (getattr(result, "net_routes", None) or {}).items()
            if getattr(rr, "success", False)}),
    }
    return {
        "counts": counts,
        "shape_unordered": shape_unordered,
        "shape_ordered": shape_ordered,
        "shape_per_net": shape_per_net,
        "stages": stages,
        "timings": timings,
        "failed": failed,
        "top_nets": [
            {"net": n,
             "wall_s": round(float((s or {}).get("wall_s", 0.0) or 0.0), 3),
             "expansions": int((s or {}).get("expansions", 0) or 0),
             "ok": bool((s or {}).get("ok", False))}
            for n, s in top if isinstance(s, dict)
        ],
    }


def default_score(features: Dict[str, dict], baseline: Dict[str, dict],
                  weights: Dict[str, float] | None = None,
                  veto: bool = False) -> Tuple[float, dict]:
    """Default weighted score of a feature record vs baseline (post-hoc).

    All inputs are raw saved dimensions; re-weighting never re-routes.
    Returns ``(score, parts)`` with per-term contributions. Wall-time is
    reported in parts but excluded from the total; rescued nets earn a
    fixed bounty via parts["routed"].
    Lost nets are PRICED (``routed_bounty`` per net, negative), not
    disqualifying — ratified 2026-11-24 (weight review: the veto buried
    the best-shaped s1 final; routability is the purpose, priced
    accordingly). ``veto=True`` restores the legacy hard gate (-inf on
    any routed loss) for analysis/back-comparison only.
    """
    # Ratified weights (weight review 2026-11-24; single set, all boards):
    # sharps 10 / via_jogs 10 — HELD by judgment (beautification progress
    #   toward room for congested nets). Eye-conformant would be ~0.1;
    #   P3/P4/P5 contradict at any positive value — RECORDED RESIDUALS.
    # radius 2 / arcs 2 — eye-conformant (arcs inside [0, 2.5]; radius
    #   unpinned but harmless). Curvature carries eye judgment.
    # wire 30 (2% free) — UNJUDGED guardrail: nothing ever spends enough
    #   for the price to matter (caps do the work); it only charges
    #   future wire-spending avenues.
    # routed_bounty 50 — PURPOSE-DRIVEN (room for congested nets is the
    #   job; a rescued net outweighs shape noise). Eye votes cap it at
    #   ~1-20 (P3 breaks above ~1.1) — RECORDED CONTRADICTION: P3 filed
    #   vote accepted as noise; purpose holds.
    w = {"sharps": 10.0, "radius": 2.0, "arcs": 2.0,
         "wire": 30.0, "time": 5.0, "via_jogs": 10.0, "pieces_absent": 5.0,
         "routed_bounty": 50.0,
         "wire_free": 0.02, "time_slack": 0.10}
    if weights:
        w.update({k: float(v) for k, v in weights.items()
                  if k in w})
    f, b = features, baseline
    f_ord, b_ord = f.get("shape_ordered", {}), b.get("shape_ordered", {})
    f_c, b_c = f.get("counts", {}), b.get("counts", {})
    sharps = float(b_ord.get("sharp_joints", 0.0) or 0.0) - float(f_ord.get("sharp_joints", 0.0) or 0.0)
    via_jogs = float(b_ord.get("via_jogs", 0.0) or 0.0) - float(f_ord.get("via_jogs", 0.0) or 0.0)
    # Prefer the clipped mean when both sides recorded it (old JSON rows
    # predate the clip and fall back to the raw mean).
    if "mean_radius_clipped_mm" in f_ord and "mean_radius_clipped_mm" in b_ord:
        radius = float(f_ord.get("mean_radius_clipped_mm", 0.0) or 0.0) - float(b_ord.get("mean_radius_clipped_mm", 0.0) or 0.0)
    else:
        radius = float(f_ord.get("mean_radius_mm", 0.0) or 0.0) - float(b_ord.get("mean_radius_mm", 0.0) or 0.0)
    # Fall back to the unordered ruler when ordered pieces are unavailable.
    if not f_ord.get("n_nets") and not b_ord.get("n_nets"):
        f_u, b_u = f.get("shape_unordered", {}), b.get("shape_unordered", {})
        if "mean_radius_clipped_mm" in f_u and "mean_radius_clipped_mm" in b_u:
            radius = float(f_u.get("mean_radius_clipped_mm", 0.0) or 0.0) - float(b_u.get("mean_radius_clipped_mm", 0.0) or 0.0)
        else:
            radius = float(f_u.get("mean_radius_mm", 0.0) or 0.0) - float(b_u.get("mean_radius_mm", 0.0) or 0.0)
    arcs = float(f_c.get("arcs_added", 0) or 0) - float(b_c.get("arcs_added", 0) or 0)
    bw = float(b_c.get("total_wire_mm", 0.0) or 0.0) or 1.0
    wire_excess = max(0.0, (float(f_c.get("total_wire_mm", 0.0) or 0.0) - bw) / bw - w["wire_free"])
    btw = float(b_c.get("wall_s", 1.0) or 1.0) or 1.0
    time_excess = max(0.0, (float(f_c.get("wall_s", 0.0) or 0.0) - btw) / btw - w["time_slack"])
    routed_delta = int(f_c.get("nets_routed", 0) or 0) - int(b_c.get("nets_routed", 0) or 0)
    if veto and (routed_delta < 0 or len((f.get("failed") or {}).get("failed_reasons", {})) > len((b.get("failed") or {}).get("failed_reasons", {}))):
        return (float("-inf"), {"rejected": "routability",
                                "routed_delta": routed_delta})
    parts = {
        "sharps": w["sharps"] * sharps,
        "via_jogs": w["via_jogs"] * via_jogs,
        "radius": w["radius"] * radius,
        "arcs": w["arcs"] * arcs,
        "wire": -w["wire"] * wire_excess,
        # Wall-time is a harness cost, not board quality: reported here
        # for the leaderboard print but excluded from the total.
        "time": -w["time"] * time_excess,
        "routed_delta": routed_delta,
        # A rescued net is worth five sharps: routability outranks shape
        # noise but not a genuine reflow-grade win. Lost nets are priced
        # symmetrically (softened veto, ratified 2026-11-24).
        "routed": w["routed_bounty"] * routed_delta,
    }
    # Arcs-absent guard: a route with no scored pieces (e.g. smoothing
    # below the arc-engagement effort) reports zero sharps AND zero
    # via-jogs, which is missing information, not perfection. Zero any
    # fake shape-count gains and charge the missing-curvature penalty
    # instead (real deficits in arcs/radius still count).
    if f_ord.get("pieces_absent") and not b_ord.get("pieces_absent"):
        parts["sharps"] = min(parts["sharps"], 0.0)
        parts["via_jogs"] = min(parts["via_jogs"], 0.0)
        parts["pieces_absent"] = -w["pieces_absent"]
    # NOTE: parts["time"] is informational only (see above); the total
    # sums quality terms plus the routability bounty.
    return (parts["sharps"] + parts["via_jogs"] + parts["radius"] + parts["arcs"] + parts["wire"] + parts["routed"] + parts.get("pieces_absent", 0.0), parts)


# Gallery preset: every museum avenue on at once with taste gates
# relaxed so alternative final products get *seen* instead of vetoed.
# Wire caps go to 1.50 (audio boards don't care about +50% copper),
# sharp/uniformity bars loosen to let kink-buying trades through.
# Hard gates never relax: fitted-pieces clearance and routed-count
# parity are correctness, not taste. Shared by benchmark_routing.py
# (--gallery) and scripts/sweep_params.py ("gallery" candidate) so
# the preset is one definition, not two drifting copies.
GALLERY_PRESET = {
    "spline_pass": True,
    "spline_iters": 16,
    "smooth_effort": 3.0,
    "arc_keep_min_radius_mm": 0.5,
    "arc_max_radius_mm": 25.4,
    "pair_join_max": 8,
    "pair_wire_tolerance": 1.50,
    "polish_wire_tolerance": 1.50,
    "pair_uniform_tol_mm": 1.00,
    "pair_max_sharp_gain": 2,
    "reflow_max_nets": 8,
    "reflow_wire_tolerance": 1.50,
    "reflow_mean_hold": 0.90,
    "hot_retry_max": 4,
    "hot_retry_wire_tolerance": 1.50,
    "g1_sweeps": True,
    "g1_max_wire_factor": 2.0,
    "g1_max_wire_extra_cells": 60.0,
    "sweep_chain_span": 4,
    "sweep_chain_max_deg": 15.0,
    "octilinear_snap": True,
    "snap_max_wire_growth": 1.50,
    "snap_max_drift_cells": 4.0,
    "splfit_span_edges": 4,
    "viajog_max_nets": 8,
    "viajog_wire_tolerance": 1.50,
    "river_max_windows": 8,
    "river_wire_tolerance": 1.50,
    "river_uniform_tol_mm": 1.00,
    "river_max_sharp_gain": 2,
    "lift_max_joints": 8,
    "lift_dist_mm": 2.0,
    "lift_wire_tolerance": 1.50,
}


def gallery_score(features: Dict[str, dict],
                  baseline: Dict[str, dict]) -> Tuple[float, dict]:
    """Shape-only re-rank of a feature record vs baseline (post-hoc).

    Same machinery as ``default_score`` with the wire term zeroed:
    the gallery preset authorizes +50% copper, so charging wire
    would bury every alternative final for spending what it was
    given. Wire stays visible in parts (``wire_mm``/deltas are still
    recorded) — it just doesn't vote. Routed-count parity is priced,
    not vetoed (softened veto follows the default scheme).
    """
    return default_score(features, baseline, weights={"wire": 0.0})
