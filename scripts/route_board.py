"""Route-only CLI: run the shared product flow on a board file.

Same copper the GUI Route button produces (``routing.flow.run_product_flow``:
single trial or staged recovery, grid rebuild, auto-polish), without the
server. Replaces the one-off ``/tmp/exp1_flow.py`` / ``/tmp/regen_tube.py``
scratch scripts.

Usage:
    .venv/bin/python scripts/route_board.py tests/fixtures/tube111.kicad_pcb \\
        --out /tmp/tube_routed.kicad_pcb --seed 1 --jitter-mm 1.0 --drc
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model.model import (  # noqa: E402
    seed_power_nets_from_netclasses,
)
from kicad_autorouter.routing.diagnostics import write_diagnostics  # noqa: E402
from kicad_autorouter.routing.flow import run_product_flow  # noqa: E402
from kicad_autorouter.routing.pipeline import RoutingParams  # noqa: E402
from kicad_autorouter.sexpr import parse_file, to_sexpr  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("board", help=".kicad_pcb input")
    ap.add_argument("--out", default="",
                    help="output board (default <stem>_routed.kicad_pcb)")
    ap.add_argument("--nets", default="",
                    help="comma-separated net subset (default: all routable)")
    ap.add_argument("--no-polish", action="store_true",
                    help="skip auto-polish (route stands)")
    ap.add_argument("--polish-effort", type=float, default=None,
                    help="polish effort override (default: smooth_effort)")
    ap.add_argument("--seed", type=int, default=None,
                    help="refine_seed override")
    ap.add_argument("--smooth-effort", type=float, default=None,
                    help="smooth_effort override")
    ap.add_argument("--no-retry", action="store_true",
                    help="single pass only (retry_stages=False)")
    ap.add_argument("--drc", action="store_true",
                    help="run kicad-cli DRC on the written board")
    ap.add_argument("--no-diagnostics", action="store_true",
                    help="skip the <out>.diagnostics.json sidecar")
    args = ap.parse_args()

    board = Path(args.board)
    out = Path(args.out) if args.out else board.with_name(
        f"{board.stem}_routed.kicad_pcb")
    t0 = time.perf_counter()
    tree = parse_file(board)
    model = board_model(tree)
    extra_power = seed_power_nets_from_netclasses(model)
    if args.nets:
        wanted = {n.strip() for n in args.nets.split(",") if n.strip()}
        net_names = [n for n in model.nets if n in wanted]
    else:
        net_names = [n for n, conns in model.nets.items() if len(conns) >= 2]
    params_dict = RoutingParams().to_dict()
    if args.seed is not None:
        params_dict["refine_seed"] = args.seed
    if args.smooth_effort is not None:
        params_dict["smooth_effort"] = args.smooth_effort
    if args.no_retry:
        params_dict["retry_stages"] = False
    params = RoutingParams.from_dict(params_dict)

    def _progress(net, done, total, expansions):
        print(f"  [{done}/{total}] {net} ({expansions} exp)",
              flush=True)

    result, _, _, info = run_product_flow(
        model, tree, net_names, set(), params,
        extra_power_nets=extra_power,
        use_recovery=None,
        polish=not args.no_polish,
        polish_effort=args.polish_effort,
        progress_cb=_progress,
    )
    out.write_text(to_sexpr(result.pcb_tree) + "\n", encoding="utf-8")
    wall = time.perf_counter() - t0
    print(f"routed {result.nets_routed}/{len(net_names)} "
          f"failed={result.nets_failed} wire={result.total_wire_mm:.1f}mm "
          f"arcs={result.arcs_added} "
          f"polish={info.get('polish_changed')} ({wall:.1f}s)")
    st = info.get("stage_times") or {}
    if st:
        print("stages: " + " ".join(
            f"{k}={v:.2f}s" for k, v in st.items() if v >= 0.005))
    core = getattr(result, "timings", None) or {}
    core = {k: v for k, v in core.items() if k.endswith("_s")
            and isinstance(v, (int, float))}
    if core:
        print("core:   " + " ".join(
            f"{k}={v:.2f}s" for k, v in sorted(core.items())
            if v >= 0.005))
    ns = getattr(result, "net_stats", None) or {}
    slow = sorted(ns.items(),
                  key=lambda kv: -(kv[1].get("wall_s") or 0.0))[:5]
    if slow:
        print("slowest nets: " + ", ".join(
            f"{n}={d.get('wall_s', 0.0):.1f}s" for n, d in slow))
    if result.failed_reasons:
        for net, reason in sorted(result.failed_reasons.items()):
            print(f"  FAILED {net}: {reason}")
    if not args.no_diagnostics:
        diag_path = out.with_name(f"{out.stem}.diagnostics.json")
        try:
            wrote = write_diagnostics(result, info, diag_path, model)
            print(f"diagnostics -> {wrote}")
        except Exception as exc:  # noqa: BLE001 — diagnostics never fail the run
            print(f"diagnostics skipped: {exc}")
    if args.drc:
        from kicad_autorouter.validate import validate_pcb  # noqa: E402
        rep = validate_pcb(out)
        counts: dict = {}
        for v in rep.filtered_violations():
            counts[v.get("type", "?")] = counts.get(v.get("type", "?"), 0) + 1
        print(f"DRC clean={rep.clean} filtered_issues={rep.filtered_total_issues()} "
              f"{counts}")
    return 0 if not result.failed_reasons else 1


if __name__ == "__main__":
    raise SystemExit(main())
