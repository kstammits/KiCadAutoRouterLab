"""Batch seed sweep: jittered place+route many seeds per board, in parallel.

Failure-hunting tool for unroutable nets: each task is one
scripts/seed_gallery.py :func:`run_seed` run (jitter -> place -> route ->
shape -> audit) with galleries off. Per run, ``<outdir>/<board>_s<seed>/``
holds the placed/before/after .kicad_pcb artifacts plus a
``<board>_s<seed>_metrics.json`` (routing outcome, failed nets + reasons,
clearance verdict, splits/shorts, wall time, peak RSS).
``<outdir>/index.json`` aggregates
every run. Resume-safe: a run whose metrics file already exists (without
an error) is skipped, so an interrupted sweep can be relaunched.

Parallelism is process-based (fork pool): the engine JIT-compiles numba
raster stamps per process and threads would serialize on the GIL anyway.
A crashed seed is recorded in its metrics file as an error instead of
killing the pool — one bad board/seed can't take down the sweep.

Usage:
    .venv/bin/python scripts/batch_seed_sweep.py --workers 4
    .venv/bin/python scripts/batch_seed_sweep.py \\
        --boards dccf --seeds 31-40 --jitter-mm 5
    # kicad-cli DRC over each shipped board (needs kicad-cli on PATH):
    .venv/bin/python scripts/batch_seed_sweep.py --drc --workers 4
    # retrofit DRC onto finished runs, then rewrite index.json:
    .venv/bin/python scripts/batch_seed_sweep.py --backfill-drc
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
import time
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from seed_gallery import run_seed  # noqa: E402


def parse_seeds(spec: str) -> list:
    """'31-40,45' -> [31, ..., 40, 45]."""
    seeds = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            seeds.extend(range(int(lo), int(hi) + 1))
        else:
            seeds.append(int(part))
    return seeds


def _task_paths(board: str, seed: int, outdir: Path) -> tuple:
    run_dir = outdir / ("%s_s%d" % (board, seed))
    metrics = run_dir / ("%s_s%d_metrics.json" % (board, seed))
    return run_dir, metrics


def _drc_check(after: Path, sidecar: Path) -> dict:
    """kicad-cli DRC over one shipped board -> compact triage summary.

    Raw counts (all severities/types) plus the actionable count after
    DEFAULT_IGNORED_TYPES filtering — the ``clean`` criterion the engine
    itself uses. The full violation/unconnected lists go to ``sidecar``
    when there are findings; clean runs stay sidecar-free.
    """
    from kicad_autorouter.drc import run_drc_on_tree
    from kicad_autorouter.sexpr import parse_file

    res = run_drc_on_tree(parse_file(str(after)), keep_report=False)
    if res.error:
        return {"error": res.error}
    by_type: dict = {}
    for v in res.violations:
        t = v.get("type", "unknown")
        by_type[t] = by_type.get(t, 0) + 1
    if res.violations or res.unconnected_items:
        sidecar.write_text(json.dumps(
            {"violations": res.violations,
             "unconnected_items": res.unconnected_items},
            indent=1, default=str) + "\n", encoding="utf-8")
    return {
        "violations": res.violation_count,
        "actionable": res.filtered_total_issues(),
        "unconnected": res.unconnected_count,
        "by_severity": res.violations_by_severity(),
        "by_type": dict(sorted(by_type.items(), key=lambda kv: -kv[1])),
    }


def _run_task(task) -> dict:
    """One sweep task in a pool worker: run_seed + metrics JSON on disk.

    Never raises — a crash becomes an ``error`` record in the metrics
    file, so the sweep survives bad seeds and a relaunch retries them.
    """
    import resource

    (board, seed, outdir, jitter_mm, effort, max_iterations,
     want_drc) = task
    outdir = Path(outdir)
    run_dir, metrics_path = _task_paths(board, seed, outdir)
    if metrics_path.exists():
        try:
            prev = json.loads(metrics_path.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
        if not prev.get("error"):
            return {"board": board, "seed": seed, "skipped": True}
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        rec = run_seed(board, seed, run_dir, jitter_mm=jitter_mm,
                       effort=effort, max_iterations=max_iterations,
                       gallery=False)
        if want_drc and not rec.get("error"):
            try:
                rec["drc"] = _drc_check(
                    Path(rec["after"]),
                    run_dir / ("%s_drc.json" % rec["prefix"]))
            except Exception:
                rec["drc"] = {"error": traceback.format_exc(limit=4)}
    except Exception:
        rec = {"board": board, "seed": seed,
               "error": traceback.format_exc(limit=8)}
    rec["peak_rss_mb"] = round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    metrics_path.write_text(json.dumps(rec, indent=1, default=str) + "\n",
                            encoding="utf-8")
    return rec


def _print_rec(rec) -> None:
    tag = "%s s%d" % (rec["board"], rec["seed"])
    if rec.get("skipped"):
        print("%s: skipped (already done)" % tag, flush=True)
        return
    if rec.get("error"):
        print("%s: ERROR (see metrics file)" % tag, flush=True)
        return
    print("%s: routed=%d failed=%d legal=%s wire=%.1fmm (%ss, rss %sMB)"
          % (tag, rec["nets_routed"], rec["nets_failed"], rec["legal"],
             rec["wire_mm"], rec["wall_s"], rec["peak_rss_mb"]),
          flush=True)
    for net, reason in sorted(rec["failed_reasons"].items()):
        print("    FAILED %s: %s" % (net, reason), flush=True)
    for net, d in sorted(rec.get("clearance_flagged", {}).items()):
        print("    CLEARANCE-FLAGGED %s: %s (min margin %s mm)"
              % (net, d.get("reason"), d.get("min_margin_mm")), flush=True)


def _backfill_drc(outdir: Path) -> int:
    """Retrofit kicad-cli DRC onto finished runs that lack it.

    Sequential (~2 s/board); merges into each metrics JSON, writes the
    _drc.json sidecars, and rewrites index.json over every run on disk —
    including runs from earlier launches.
    """
    done = 0
    for metrics_path in sorted(outdir.glob("*/*_metrics.json")):
        rec = json.loads(metrics_path.read_text(encoding="utf-8"))
        if rec.get("drc") or rec.get("error"):
            continue
        after = Path(rec.get("after", ""))
        if not after.exists():
            continue
        try:
            rec["drc"] = _drc_check(after, metrics_path.with_name(
                rec["prefix"] + "_drc.json"))
        except Exception:
            rec["drc"] = {"error": traceback.format_exc(limit=4)}
        metrics_path.write_text(json.dumps(rec, indent=1, default=str) + "\n",
                                encoding="utf-8")
        done += 1
        d = rec["drc"]
        print("drc %s s%d: %s" % (rec["board"], rec["seed"],
              "ERROR " + str(d.get("error")) if d.get("error") else
              "violations=%d actionable=%d unconnected=%d" % (
                  d["violations"], d["actionable"], d["unconnected"])),
              flush=True)
    _rewrite_index(outdir)
    print("backfill: %d runs DRC'd, index.json rewritten" % done, flush=True)
    return 0


def _rewrite_index(outdir: Path) -> list:
    """index.json over every metrics file on disk (all launches)."""
    index = [json.loads(p.read_text(encoding="utf-8"))
             for p in sorted(outdir.glob("*/*_metrics.json"))]
    (Path(outdir) / "index.json").write_text(
        json.dumps(index, indent=1, default=str) + "\n", encoding="utf-8")
    return index


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--boards", default="tube111,dccf",
                    help="comma-separated board names (place_board BOARDS)")
    ap.add_argument("--seeds", default="31-40",
                    help="seed spec: '31-40' or '31,33,40-42'")
    ap.add_argument("--jitter-mm", type=float, default=5.0,
                    help="seeded pre-place footprint perturbation in mm")
    ap.add_argument("--workers", type=int, default=4,
                    help="parallel pool size (watch memory on a busy box)")
    ap.add_argument("--outdir", default="/tmp/jitter_sweep")
    ap.add_argument("--effort", type=float, default=2.0,
                    help="smooth_effort (seed_gallery default)")
    ap.add_argument("--max-iterations", type=int, default=1000,
                    help="place-stage sim iterations")
    ap.add_argument("--drc", action="store_true",
                    help="run kicad-cli DRC on each shipped board and "
                         "record a summary in the metrics JSON")
    ap.add_argument("--backfill-drc", action="store_true",
                    help="retrofit DRC onto finished runs (no new runs), "
                         "then rewrite index.json")
    args = ap.parse_args(argv)

    boards = [b.strip() for b in args.boards.split(",") if b.strip()]
    seeds = parse_seeds(args.seeds)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    if args.backfill_drc:
        return _backfill_drc(outdir)
    tasks = [(b, s, str(outdir), args.jitter_mm, args.effort,
              args.max_iterations, args.drc)
             for b in boards for s in seeds]
    print("sweep: %d tasks (%s x seeds %s), workers=%d, jitter=%.1fmm -> %s"
          % (len(tasks), boards, args.seeds, args.workers,
             args.jitter_mm, outdir), flush=True)

    t0 = time.perf_counter()
    ctx = multiprocessing.get_context("fork")
    with ctx.Pool(processes=max(1, min(args.workers, len(tasks)))) as pool:
        for rec in pool.imap_unordered(_run_task, tasks):
            _print_rec(rec)

    index = _rewrite_index(outdir)
    done = [r for r in index if not r.get("skipped") and "error" not in r]
    errored = [r for r in index if r.get("error")]
    failed = [r for r in done if r.get("failed_reasons")]
    clr = [r for r in done if r.get("clearance_flagged")]
    print("\nsweep: %d runs in %.0fs — %d clean, %d with failed nets, "
          "%d clearance-flagged, %d errors"
          % (len(index), time.perf_counter() - t0,
             len(done) - len(failed), len(failed), len(clr), len(errored)),
          flush=True)
    for r in failed:
        for net, reason in sorted(r["failed_reasons"].items()):
            print("  %s s%d: %s — %s" % (r["board"], r["seed"], net, reason),
                  flush=True)
    for r in clr:
        for net, d in sorted(r["clearance_flagged"].items()):
            print("  %s s%d: clearance %s — %s"
                  % (r["board"], r["seed"], net, d.get("reason")),
                  flush=True)
    for r in errored:
        print("  ERROR %s s%d: %s" % (r["board"], r["seed"],
                                      r["error"].strip().splitlines()[-1]),
              flush=True)
    return 1 if errored else 0


if __name__ == "__main__":
    raise SystemExit(main())
