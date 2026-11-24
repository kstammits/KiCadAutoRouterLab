"""Parameter sweep: OFAT screen over hot/revival knobs with full feature capture.

Saves every raw feature dimension per attempt so any weighted score is a
post-hoc function over the JSON (see routing/sweep.py::default_score).
Defaults are never changed — each candidate overrides per-run only.

Usage:
    .venv/bin/python scripts/sweep_params.py \
        --board both --max-nets 10 --repeat 1 \
        --out docs/benchmarks/sweep_YYYY-MM-DD.json

Grid (OFAT from the legacy bench baseline + hot-full reference):
  baseline, hot-full, and one-knob variations (effort/keep/radius,
  spline, pair, polish tol, reflow, G1, chain, snap, hot-retry).
Screen on subsets (--max-nets 10, --repeat 1); confirm finalists with
scripts/benchmark_routing.py at full scale.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from statistics import median

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model.model import (  # noqa: E402
    is_ground_net,
    is_power_net,
)
from kicad_autorouter.board_model.query import apply_deltas  # noqa: E402
from kicad_autorouter.io import (  # noqa: E402
    nudge_footprint_by_uuid,
    rip_up_nets,
)
from kicad_autorouter.routing.pipeline import RoutingParams, route_nets  # noqa: E402
from kicad_autorouter.routing.sweep import (  # noqa: E402
    GALLERY_PRESET,
    collect_features,
    default_score,
    gallery_score,
)
from kicad_autorouter.sexpr import parse_file  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
BOARDS = {
    "tube111": FIXTURES / "tube111.kicad_pcb",
    "dccf": FIXTURES / "DCCF.sved.kicad_pcb",
}


def bench_params() -> RoutingParams:
    return RoutingParams(
        run_drc=False,
        refill_zones=False,
        stitch_gnd_vias=True,
        max_attempts_per_net=1,
        max_expansions_per_net=2_000_000,
    )


def routable_nets(model) -> list[str]:
    return [n for n, conns in model.nets.items() if len(conns) >= 2]


def candidates() -> list[tuple[str, dict]]:
    """(name, param-overrides) OFAT list from the legacy baseline."""
    C: list[tuple[str, dict]] = [("baseline", {})]
    C += [
        ("effort_2.5", {"smooth_effort": 2.5}),
        ("effort_3.0", {"smooth_effort": 3.0}),
        ("keep_0.25", {"arc_keep_min_radius_mm": 0.25}),
        ("keep_0.5", {"arc_keep_min_radius_mm": 0.5}),
        ("maxR_25.4", {"arc_max_radius_mm": 25.4}),
        ("keep0.5_maxR25.4", {"arc_keep_min_radius_mm": 0.5,
                              "arc_max_radius_mm": 25.4}),
        ("spline", {"spline_pass": True}),
        ("spline_16", {"spline_pass": True, "spline_iters": 16}),
        ("pair_8", {"pair_join_max": 8}),
        ("pair_tol1.4", {"pair_join_max": 8,
                         "pair_wire_tolerance": 1.40}),
        ("pair_uniform0.5", {"pair_join_max": 8,
                             "pair_uniform_tol_mm": 0.50}),
        ("pair_sharp1", {"pair_join_max": 8, "pair_max_sharp_gain": 1,
                         "pair_uniform_tol_mm": 0.50,
                         "pair_wire_tolerance": 1.40}),
        ("pair_spacing1.5", {"pair_join_max": 8,
                             "pair_spacing_mm": 1.5}),
        ("pair_minlen3", {"pair_join_max": 8,
                          "pair_min_length_mm": 3.0}),
        ("polish_tol1.3", {"polish_wire_tolerance": 1.30}),
        ("reflow_8", {"reflow_max_nets": 8}),
        ("reflow_tol1.4", {"reflow_max_nets": 8,
                           "reflow_wire_tolerance": 1.40}),
        ("reflow_hold0.90", {"reflow_max_nets": 8,
                             "reflow_wire_tolerance": 1.40,
                             "reflow_mean_hold": 0.90}),
        ("g1", {"g1_sweeps": True}),
        ("g1_hotcaps", {"g1_sweeps": True, "g1_max_wire_factor": 2.0,
                        "g1_max_wire_extra_cells": 60.0}),
        ("chain_4", {"sweep_chain_span": 4}),
        ("chain_4_deg15", {"sweep_chain_span": 4,
                           "sweep_chain_max_deg": 15.0}),
        ("snap", {"octilinear_snap": True}),
        ("snap_hotcaps", {"octilinear_snap": True,
                          "snap_max_wire_growth": 1.10,
                          "snap_max_drift_cells": 4.0}),
        ("hot_full", {"pair_wire_tolerance": 1.40,
                      "polish_wire_tolerance": 1.30,
                      "pair_uniform_tol_mm": 0.50,
                      "pair_max_sharp_gain": 1,
                      "spline_pass": True, "spline_iters": 16,
                      "smooth_effort": 3.0,
                      "arc_keep_min_radius_mm": 0.5,
                      "arc_max_radius_mm": 25.4,
                      "pair_join_max": 8,
                      "reflow_max_nets": 8,
                      "reflow_wire_tolerance": 1.40,
                      "reflow_mean_hold": 0.90,
                      "g1_sweeps": True,
                      "g1_max_wire_factor": 2.0,
                      "g1_max_wire_extra_cells": 60.0,
                      "sweep_chain_span": 4,
                      "sweep_chain_max_deg": 15.0,
                      "octilinear_snap": True,
                      "snap_max_wire_growth": 1.10,
                      "snap_max_drift_cells": 4.0}),
        ("hot_retry4", {"hot_retry_max": 4,
                        "hot_retry_wire_tolerance": 1.40}),
        ("refine_0", {"refine_seeds": 0}),
        ("refine_1", {"refine_seeds": 1}),
        ("refine_8", {"refine_seeds": 8}),
        ("seed_1", {"refine_seed": 1}),
        ("seed_2", {"refine_seed": 2}),
        ("noretry", {"retry_stages": False}),
        ("attempts_5", {"max_attempts_per_net": 5}),
        ("grid_007", {"grid_resolution_mm": 0.07}),
        ("grid_015", {"grid_resolution_mm": 0.15}),
        ("nocorridor", {"corridor": False}),
        ("winret1", {"window_retries": 1}),
        ("winret5", {"window_retries": 5}),
        ("fanout03", {"fanout_margin_mm": 0.3}),
        ("pour0", {"pour_severance_weight": 0.0}),
        ("viacost2", {"via_cost_mm": 2.0}),
        ("viacost10", {"via_cost_mm": 10.0}),
        ("heur15", {"heuristic_weight": 1.5}),
        ("heur5", {"heuristic_weight": 5.0}),
        # --- C ladders (dose-response rungs over untried intermediates) ---
        # C1: spline step axis (never swept) x iters knees.
        ("lad_spline_step025", {"spline_pass": True,
                               "spline_step": 0.25}),
        ("lad_spline_step075", {"spline_pass": True,
                               "spline_step": 0.75}),
        ("lad_spline_step100", {"spline_pass": True,
                               "spline_step": 1.0}),
        ("lad_spline_iters2", {"spline_pass": True, "spline_iters": 2}),
        ("lad_spline_iters4", {"spline_pass": True, "spline_iters": 4}),
        ("lad_spline_iters32", {"spline_pass": True, "spline_iters": 32}),
        # C2: reflow acceptance gate (eps never swept; hold/max 2 pts only).
        ("lad_reflow_eps105", {"reflow_max_nets": 8,
                              "reflow_wire_tolerance": 1.40,
                              "reflow_mean_eps": 1.05}),
        ("lad_reflow_eps110", {"reflow_max_nets": 8,
                              "reflow_wire_tolerance": 1.40,
                              "reflow_mean_eps": 1.10}),
        ("lad_reflow_hold095", {"reflow_max_nets": 8,
                               "reflow_wire_tolerance": 1.40,
                               "reflow_mean_hold": 0.95}),
        ("lad_reflow_hold080", {"reflow_max_nets": 8,
                               "reflow_wire_tolerance": 1.40,
                               "reflow_mean_hold": 0.80}),
        ("lad_reflow_max2", {"reflow_max_nets": 2}),
        ("lad_reflow_max4", {"reflow_max_nets": 4}),
        # C3: chain enable threshold (>=3 unlocated) x angular budget.
        ("lad_chain_2", {"sweep_chain_span": 2}),
        ("lad_chain_3", {"sweep_chain_span": 3}),
        ("lad_chain_6", {"sweep_chain_span": 6}),
        ("lad_chain_8", {"sweep_chain_span": 8}),
        ("lad_chain_deg5", {"sweep_chain_span": 4,
                           "sweep_chain_max_deg": 5.0}),
        ("lad_chain_deg25", {"sweep_chain_span": 4,
                            "sweep_chain_max_deg": 25.0}),
        # C4: pair join count x minlen/spacing (only one direction tested).
        ("lad_pair_2", {"pair_join_max": 2}),
        ("lad_pair_4", {"pair_join_max": 4}),
        ("lad_pair_minlen2", {"pair_join_max": 8,
                             "pair_min_length_mm": 2.0}),
        ("lad_pair_minlen8", {"pair_join_max": 8,
                             "pair_min_length_mm": 8.0}),
        ("lad_pair_spacing075", {"pair_join_max": 8,
                                "pair_spacing_mm": 0.75}),
        ("lad_pair_spacing20", {"pair_join_max": 8,
                               "pair_spacing_mm": 2.0}),
        # C5: snap drift upper range (top 75% unsampled) x growth.
        ("lad_snap_drift1", {"octilinear_snap": True,
                            "snap_max_drift_cells": 1.0}),
        ("lad_snap_drift8", {"octilinear_snap": True,
                            "snap_max_drift_cells": 8.0}),
        ("lad_snap_growth105", {"octilinear_snap": True,
                               "snap_max_wire_growth": 1.05}),
        ("lad_snap_growth120", {"octilinear_snap": True,
                               "snap_max_wire_growth": 1.20}),
        # C6: confirmatory singles (saturation/inert points, dose slopes).
        ("lad_g1_factor125", {"g1_sweeps": True,
                             "g1_max_wire_factor": 1.25}),
        ("lad_g1_extra120", {"g1_sweeps": True,
                            "g1_max_wire_extra_cells": 120.0}),
        ("lad_keep_01", {"arc_keep_min_radius_mm": 0.1}),
        ("lad_keep_10", {"arc_keep_min_radius_mm": 1.0}),
        ("lad_effort_10", {"smooth_effort": 1.0}),
        ("lad_effort_15", {"smooth_effort": 1.5}),
        ("lad_pour10", {"pour_severance_weight": 10.0}),
        ("lad_fanout015", {"fanout_margin_mm": 0.15}),
        ("lad_attempts3", {"max_attempts_per_net": 3}),
        ("lad_refine2", {"refine_seeds": 2}),
        ("lad_grid012", {"grid_resolution_mm": 0.12}),
        ("lad_grid020", {"grid_resolution_mm": 0.20}),
        ("lad_wingrowth15", {"window_growth": 1.5}),
        ("lad_wingrowth30", {"window_growth": 3.0}),
        ("lad_margin16", {"window_margin_cells": 16}),
        ("lad_margin64", {"window_margin_cells": 64}),
        ("lad_polish15", {"polish_wire_tolerance": 1.50}),
        ("lad_retry2", {"hot_retry_max": 2,
                       "hot_retry_wire_tolerance": 1.40}),
        # --- A1 bend-fit mini-grid (window-scale tangent fillets) ---
        ("splfit_4", {"splfit_span_edges": 4}),
        ("splfit_8", {"splfit_span_edges": 8}),
        ("splfit_deg25", {"splfit_span_edges": 4,
                         "splfit_max_deg": 25.0}),
        ("splfit_tight", {"splfit_span_edges": 8,
                         "splfit_max_wire_factor": 1.2,
                         "splfit_max_wire_extra_cells": 10.0}),
        # A1 in the richest context: hot_full + bend-fit.
        ("hot_splfit", {"pair_wire_tolerance": 1.40,
                       "polish_wire_tolerance": 1.30,
                       "pair_uniform_tol_mm": 0.50,
                       "pair_max_sharp_gain": 1,
                       "spline_pass": True, "spline_iters": 16,
                       "smooth_effort": 3.0,
                       "arc_keep_min_radius_mm": 0.5,
                       "arc_max_radius_mm": 25.4,
                       "pair_join_max": 8,
                       "reflow_max_nets": 8,
                       "reflow_wire_tolerance": 1.40,
                       "reflow_mean_hold": 0.90,
                       "g1_sweeps": True,
                       "g1_max_wire_factor": 2.0,
                       "g1_max_wire_extra_cells": 60.0,
                       "sweep_chain_span": 4,
                       "sweep_chain_max_deg": 15.0,
                       "octilinear_snap": True,
                       "snap_max_wire_growth": 1.10,
                       "snap_max_drift_cells": 4.0,
                       "splfit_span_edges": 8}),
        # --- H: via-jog elimination mini-grid (touchback splice + 5mm
        # window re-pull, gated) ---
        # A6: keep x maxR cross (untested quadrant) + radius ladder ends.
        ("keep0.75", {"arc_keep_min_radius_mm": 0.75}),
        ("keep1.5", {"arc_keep_min_radius_mm": 1.5}),
        ("maxR15", {"arc_max_radius_mm": 15.0}),
        ("maxR40", {"arc_max_radius_mm": 40.0}),
        ("keep0.75_maxR25.4", {"arc_keep_min_radius_mm": 0.75,
                              "arc_max_radius_mm": 25.4}),
        ("keep1.0_maxR25.4", {"arc_keep_min_radius_mm": 1.0,
                             "arc_max_radius_mm": 25.4}),
        ("viajog_4", {"viajog_max_nets": 4}),
        ("viajog_8", {"viajog_max_nets": 8}),
        ("viajog_deg45", {"viajog_max_nets": 8,
                         "viajog_min_deg": 45.0}),
        ("viajog_win10", {"viajog_max_nets": 8,
                         "viajog_window_mm": 10.0}),
        ("viajog_hotcombo", {"pair_wire_tolerance": 1.40,
                            "polish_wire_tolerance": 1.30,
                            "pair_uniform_tol_mm": 0.50,
                            "pair_max_sharp_gain": 1,
                            "spline_pass": True, "spline_iters": 16,
                            "smooth_effort": 3.0,
                            "arc_keep_min_radius_mm": 0.5,
                            "arc_max_radius_mm": 25.4,
                            "pair_join_max": 8,
                            "reflow_max_nets": 8,
                            "reflow_wire_tolerance": 1.40,
                            "reflow_mean_hold": 0.90,
                            "g1_sweeps": True,
                            "g1_max_wire_factor": 2.0,
                            "g1_max_wire_extra_cells": 60.0,
                            "sweep_chain_span": 4,
                            "sweep_chain_max_deg": 15.0,
                            "octilinear_snap": True,
                            "snap_max_wire_growth": 1.10,
                            "snap_max_drift_cells": 4.0,
                            "viajog_max_nets": 8}),
        ("river_4", {"river_max_windows": 4}),
        ("river_8", {"river_max_windows": 8}),
        ("river_win10", {"river_max_windows": 8,
                         "river_window_mm": 10.0}),
        ("river_tight", {"river_max_windows": 8,
                         "river_entry_tol_mm": 1.0}),
        ("river_sharp1", {"river_max_windows": 8,
                          "river_max_sharp_gain": 1}),
        ("gallery", dict(GALLERY_PRESET)),
        ("gallery_m_spline", dict(GALLERY_PRESET, spline_pass=False)),
        ("gallery_m_snap", dict(GALLERY_PRESET, octilinear_snap=False)),
        ("gallery_m_chain", dict(GALLERY_PRESET, sweep_chain_span=0)),
        ("gallery_m_g1", dict(GALLERY_PRESET, g1_sweeps=False)),
        ("gallery_m_splfit", dict(GALLERY_PRESET, splfit_span_edges=0)),
        ("gallery_m_effort", dict(GALLERY_PRESET, smooth_effort=2.0)),
        # Second-order: spline add-backs onto gallery-minus-spline.
        ("gal_spl_only", {"spline_pass": True, "spline_iters": 16,
                          "smooth_effort": 3.0}),
        ("gal_spl_caps", {"spline_pass": True, "spline_iters": 16,
                          "smooth_effort": 3.0,
                          "pair_wire_tolerance": 1.50,
                          "polish_wire_tolerance": 1.50,
                          "reflow_wire_tolerance": 1.50,
                          "viajog_wire_tolerance": 1.50,
                          "river_wire_tolerance": 1.50}),
        ("gal_spl_snap", {"spline_pass": True, "spline_iters": 16,
                          "smooth_effort": 3.0,
                          "octilinear_snap": True}),
        ("gal_spl_pair", {"spline_pass": True, "spline_iters": 16,
                          "smooth_effort": 3.0,
                          "pair_join_max": 8,
                          "pair_wire_tolerance": 1.50,
                          "pair_uniform_tol_mm": 1.00,
                          "pair_max_sharp_gain": 2}),
        ("gal_spl_reflow", {"spline_pass": True, "spline_iters": 16,
                            "smooth_effort": 3.0,
                            "reflow_max_nets": 8,
                            "reflow_wire_tolerance": 1.50}),
        ("lift_4", {"lift_max_joints": 4}),
        ("lift_8", {"lift_max_joints": 8}),
        ("lift_far", {"lift_max_joints": 8, "lift_dist_mm": 4.0}),
    ]
    return C


def warmup() -> None:
    m = board_model(parse_file(FIXTURES / "minimal.kicad_pcb"))
    nets = routable_nets(m)
    if nets:
        route_nets(m, nets[:1], set(), params=bench_params())


def pick_moved_footprint(model):
    """Footprint touching the most distinct nets (unlocked, has uuid)."""
    best, best_nets = None, set()
    for fp in model.footprints:
        if fp.locked or not fp.uuid:
            continue
        nets = {net for net, conns in model.nets.items()
                for c in conns if c.ref == fp.ref}
        if len(nets) > len(best_nets):
            best, best_nets = fp, nets
    return best


def apply_polish(result, routing_grid, params, effort: float):
    """Harness-level auto-polish: re-smooth at effort, splice winners back.

    Mirrors server auto-polish (keep-if-better, rip-up + apply). Never
    fails the route. Returns the (possibly new) result.
    """
    from dataclasses import replace

    from kicad_autorouter.routing.output import (  # noqa: E402
        apply_routes_to_tree,
        routes_to_tracks_vias,
    )
    from kicad_autorouter.routing.polish import polish_routes  # noqa: E402
    from kicad_autorouter.routing.stage_grid import (  # noqa: E402
        _tht_sites_by_net,
    )

    stored = dict(getattr(result, "net_routes", None) or {})
    widths = dict(getattr(result, "width_map", None) or {})
    todo = [n for n in stored if isinstance(n, str) and n]
    if not todo or getattr(result, "pcb_tree", None) is None:
        return result
    copper_model = board_model(result.pcb_tree)
    new_results, report = polish_routes(stored, widths, copper_model,
                                        routing_grid, params, todo,
                                        effort=effort)
    harness_report = dict(report)
    changed = sorted(n for n in todo
                     if new_results.get(n) is not None
                     and new_results.get(n) is not stored.get(n))
    if not changed:
        try:
            result.polish_harness_report = harness_report  # type: ignore[attr-defined]
        except Exception:
            pass
        return result
    common = dict(
        net_class_widths=widths,
        default_width_mm=params.track_width_mm,
        power_width_mm=params.power_width_mm,
        via_size_mm=params.via_size_mm,
        via_drill_mm=params.via_drill_mm,
        tht_sites=_tht_sites_by_net(copper_model, routing_grid),
        extra_power=(),
    )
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
        pcb_tree=tree,
        net_routes={**stored, **{n: new_results[n] for n in changed}},
    )
    try:
        out.polish_harness_report = harness_report  # type: ignore[attr-defined]
        for _attr in ("pair_report", "reflow_report", "hot_retry_report"):
            if hasattr(result, _attr):
                setattr(out, _attr, getattr(result, _attr))
    except Exception:
        pass
    return out


def run_candidate(model, net_names, base: RoutingParams, overrides: dict,
                  repeat: int, original_pcb_tree=None, *,
                  use_retry: bool = False, polish_effort: float = 0.0,
                  attempts: int = 1) -> dict:
    runs = []
    for _ in range(repeat):
        merged = dict(base.to_dict())
        merged.update(overrides or {})
        if attempts != 1:
            merged["max_attempts_per_net"] = attempts
        params = RoutingParams.from_dict(merged)
        t0 = time.perf_counter()
        path = "direct"
        if use_retry:
            from kicad_autorouter.routing.retry import (  # noqa: E402
                route_with_retry,
            )
            result, _ = route_with_retry(
                model, original_pcb_tree, list(net_names), set(),
                params)
            grid = None
            path = "retry"
        else:
            result, _, grid = route_nets(
                model, list(net_names), set(), params=params,
                original_pcb_tree=original_pcb_tree)
        if polish_effort and not use_retry:
            result = apply_polish(result, grid, params, polish_effort)
            path = f"direct+polish{polish_effort:g}"
        wall = time.perf_counter() - t0
        try:
            res_mm = float(getattr(grid, "resolution_mm", 0.0) or 0.0) or 0.0
        except Exception:
            res_mm = 0.0
        if not res_mm:
            try:
                res_mm = float(params.grid_resolution_mm or 0.1)
            except Exception:
                res_mm = 0.1
        feats = collect_features(result, net_names, wall, res_mm=res_mm)
        runs.append({"features": feats, "params": params.to_dict(),
                     "path": path})
    first_path = runs[0]["path"] if runs else "direct"
    walls = sorted(r["features"]["counts"]["wall_s"] for r in runs)
    med = median(walls)
    best_idx = min(range(len(runs)),
                   key=lambda k: abs(runs[k]["features"]["counts"]["wall_s"] - med))
    rep = runs[best_idx]["features"]
    keys: set[str] = set()
    for r in runs:
        keys.update(r["features"]["timings"])
    return {
        "repeat": repeat,
        "path": first_path,
        "wall_s_each": walls,
        "wall_s_median": round(med, 3),
        "representative": rep,
        "repeats": [r["features"] for r in runs],
        "timings_median": {
            k: round(median([r["features"]["timings"].get(k, 0.0)
                             for r in runs]), 4)
            for k in sorted(keys)
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="both",
                    choices=["both", "tube111", "dccf"])
    ap.add_argument("--max-nets", type=int, default=10)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--only", default="",
                    help="comma-separated candidate name substring filter")
    ap.add_argument("--tube-file", default="",
                    help="override .kicad_pcb for tube111 (e.g. a placed board)")
    ap.add_argument("--dccf-file", default="",
                    help="override .kicad_pcb for dccf (e.g. a placed board)")
    ap.add_argument("--mode", default="full", choices=["full", "move-reroute"],
                    help="full route vs displace-one-footprint + re-route loop")
    ap.add_argument("--move-mm", type=float, default=3.0,
                    help="displacement for move-reroute mode")
    ap.add_argument("--displace-ref", default="",
                    help="footprint ref to displace (default: max-connectivity pick)")
    ap.add_argument("--retry", action="store_true",
                    help="route_with_retry instead of route_nets (order search + repair)")
    ap.add_argument("--polish", type=float, default=0.0, metavar="EFFORT",
                    help="harness auto-polish effort after route (0 disables)")
    ap.add_argument("--attempts", type=int, default=1,
                    help="max_attempts_per_net override (advance-gated)")
    ap.add_argument("--net-filter", default="all",
                    choices=["all", "power", "gnd", "signal"],
                    help="route only one net class (applied before --max-nets slice)")
    ap.add_argument("--out", default="",
                    help="JSON path (default docs/benchmarks/sweep_<date>.json)")
    args = ap.parse_args()

    boards = ["tube111", "dccf"] if args.board == "both" else [args.board]
    board_files = dict(BOARDS)
    if args.tube_file:
        board_files["tube111"] = Path(args.tube_file)
    if args.dccf_file:
        board_files["dccf"] = Path(args.dccf_file)
    cands = candidates()
    if args.only:
        subs = [s.strip() for s in args.only.split(",") if s.strip()]
        cands = [(n, o) for n, o in cands
                 if any(s in n for s in subs)]
        if not cands:
            print("no candidates match --only filter", flush=True)
            return 2

    print("warming up numba on minimal...", flush=True)
    warmup()
    base = bench_params()
    out = (Path(args.out) if args.out else
           REPO / "docs" / "benchmarks" / f"sweep_{date.today()}.json")

    results: list[dict] = []
    baselines: dict = {}
    for board in boards:
        model = board_model(parse_file(board_files[board]))
        tree = parse_file(board_files[board])
        all_nets = routable_nets(model)
        if args.net_filter == "power":
            all_nets = [n for n in all_nets if is_power_net(n)]
        elif args.net_filter == "gnd":
            all_nets = [n for n in all_nets if is_ground_net(n)]
        elif args.net_filter == "signal":
            all_nets = [n for n in all_nets
                        if not is_power_net(n) and not is_ground_net(n)]
        mode_info: dict = {"mode": args.mode}
        if args.mode == "move-reroute":
            if args.displace_ref:
                fp = next((f for f in model.footprints
                           if f.ref == args.displace_ref), None)
                if fp is None:
                    print(f"no footprint {args.displace_ref} on {board}",
                          flush=True)
                    return 2
            else:
                fp = pick_moved_footprint(model)
            model = apply_deltas(model, {fp.uuid: (args.move_mm, 0.0, 0.0)})
            tree = nudge_footprint_by_uuid(tree, fp.uuid, args.move_mm, 0.0)
            affected = sorted({n for n, conns in model.nets.items()
                               for c in conns if c.ref == fp.ref}
                              & set(routable_nets(model)))
            all_nets = [n for n in affected if n in set(all_nets)]
            mode_info.update({"move_mm": args.move_mm, "moved_ref": fp.ref,
                              "affected_nets": affected})
            print(f"{board}: displaced {fp.ref} by {args.move_mm}mm -> "
                  f"{len(affected)} affected nets", flush=True)
        nets = all_nets[:args.max_nets] if args.max_nets else all_nets
        print(f"{board}: {len(all_nets)} routable, screening {len(nets)} "
              f"x {len(cands)} candidates x{args.repeat} "
              f"[mode={args.mode} retry={args.retry} polish={args.polish:g} "
              f"attempts={args.attempts} filter={args.net_filter}]...",
              flush=True)
        for name, overrides in cands:
            t0 = time.perf_counter()
            try:
                rec = run_candidate(model, nets, base, overrides, args.repeat,
                                    original_pcb_tree=tree,
                                    use_retry=args.retry,
                                    polish_effort=args.polish,
                                    attempts=args.attempts)
            except Exception as exc:  # kill rule: record, don't lose the file
                dt = time.perf_counter() - t0
                print(f"  {name:18s} ERROR {type(exc).__name__}: {exc} "
                      f"({dt:.1f}s)", flush=True)
                results.append({"board": board, "candidate": name,
                                "overrides": overrides, "n_nets": len(nets),
                                "path": "retry" if args.retry else "direct",
                                **mode_info, "error": f"{type(exc).__name__}: {exc}",
                                "score_default": None,
                                "score_parts": {"rejected": "error"}})
                continue
            dt = time.perf_counter() - t0
            rep = rec["representative"]
            print(f"  {name:18s} routed {rep['counts']['nets_routed']:3d} "
                  f"arcs {rep['counts']['arcs_added']:3d} "
                  f"wire {rep['counts']['total_wire_mm']:9.1f} "
                  f"sharps {rep['shape_ordered'].get('sharp_joints', 0):.0f} "
                  f"meanR {rep['shape_ordered'].get('mean_radius_mm', 0):.2f} "
                  f"({dt:.1f}s)", flush=True)
            results.append({"board": board, "candidate": name,
                            "overrides": overrides, "n_nets": len(nets),
                            "path": rec.get("path", "direct"),
                            **mode_info, **rec})
        try:
            b = next(r for r in results
                     if r["board"] == board and r["candidate"] == "baseline")
            baselines[board] = b["representative"]
        except StopIteration:
            pass
        for r in results:
            if r["board"] != board or "representative" not in r:
                continue
            if board not in baselines:
                r["score_default"] = None
                r["score_parts"] = {"rejected": "no-baseline"}
                continue
            score, parts = default_score(r["representative"],
                                        baselines[board])
            r["score_default"] = score if score != float("-inf") else None
            r["score_parts"] = {k: (round(v, 3) if isinstance(v, float)
                                    and v == v and abs(v) != float("inf")
                                    else v)
                                for k, v in parts.items()}
            # Gallery re-rank: shape-only (wire authorized, not charged).
            # Post-hoc and recomputable like the default score.
            gscore, gparts = gallery_score(r["representative"],
                                           baselines[board])
            r["score_gallery"] = (gscore
                                  if gscore != float("-inf") else None)
            r["score_gallery_parts"] = {
                k: (round(v, 3) if isinstance(v, float)
                    and v == v and abs(v) != float("inf") else v)
                for k, v in gparts.items()}
    payload = {
        "meta": {
            "created": datetime.now().isoformat(timespec="seconds"),
            "board": args.board,
            "max_nets": args.max_nets,
            "repeat": args.repeat,
            "mode": args.mode,
            "move_mm": args.move_mm,
            "displace_ref": args.displace_ref,
            "retry": args.retry,
            "polish": args.polish,
            "attempts": args.attempts,
            "net_filter": args.net_filter,
            "base_params": base.to_dict(),
            "board_files": {b: str(board_files[b]) for b in boards},
            "objective": "default_score (recomputable; see routing/sweep.py)",
        },
        "baselines": baselines,
        "results": results,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2))
    print(f"wrote {out} ({len(results)} rows)", flush=True)
    # Leaderboard per board by default score.
    for board in boards:
        rows = sorted(
            (r for r in results if r["board"] == board),
            key=lambda r: (r["score_default"] is None,
                           -(r["score_default"] or 0.0)))
        print(f"--- {board} top-5 (default score) ---")
        for r in rows[:5]:
            print(f"  {r['candidate']:18s} score={r['score_default']} "
                  f"parts={r['score_parts']}")
    # Gallery leaderboard: shape-only (wire authorized, not charged).
    for board in boards:
        rows = sorted(
            (r for r in results
             if r["board"] == board and r.get("score_gallery") is not None),
            key=lambda r: -(r["score_gallery"] or 0.0))
        print(f"--- {board} top-5 (gallery score) ---")
        for r in rows[:5]:
            print(f"  {r['candidate']:18s} score={r['score_gallery']} "
                  f"parts={r['score_gallery_parts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
