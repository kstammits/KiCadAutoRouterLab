"""Label association scatterplot: x = anchor-to-own-centroid, y = text
bbox to nearest other same-side courtyard (mm).

Boards: original fixtures first (as-filed baseline), then /tmp junk
(placed poses — current performance). Parse-only, no placement runs.

Usage:
    .venv/bin/python scripts/label_scatter.py [--out-dir /tmp/label_scatter]

Writes one CSV + one PNG per board plus a combined CSV, all scratch
(never committed). Points below the y=x diagonal read as a wrong part's
label; the y=0 row sits physically under one. Locked-parent labels are
welded by design, so the plot and headline stats cover movable parents
only (``--include-locked`` restores them); the CSV keeps every row with
a ``parent_locked`` flag.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.placement.label_metrics import (  # noqa: E402
    label_self_other_mm,
)
from kicad_autorouter.sexpr import parse_file  # noqa: E402

FIXTURES = sorted((REPO / "tests" / "fixtures").glob("*.kicad_pcb"))


def _measure(path: Path):
    """Parse a board and score its labels; (stem, rows) or None on failure."""
    try:
        model = board_model(parse_file(path))
    except Exception as exc:
        print(f"  skip {path.name}: parse error ({exc})", flush=True)
        return None
    try:
        rows = label_self_other_mm(model)
    except Exception as exc:
        print(f"  skip {path.name}: metric error ({exc})", flush=True)
        return None
    return path.stem, rows


def _write_csv(path: Path, rows) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("ref", "uuid", "side", "parent_locked", "x_self_mm",
                    "y_other_mm", "nearest_other_ref", "nearest_other_uuid",
                    "wrong_overlap_mm2"))
        for r in rows:
            w.writerow((r["ref"], r["uuid"], r["side"],
                        "1" if r.get("parent_locked") else "0",
                        f"{r['x_self_mm']:.4f}",
                        "inf" if math.isinf(r["y_other_mm"])
                        else f"{r['y_other_mm']:.4f}",
                        r["nearest_other_ref"], r["nearest_other_uuid"],
                        f"{r['wrong_overlap_mm2']:.4f}"))


# Fixed plot window (mm): the corner cluster is the story, far outliers
# just stretch the axes into empty space. Off-window points are counted
# in the title so nothing is silently dropped.
_PLOT_LIM_MM = 15.0
_PLOT_ANNOT_MAX = 10


def _plot(path: Path, stem: str, rows, include_locked: bool = False) -> None:
    shown = [r for r in rows
             if include_locked or not r.get("parent_locked")]
    finite = [r for r in shown if math.isfinite(r["y_other_mm"])]
    beyond = [r for r in finite
              if r["x_self_mm"] > _PLOT_LIM_MM
              or r["y_other_mm"] > _PLOT_LIM_MM]
    inside = [r for r in finite if r not in beyond]
    n_clean = sum(1 for r in shown
                  if math.isfinite(r["y_other_mm"])
                  and r["y_other_mm"] > 0.0)
    pct = (100.0 * n_clean / len(shown)) if shown else math.nan
    fig, ax = plt.subplots(figsize=(7, 7))
    if inside:
        xs = [r["x_self_mm"] for r in inside]
        ys = [r["y_other_mm"] for r in inside]
        bad = [r["wrong_overlap_mm2"] > 0.0 for r in inside]
        ax.scatter([x for x, b in zip(xs, bad) if not b],
                   [y for y, b in zip(ys, bad) if not b],
                   s=12, c="#4c8eda", alpha=0.7, label="clean",
                   zorder=2)
        if any(bad):
            ax.scatter([x for x, b in zip(xs, bad) if b],
                       [y for y, b in zip(ys, bad) if b],
                       s=24, c="#e05252", alpha=0.9,
                       label="under wrong courtyard", zorder=3)
        # Worst offenders only: every y==0 row by overlap, then the
        # farthest-below-diagonal, capped — no more corner pileup.
        cand = sorted(
            (r for r in inside if r["y_other_mm"] <= 0.0),
            key=lambda r: -r["wrong_overlap_mm2"])
        cand += sorted(
            (r for r in inside
             if r["y_other_mm"] > 0.0
             and r["y_other_mm"] < r["x_self_mm"]),
            key=lambda r: r["x_self_mm"] - r["y_other_mm"],
            reverse=True)
        seen = set()
        for r in cand[:_PLOT_ANNOT_MAX]:
            key = (r["ref"], r["uuid"])
            if key in seen:
                continue
            seen.add(key)
            ax.annotate(r["ref"] or r["uuid"][:8],
                        (r["x_self_mm"], r["y_other_mm"]),
                        fontsize=7, alpha=0.9)
    ax.plot([0, _PLOT_LIM_MM], [0, _PLOT_LIM_MM], c="#888888", lw=1,
            ls="--", label="y = x (misassociation boundary)", zorder=1)
    ax.set_xlim(0, _PLOT_LIM_MM)
    ax.set_ylim(0, _PLOT_LIM_MM)
    ax.set_aspect("equal", adjustable="box")
    ax.set_xlabel("x: label anchor to own centroid (mm)")
    ax.set_ylabel("y: text bbox to nearest other same-side courtyard (mm)")
    scope = "all" if include_locked else "movable"
    ax.set_title(f"{stem}  ({scope}: {n_clean}/{len(shown)} clean "
                 f"({pct:.0f}%), +{len(beyond)} beyond 15mm)")
    ax.legend(loc="upper left", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="/tmp/label_scatter")
    ap.add_argument("--include-locked", action="store_true",
                    help="Plot locked-parent labels too (default: "
                         "movable only).")
    ap.add_argument("boards", nargs="*",
                    help="Board files (default: fixtures, then /tmp junk).")
    args = ap.parse_args()

    if args.boards:
        paths = [Path(b) for b in args.boards]
    else:
        paths = list(FIXTURES) + sorted(Path("/tmp").glob("*.kicad_pcb"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    combined = []
    print(f"{'board':44s} {'mov':>4s} {'%cln':>6s} {'med_x':>7s} "
          f"{'<diag':>6s} {'y==0':>5s}", flush=True)
    for path in paths:
        got = _measure(path)
        if got is None:
            continue
        stem, rows = got
        _write_csv(out_dir / f"{stem}.csv", rows)
        _plot(out_dir / f"{stem}.png", stem, rows,
              include_locked=args.include_locked)
        for r in rows:
            combined.append((stem, r))
        shown = [r for r in rows
                 if args.include_locked or not r.get("parent_locked")]
        finite = [r for r in shown if math.isfinite(r["y_other_mm"])]
        xs = sorted(r["x_self_mm"] for r in shown)
        med_x = xs[len(xs) // 2] if xs else math.nan
        n_clean = sum(1 for r in finite if r["y_other_mm"] > 0.0)
        pct = (100.0 * n_clean / len(shown)) if shown else math.nan
        below = sum(1 for r in finite
                    if r["y_other_mm"] < r["x_self_mm"])
        at_zero = sum(1 for r in finite if r["y_other_mm"] <= 0.0)
        print(f"{stem:44s} {len(shown):4d} {pct:6.1f} {med_x:7.2f} "
              f"{below:6d} {at_zero:5d}  -> {stem}.png", flush=True)
    _write_csv(out_dir / "_combined.csv",
               [dict(r, ref=f"{stem}:{r['ref']}", uuid=r["uuid"])
                for stem, r in combined])
    print(f"wrote {out_dir} ({len(combined)} label rows)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
