"""Tidy-success alignment report: m_orient / m_row / m_col / fill / m_gap floats.

Pure measurement over board files (parse-only, no placement runs) using
placement/tidy_metrics — the same floats the stage logs and gallery lines
carry, so a sweep table and a run log read identically. No thresholds,
no pass/fail: numbers to optimize against, filed fixtures as the
reference row.

Usage:
    .venv/bin/python scripts/alignment_report.py [--out-dir /tmp/alignment_report]
    .venv/bin/python scripts/alignment_report.py /tmp/jitter_sweep/*_placed_s*.kicad_pcb

Writes one CSV per board plus _combined.csv (per-part orientation rows),
all scratch (never committed). Default board set: fixtures, then
/tmp/*.kicad_pcb.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.placement.tidy_metrics import (  # noqa: E402
    orientation_rows,
    tidy_summary,
)
from kicad_autorouter.sexpr import parse_file  # noqa: E402

FIXTURES = sorted((REPO / "tests" / "fixtures").glob("*.kicad_pcb"))

COLS = ("m_orient", "m_row", "m_col", "fill", "m_gap")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", default="/tmp/alignment_report")
    ap.add_argument("boards", nargs="*",
                    help="Board files (default: fixtures, then /tmp junk).")
    args = ap.parse_args()

    if args.boards:
        paths = [Path(b) for b in args.boards]
    else:
        paths = list(FIXTURES) + sorted(Path("/tmp").glob("*.kicad_pcb"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    header = " ".join(f"{c:>9s}" for c in COLS)
    print(f"{'board':44s} {header}", flush=True)
    combined = []
    for path in paths:
        try:
            model = board_model(parse_file(path))
        except Exception as exc:
            print(f"  skip {path.name}: parse error ({exc})", flush=True)
            continue
        s = tidy_summary(model)
        print(f"{path.stem:44s} " +
              " ".join(f"{s[c]:9.3f}" for c in COLS), flush=True)
        with open(out_dir / f"{path.stem}.csv", "w", newline="",
                  encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(COLS)
            w.writerow([f"{s[c]:.4f}" for c in COLS])
        for r in orientation_rows(model):
            combined.append((path.stem, r))
    with open(out_dir / "_combined.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(("board", "ref", "uuid", "locked", "axis_err_deg"))
        for stem, r in combined:
            w.writerow((stem, r["ref"], r["uuid"],
                        "1" if r["locked"] else "0",
                        f"{r['axis_err_deg']:.3f}"))
    print(f"wrote {out_dir} ({len(combined)} orientation rows)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
