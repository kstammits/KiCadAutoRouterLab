"""Routing re-route benchmark: full route vs move-footprint + re-route.

Measures where wall-time goes when a footprint moves and affected nets
must be re-routed (the practical re-route loop).

Usage:
    .venv/bin/python scripts/benchmark_routing.py \
        --board both --mode both --repeat 2 --out docs/benchmarks/routing_YYYY-MM-DD.json

Bench preset (bounded, deterministic): route_nets single pass
(trial-0 cost, the unit re-route pays), run_drc=False,
refill_zones=False, retry_stages N/A (route_with_retry not used),
max_attempts_per_net=1. Stitch stays ON (finish_routes cost is real).
Numba warms up on `minimal` before timing so JIT compile is excluded.
"""
from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import sys
import time
from datetime import date
from pathlib import Path
from statistics import median

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model.query import apply_deltas  # noqa: E402
from kicad_autorouter.io import nudge_footprint_by_uuid  # noqa: E402
from kicad_autorouter.routing.pipeline import RoutingParams, route_nets  # noqa: E402
from kicad_autorouter.routing.swoop import score_tracks_arcs  # noqa: E402
from kicad_autorouter.sexpr import parse_file  # noqa: E402
from kicad_autorouter.svg_render import render_board_svg  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
BOARDS = {
    "tube111": FIXTURES / "tube111.kicad_pcb",
    "dccf": FIXTURES / "DCCF.sved.kicad_pcb",
}

TIMING_KEYS = (
    "grid_build_s", "occupancy_s", "pour_s", "astar_s",
    "smooth_s", "smooth_pull_s", "smooth_fit_s", "smooth_verify_s",
    "smooth_verify_build_s", "route_s", "total_s",
)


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


def pick_moved_footprint(model):
    """Footprint touching the most distinct nets (unlocked, has uuid)."""
    best, best_nets = None, set()
    for fp in model.footprints:
        if fp.locked or not fp.uuid:
            continue
        nets = {
            net for net, conns in model.nets.items()
            for c in conns if c.ref == fp.ref
        }
        if len(nets) > len(best_nets):
            best, best_nets = fp, nets
    return best, sorted(best_nets)


def shape_scores(result, net_names) -> dict:
    """Routed-nets copper shape quality (the swoop A/B verdict).

    Pooled over the emitted tracks + arcs of ``net_names`` only: the
    fixtures carry pre-existing hand copper, so unfiltered board-wide
    scoring would drown the autorouter's contribution. Order-independent
    only (emitted lists carry no joint order) — joint/kink stats stay in
    unit + seam tests. Empty when the run routed nothing (pcb_tree None).
    """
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


