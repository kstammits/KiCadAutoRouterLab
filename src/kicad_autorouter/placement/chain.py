"""Canonical place → legalize → tidy placement chain.

One definition of the regime chain, shared by ``scripts/place_board.py``
(headless board sweeps) and the GUI full-pipeline job, so the two can
never drift: the presets live here and the script imports them. Stages:

  1. place    — the caller's stage-1 params (default: engine defaults
                from filed spots, ``max_iterations`` 1000)
  2. legalize — the :data:`LEGALIZE` preset at 80% of the stage-1 budget
                per round (consecutive rounds share the settle work)
  3. tidy     — the :data:`TIDY` preset (Manhattan snap + weak hold)

The chain runs model-side only: each stage's proposal folds through
:func:`~kicad_autorouter.board_model.query.apply_deltas` (world translation
plus additive angle; pads rotate rigidly with the footprint), so stage N+1
simulates from stage N's pose exactly. Tree writeback happens once — at
accept time — from the exact cumulative pose diff, so locked/uuid-less
footprints obey ``apply_deltas``' skip rules on both sides.

``label_deltas`` sum across stages: exact for translation-only orbits; a
multi-rotation orbit's local-frame offsets are a documented approximation
(the model-side chain still integrates them per stage, and the final pose
is what the cumulative diff preserves).
"""

from __future__ import annotations

import time
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..board_model import BoardModel, apply_deltas
from .legality import check_legality
from .params import PlacementParams
from .runner import run_placement
from .tidy_metrics import tidy_summary

# Canonical regime presets (SI units == PlacementParams). Mirror of
# ui/app-params.js REGIME_PRESETS, which the manual regime buttons merge
# into the params file; the pipeline and the headless script import these.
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

# Legalize rounds run at this fraction of the stage-1 budget.
LEGALIZE_BUDGET_FRACTION = 0.8
# Extra-pass legalize budget (fat re-runs until the geometric audit is clean).
EXTRA_PASS_ITERATIONS = 2000


@dataclass
class ChainStage:
    """One stage's record: movement, stop reason, legality, metrics.

    ``overlaps``/``walls`` are the proposal's post-run counts, except on
    ``separate*`` extra-pass stages where they are the pre-pass audit
    counts that justified the re-run (CLI parity).
    """

    name: str
    applied: int = 0
    skipped: int = 0
    iterations: int = 0
    stop: str = ""
    legal: bool = True
    overlaps: int = 0
    walls: int = 0
    unjam_trips: Optional[int] = None
    metrics: Optional[dict] = None


@dataclass
class PlacementChainResult:
    """Chain outcome: final model, cumulative deltas, stage records.

    ``model`` is the chain's final model — the input object itself only
    when nothing moved (``apply_deltas`` short-circuits empty deltas);
    the input is never mutated either way. ``deltas``
    is the exact cumulative pose diff (uuid → dx_mm, dy_mm, dangle_deg)
    from the input model's filed poses — feed it to ``apply_deltas`` or
    ``nudge_footprint_by_uuid`` to reproduce the chain's final placement
    in one shot. ``last_proposal`` carries the final stage's diagnostics
    (stop reason, legality, exempt pairs) for synthesis into a reviewable
    PlacementProposal.
    """

    model: BoardModel
    deltas: Dict[str, Tuple[float, float, float]]
    label_deltas: Dict[str, Tuple[float, float]]
    # (uuid, text, overlap_area_mm2) labels the last stage's depenetration
    # could not clean; empty when every label settled clean.
    label_residuals: Tuple[Tuple[str, str, float], ...] = ()
    stages: List[ChainStage] = field(default_factory=list)
    last_proposal: object = None
    wall_s: float = 0.0
    cancelled: bool = False


