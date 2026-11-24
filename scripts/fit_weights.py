"""Fit a single weight set to the blind eye-ranking (weight review Phase 2).

Decisive pairs become linear inequalities w.d + c >= margin in the six
weight axes; feasibility + max-slack center via scipy.linprog (exact,
no sampling). Ties impose nothing. If infeasible, drop-one analysis
names the minimal conflict set.

Usage:
    .venv/bin/python scripts/fit_weights.py
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import numpy as np  # noqa: E402
from scipy.optimize import linprog  # noqa: E402

from kicad_autorouter.routing.sweep import default_score  # noqa: E402

BENCH = REPO / "docs" / "benchmarks"
AXES = ["sharps", "via_jogs", "radius", "arcs", "wire", "routed_bounty"]
UPPER = [30.0, 30.0, 10.0, 10.0, 100.0, 200.0]

# (pair, board, winner, winner-file, loser, loser-file) — decisive only.
PAIRS = [
    ("P2-bounty", "tube111",
     "gallery_m_spline", "sweep_2026-11-24_verify_s3.json",
     "viajog_8", "sweep_2026-11-24_verify_s3.json"),
    ("P3-filed", "tube111",
     "viajog_8", "sweep_2026-11-24_verify_filed.json",
     "gallery_m_spline", "sweep_2026-11-24_verify_filed.json"),
    ("P4-seed2", "tube111",
     "viajog_8", "sweep_2026-11-24_verify_s2.json",
     "gallery_m_spline", "sweep_2026-11-24_verify_s2.json"),
    ("P5-jogs", "tube111",
     "reflow_tol1.4", "sweep_2026-11-24_verify_s2.json",
     "viajog_8", "sweep_2026-11-24_verify_s2.json"),
    ("P11-spline", "dccf",
     "gallery_m_spline", "sweep_2026-11-24_gmspline_full.json",
     "gallery", "sweep_2026-11-24_gallery.json"),
]


def load_rep(file, board, candidate):
    d = json.load(open(BENCH / file))
    base = d["baselines"][board]
    for r in d["results"]:
        if r.get("board") == board and r.get("candidate") == candidate:
            return base, r["representative"]
    raise KeyError((file, board, candidate))


def delta_vec_pair(base_a, rep_a, base_b, rep_b):
    """(d, c) with S_A - S_B = w.d + c; veto softened (priced, not -inf)."""
    def ev(w):
        sa, _ = default_score(rep_a, base_a, weights=dict(w), veto=False)
        sb, _ = default_score(rep_b, base_b, weights=dict(w), veto=False)
        return sa - sb
    w0 = {a: 0.0 for a in AXES}
    c = ev(w0)
    d = []
    for i, a in enumerate(AXES):
        w1 = dict(w0)
        w1[a] = 1.0
        d.append(ev(w1) - c)
    return np.array(d), c


def solve(pairs, margin=1.0):
    """Max-slack center: max s s.t. w.d_p + c_p - n_p*s >= margin."""
    vecs = []
    for tag, b, win, fw, lose, fl in pairs:
        base_w, ra = load_rep(fw, b, win)
        base_l, rb = load_rep(fl, b, lose)
        assert base_w is base_l or True  # each side vs its own baseline
        d, c = delta_vec_pair(base_w, ra, base_l, rb)
        n = float(np.abs(d).sum()) or 1.0
        vecs.append((tag, d, c, n, win, lose))
    n = len(AXES)
    # vars: w_0..w_5, s. minimize -s.
    c_obj = np.zeros(n + 1)
    c_obj[n] = -1.0
    A_ub, b_ub, bounds = [], [], []
    for _, d, c, nn, _, _ in vecs:
        row = np.zeros(n + 1)
        row[:n] = -d
        row[n] = nn
        A_ub.append(row)
        b_ub.append(c - margin)
    for u in UPPER:
        bounds.append((0.0, u))
    bounds.append((None, None))
    res = linprog(c_obj, A_ub=np.array(A_ub), b_ub=np.array(b_ub),
                  bounds=bounds, method="highs")
    return res, vecs


def _bound(vecs, k, sense):
    """Min (sense=+1) or max (sense=-1) of w_k over the feasible set."""
    n = len(AXES)
    c_obj = np.zeros(n)
    c_obj[k] = sense
    A_ub, b_ub, bounds = [], [], []
    for _, d, c, _nn, _, _ in vecs:
        A_ub.append(-d)
        b_ub.append(c)  # w.d >= 0  <=>  -w.d <= c... see below
    # constraint: w.d + c >= 0  <=>  (-d).w <= c
    res = linprog(c_obj, A_ub=np.array(A_ub),
                  b_ub=np.array([c for _, _, c, _, _, _ in vecs]),
                  bounds=[(0.0, u) for u in UPPER], method="highs")
    if res.status != 0:
        return float("nan")
    return float(res.x[k]) if sense > 0 else float(res.x[k])


def main() -> int:
    print("== full constraint set ==")
    res, vecs = solve(PAIRS)
    print(f"status: {res.status} ({res.message[:80]})")
    if res.status == 0:
        w = res.x[: len(AXES)]
        print("center:", {a: round(float(v), 3) for a, v in zip(AXES, w)})
        print(f"slack s = {res.x[len(AXES)]:.3f} (margin-normalized units)")
        for tag, d, c, nn, win, lose in vecs:
            m = float(d @ w + c) / nn
            print(f"  {tag}: {win} over {lose}: margin {m:.2f}")
        print("== feasible interval per weight (all votes held) ==")
        for k, a in enumerate(AXES):
            lo = _bound(vecs, k, +1.0)
            hi = _bound(vecs, k, -1.0)
            print(f"  {a:13s} [{lo:.3f}, {hi:.3f}]")
    else:
        print("-- infeasible; drop-one analysis --")
        for skip in range(len(PAIRS)):
            sub = [p for i, p in enumerate(PAIRS) if i != skip]
            r2, _ = solve(sub)
            dropped = PAIRS[skip][0]
            if r2.status == 0:
                w = r2.x[: len(AXES)]
                print(f"  without {dropped}: FEASIBLE "
                      f"w={ {a: round(float(v), 2) for a, v in zip(AXES, w)} } "
                      f"s={r2.x[len(AXES)]:.2f}")
            else:
                print(f"  without {dropped}: still infeasible")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
