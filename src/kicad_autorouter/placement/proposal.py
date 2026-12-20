"""PlacementProposal dataclass: result of a placement run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class PlacementProposal:
    """Result of a placement run: per-footprint deltas keyed by UUID + diagnostics.

    Deltas are (dx_mm, dy_mm, dangle_deg) per movable footprint.
    ``stop_reason`` is one of "converged" / "stalled" / "budget" / "empty"
    (semantics in AGENTS.md + docs/si_force_laws.md). ``residual_max_force_N``
    is the largest final net-force norm (N, post-friction). ``frames`` /
    ``force_frames`` (opt-in via ``record_frames``) hold sampled poses and
    per-cause forces for the SVG motion player; frames tolerate 3-tuples.
    ``depenetrated`` flags a post-loop geometric eject; ``skipped_uuidless``
    counts uuid-less footprints exempt from physics. ``label_deltas``
    (orbit mode) maps footprint UUID to label offset from its filed anchor.
    ``label_residuals`` lists labels the finish depenetration could not
    clean (uuid, text, overlap mm2).
    """

    deltas: Dict[str, Tuple[float, float, float]]
    iterations: int
    final_max_disp_mm: float
    elapsed_s: float
    params: dict
    forces: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    force_components: Dict[str, Dict[str, Tuple[float, float]]] = field(
        default_factory=dict
    )
    frames: List[Dict[str, Tuple[float, float, float]]] = field(default_factory=list)
    force_frames: List[Dict[str, Dict[str, Tuple[float, float]]]] = field(
        default_factory=list
    )
    label_deltas: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    frame_stride: int = 1
    stop_reason: str = "budget"
    residual_max_force_N: float = 0.0
    # True when the post-loop de-penetration eject moved parts: the final
    # pose is geometric ejection, not pure force settle, and
    # residual_max_force_N was re-read at the ejected pose. A "converged"
    # run with this set settled its dynamics, then got pushed — headless
    # callers deciding "run again" should weigh it like attention, not rest.
    depenetrated: bool = False
    # Footprints (real + ghost) skipped for lack of a uuid. See class doc.
    skipped_uuidless: int = 0
    # Legality fields (post-hoc geometric check on final positions)
    legality_is_legal: bool = True
    overlapping_pairs: Tuple[Tuple[str, str, float], ...] = ()
    wall_violations: Tuple[Tuple[str, float], ...] = ()
    max_pair_overlap_mm2: float = 0.0
    max_wall_penetration_mm: float = 0.0
    exempt_pairs: Tuple[Tuple[str, str], ...] = ()
    # Refs whose declared courtyard outline is drafting debris (e.g. Fab
    # layers carrying only pin-marker dots): collision, mass, and the SVG
    # all fall back to the pad bounding box for these parts. Surfaced so a
    # bad library footprint is visible instead of silently body-less.
    degenerate_bodies: Tuple[str, ...] = ()
    # In-loop unjam hops: one entry per trapped-part trip
    # (uuid, dx_mm, dy_mm, trip_index). Empty when unjam is off or no trap
    # fired. Headless callers use it to tell a hop-assisted settle from a
    # clean one.
    unjam_trips: Tuple[Tuple[str, float, float, int], ...] = ()
    # Labels the finish depenetration could not clean: (uuid, text,
    # overlap_area_mm2) for each still-dirty label — bound-limited (no
    # clean spot in the orbit ellipse; it stays put) or improved but
    # still overlapping. The mechanism tries alternate positions first;
    # this is what is left, reported not re-moved. Empty when every
    # label settled clean.
    label_residuals: Tuple[Tuple[str, str, float], ...] = ()
    # Debug instrumentation (only populated when params.debug is True).
    # Keys: "per_iteration" (list of per-iteration snapshots), "depen"
    # (before/after overlap + steps applied for the depenetration pass),
    # "label_samples" (stride-sampled label node + parent-carried anchor +
    # parent board angle per orbiting label — only when record_frames is
    # also True; raw points for offline overlap/rim analysis, no geometry
    # in-loop).
    debug_trace: dict = field(default_factory=dict)