def run_placement_chain(
    model: BoardModel,
    stage1_params: Optional[PlacementParams] = None,
    *,
    movable_uuids: Optional[Set[str]] = None,
    legalize_passes: int = 1,
    halo_mm: float = 0.0,
    skip_tidy: bool = False,
    extra_passes: int = 0,
    extra_power_nets: Collection[str] = (),
    progress_cb: Optional[Callable[[str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> PlacementChainResult:
    """Run the place → legalize → tidy chain on ``model`` (model-side).

    ``stage1_params`` drives the place stage; ``None`` uses engine defaults
    with ``max_iterations`` 1000. The legalize budget is 80% of the
    stage-1 ``max_iterations``. ``halo_mm`` (>0) overrides ``wall_halo_m``
    on the legalize/tidy stages ("leave room"); 0 keeps the filed presets.
    ``extra_passes`` re-runs a fat legalize until ``check_legality`` is
    clean (0 = classic three-stage). Cancellation is checked between
    stages; a cancelled chain returns its partial result with
    ``cancelled=True`` and the partial cumulative deltas.
    """
    t0 = time.perf_counter()
    base = stage1_params if stage1_params is not None else PlacementParams()
    legalize_iters = max(0, int(LEGALIZE_BUDGET_FRACTION * int(base.max_iterations)))
    halo_ov = {"wall_halo_m": halo_mm * 1e-3} if halo_mm > 0 else {}

    work = model
    stages: List[ChainStage] = []
    label_sum: Dict[str, Tuple[float, float]] = {}
    last_proposal = None
    last_residuals: Tuple[Tuple[str, str, float], ...] = ()
    cancelled = False

    def _run(name: str, params: PlacementParams, count_unjam: bool = False) -> bool:
        nonlocal work, last_proposal, last_residuals, cancelled
        if should_cancel is not None and should_cancel():
            cancelled = True
            return False
        if progress_cb is not None:
            progress_cb(name)
        proposal = run_placement(work, params, movable_uuids,
                                 extra_power_nets=extra_power_nets)
        last_proposal = proposal
        last_residuals = tuple(getattr(proposal, "label_residuals", ()) or ())
        deltas = proposal.deltas or {}
        work = apply_deltas(work, deltas,
                            label_deltas=getattr(proposal, "label_deltas", None))
        applied = sum(1 for d in deltas.values()
                      if any(abs(float(c)) > 1e-12 for c in d))
        for u, ld in (getattr(proposal, "label_deltas", None) or {}).items():
            px, py = label_sum.get(u, (0.0, 0.0))
            label_sum[u] = (px + float(ld[0]), py + float(ld[1]))
        stage = ChainStage(
            name=name,
            applied=applied,
            skipped=len(deltas) - applied,
            iterations=int(getattr(proposal, "iterations", 0)),
            stop=getattr(proposal, "stop_reason", "budget"),
            legal=bool(getattr(proposal, "legality_is_legal", True)),
            overlaps=len(getattr(proposal, "overlapping_pairs", None) or ()),
            walls=len(getattr(proposal, "wall_violations", None) or ()),
            unjam_trips=(len(getattr(proposal, "unjam_trips", None) or ())
                         if count_unjam else None),
            metrics=tidy_summary(work),
        )
        stages.append(stage)
        return True

    _run("place", base)
    for r in range(max(1, int(legalize_passes))):
        name = "legalize" if r == 0 else "legalize%d" % (r + 1)
        if not _run(name, PlacementParams.from_dict(
                dict(LEGALIZE, max_iterations=legalize_iters, **halo_ov)),
                count_unjam=True):
            break
    if not cancelled and not skip_tidy:
        _run("tidy", PlacementParams.from_dict(dict(TIDY, **halo_ov)))
    if not cancelled:
        for p in range(max(0, int(extra_passes))):
            audit = check_legality(work, {})
            if audit.is_legal:
                stages.append(ChainStage(name="audit%d" % p))
                break
            if not _run("separate%d" % p, PlacementParams.from_dict(
                    dict(LEGALIZE, max_iterations=EXTRA_PASS_ITERATIONS,
                         **halo_ov))):
                break
            # CLI parity: the separate stage records the pre-pass audit
            # counts that justified the re-run.
            stages[-1].overlaps = len(audit.overlapping_pairs or ())
            stages[-1].walls = len(audit.wall_violations or ())

    orig_by_uuid = {fp.uuid: fp for fp in model.footprints
                    if getattr(fp, "uuid", None)}
    deltas: Dict[str, Tuple[float, float, float]] = {}
    for fp in work.footprints:
        u = getattr(fp, "uuid", None)
        if not u or fp.locked:
            continue
        o = orig_by_uuid.get(u)
        if o is None:
            continue
        dx = float(fp.x_mm) - float(o.x_mm)
        dy = float(fp.y_mm) - float(o.y_mm)
        da = float(fp.angle_deg) - float(o.angle_deg)
        if dx or dy or da:
            deltas[u] = (dx, dy, da)

    return PlacementChainResult(
        model=work,
        deltas=deltas,
        label_deltas=label_sum,
        label_residuals=last_residuals,
        stages=stages,
        last_proposal=last_proposal,
        wall_s=round(time.perf_counter() - t0, 1),
        cancelled=cancelled,
    )