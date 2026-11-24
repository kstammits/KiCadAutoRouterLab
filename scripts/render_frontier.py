"""Render frontier finals to SVG for human ranking (weight review Phase 2).

Reuses the exact candidate override table from sweep_params (no flag
mapping drift) and dumps one SVG per (board, candidate) via
render_board_svg. Blind-review ready: files are named by index, with
a separate key file mapping index -> (board, candidate).

Usage:
    .venv/bin/python scripts/render_frontier.py --out-dir /tmp/frontier
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.routing.pipeline import route_nets  # noqa: E402
from kicad_autorouter.sexpr import parse_file  # noqa: E402
from kicad_autorouter.svg_render import render_board_svg  # noqa: E402
from sweep_params import bench_params, candidates, routable_nets  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"

# (label, board file, [candidate names]) — the stability frontier.
FRONTIER = [
    ("filed", FIXTURES / "tube111.kicad_pcb",
     ["baseline", "viajog_8", "gallery_m_spline", "effort_3.0",
      "snap_hotcaps"]),
    ("seed1", Path("/tmp/kicad_placed_clean/tube111_placed_s1.kicad_pcb"),
     ["baseline", "viajog_8", "gallery_m_spline"]),
    ("seed2", Path("/tmp/kicad_placed_clean/tube111_placed_s2.kicad_pcb"),
     ["baseline", "viajog_8", "gallery_m_spline", "reflow_tol1.4"]),
    ("seed3", Path("/tmp/kicad_placed_clean/tube111_placed_s3.kicad_pcb"),
     ["baseline", "viajog_8", "gallery_m_spline"]),
    ("dccf", FIXTURES / "DCCF.sved.kicad_pcb",
     ["baseline", "lift_8", "gallery_m_spline", "gallery"]),
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="/tmp/frontier")
    args = ap.parse_args()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    table = dict(candidates())
    base = bench_params()
    key = {}
    idx = 0
    for label, board_file, cands in FRONTIER:
        if not board_file.exists():
            print(f"skip {label}: missing {board_file}", flush=True)
            continue
        tree = parse_file(board_file)
        model = board_model(tree)
        nets = routable_nets(model)
        for cand in cands:
            if cand not in table:
                print(f"skip unknown candidate {cand}", flush=True)
                continue
            idx += 1
            t0 = time.perf_counter()
            params = base.from_dict({**base.to_dict(), **table[cand]})
            result, _, _ = route_nets(
                model, list(nets), set(), params=params,
                original_pcb_tree=tree)
            svg = render_board_svg(board_model(result.pcb_tree))
            (out / f"final_{idx:02d}.svg").write_text(svg, encoding="utf-8")
            key[idx] = {"board": label, "candidate": cand,
                        "wall_s": round(time.perf_counter() - t0, 1)}
            print(f"  final_{idx:02d} = {label}/{cand} "
                  f"({key[idx]['wall_s']}s)", flush=True)
    (out / "key.json").write_text(json.dumps(key, indent=2))
    print(f"wrote {idx} renders + key to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
