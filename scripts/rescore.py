"""Post-hoc weight-stability analysis (no routing; recompute only).

Linearity: for fixed raw dims, S(w) = sum_i w_i * d_i. Along one weight
axis each candidate is a line, so rankings change only at pairwise
crossings — computed exactly, never sampled. (Simplex edges, not the
hypercube.)

Usage:
    .venv/bin/python scripts/rescore.py [--veto-off-too]

Reads the banked sweep JSONs in docs/benchmarks/, unions rows per
board (base params verified identical), and reports per board:
  1. axis walks from the current weight point (exact hold interval
     of the top pick + challenger at each end),
  2. break-even prices for fragile pairs,
  3. plausible-box corners (2^6): which candidates ever top a corner,
  4. veto-off ranking at current weights (what the REJECTED rows
     would win on shape alone).
"""

from __future__ import annotations

import itertools
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from kicad_autorouter.routing.sweep import default_score  # noqa: E402

BENCH = REPO / "docs" / "benchmarks"

# (file, board) groups analysed. DCCF rows union across files.
GROUPS = [
    ("tube-filed", "tube111", ["sweep_2026-11-24_verify_filed.json"]),
    ("tube-s1", "tube111", ["sweep_2026-11-24_verify_s1.json"]),
    ("tube-s2", "tube111", ["sweep_2026-11-24_verify_s2.json"]),
    ("tube-s3", "tube111", ["sweep_2026-11-24_verify_s3.json"]),
    ("dccf", "dccf", [
        "sweep_2026-11-22_full.json",
        "sweep_2026-11-24_gallery.json",
        "sweep_2026-11-24_gmspline_full.json",
        "sweep_2026-11-24_lift_full.json",
        "sweep_2026-11-24_rivers_full.json",
        "sweep_2026-11-23_hot_splfit.json",
    ]),
]

W0 = {"sharps": 10.0, "via_jogs": 10.0, "radius": 2.0, "arcs": 2.0,
      "wire": 30.0, "routed_bounty": 50.0}
AXES = list(W0.keys())
# Plausible box for the corner check.
BOUNDS = {"sharps": (1.0, 30.0), "via_jogs": (0.0, 30.0),
          "radius": (0.0, 10.0), "arcs": (0.0, 10.0),
          "wire": (0.0, 100.0), "routed_bounty": (0.0, 200.0)}


def load_group(files, board):
    reps, base = {}, None
    for f in files:
        d = json.load(open(BENCH / f))
        bl = (d.get("baselines") or {}).get(board)
        if bl is not None:
            base = bl
        for r in d.get("results", []):
            if r.get("board") != board or "representative" not in r:
                continue
            reps[r["candidate"]] = r["representative"]
    return base, reps


def score_all(base, reps, weights, veto):
    out = {}
    for c, rep in reps.items():
        s, parts = default_score(rep, base, weights=dict(weights), veto=veto)
        out[c] = (s, parts)
    return out


def finite(scores):
    return {c: s for c, (s, _) in scores.items() if s != float("-inf")}


def top_of(scores):
    f = finite(scores)
    if not f:
        return None, float("-inf")
    c = max(f, key=lambda k: (f[k], k))
    return c, f[c]


def axis_walk(base, reps, axis, veto):
    """Exact hold interval of the current top pick along one axis.

    Two evals per candidate give line coefficients (a, b); pairwise
    crossings with the top pick bound the interval. Returns
    (top, x0, lo, hi, lo_challenger, hi_challenger).
    """
    x0 = W0[axis]
    w_a = dict(W0)
    w_b = dict(W0)
    w_b[axis] = x0 + 1.0
    sa = finite(score_all(base, reps, w_a, veto))
    sb = finite(score_all(base, reps, w_b, veto))
    cands = [c for c in sa if c in sb]
    if not cands:
        return None, x0, x0, x0, None, None
    coef = {c: (sb[c] - sa[c], sa[c] - (sb[c] - sa[c]) * x0)
            for c in cands}
    top = max(cands, key=lambda k: (sa[k], k))
    a_t, b_t = coef[top]
    lo, hi, lo_c, hi_c = float("-inf"), float("inf"), None, None
    for c in cands:
        if c == top:
            continue
        a_c, b_c = coef[c]
        denom = a_t - a_c
        if abs(denom) < 1e-12:
            continue
        x_star = (b_c - b_t) / denom
        if a_c > a_t:  # challenger takes over above x_star
            if x_star >= x0 and x_star < hi:
                hi, hi_c = x_star, c
        else:  # challenger takes over below x_star
            if x_star <= x0 and x_star > lo:
                lo, lo_c = x_star, c
    return top, x0, lo, hi, lo_c, hi_c


def fmt_x(x):
    if x == float("inf"):
        return "+inf"
    if x == float("-inf"):
        return "0-floor" if False else "-inf"
    return f"{x:.2f}"


def corners(base, reps, veto):
    seen = {}
    for combo in itertools.product(*[(BOUNDS[a][0], BOUNDS[a][1])
                                     for a in AXES]):
        w = dict(zip(AXES, combo))
        t, _ = top_of(score_all(base, reps, w, veto))
        if t is not None:
            seen[t] = seen.get(t, 0) + 1
    return seen


def main() -> int:
    veto_modes = [True] + ([False] if "--veto-off-too" in sys.argv else [])
    for name, board, files in GROUPS:
        base, reps = load_group(files, board)
        if base is None or not reps:
            print(f"=== {name}: no data, skipped ===")
            continue
        print(f"=== {name} ({len(reps)} candidates) ===")
        for veto in veto_modes:
            tag = "veto-ON " if veto else "veto-OFF"
            cur = score_all(base, reps, dict(W0), veto)
            t, ts = top_of(cur)
            rej = sorted(c for c, (s, _) in cur.items()
                         if s == float("-inf"))
            print(f"  [{tag}] top @current = {t} ({ts:.1f})"
                  + (f"; rejected: {', '.join(rej)}" if rej else ""))
            if not veto:
                order = sorted(finite(cur).items(),
                               key=lambda kv: -kv[1])[:6]
                print("    veto-off top-6: " + ", ".join(
                    f"{c}={s:.0f}" for c, s in order))
                continue
            for axis in AXES:
                top, x0, lo, hi, lo_c, hi_c = axis_walk(
                    base, reps, axis, veto)
                print(f"    {axis:13s} hold [{fmt_x(lo)}, {fmt_x(hi)}]"
                      f" (now {x0:g}; top {top}"
                      + (f"; -{lo_c} below" if lo_c else "")
                      + (f"; -{hi_c} above" if hi_c else "") + ")")
            seen = corners(base, reps, veto)
            print(f"    corners ever-top: {dict(sorted(seen.items(), key=lambda kv: -kv[1]))}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
