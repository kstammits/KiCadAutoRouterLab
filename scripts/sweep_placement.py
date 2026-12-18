"""Placement-stage knob sweep: legalize/tidy force variations, paired per seed.

Runs the place → legalize → tidy flow headlessly (place_board.py regimes),
placement-only — no routing. The place pose is computed ONCE per seed and
branched by every combo (placement is deterministic, so combo runs share
the settle). Combos are OFAT overrides on the REGIME_PRESETS mirrors;
engine defaults are never touched.

Output: JSON lines to --out-json, one record per combo×seed×stage
(metrics + legality profile). Scoring lens: paired delta vs the baseline
combo (seed noise cancels).

Usage:
    .venv/bin/python scripts/sweep_placement.py --out-json /tmp/sweep_pl/sweep.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model.query import apply_deltas  # noqa: E402
from kicad_autorouter.io import nudge_footprint_by_uuid  # noqa: E402
from kicad_autorouter.placement.params import PlacementParams  # noqa: E402
from kicad_autorouter.placement.runner import run_placement  # noqa: E402
from kicad_autorouter.placement.tidy_metrics import tidy_summary, density_metrics  # noqa: E402
from kicad_autorouter.sexpr import parse_file  # noqa: E402

from place_board import LEGALIZE, TIDY, BOARDS  # noqa: E402

SEEDS = list(range(31, 37))
JITTER_MM = 4.0
# OFAT combos on the two scored stages; baseline = filed presets.
COMBOS = [
    ("base", {}),
    ("lz_attract_x0.5", {"legalize": {"attraction_k_N": 0.002}}),
    ("lz_attract_x2", {"legalize": {"attraction_k_N": 0.008}}),
    ("lz_repel_x0.5", {"legalize": {"repulsion_k_N_m2": 1e-9}}),
    ("lz_repel_x2", {"legalize": {"repulsion_k_N_m2": 4e-9}}),
    ("ty_attract_x0.5", {"tidy": {"attraction_k_N": 0.001}}),
    ("ty_attract_x2", {"tidy": {"attraction_k_N": 0.004}}),
    ("ty_repel_x0.5", {"tidy": {"repulsion_k_N_m2": 1e-9}}),
    ("ty_repel_x2", {"tidy": {"repulsion_k_N_m2": 4e-9}}),
    ("ty_deadband_5", {"tidy": {"align_deadband_deg": 5.0}}),
]

# Round 2: legalize repulsion ladder (1e-9 looked best, 2e-9 is filed,
# 4e-9 collapsed legality) + deadband reference + row-neighborhood
# radius probes (row-detection structure is a radius gate, not stiffness).
COMBOS_FINE = [
    ("base", {}),
    ("lz_repel_0.5e-9", {"legalize": {"repulsion_k_N_m2": 0.5e-9}}),
    ("lz_repel_0.75e-9", {"legalize": {"repulsion_k_N_m2": 0.75e-9}}),
    ("lz_repel_1e-9", {"legalize": {"repulsion_k_N_m2": 1e-9}}),
    ("lz_repel_1.25e-9", {"legalize": {"repulsion_k_N_m2": 1.25e-9}}),
    ("lz_repel_1.5e-9", {"legalize": {"repulsion_k_N_m2": 1.5e-9}}),
    ("lz_repel_3e-9", {"legalize": {"repulsion_k_N_m2": 3e-9}}),
    ("ty_deadband_5", {"tidy": {"align_deadband_deg": 5.0}}),
    ("ty_radius_10mm", {"tidy": {"align_radius_m": 0.010}}),
    ("ty_radius_30mm", {"tidy": {"align_radius_m": 0.030}}),
]


def _jitter(model, tree, seed: float, jitter_mm: float) -> tuple:
    """Seed jitter before the settle (place_board semantics)."""
    if not jitter_mm:
        return model, tree
    rng = random.Random(seed)
    jd = {}
    for fp in model.footprints:
        if not getattr(fp, "uuid", None) or getattr(fp, "locked", False):
            continue
        jd[fp.uuid] = (rng.uniform(-jitter_mm, jitter_mm),
                       rng.uniform(-jitter_mm, jitter_mm), 0.0)
    for uuid, d in jd.items():
        try:
            tree = nudge_footprint_by_uuid(tree, uuid, d[0], d[1], 0.0)
        except Exception:
            jd.pop(uuid, None)
    return apply_deltas(model, jd), tree


def _run_stage(model, params: PlacementParams) -> dict:
    """One dynamics stage: run, apply, score. Returns (model, record)."""
    proposal = run_placement(model, params)
    model = apply_deltas(model, proposal.deltas or {},
                         label_deltas=getattr(proposal, "label_deltas", None))
    m = tidy_summary(model)
    dens = density_metrics(model)
    rec = {"stop": proposal.stop_reason,
           "legal": bool(proposal.legality_is_legal),
           "overlaps": len(proposal.overlapping_pairs or ()),
           "walls": len(proposal.wall_violations or ()),
           "metrics": m,
           "gap_med_mm": dens["m_gap_median_mm"],
           "gap_mad_mm": dens["m_gap_mad_mm"]}
    return model, rec


# Round 3: legality resolution — the ladder's 6/6 vs 5/6 reading needs
# binomial separation, so the filed value faces the low candidates on
# double the seeds with nothing else varied.
COMBOS_LEGAL = [
    ("lz_repel_0.75e-9", {"legalize": {"repulsion_k_N_m2": 0.75e-9}}),
    ("lz_repel_1e-9", {"legalize": {"repulsion_k_N_m2": 1e-9}}),
    ("lz_repel_2e-9", {"legalize": {"repulsion_k_N_m2": 2e-9}}),
]

# "Leave room" via the spacing knob instead of ghost walls: wall_halo_m is
# the near-miss reach parts push apart at. Legalize/tidy pin it to 0.5 mm
# while the place stage and the engine default run 6 mm, so there is 12x
# headroom to climb. The ladder is applied to both scored stages so the
# extra room survives tidy (the shipped pose); scored on m_gap_median_mm
# (room) + legality, not legality alone.
COMBOS_HALO = [
    ("base", {}),
    ("halo_1mm", {"legalize": {"wall_halo_m": 0.001},
                  "tidy": {"wall_halo_m": 0.001}}),
    ("halo_1.5mm", {"legalize": {"wall_halo_m": 0.0015},
                    "tidy": {"wall_halo_m": 0.0015}}),
    ("halo_2mm", {"legalize": {"wall_halo_m": 0.002},
                  "tidy": {"wall_halo_m": 0.002}}),
    ("halo_2.5mm", {"legalize": {"wall_halo_m": 0.0025},
                    "tidy": {"wall_halo_m": 0.0025}}),
    ("halo_3mm", {"legalize": {"wall_halo_m": 0.003},
                  "tidy": {"wall_halo_m": 0.003}}),
    ("halo_4mm", {"legalize": {"wall_halo_m": 0.004},
                  "tidy": {"wall_halo_m": 0.004}}),
    ("halo_6mm", {"legalize": {"wall_halo_m": 0.006},
                  "tidy": {"wall_halo_m": 0.006}}),
]

COMBO_SETS = {"coarse": COMBOS, "fine": COMBOS_FINE, "legal12": COMBOS_LEGAL,
              "halo": COMBOS_HALO}


def sweep(board: str, out_json: Path, combos: list, seeds: list) -> None:
    src = BOARDS[board]
    out_json.parent.mkdir(parents=True, exist_ok=True)
    t_all = time.perf_counter()
    with out_json.open("w", encoding="utf-8") as fh:
        for seed in seeds:
            base_tree = parse_file(src)
            model0 = board_model(base_tree)
            model0, base_tree = _jitter(model0, base_tree, seed, JITTER_MM)
            # Place once per seed: every combo branches this pose.
            t0 = time.perf_counter()
            place_model, place_rec = _run_stage(
                model0, PlacementParams(max_iterations=1000))
            place_secs = time.perf_counter() - t0
            place_rec.update({"combo": "place", "seed": seed, "stage": "place",
                              "secs": round(place_secs, 1)})
            fh.write(json.dumps(place_rec) + "\n")
            fh.flush()
            print(f"s{seed} place: stop={place_rec['stop']} "
                  f"legal={place_rec['legal']} ({place_secs:.0f}s)", flush=True)
            for combo, overrides in combos:
                t0 = time.perf_counter()
                lz_params = PlacementParams.from_dict(
                    dict(LEGALIZE, **overrides.get("legalize", {})))
                lz_model, lz_rec = _run_stage(place_model, lz_params)
                ty_params = PlacementParams.from_dict(
                    dict(TIDY, **overrides.get("tidy", {})))
                ty_model, ty_rec = _run_stage(lz_model, ty_params)
                secs = time.perf_counter() - t0
                for stage, rec in (("legalize", lz_rec), ("tidy", ty_rec)):
                    rec.update({"combo": combo, "seed": seed, "stage": stage,
                                "secs": round(secs, 1)})
                    fh.write(json.dumps(rec) + "\n")
                fh.flush()
                m = ty_rec["metrics"]
                print(f"s{seed} {combo:18s} tidy: legal={ty_rec['legal']} "
                      f"ovl={ty_rec['overlaps']} walls={ty_rec['walls']} "
                      f"gap_med={ty_rec['gap_med_mm']:.2f}mm "
                      f"m_gap={m['m_gap']:.3f} fill={m['fill']:.3f} "
                      f"({secs:.0f}s)", flush=True)
    print(f"sweep done in {time.perf_counter() - t_all:.0f}s", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="tube111")
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--combos", default="coarse", choices=tuple(COMBO_SETS),
                    help="coarse = OFAT grid; fine = repulsion ladder + "
                         "structural probes; legal12 = legality resolution; "
                         "halo = wall_halo_m spacing ladder (leave room)")
    ap.add_argument("--n-seeds", type=int, default=len(SEEDS),
                    help="seeds 31..31+n-1 (jitter 4 mm)")
    ap.add_argument("--seeds", default=None,
                    help="explicit comma-separated seed list, overrides "
                         "--n-seeds; lets two instances split the seed set "
                         "for 2-way parallel runs (placement is deterministic "
                         "per seed, so split == sequential)")
    args = ap.parse_args()
    seeds = ([int(s) for s in args.seeds.split(",")] if args.seeds
             else list(range(31, 31 + args.n_seeds)))
    sweep(args.board, Path(args.out_json), COMBO_SETS[args.combos], seeds)


if __name__ == "__main__":
    main()