def summarize(result, wall_s: float, net_names=()) -> dict:
    timings = {
        k: v for k, v in result.timings.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    top = sorted(
        result.net_stats.items(),
        key=lambda kv: kv[1].get("wall_s", 0.0),
        reverse=True,
    )[:10]
    return {
        "wall_s": round(wall_s, 3),
        "nets_routed": result.nets_routed,
        "nets_failed": result.nets_failed,
        "expansions": result.expansions,
        "tracks_added": result.tracks_added,
        "vias_added": result.vias_added,
        "arcs_added": result.arcs_added,
        "total_wire_mm": round(result.total_wire_mm, 3),
        "stitch_vias_added": result.stitch_vias_added,
        "shape": shape_scores(result, net_names),
        "timings": {k: round(float(v), 4) for k, v in timings.items()},
        "astar_ms_per_kexp": (
            round(1000.0 * result.timings.get("astar_s", 0.0)
                  / max(result.expansions, 1) * 1000.0 / 1000.0, 3)
            if result.expansions else None
        ),
        "failed_reasons": dict(result.failed_reasons or {}),
        "top_nets": [
            {"net": n,
             "wall_s": round(s.get("wall_s", 0.0), 3),
             "expansions": s.get("expansions", 0),
             "ok": s.get("ok", False)}
            for n, s in top
        ],
    }


def run_once(model, net_names, params, original_pcb_tree=None) -> tuple[dict, object]:
    t0 = time.perf_counter()
    result, _, _ = route_nets(model, list(net_names), set(), params=params,
                              original_pcb_tree=original_pcb_tree)
    wall = time.perf_counter() - t0
    return summarize(result, wall, net_names), result


def median_runs(model, net_names, params, repeat: int,
               original_pcb_tree=None) -> tuple[dict, object]:
    runs = [run_once(model, net_names, params, original_pcb_tree)
            for _ in range(repeat)]
    walls = sorted(r[0]["wall_s"] for r in runs)
    med = median(walls)
    best_idx = min(range(len(runs)),
                   key=lambda k: abs(runs[k][0]["wall_s"] - med))
    keys: set[str] = set()
    for summary, _ in runs:
        keys.update(summary["timings"])
    med_timings = {
        k: round(median([runs[k][0]["timings"].get(k, 0.0)
                         for k in range(len(runs))]), 4)
        for k in sorted(keys)
    }
    record = {
        "repeat": repeat,
        "wall_s_each": walls,
        "wall_s_median": round(median(walls), 3),
        "representative": runs[best_idx][0],
        "timings_median": med_timings,
        "expansions_median": median([r[0]["expansions"] for r in runs]),
    }
    return record, runs[best_idx][1]


def board_svg(result) -> str:
    """Render the routed board for human A/B eyeballing (empty on failure)."""
    try:
        if result is None or result.pcb_tree is None:
            return ""
        return render_board_svg(board_model(result.pcb_tree))
    except Exception:
        return ""


def warmup() -> None:
    m = board_model(parse_file(FIXTURES / "minimal.kicad_pcb"))
    nets = routable_nets(m)
    if nets:
        route_nets(m, nets[:1], set(), params=bench_params())


def profile_move_reroute(board: str, move_mm: float, top_n: int = 20) -> str:
    model = board_model(parse_file(BOARDS[board]))
    fp, affected = pick_moved_footprint(model)
    moved = apply_deltas(model, {fp.uuid: (move_mm, 0.0, 0.0)})
    nets = [n for n in affected if n in set(routable_nets(moved))]
    pr = cProfile.Profile()
    pr.enable()
    run_once(moved, nets, bench_params())
    pr.disable()
    buf = io.StringIO()
    pstats.Stats(pr, stream=buf).sort_stats("cumulative").print_stats(top_n)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="both",
                    choices=["both", "tube111", "dccf"])
    ap.add_argument("--mode", default="both",
                    choices=["both", "full", "move-reroute"])
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--move-mm", type=float, default=3.0)
    ap.add_argument("--max-nets", type=int, default=0,
                    help="cap full-route net count (0 = all routable)")
    ap.add_argument("--profile", action="store_true",
                    help="cProfile one move-reroute run per board")
    ap.add_argument("--out", default="",
                    help="JSON path (default docs/benchmarks/routing_<date>.json)")
    ap.add_argument("--svg", action=argparse.BooleanOptionalAction, default=True,
                    help="dump representative routed-board SVGs next to the JSON")
    ap.add_argument("--pair", action="store_true",
                    help="pair-joiner: seat the 8 longest parallel spans "
                    "at uniform pitch (params pair_join_max=8)")
    ap.add_argument("--spline", action="store_true",
                    help="enable the Branch-B spline relax pass (A/B vs default)")
    ap.add_argument("--relax", action="store_true",
                    help="relax the pad-entry leg floor (A/B vs default)")
    ap.add_argument("--hot", action="store_true",
                    help="hot-veto preset: looser wire/shape gates so smoothers "
                    "engage (+30-50%% wire, spline on, effort 3.0)")
    ap.add_argument("--hot-retry", type=int, default=0, metavar="N",
                    help="Stage-G room-changed retry: re-smooth up to N vetoed + "
                    "neighbour nets after pair (0 disables)")
    ap.add_argument("--reflow", type=int, default=0, metavar="N",
                    help="shape reflow: re-smooth the N worst-shaped nets "
                    "with roomier fillet rungs (params reflow_max_nets=N)")
    ap.add_argument("--g1", action="store_true",
                    help="G1 sweep pairs: merge consecutive fillets into "
                    "tangent-continuous biarcs (params g1_sweeps=True)")
    ap.add_argument("--chain", type=int, default=0, metavar="N",
                    help="chain sweeps: span clean elbow pairs with one broad "
                    "arc (params sweep_chain_span=N, 0 disables)")
    ap.add_argument("--snap", action="store_true",
                    help="octilinear snap: quantize run headings to 45-degree "
                    "multiples (params octilinear_snap=True)")
    ap.add_argument("--viajog", type=int, default=0, metavar="N",
                    help="via-jog elimination: repair the N worst via-layer "
                    "kinks (touchback splice + 5mm window re-pull, "
                    "params viajog_max_nets=N)")
    ap.add_argument("--rivers", type=int, default=0, metavar="N",
                    help="regional river redraw: redraw the N most "
                    "non-uniform shared entry/exit windows as concentric "
                    "bundles (params river_max_windows=N)")
    ap.add_argument("--splfit", type=int, default=0, metavar="N",
                    help="bend-fit collapser: span clean elbow pairs with "
                    "one broad arc (params splfit_span_edges=N, 0 disables)")
    ap.add_argument("--gallery", action="store_true",
                    help="gallery preset: every museum avenue on at once "
                    "with taste gates relaxed (wire caps 1.50, sharp gains "
                    "up) so alternative final products get seen; clearance "
                    "and routed-count gates stay hard")
    ap.add_argument("--lift", type=int, default=0, metavar="N",
                    help="corner-lift for radius: lift the N worst kinks "
                    "outward, spending wire up to lift_wire_tolerance "
                    "(params lift_max_joints=N)")
    args = ap.parse_args()

    boards = ["tube111", "dccf"] if args.board == "both" else [args.board]
    modes = (["full", "move-reroute"] if args.mode == "both"
             else [args.mode])

    print("warming up numba on minimal...", flush=True)
    warmup()
    params = bench_params()
    if args.pair:
        params.pair_join_max = 8
    if args.spline:
        params.spline_pass = True
        print("spline relax ON (Branch-B A/B)", flush=True)
    if args.relax:
        params.pad_entry_relax = True
        print("pad-entry relax ON (Branch-A A/B)", flush=True)
    if args.reflow:
        params.reflow_max_nets = int(args.reflow)
        print(f"shape reflow ON (Stage-E up to {params.reflow_max_nets} nets)",
              flush=True)
    if args.g1:
        params.g1_sweeps = True
        print("G1 sweep pairs ON (W2 A/B)", flush=True)
    if args.chain:
        params.sweep_chain_span = int(args.chain)
        print(f"chain sweeps ON (span {params.sweep_chain_span})", flush=True)
    if args.snap:
        params.octilinear_snap = True
        print("octilinear snap ON (W1 A/B)", flush=True)
    if args.viajog:
        params.viajog_max_nets = int(args.viajog)
        print(f"via-jog elimination ON (Stage-H up to {params.viajog_max_nets} nets)",
              flush=True)
    if args.rivers:
        params.river_max_windows = int(args.rivers)
        print(f"river redraw ON (Stage-R up to {params.river_max_windows} windows)",
              flush=True)
    if args.splfit:
        params.splfit_span_edges = int(args.splfit)
        print(f"bend-fit collapser ON (span {params.splfit_span_edges})",
              flush=True)
    if args.gallery:
        from kicad_autorouter.routing.sweep import GALLERY_PRESET
        for k, v in GALLERY_PRESET.items():
            setattr(params, k, v)
        print("gallery preset ON (all avenues, wire caps 1.50, taste gates "
              "relaxed; clearance + routed parity stay hard)", flush=True)
    if args.lift:
        params.lift_max_joints = int(args.lift)
        print(f"corner-lift ON (Stage-L up to {params.lift_max_joints} joints)",
              flush=True)
    if args.hot:
        params.pair_wire_tolerance = 1.40
        params.polish_wire_tolerance = 1.30
        params.pair_uniform_tol_mm = 0.50
        params.pair_max_sharp_gain = 1
        params.spline_pass = True
        params.spline_iters = 16
        params.smooth_effort = 3.0
        params.arc_keep_min_radius_mm = 0.5
        params.arc_max_radius_mm = 25.4
        params.reflow_max_nets = 8
        params.reflow_wire_tolerance = 1.40
        params.reflow_mean_hold = 0.90
        params.g1_sweeps = True
        params.g1_max_wire_factor = 2.0
        params.g1_max_wire_extra_cells = 60.0
        params.sweep_chain_span = 4
        params.sweep_chain_max_deg = 15.0
        params.octilinear_snap = True
        params.snap_max_wire_growth = 1.10
        params.snap_max_drift_cells = 4.0
        print("hot-veto preset ON (+30-50% wire, spline, effort 3.0, "
              "reflow+G1+chain+snap revived)", flush=True)
    if args.hot_retry:
        params.hot_retry_max = int(args.hot_retry)
        params.hot_retry_wire_tolerance = 1.40
        print(f"hot retry ON (Stage-G up to {params.hot_retry_max} nets)", flush=True)

    out = (Path(args.out) if args.out else
           REPO / "docs" / "benchmarks" / f"routing_{date.today()}.json")
    out.parent.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    for board in boards:
        model = board_model(parse_file(BOARDS[board]))
        tree = parse_file(BOARDS[board])
        all_nets = routable_nets(model)
        full_nets = (all_nets[:args.max_nets] if args.max_nets else all_nets)
        fp, affected = pick_moved_footprint(model)
        moved = apply_deltas(model, {fp.uuid: (args.move_mm, 0.0, 0.0)})
        moved_tree = nudge_footprint_by_uuid(tree, fp.uuid, args.move_mm, 0.0)
        affected_nets = [n for n in affected
                         if n in set(routable_nets(moved))]
        print(f"{board}: {len(all_nets)} routable nets; "
              f"move {fp.ref} ({fp.uuid[:8]}) by {args.move_mm}mm -> "
              f"{len(affected_nets)} affected nets {affected_nets}",
              flush=True)
        if "full" in modes:
            print(f"  full route x{args.repeat} ...", flush=True)
            full, full_result = median_runs(model, full_nets, params,
                                           args.repeat,
                                           original_pcb_tree=tree)
            full.update({"board": board, "mode": "full",
                         "n_nets": len(full_nets)})
            results.append(full)
            if args.svg:
                dump_svg(out, board, "full", full_result)
            print(f"  full median {full['wall_s_median']}s "
                  f"exp {full['expansions_median']}", flush=True)
        if "move-reroute" in modes:
            print(f"  move-reroute x{args.repeat} ...", flush=True)
            reroute, reroute_result = median_runs(moved, affected_nets,
                                                 params, args.repeat,
                                                 original_pcb_tree=moved_tree)
            reroute.update({"board": board, "mode": "move-reroute",
                            "n_nets": len(affected_nets),
                            "moved_ref": fp.ref,
                            "affected_nets": affected_nets})
            results.append(reroute)
            if args.svg:
                dump_svg(out, board, "move-reroute", reroute_result)
            print(f"  reroute median {reroute['wall_s_median']}s "
                  f"exp {reroute['expansions_median']}", flush=True)
        if args.profile:
            print(f"--- cProfile move-reroute {board} ---")
            print(profile_move_reroute(board, args.move_mm))

    payload = {
        "meta": {
            "params": params.to_dict(),
            "move_mm": args.move_mm,
            "repeat": args.repeat,
            "max_nets": args.max_nets,
        },
        "results": results,
    }
    out.write_text(json.dumps(payload, indent=2))
    print(f"wrote {out}")
    return 0


def dump_svg(out: Path, board: str, mode: str, result) -> None:
    """Write the representative routed-board SVG next to the JSON report."""
    svg = board_svg(result)
    if not svg:
        return
    path = out.parent / f"{out.stem}_{board}_{mode}.svg"
    path.write_text(svg)
    print(f"  wrote {path}")


if __name__ == "__main__":
    raise SystemExit(main())
