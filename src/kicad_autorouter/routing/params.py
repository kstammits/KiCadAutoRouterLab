"""Routing configuration: params, validation, per-net width/clearance policy.

Leaf module: configuration + validation + per-net width/clearance
resolution (pure policy over ``BoardModel`` predicates). Grid/terminal
geometry (``RoutingGrid``, ``board_to_grid``) stays in ``pipeline.py``.
``pipeline.py`` re-exports these names so existing imports keep working.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Collection, Dict, List, Optional

from ..board_model import (
    BoardModel,
    netclass_clearance,
    resolve_track_width_mm,
)


@dataclass
class RoutingParams:
    """Routing configuration parameters."""
    grid_resolution_mm: float = 0.1
    margin_mm: float = 2.0
    via_cost_mm: float = 5.0          # Via cost in mm wire equivalent
    track_width_mm: float = 0.25      # Default signal track width
    power_width_mm: float = 0.5       # Power/ground track width
    clearance_mm: float = 0.21        # Default clearance between tracks (0.2 rule + 0.01 safety)
    via_size_mm: float = 0.8          # Via outer diameter
    via_drill_mm: float = 0.4         # Via drill diameter
    max_attempts_per_net: int = 5     # Retry attempts per net (advance-gated: no-progress retries fail fast, so idle extra attempts cost nothing)
    run_drc: bool = False             # Run DRC after routing (slow)
    debug: bool = False               # Enable debug output (cost grid, search frontier)
    net_widths: Dict[str, float] = field(default_factory=dict)  # Explicit per-net trace widths (override)
    heuristic_weight: float = 3.0     # Weighted-A* greediness (lower respects penalties)
    max_expansions: int = 2_000_000   # A* node-expansion cap per search (fail fast, don't hang)
    max_expansions_per_net: int = 4_000_000  # Fail-fast cap on total
    # expansions across one net's pair-searches (0 = no cap). Bounds the
    # ~n-1 capped A* searches × window retries that make dense multi-terminal
    # nets burn tens of millions of expansions; failing nets report the
    # budget in their failure reason instead of hanging the job. Sized so
    # one budget-burn stays under ~100s even at the worst observed rate
    # (~20ms/kexp on large boards); healthy nets route far below this
    # (DCCF 20-net batch: 1.3M total).
    max_terminals_per_net: int = 16  # Piecemeal tripwire on net size
    # (grid terminals); larger nets auto-split into terminal chunks
    # (see piecemeal_chunk_terminals) instead of burning hours of
    # Steiner pair-searches in a single flight. 0 = no cap (route whole,
    # no chunking).
    piecemeal_chunk_terminals: int = 12  # Terminals per piecemeal chunk
    # for nets over max_terminals_per_net (consecutive chunks overlap by
    # one terminal so sub-trees join). 0 disables chunking: over-cap nets
    # fail fast with an explicit reason (prior behavior).
    stitch_gnd_vias: bool = True      # Auto-repair GND pour continuity after routing
    strip_gnd_blockers: bool = True  # Evict GND vias/tracks upfront (rebuildable via stitcher);
    # GND-only exception to protected_nets: signal/power copper is never
    # evicted except when explicitly requested, so tracks can't rip each other.
    stitch_vias_max: int = 32         # Cap on auto stitching vias
    stitch_bridges_max: int = 16      # Cap on auto GND bridge tracks (repairs)
    stitch_bridge_max_mm: float = 30.0  # Longest single bridge track
    stitch_bridge_width_mm: float = 0.3  # Bridge track width (narrower than
    # power_width_mm: bridges squeeze through tight pour gaps, so a thin
    # width avoids clearance violations there.
    stitch_min_island_mm2: float = 2.0  # Unfed pour islands below this area
    # are ignored (never stitched, never counted unjoined): a via joining
    # a part-less sliver to the pour connects nothing.
    pour_severance_weight: float = 30.0  # Soft cost for tracks severing a pour (0 disables)
    fanout_margin_mm: float = 0.0  # Extra steering push around foreign pads (soft outer halo + smoother corridor + reservation); 0 = DRC clearance only
    window_margin_cells: int = 32  # Initial A* bbox dilation around a pair (cells)
    window_growth: float = 2.0  # Search-window expansion factor per retry
    window_retries: int = 3  # Window attempts per pair (last = full board)
    corridor: bool = True  # Attempt coarse corridor guidance when initial window fails
    refill_zones: bool = False  # Refill copper pours after routing (kicad-cli --refill-zones --save-board)
    arc_fillets: bool = True  # Tangent-arc corner fillets (biarc post-pass)
    # When True, smoothed branches get sharp interior corners replaced with
    # tangent circular arcs (clearance-gated, vias/pins untouched) and emit
    # KiCad (arc) copper. False = straight-segment output (prior behavior).
    arc_max_radius_mm: float = 10.0  # Tangent-length cap for corner fillets; R = t / tan(phi/2). API/POST accepts larger (e.g. 25.4 for a full inch); radii sliders stay hidden, set-and-forget at calibrated default.
    arc_min_leg_mm: float = 0.3  # Corners with a shorter leg keep the sharp joint
    arc_sample_mm: float = 0.05  # Arc clearance-gate sample spacing
    arc_keep_min_radius_mm: float = 0.0  # Spare open corners admitting >= this fillet radius from the pull-string
    # (same pass, same clearance gate — kept corners always become arcs).
    # Census-tuned: 0.5 adds arcs with fewer sharp leftovers and ~2% wire;
    # 1.0 is nearly inert at default cap, 0.25 buys more arcs at ~4% wire
    # with occasional sharp regressions. 0.0 = legacy shortcut-everything.
    # Staircases still collapse; only corners with roomy legs survive, so
    # this buys broad arcs with air.
    pad_entry_relax: bool = True  # Pad-entry leg-floor relax: endpoint-
    # adjacent corners use half the leg floor, so short terminal nubs
    # still round tangentially into the pad instead of keeping a sharp
    # entry stub. Measured: +12/+9 arcs on tube111/DCCF, wire slightly
    # down, no routability change. False restores the legacy floor.
    smooth_effort: float = 2.0  # Smoother engagement: 0 skips smoothing
    # (raw A* Manhattan), 1 is shortcut-only without arcs, 2 is the full
    # default (arcs + keep radius). Fractional values interpolate the keep
    # radius between anchors; (2, 3] configures a hotter single pass
    # (denser arc sampling, stronger keep). Retries live in polish, not
    # in routing: route time takes one pass, auto-polish runs the
    # deterministic re-attempt ladder. 3 is the high-effort polish rung.
    # Resolved by smooth.resolve_config.
    fanout_planes: bool = False  # Via-to-plane stubs for plane-owned nets (inner zones)
    # When True, a ground/power-effective net owning an inner-copper zone
    # (In*.Cu) is satisfied with short outer stubs + through-vias tapping
    # the plane instead of long outer MST tracks. Two-layer preset forces
    # False (prior behavior retained); four-layer preset forces True.
    fanout_plane_vias_max: int = 16  # Cap on plane-fanout vias per route_nets call
    refine_seeds: int = 3  # Candidate orderings tried by refine_routing
    # (baseline current copper + refine_seeds shuffled re-routes; best wins).
    refine_seed: int = 0  # Base RNG seed for refine order shuffles (0 = fixed
    # sequence; reproducible across runs).
    retry_stages: bool = True  # Run the staged post-trial chain in
    # route_with_retry (refine relay, casualty repair, GND/signal shove).
    # False returns the trial-0 result untouched, so a clean board provably
    # costs one pass and recovery stays out of the UI path unless asked.
    spline_pass: bool = False  # Branch-B curvature relax: Laplacian flow on
    # smoothed runs before arc fitting (False = off, byte-identical). Pulls
    # corners into broad bends through the same clearance gate; wire never
    # grows (rejected moves keep the old point).
    spline_iters: int = 8  # Relax passes per run (bounded, early-stops).
    spline_step: float = 0.5  # Fraction toward the neighbors' midpoint per pass.
    allowed_layers: Optional[List[str]] = None  # Copper subset to route on (None = all stackup layers).
    # Enforced in route_nets: terminals on disallowed layers fail the net
    # with an explicit reason, and A* moves / via landings are confined to
    # the allowed subset via the grid shape. The grid itself is outer-only
    # (F.Cu/B.Cu); inner-layer entries validate but do not add routable
    # layers — inner-layer routing is not supported (see board_mode_spec).
    pair_join_max: int = 0  # Pair-join attempts per route_nets call
    # (longest sustained parallel span first, each net in at most one
    # pair). The joiner is re-seated at pair_spacing_mm from the
    # reference spine, kept iff gate-clean, within wire tolerance, and
    # truly uniform. 0 disables joining (prior behavior, byte-identical).
    pair_spacing_mm: float = 1.0  # Target river pitch (center-to-center)
    pair_min_length_mm: float = 5.0  # Shortest joinable shared run
    pair_wire_tolerance: float = 1.10  # Per-net wire cap for join adoption
    # Hot-veto experiment (all default-off / legacy behavior):
    # looser wire + shape gates so smoothers engage, plus a scoped
    # room-changed retry (Stage G). 0 / legacy values = byte-identical.
    polish_wire_tolerance: float = 1.10  # Polish rung + adoption wire cap
    pair_uniform_tol_mm: float = 0.25  # Already-uniform bar (max |d-spacing|)
    pair_max_sharp_gain: int = 0  # Extra sharp joints a join may buy when
    # uniformity improves >=2x (0 = legacy no-new-sharps veto)
    hot_retry_max: int = 0  # Stage-G rescues: vetoed + neighbor nets to
    # re-smooth at effort 3.0 after pair (0 disables the stage entirely)
    hot_retry_wire_tolerance: float = 1.40  # Per-net wire cap for Stage-G retry
    # Parked-branch revival (all default-off / legacy behavior):
    # reflow (Stage E), G1 sweep pairs, chain sweeps, octilinear snap.
    # 0 / False = off, byte-identical.
    reflow_max_nets: int = 0  # Shape-reflow candidates per route_nets call
    # (worst-first by the swoop scorer). 0 disables reflow.
    reflow_wire_tolerance: float = 1.10  # Per-net wire cap for reflow adoption
    reflow_mean_hold: float = 0.99  # Mean-radius hold when sharps drop
    # (hot softens to 0.90: accept sharps-N removal with a smaller mean)
    reflow_mean_eps: float = 1.01  # Mean-radius growth bar at equal sharps
    g1_sweeps: bool = False  # G1 sweep pairs: consecutive fillets merge
    # into tangent-continuous biarcs (per-pair wire growth capped)
    g1_max_wire_factor: float = 1.5  # Per-pair relative wire cap (hot: 2.0)
    g1_max_wire_extra_cells: float = 30.0  # Per-pair absolute wire cap
    # in cells (hot: 60.0)
    sweep_chain_span: int = 0  # Chain sweeps: max edges one clean-window
    # arc may span (0 = off, byte-identical). >= 3 joins elbow pairs.
    sweep_chain_max_deg: float = 10.0  # Largest end-tangent break a
    # chain sweep may introduce (hot: 15.0)
    octilinear_snap: bool = False  # Octilinear snap: run headings near
    # 45-degree multiples snap exact (clearance-gated, whole-run reject)
    snap_max_wire_growth: float = 1.02  # Snap whole-run wire cap (hot: 1.10)
    snap_max_drift_cells: float = 2.0  # Snap max waypoint drift in cells
    # (hot: 4.0)
    # Bend-fit sweeps (A1, all default-off / legacy behavior): span
    # shallow-wiggle windows (interiors no sharper than ~30-degree turns)
    # with one circumcircle arc. Complements the noisy pass (needs a
    # jagged step) and the chain pass (needs genuine-turn elbows); 0 =
    # off, byte-identical.
    splfit_span_edges: int = 0  # Max edges one bend-fit arc may span
    # (0 = off, byte-identical). >= 3 joins shallow wiggles.
    splfit_max_deg: float = 10.0  # Largest end-tangent break a bend-fit
    # may introduce where it meets the neighbor stubs
    splfit_max_wire_factor: float = 1.5  # Per-window relative wire cap
    splfit_max_wire_extra_cells: float = 30.0  # Per-window absolute
    # wire cap in cells
    # Via-jog elimination (Stage H, all default-off / legacy behavior):
    # repair hidden kinks across via layer changes. Touchbacks (trace
    # dives into a via and returns along the same line) are spliced out
    # outright; general jogs get a via-local re-smooth. 0 = off,
    # byte-identical.
    viajog_max_nets: int = 0  # Candidate nets per route_nets call
    # (worst-first by via-jog count). 0 disables the stage entirely.
    viajog_min_deg: float = 30.0  # Repair threshold: only jogs breaking
    # at least this hard (degrees) are attempted
    viajog_wire_tolerance: float = 1.20  # Per-net wire cap for adoption
    # (touchback splices shrink wire; general re-pulls may buy some
    # copper to unwind a kink — the score arbitrates the trade)
    viajog_window_mm: float = 5.0  # Look distance around the via: branch
    # waypoints within this path distance (mm) of the via form the
    # repair window, so nearby copper is in scope for the splice
    river_max_windows: int = 0  # Shared-window redraws per route_nets
    # call (most-non-uniform first). 0 disables the stage entirely.
    river_window_mm: float = 5.0  # Window disc radius: runs crossing
    # one disc with matching entry/exit zones form a window
    river_entry_tol_mm: float = 2.0  # Entry/exit zones match within
    # this distance (either flow direction)
    river_min_length_mm: float = 3.0  # Minimum in-window run length
    river_spacing_mm: float = 1.0  # Target river pitch (center to
    # center); outer runs sit at k * spacing from the spine
    river_wire_tolerance: float = 1.20  # Per-net wire cap for adoption
    # (redraws may buy copper to build uniformity — score arbitrates)
    river_uniform_tol_mm: float = 0.25  # Already-uniform bar: max
    # |distance - pitch| over the span (same bar as the pair-joiner)
    river_max_sharp_gain: int = 0  # Sharp joints the redraw may add
    lift_max_joints: int = 0  # Corner lifts per route_nets call
    # (worst-first by kink angle). 0 disables the stage entirely.
    lift_dist_mm: float = 2.0  # Max outward lift of the corner
    # (largest lift attempted first; the wire cap is the backstop)
    lift_wire_tolerance: float = 1.50  # Per-net wire cap for adoption
    # (lifts buy copper for radius — authorized to spend it)

    def to_dict(self) -> dict:
        return {
            "grid_resolution_mm": self.grid_resolution_mm,
            "margin_mm": self.margin_mm,
            "via_cost_mm": self.via_cost_mm,
            "track_width_mm": self.track_width_mm,
            "power_width_mm": self.power_width_mm,
            "clearance_mm": self.clearance_mm,
            "via_size_mm": self.via_size_mm,
            "via_drill_mm": self.via_drill_mm,
            "max_attempts_per_net": self.max_attempts_per_net,
            "run_drc": self.run_drc,
            "debug": self.debug,
            "net_widths": dict(self.net_widths),
            "heuristic_weight": self.heuristic_weight,
            "max_expansions": self.max_expansions,
            "max_expansions_per_net": self.max_expansions_per_net,
            "max_terminals_per_net": self.max_terminals_per_net,
            "piecemeal_chunk_terminals": self.piecemeal_chunk_terminals,
            "stitch_gnd_vias": self.stitch_gnd_vias,
            "strip_gnd_blockers": self.strip_gnd_blockers,
            "stitch_vias_max": self.stitch_vias_max,
            "stitch_bridges_max": self.stitch_bridges_max,
            "stitch_bridge_max_mm": self.stitch_bridge_max_mm,
            "stitch_bridge_width_mm": self.stitch_bridge_width_mm,
            "stitch_min_island_mm2": self.stitch_min_island_mm2,
            "pour_severance_weight": self.pour_severance_weight,
            "fanout_margin_mm": self.fanout_margin_mm,
            "window_margin_cells": self.window_margin_cells,
            "window_growth": self.window_growth,
            "window_retries": self.window_retries,
            "corridor": self.corridor,
            "refill_zones": self.refill_zones,
            "arc_fillets": self.arc_fillets,
            "arc_max_radius_mm": self.arc_max_radius_mm,
            "arc_min_leg_mm": self.arc_min_leg_mm,
            "arc_sample_mm": self.arc_sample_mm,
            "arc_keep_min_radius_mm": self.arc_keep_min_radius_mm,
            "smooth_effort": self.smooth_effort,
            "fanout_planes": self.fanout_planes,
            "fanout_plane_vias_max": self.fanout_plane_vias_max,
            "refine_seeds": self.refine_seeds,
            "refine_seed": self.refine_seed,
            "retry_stages": self.retry_stages,
            "pad_entry_relax": self.pad_entry_relax,
            "spline_pass": self.spline_pass,
            "spline_iters": self.spline_iters,
            "spline_step": self.spline_step,
            "allowed_layers": list(self.allowed_layers) if self.allowed_layers is not None else None,
            "pair_join_max": self.pair_join_max,
            "pair_spacing_mm": self.pair_spacing_mm,
            "pair_min_length_mm": self.pair_min_length_mm,
            "pair_wire_tolerance": self.pair_wire_tolerance,
            "polish_wire_tolerance": self.polish_wire_tolerance,
            "pair_uniform_tol_mm": self.pair_uniform_tol_mm,
            "pair_max_sharp_gain": self.pair_max_sharp_gain,
            "hot_retry_max": self.hot_retry_max,
            "hot_retry_wire_tolerance": self.hot_retry_wire_tolerance,
            "reflow_max_nets": self.reflow_max_nets,
            "reflow_wire_tolerance": self.reflow_wire_tolerance,
            "reflow_mean_hold": self.reflow_mean_hold,
            "reflow_mean_eps": self.reflow_mean_eps,
            "g1_sweeps": self.g1_sweeps,
            "g1_max_wire_factor": self.g1_max_wire_factor,
            "g1_max_wire_extra_cells": self.g1_max_wire_extra_cells,
            "sweep_chain_span": self.sweep_chain_span,
            "sweep_chain_max_deg": self.sweep_chain_max_deg,
            "octilinear_snap": self.octilinear_snap,
            "snap_max_wire_growth": self.snap_max_wire_growth,
            "snap_max_drift_cells": self.snap_max_drift_cells,
            "splfit_span_edges": self.splfit_span_edges,
            "splfit_max_deg": self.splfit_max_deg,
            "splfit_max_wire_factor": self.splfit_max_wire_factor,
            "splfit_max_wire_extra_cells": self.splfit_max_wire_extra_cells,
            "viajog_max_nets": self.viajog_max_nets,
            "viajog_min_deg": self.viajog_min_deg,
            "viajog_wire_tolerance": self.viajog_wire_tolerance,
            "viajog_window_mm": self.viajog_window_mm,
            "river_max_windows": self.river_max_windows,
            "river_window_mm": self.river_window_mm,
            "river_entry_tol_mm": self.river_entry_tol_mm,
            "river_min_length_mm": self.river_min_length_mm,
            "river_spacing_mm": self.river_spacing_mm,
            "river_wire_tolerance": self.river_wire_tolerance,
            "river_uniform_tol_mm": self.river_uniform_tol_mm,
            "river_max_sharp_gain": self.river_max_sharp_gain,
            "lift_max_joints": self.lift_max_joints,
            "lift_dist_mm": self.lift_dist_mm,
            "lift_wire_tolerance": self.lift_wire_tolerance,
        }

    @classmethod
    def from_dict(cls, d: dict, strict: bool = False) -> "RoutingParams":
        # Filter to only known keys
        valid_keys = {
            "grid_resolution_mm", "margin_mm", "via_cost_mm",
            "track_width_mm", "power_width_mm", "clearance_mm", "via_size_mm",
            "via_drill_mm", "max_attempts_per_net", "run_drc", "debug",
            "net_widths", "heuristic_weight", "max_expansions",
            "max_expansions_per_net", "max_terminals_per_net",
            "piecemeal_chunk_terminals",
            "stitch_gnd_vias", "strip_gnd_blockers", "stitch_vias_max", "stitch_bridges_max",
            "stitch_bridge_max_mm", "stitch_bridge_width_mm", "stitch_min_island_mm2", "pour_severance_weight", "fanout_margin_mm",
            "window_margin_cells", "window_growth", "window_retries",
            "corridor", "refill_zones", "allowed_layers",
            "arc_fillets", "arc_max_radius_mm", "arc_min_leg_mm",
            "arc_sample_mm", "arc_keep_min_radius_mm", "smooth_effort",
            "fanout_planes", "fanout_plane_vias_max",
            "refine_seeds", "refine_seed", "retry_stages",
            "pad_entry_relax",
            "pair_join_max", "pair_spacing_mm", "pair_min_length_mm",
            "pair_wire_tolerance", "polish_wire_tolerance",
            "pair_uniform_tol_mm", "pair_max_sharp_gain",
            "hot_retry_max", "hot_retry_wire_tolerance",
            "reflow_max_nets", "reflow_wire_tolerance",
            "reflow_mean_hold", "reflow_mean_eps",
            "g1_sweeps", "g1_max_wire_factor", "g1_max_wire_extra_cells",
            "sweep_chain_span", "sweep_chain_max_deg",
            "octilinear_snap", "snap_max_wire_growth", "snap_max_drift_cells",
            "splfit_span_edges", "splfit_max_deg",
            "splfit_max_wire_factor", "splfit_max_wire_extra_cells",
            "viajog_max_nets", "viajog_min_deg",
            "viajog_wire_tolerance", "viajog_window_mm",
            "river_max_windows", "river_window_mm",
            "river_entry_tol_mm", "river_min_length_mm",
            "river_spacing_mm", "river_wire_tolerance",
            "river_uniform_tol_mm", "river_max_sharp_gain",
            "lift_max_joints", "lift_dist_mm",
            "lift_wire_tolerance",
            "spline_pass", "spline_iters", "spline_step",
        }
        unknown = sorted(k for k in d if k not in valid_keys)
        if strict and unknown:
            raise ValueError(f"unknown routing params: {unknown}")
        filtered = {k: v for k, v in d.items() if k in valid_keys}
        if isinstance(filtered.get("allowed_layers"), (list, tuple)):
            filtered["allowed_layers"] = list(filtered["allowed_layers"])
        # Anything else (e.g. a bare string, which list() would shred
        # into characters) is left for _validate_routing_params to reject.
        params = cls(**filtered)
        _validate_routing_params(params)
        return params


def _validate_routing_params(params: "RoutingParams") -> None:
    """Reject corrupt routing params (unvalidated client input otherwise
    reaches grid math as zero-divisors or DoS-scale budgets)."""
    nonneg = (
        "margin_mm", "via_cost_mm", "track_width_mm", "power_width_mm",
        "clearance_mm", "via_size_mm", "via_drill_mm", "heuristic_weight",
        "stitch_bridge_max_mm", "stitch_bridge_width_mm", "stitch_min_island_mm2",
        "pour_severance_weight", "fanout_margin_mm",
        "arc_max_radius_mm", "arc_min_leg_mm", "arc_sample_mm",
        "arc_keep_min_radius_mm",
    )
    # smooth_effort has its own range check below (0..3), so it is not
    # part of the plain nonneg group.
    for name in nonneg:
        value = getattr(params, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number")
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
    if (
        isinstance(params.grid_resolution_mm, bool)
        or not isinstance(params.grid_resolution_mm, (int, float))
        or not math.isfinite(params.grid_resolution_mm)
        or params.grid_resolution_mm <= 0
    ):
        raise ValueError("grid_resolution_mm must be a positive finite number")
    for name in (
        "max_attempts_per_net", "max_expansions", "max_expansions_per_net", "max_terminals_per_net",
        "piecemeal_chunk_terminals", "stitch_vias_max",
        "stitch_bridges_max", "fanout_plane_vias_max", "window_margin_cells", "window_retries",
        "refine_seeds", "refine_seed", "pair_join_max",
        "pair_max_sharp_gain", "hot_retry_max",
        "reflow_max_nets", "sweep_chain_span", "splfit_span_edges",
        "viajog_max_nets", "river_max_windows", "river_max_sharp_gain",
        "lift_max_joints",
    ):
        value = getattr(params, name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
    if params.max_expansions > 100_000_000:
        raise ValueError("max_expansions is capped at 100M per search (single-flight server)")
    if params.max_expansions_per_net > 1_000_000_000:
        raise ValueError("max_expansions_per_net is capped at 1B per net (single-flight server)")
    if params.stitch_vias_max > 100_000 or params.stitch_bridges_max > 100_000:
        raise ValueError("stitch budgets are capped at 100k")
    if params.fanout_plane_vias_max > 100_000:
        raise ValueError("fanout_plane_vias_max is capped at 100k")
    if params.refine_seeds > 8:
        raise ValueError("refine_seeds is capped at 8 (each seed re-routes the set)")
    if params.pair_max_sharp_gain > 10:
        raise ValueError("pair_max_sharp_gain is capped at 10")
    if params.hot_retry_max > 64:
        raise ValueError("hot_retry_max is capped at 64 (scoped Stage-G retry)")
    if params.reflow_max_nets > 64:
        raise ValueError("reflow_max_nets is capped at 64 (worst-first ladder)")
    if params.viajog_max_nets > 64:
        raise ValueError("viajog_max_nets is capped at 64 (worst-first ladder)")
    if params.river_max_windows > 64:
        raise ValueError("river_max_windows is capped at 64 (worst-first ladder)")
    if params.river_max_sharp_gain > 10:
        raise ValueError("river_max_sharp_gain is capped at 10")
    if params.lift_max_joints > 64:
        raise ValueError("lift_max_joints is capped at 64 (worst-first ladder)")
    if params.sweep_chain_span > 128:
        raise ValueError("sweep_chain_span is capped at 128 edges")
    if params.splfit_span_edges > 128:
        raise ValueError("splfit_span_edges is capped at 128 edges")
    if (
        not isinstance(params.window_growth, (int, float))
        or isinstance(params.window_growth, bool)
        or not math.isfinite(params.window_growth)
        or params.window_growth <= 0
    ):
        raise ValueError("window_growth must be a positive finite number")
    if (
        isinstance(params.smooth_effort, bool)
        or not isinstance(params.smooth_effort, (int, float))
        or not math.isfinite(params.smooth_effort)
        or not 0.0 <= params.smooth_effort <= 3.0
    ):
        raise ValueError("smooth_effort must be a finite number in [0, 3]")
    for name in ("pair_wire_tolerance", "polish_wire_tolerance",
                 "hot_retry_wire_tolerance", "reflow_wire_tolerance",
                 "viajog_wire_tolerance", "river_wire_tolerance",
                 "lift_wire_tolerance"):
        value = getattr(params, name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 1.0 <= value <= 2.0):
            raise ValueError(f"{name} must be a finite number in [1.0, 2.0]")
    if (
        isinstance(params.pair_uniform_tol_mm, bool)
        or not isinstance(params.pair_uniform_tol_mm, (int, float))
        or not math.isfinite(params.pair_uniform_tol_mm)
        or not 0.05 <= params.pair_uniform_tol_mm <= 2.0
    ):
        raise ValueError("pair_uniform_tol_mm must be a finite number in [0.05, 2.0]")
    for name, lo, hi in (("pair_spacing_mm", 0.2, 5.0),
                         ("pair_min_length_mm", 1.0, 50.0),
                         ("g1_max_wire_factor", 1.0, 3.0),
                         ("g1_max_wire_extra_cells", 0.0, 500.0),
                         ("sweep_chain_max_deg", 1.0, 45.0),
                         ("snap_max_wire_growth", 1.0, 2.0),
                         ("snap_max_drift_cells", 0.5, 16.0),
                         ("splfit_max_deg", 1.0, 45.0),
                         ("splfit_max_wire_factor", 1.0, 3.0),
                         ("splfit_max_wire_extra_cells", 0.0, 500.0),
                         ("viajog_min_deg", 10.0, 170.0),
                         ("viajog_window_mm", 1.0, 20.0),
                         ("river_window_mm", 1.0, 20.0),
                         ("river_entry_tol_mm", 0.0, 10.0),
                         ("river_min_length_mm", 1.0, 50.0),
                         ("river_spacing_mm", 0.2, 5.0),
                         ("river_uniform_tol_mm", 0.05, 2.0),
                         ("lift_dist_mm", 0.5, 5.0),
                         ("reflow_mean_hold", 0.5, 1.0),
                         ("reflow_mean_eps", 1.0, 2.0)):
        value = getattr(params, name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not lo <= value <= hi):
            raise ValueError(f"{name} must be a finite number in [{lo}, {hi}]")
    for name in (
        "run_drc", "debug", "stitch_gnd_vias", "strip_gnd_blockers",
        "corridor", "refill_zones", "fanout_planes", "arc_fillets",
        "retry_stages", "spline_pass", "pad_entry_relax",
        "g1_sweeps", "octilinear_snap",
    ):
        if not isinstance(getattr(params, name), bool):
            raise ValueError(f"{name} must be a boolean")
    if (
        isinstance(params.spline_iters, bool)
        or not isinstance(params.spline_iters, int)
        or not 0 <= params.spline_iters <= 64
    ):
        raise ValueError("spline_iters must be an integer in [0, 64]")
    if (
        isinstance(params.spline_step, bool)
        or not isinstance(params.spline_step, (int, float))
        or not math.isfinite(params.spline_step)
        or not 0.0 < params.spline_step <= 1.0
    ):
        raise ValueError("spline_step must be a finite number in (0, 1]")
    if not isinstance(params.net_widths, dict) or any(
        not isinstance(v, (int, float)) or isinstance(v, bool)
        or not math.isfinite(v) or v < 0
        for v in params.net_widths.values()
    ):
        raise ValueError("net_widths must map net names to non-negative finite widths")
    if params.allowed_layers is not None and (
        not isinstance(params.allowed_layers, (list, tuple))
        or any(not isinstance(layer, str) for layer in params.allowed_layers)
    ):
        raise ValueError("allowed_layers must be null or a list of layer names")


    # Upper bound on total routing cells (all layers) per route_nets call.
# DCCF at 0.1mm ~= 9.6M cells (routes in ~1s); at 0.05mm ~= 38M cells
# (multi-minute A* + ~150MB g-score arrays). Fail fast above this.
MAX_GRID_CELLS_TOTAL = 12_000_000


def resolve_track_width(model: BoardModel, params: RoutingParams, net_name: Optional[str], extra_power: Collection[str] = ()) -> float:
    """Emitted trace width for a net (thin wrapper over the canonical resolver).

    Precedence: explicit ``params.net_widths`` → board ``(net_class
    trace_width)`` → effective-power heuristic → ``params.track_width_mm``.
    """
    return resolve_track_width_mm(
        net_name,
        net_widths=params.net_widths,
        net_netclass=model.net_netclass,
        net_classes=model.net_classes,
        default_mm=params.track_width_mm,
        power_mm=params.power_width_mm,
        extra_power=extra_power,
    )


def resolve_clearance(model: BoardModel, params: RoutingParams, net_name: Optional[str]) -> float:
    """Clearance for a net: board netclass → ``params.clearance_mm``."""
    if net_name and net_name in model.net_netclass:
        return netclass_clearance(model, net_name, params.clearance_mm)
    return params.clearance_mm
