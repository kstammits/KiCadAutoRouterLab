"""Place/legal/tidy pipeline: fresh positioned starting point for routing sweeps.

Runs the GUI regime workflow headlessly:
  1. place    — default PlacementParams (force-spring settle from filed spots)
  2. legalize — REGIME_PRESETS legalize (0.5mm halo, attraction 0.004)
  3. tidy     — REGIME_PRESETS tidy (Manhattan snap + weak hold, 150 iters)

Preset values mirror ui/app-params.js REGIME_PRESETS (SI units, same key
names as PlacementParams). Each stage commits deltas at model level and
nudges the S-expression tree, so stage N+1 simulates from stage N copper.
Final board is written with ALL routing copper ripped up (fresh routing
start; moved footprints would otherwise face stale copper).

Usage:
    .venv/bin/python scripts/place_board.py --board both \
        --out-dir /tmp/kicad_placed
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

from kicad_autorouter.board_model import board_model  # noqa: E402
from kicad_autorouter.board_model.query import apply_deltas  # noqa: E402
from kicad_autorouter.io import (  # noqa: E402
    nudge_footprint_by_uuid,
    rip_up_nets,
)
from kicad_autorouter.placement.params import PlacementParams  # noqa: E402
from kicad_autorouter.placement.legality import check_legality  # noqa: E402
from kicad_autorouter.placement.runner import run_placement  # noqa: E402
from kicad_autorouter.placement.tidy_metrics import tidy_summary  # noqa: E402
from kicad_autorouter.sexpr import parse_file, to_sexpr  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures"
BOARDS = {
    "tube111": FIXTURES / "tube111.kicad_pcb",
    "dccf": FIXTURES / "DCCF.sved.kicad_pcb",
}

# Mirror of ui/app-params.js REGIME_PRESETS (SI units == PlacementParams).
LEGALIZE = {
    "attraction_k_N": 0.004, "wall_k_N": 0.1, "damping_Ns_m": 0.12,
    "dt_s": 1e-3, "vmax_m_s": 1.0, "friction_N": 1e-6,
    "wall_halo_m": 0.0005, "cross_layer_pin_halo_m": 0.0007,
    "wall_exponent": 2.0, "convergence_eps_m": 2e-5,
    "align_angle_k_N": 0, "align_pos_k_N_m": 0,
    "align_deadband_deg": 10, "align_radius_m": 0.020,
    "unjam_enabled": True,
    "unjam_hop_mm": 1.0, "unjam_max_trips": 3,
}
TIDY = {
    "attraction_k_N": 0.002, "wall_k_N": 0.1, "damping_Ns_m": 0.12,
    "dt_s": 1e-3, "vmax_m_s": 1.0, "friction_N": 1e-4,
    "wall_halo_m": 0.0005, "cross_layer_pin_halo_m": 0.0007,
    "wall_exponent": 2.0, "convergence_eps_m": 2e-5,
    "align_angle_k_N": 3e-3, "align_pos_k_N_m": 0.5,
    "align_deadband_deg": 5, "align_radius_m": 0.020,
    "contact_tangent_gamma": 0, "max_iterations": 150,
    "unjam_enabled": False,
}


def _apply_stage(tree, model, proposal) -> tuple:
    """Nudge tree footprints by proposal deltas; return (tree, applied, skipped).

    Skips locked/uuid-less footprints exactly like apply_deltas does —
    the tree and the model must obey identical skip rules or they
    diverge and the written file audits dirty while memory is clean.
    """
    label_deltas = getattr(proposal, "label_deltas", None) or {}
    locked = {fp.uuid for fp in model.footprints
              if getattr(fp, "locked", False) or not getattr(fp, "uuid", None)}
    applied, skipped = 0, 0
    for uuid, d in (proposal.deltas or {}).items():
        dx, dy, da = float(d[0]), float(d[1]), float(d[2])
        if dx == 0.0 and dy == 0.0 and da == 0.0:
            continue
        if uuid in locked:
            skipped += 1
            continue
        ld = label_deltas.get(uuid, (0.0, 0.0)) if isinstance(label_deltas, dict) else (0.0, 0.0)
        try:
            tree = nudge_footprint_by_uuid(
                tree, uuid, dx, dy, da,
                label_dx_mm=float(ld[0]), label_dy_mm=float(ld[1]))
            applied += 1
        except Exception:
            skipped += 1
    return tree, applied, skipped


def place_board(board: str, out_dir: Path, max_iterations: int = 1000,
                jitter_mm: float = 0.0, seed: int = 0,
                extra_passes: int = 0, skip_tidy: bool = False,
                save_poses: bool = False, legalize_passes: int = 1,
                halo_mm: float = 0.0) -> dict:
    src = BOARDS[board]
    model = board_model(parse_file(src))
    tree = parse_file(src)
    t0 = time.perf_counter()
    stages = []
    pose_order = {"place": 1, "legalize": 2, "tidy": 3}

    def _save_pose(tree, stage: str):
        """Persist one intermediate pose so metric deltas have files.

        Snapshots keep the tree's current copper (only footprints move
        between stages), so a pose file scores identically to the
        in-memory model logged for that stage.
        """
        if not save_poses:
            return
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"{src.stem}_pose{pose_order[stage]}" \
                         f"_{stage}_s{seed}.kicad_pcb"
        out.write_text(to_sexpr(tree) + "\n", encoding="utf-8")
        print(f"  pose saved: {out.name}", flush=True)
    # Seed jitter: perturb unlocked footprints with a seeded RNG before
    # stage 1 so the sim settles into a different basin (another view).
    # Ghosts are fixed anchors — never touched. jitter_mm=0 (default)
    # reproduces today's behavior exactly.
    jittered = 0
    if jitter_mm and jitter_mm > 0:
        rng = random.Random(seed)
        jd = {}
        for fp in model.footprints:
            # Locked footprints (edge connectors, ghost anchors) and
            # uuid-less ones never move: apply_deltas skips them, so the
            # tree must too, or tree/model diverge and the file audits
            # dirty while memory audits clean.
            if not getattr(fp, "uuid", None) or getattr(fp, "locked", False):
                continue
            jd[fp.uuid] = (rng.uniform(-jitter_mm, jitter_mm),
                           rng.uniform(-jitter_mm, jitter_mm), 0.0)
        for uuid, d in jd.items():
            try:
                tree = nudge_footprint_by_uuid(tree, uuid, d[0], d[1], 0.0)
                jittered += 1
            except Exception:
                jd.pop(uuid, None)
        model = apply_deltas(model, jd)
    # Stage 1: place (engine defaults from filed positions).
    params = PlacementParams(max_iterations=max_iterations)
    proposal = run_placement(model, params)
    tree, applied, skipped = _apply_stage(tree, model, proposal)
    model = apply_deltas(model, proposal.deltas or {},
                         label_deltas=getattr(proposal, "label_deltas", None))
    m = tidy_summary(model)
    stages.append({"stage": "place", "applied": applied, "skipped": skipped,
                   "stop": proposal.stop_reason,
                   "legal": bool(proposal.legality_is_legal),
                   "overlaps": len(proposal.overlapping_pairs or ()),
                   "walls": len(proposal.wall_violations or ()),
                   "metrics": m})
    print(f"  place: stop={proposal.stop_reason} legal={proposal.legality_is_legal} "
          f"nudged={applied} skipped={skipped} "
          f"m_orient={m['m_orient']:.3f} m_row={m['m_row']:.3f} m_col={m['m_col']:.3f} "
          f"fill={m['fill']:.3f} m_gap={m['m_gap']:.3f}", flush=True)
    _save_pose(tree, "place")
    # Legalize rounds run at 80% of the stage budget: consecutive rounds
    # share the settle work, so each gets less than a full stage.
    legalize_iters = max(0, int(0.8 * max_iterations))
    # "Leave room" override: raise wall_halo_m on the scored legalize/tidy
    # stages (filed presets pin it to 0.5 mm). Param is mm; the engine is
    # SI, so convert. 0 = filed behavior.
    halo_ov = {"wall_halo_m": halo_mm * 1e-3} if halo_mm > 0 else {}
    # Stage 2: legalize (deterministic unjam: same board = identical hops).
    params = PlacementParams.from_dict(
        dict(LEGALIZE, max_iterations=legalize_iters, **halo_ov))
    proposal = run_placement(model, params)
    tree, applied, skipped = _apply_stage(tree, model, proposal)
    model = apply_deltas(model, proposal.deltas or {},
                         label_deltas=getattr(proposal, "label_deltas", None))
    m = tidy_summary(model)
    stages.append({"stage": "legalize", "applied": applied, "skipped": skipped,
                   "stop": proposal.stop_reason,
                   "legal": bool(proposal.legality_is_legal),
                   "overlaps": len(proposal.overlapping_pairs or ()),
                   "walls": len(proposal.wall_violations or ()),
                   "unjam_trips": len(getattr(proposal, "unjam_trips", ()) or ()),
                   "metrics": m})
    print(f"  legalize: stop={proposal.stop_reason} legal={proposal.legality_is_legal} "
          f"nudged={applied} skipped={skipped} "
          f"unjam={len(getattr(proposal, 'unjam_trips', ()) or ())} "
          f"m_orient={m['m_orient']:.3f} m_row={m['m_row']:.3f} m_col={m['m_col']:.3f} "
          f"fill={m['fill']:.3f} m_gap={m['m_gap']:.3f}", flush=True)
    _save_pose(tree, "legalize")
    # Extra legalize rounds (legalize_passes > 1): re-run the same preset
    # from the previous round's pose. Deterministic (same board + seed =
    # identical hops), so paired runs stay comparable.
    for p in range(max(0, legalize_passes - 1)):
        params = PlacementParams.from_dict(
            dict(LEGALIZE, max_iterations=legalize_iters, **halo_ov))
        proposal = run_placement(model, params)
        tree, applied, skipped = _apply_stage(tree, model, proposal)
        model = apply_deltas(model, proposal.deltas or {},
                             label_deltas=getattr(proposal, "label_deltas", None))
        m = tidy_summary(model)
        stages.append({"stage": "legalize%d" % (p + 2), "applied": applied,
                       "skipped": skipped,
                       "stop": proposal.stop_reason,
                       "legal": bool(proposal.legality_is_legal),
                       "overlaps": len(proposal.overlapping_pairs or ()),
                       "walls": len(proposal.wall_violations or ()),
                       "unjam_trips": len(getattr(proposal, "unjam_trips", ()) or ()),
                       "metrics": m})
        print(f"  legalize{p + 2}: stop={proposal.stop_reason} "
              f"legal={proposal.legality_is_legal} "
              f"nudged={applied} skipped={skipped} "
              f"unjam={len(getattr(proposal, 'unjam_trips', ()) or ())} "
              f"m_orient={m['m_orient']:.3f} m_row={m['m_row']:.3f} m_col={m['m_col']:.3f} "
              f"fill={m['fill']:.3f} m_gap={m['m_gap']:.3f}", flush=True)
    # Stage 3: tidy (skipped with skip_tidy — legalize pose ships as-is).
    if skip_tidy:
        print("  tidy: skipped", flush=True)
    else:
        params = PlacementParams.from_dict(dict(TIDY, **halo_ov))
        proposal = run_placement(model, params)
        tree, applied, skipped = _apply_stage(tree, model, proposal)
        model = apply_deltas(model, proposal.deltas or {},
                             label_deltas=getattr(proposal, "label_deltas", None))
        m = tidy_summary(model)
        stages.append({"stage": "tidy", "applied": applied, "skipped": skipped,
                       "stop": proposal.stop_reason,
                       "legal": bool(proposal.legality_is_legal),
                       "overlaps": len(proposal.overlapping_pairs or ()),
                       "walls": len(proposal.wall_violations or ()),
                       "metrics": m})
        print(f"  tidy: stop={proposal.stop_reason} legal={proposal.legality_is_legal} "
              f"nudged={applied} skipped={skipped} "
              f"m_orient={m['m_orient']:.3f} m_row={m['m_row']:.3f} m_col={m['m_col']:.3f} "
              f"fill={m['fill']:.3f} m_gap={m['m_gap']:.3f}", flush=True)
        _save_pose(tree, "tidy")
    # Extra passes: re-run legalize with a fat budget until the geometric
    # audit is clean (zero overlaps, zero wall violations). Default 0
    # leaves the classic 3-stage behavior untouched.
    for p in range(max(0, extra_passes)):
        audit = check_legality(model, {})
        n_ov = len(audit.overlapping_pairs or ())
        n_w = len(audit.wall_violations or ())
        if audit.is_legal:
            stages.append({"stage": f"audit{p}", "overlaps": 0, "walls": 0})
            break
        params = PlacementParams.from_dict(
            dict(LEGALIZE, max_iterations=2000, **halo_ov))
        proposal = run_placement(model, params)
        tree, applied, skipped = _apply_stage(tree, model, proposal)
        model = apply_deltas(model, proposal.deltas or {},
                             label_deltas=getattr(proposal, "label_deltas", None))
        stages.append({"stage": f"separate{p}", "applied": applied,
                       "skipped": skipped, "stop": proposal.stop_reason,
                       "legal": bool(proposal.legality_is_legal),
                       "overlaps": n_ov, "walls": n_w})
        print(f"  separate{p}: stop={proposal.stop_reason} "
              f"legal={proposal.legality_is_legal} nudged={applied} "
              f"(pre-pass overlaps={n_ov} walls={n_w})", flush=True)
    # Tidy success = pose deltas the tidy stage moved on its own account:
    # legalize-pose -> tidy-pose metric shifts. A skipped tidy is a pure
    # pass-through (zero deltas).
    base = next((st.get("metrics") for st in stages if st.get("stage") == "legalize"), None)
    end = next((st.get("metrics") for st in stages if st.get("stage") == "tidy"), base)
    if base is not None and end is not None:
        delta = {k: end[k] - base[k] for k in end}
        stages.append({"stage": "tidy-delta", "metrics": delta})
        print(f"  tidy-delta: m_orient{delta['m_orient']:+.3f} m_row{delta['m_row']:+.3f} "
              f"m_col{delta['m_col']:+.3f} fill{delta['fill']:+.3f} "
              f"m_gap{delta['m_gap']:+.3f}", flush=True)
    # Fresh routing start: rip up all copper (footprints moved).
    all_nets = {n for n, conns in model.nets.items() if conns}
    tree = rip_up_nets(tree, set(all_nets))
    stem = f"{src.stem}_placed_s{seed}" if jitter_mm and jitter_mm > 0 else f"{src.stem}_placed"
    out = out_dir / f"{stem}.kicad_pcb"
    out.write_text(to_sexpr(tree) + "\n", encoding="utf-8")
    wall = time.perf_counter() - t0
    print(f"  wrote {out} ({wall:.1f}s, {len(all_nets)} nets stripped)",
          flush=True)
    return {"board": board, "src": str(src), "out": str(out),
            "wall_s": round(wall, 1), "stages": stages,
            "jitter_mm": jitter_mm, "seed": seed, "jittered": jittered,
            "extra_passes": extra_passes,
            "legalize_passes": legalize_passes, "halo_mm": halo_mm}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board", default="both",
                    choices=["both", "tube111", "dccf"])
    ap.add_argument("--max-iterations", type=int, default=1000)
    ap.add_argument("--out-dir", default="/tmp/kicad_placed")
    ap.add_argument("--jitter-mm", type=float, default=0.0,
                    help="Seeded pre-place footprint perturbation in mm "
                         "(0 = filed positions, byte-identical to before).")
    ap.add_argument("--seed", type=int, default=0,
                    help="RNG seed for --jitter-mm (recorded in output).")
    ap.add_argument("--extra-passes", type=int, default=0,
                    help="Extra legalize passes (2000 iters each) until the "
                         "geometric audit is clean. 0 = classic pipeline.")
    ap.add_argument("--legalize-passes", type=int, default=1,
                    help="Legalize rounds before tidy (2 = place, legalize, "
                         "legalize, tidy). 1 = classic pipeline.")
    ap.add_argument("--halo-mm", type=float, default=0.0,
                    help="Override wall_halo_m (in mm) on the legalize/tidy "
                         "stages to leave more room between parts (0 = filed "
                         "0.5 mm presets).")
    ap.add_argument("--no-tidy", action="store_true",
                    help="Skip the tidy stage; the legalize pose ships as-is.")
    ap.add_argument("--save-poses", action="store_true",
                    help="Write per-stage pose files (post-place/legalize/tidy) "
                         "so tidy-metric deltas can be scored from disk.")
    args = ap.parse_args()

    boards = ["tube111", "dccf"] if args.board == "both" else [args.board]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = [place_board(b, out_dir, args.max_iterations,
                           jitter_mm=args.jitter_mm, seed=args.seed,
                           extra_passes=args.extra_passes,
                           skip_tidy=args.no_tidy,
                           save_poses=args.save_poses,
                           legalize_passes=args.legalize_passes,
                           halo_mm=args.halo_mm)
                 for b in boards]
    (out_dir / "place_summary.json").write_text(json.dumps(summary, indent=2))
    print(f"wrote {out_dir / 'place_summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
