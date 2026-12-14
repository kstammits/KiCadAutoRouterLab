"""Routing configuration: params, validation, per-net width/clearance policy.

Leaf module: configuration + validation + per-net width/clearance
resolution (pure policy over ``BoardModel`` predicates). Grid/terminal
geometry (``RoutingGrid``, ``board_to_grid``) stays in ``pipeline.py``.
``pipeline.py`` re-exports these names so existing imports keep working.
"""

from __future__ import annotations

import math
from dataclasses import MISSING, dataclass, field, fields
from typing import Collection, Dict, List, Optional

from ..board_model import (
    BoardModel,
    netclass_clearance,
    resolve_track_width_mm,
)
from .net_order import STRATEGIES as _ROUTE_ORDER_STRATEGIES
from .stage_config import SearchCfg, SmoothingCfg


@dataclass(init=False)
class RoutingParams:
    """Routing configuration parameters.

    Board-wide geometry lives flat; per-stage knobs live in the grouped
    configs in ``stage_config.py`` (``params.search``, ``params.smoothing``)
    and keep their flat attribute names as delegating properties. The
    ``to_dict``/``from_dict`` wire shape is flat and unchanged.
    """
    grid_resolution_mm: float = 0.1
    margin_mm: float = 2.0
    via_cost_mm: float = 5.0          # Via cost in mm wire equivalent
    track_width_mm: float = 0.25      # Default signal track width
    power_width_mm: float = 0.5       # Power/ground track width
    clearance_mm: float = 0.21        # Default clearance between tracks (0.2 rule + 0.01 safety)
    via_size_mm: float = 0.8          # Via outer diameter
    via_drill_mm: float = 0.4         # Via drill diameter
    via_clearance_extra_mm: float = 0.05  # Extra keep-away around via copper (fabricator tolerance distrust); added to every via halo. 0 = legacy behavior.
    run_drc: bool = False             # Run DRC after routing (slow)
    debug: bool = False               # Enable debug output (cost grid, search frontier)
    net_widths: Dict[str, float] = field(default_factory=dict)  # Explicit per-net trace widths (override)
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
    congestion_weight: float = 0.5  # Space awareness: soft cost multiplier over not-yet-routed nets' pads (future breakout room); 0 disables. Scales the CONGESTION_HALO tier, still far below the hard gate.
    route_order: str = "smallest_bbox"  # Attempt order: "netlist" respects the caller's net_names verbatim (GUI composes power/ground first), "smallest_bbox" routes compact terminal bboxes first.
    corridor: bool = True  # Attempt coarse corridor guidance when initial window fails
    refill_zones: bool = False  # Refill copper pours after routing (kicad-cli --refill-zones --save-board)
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
    allowed_layers: Optional[List[str]] = None  # Copper subset to route on (None = all stackup layers).
    # Enforced in route_nets: terminals on disallowed layers fail the net
    # with an explicit reason, and A* moves / via landings are confined to
    # the allowed subset via the grid shape. The grid itself is outer-only
    # (F.Cu/B.Cu); inner-layer entries validate but do not add routable
    # layers — inner-layer routing is not supported (see board_mode_spec).
    # Polish (Stage D): keep-if-better re-smoothing of just-routed copper.
    # polish_wire_tolerance caps how much extra wire a rung may spend.
    polish_wire_tolerance: float = 1.10  # Polish rung + adoption wire cap
    record_stage_trees: bool = False  # Snapshot intermediate copper
    # (post-route, post-egress/reflow/viajog/lift, post-polish) into
    # info["stage_trees"] for before/after review. Off by default:
    # each snapshot holds a full board tree in memory.
    # Parked-branch revival (standard flow): reflow (Stage E) re-smooths
    # the worst-shaped nets with roomier fillet rungs. 0 disables reflow.
    reflow_max_nets: int = 8  # Shape-reflow candidates per route_nets call
    # (worst-first by the swoop scorer). 0 disables reflow.
    reflow_wire_tolerance: float = 1.40  # Per-net wire cap for reflow adoption
    reflow_mean_hold: float = 0.99  # Mean-radius hold when sharps drop
    # (hot softens to 0.90: accept sharps-N removal with a smaller mean)
    reflow_mean_eps: float = 1.01  # Mean-radius growth bar at equal sharps
    # Via-jog elimination (Stage H, standard flow):
    # repair hidden kinks across via layer changes. Touchbacks (trace
    # dives into a via and returns along the same line) are spliced out
    # outright; general jogs get a via-local re-smooth. 0 disables the
    # stage entirely.
    viajog_max_nets: int = 16  # Candidate nets per route_nets call
    # (worst-first by via-jog count). 0 disables the stage entirely.
    viajog_min_deg: float = 30.0  # Repair threshold: only jogs breaking
    # at least this hard (degrees) are attempted
    viajog_wire_tolerance: float = 1.20  # Per-net wire cap for adoption
    # (touchback splices shrink wire; general re-pulls may buy some
    # copper to unwind a kink — the score arbitrates the trade)
    viajog_window_mm: float = 5.0  # Look distance around the via: branch
    # waypoints within this path distance (mm) of the via form the
    # repair window, so nearby copper is in scope for the splice
    # Route-directed pad-exit egress (Stage F, standard flow): nudge the
    # first interior waypoint of each pad exit toward the local route
    # continuation, floored so copper never leaves through an acute pad
    # edge, while copper is still fluid. Runs on freshly routed copper,
    # before reflow. 0 disables egress.
    egress_max_exits: int = 16  # Candidate pad exits per route_nets call
    # (worst-first by relevant-angle deviation). 0 disables the stage.
    egress_dist_mm: float = 1.0  # Max nudge of the first interior
    # waypoint toward the relevant ray (exact correction when closer)
    egress_wire_tolerance: float = 1.10  # Per-net wire cap for adoption
    # (egress straightens exits — authorized a small spend, not a lift)
    lift_max_joints: int = 0  # Corner lifts per route_nets call
    # (worst-first by kink angle). 0 disables the stage entirely.
    # Default off: as late polish the step-away manufactured hairpins
    # (s2j5nt J2/Q2/R32/C1TubeIn); the budget stays for experiments.
    lift_dist_mm: float = 2.0  # Max outward lift of the corner
    # (largest lift attempted first; the wire cap is the backstop)
    lift_wire_tolerance: float = 1.50  # Per-net wire cap for adoption
    # (lifts buy copper for radius — authorized to spend it)
    lift_include_ground: bool = False  # Rank ground nets for lift.
    # Pours carry ground, so GND traces buy nothing: the ranker skips
    # ground nets by default. Opt-in only for pour-less boards.
    # Relief shove (Stage R, standard flow): gentle clearance relief on
    # fully-shaped copper. Runs last, after lift+groom, so each adopted
    # candidate is already biarc-refit (its own smoothing) and nothing
    # downstream rebuilds copper from the now-stale net_routes. The
    # product tree is the source of truth: relief-changed nets are folded
    # into the polish writeback from the tree, so the GUI rebase ships
    # relieved copper. 0 passes or False disables the stage (shipped
    # copper identical to a no-relief run).
    shove_relief: bool = True  # Enable relief shove in the product flow
    shove_passes: int = 2  # Relief sweeps per run (each re-measures
    # pressure worst-first; a sweep adopting nothing ends early). 1-4.
    shove_pressure_mm: float = 0.5  # Spark relief rule: nets with min
    # foreign clearance below this are relief candidates (distinct from
    # clearance_mm, the DRC floor — relief buys headroom, not just DRC).
    # Redundant-loop trim (post-emit, signal only): drop straight tracks
    # that duplicate a connection a fillet arc already makes (the arc
    # sweeps through an intermediate pad, so the chord to it is a loop).
    # Tree-level, island-count-verified (never splits a net). Ground/power
    # loops are intentional and left untouched.
    trim_redundant_loops: bool = True

    # Straightaway merge (terminal, ADR-0031): collapse grid-quantized
    # straight runs into long chords on the final copper, after every
    # shaping stage. Audit-gated per net (short-free, single-island,
    # spark clear) so a merge never ships a squeeze.
    merge_straightaways: bool = True

    # Grouped configs (leaf types in ``stage_config.py``). Search budgets and
    # smoothing knobs live there; the flat names below stay as delegating
    # properties so stages, ``to_dict``/``from_dict``, the UI sliders and the
    # gallery JSON keep using flat keys unchanged.
    search: SearchCfg = field(default_factory=SearchCfg)
    smoothing: SmoothingCfg = field(default_factory=SmoothingCfg)

    def __init__(self, **kwargs) -> None:
        """Accepts the historical flat keys, plus ``search=`` / ``smoothing=``.

        Flat keys belonging to a grouped config (``window_retries``,
        ``arc_fillets``, ``smooth_effort`` …) land inside that config, so every
        existing ``RoutingParams(...)`` call site — engine, UI, scripts, tests,
        gallery JSON — constructs unchanged. An unknown key raises, as the
        generated constructor did.
        """
        search_kw = kwargs.pop("search", None)
        smoothing_kw = kwargs.pop("smoothing", None)
        core: dict = {}
        for key, value in kwargs.items():
            if key in _SEARCH_KEYS:
                search_kw = {**(search_kw if isinstance(search_kw, dict) else {}), key: value}
            elif key in _SMOOTH_KEYS:
                smoothing_kw = {**(smoothing_kw if isinstance(smoothing_kw, dict) else {}), key: value}
            elif key in _CORE_KEYS:
                core[key] = value
            else:
                raise TypeError(f"RoutingParams got an unexpected keyword {key!r}")
        for fld in fields(self):
            if fld.name in ("search", "smoothing"):
                continue
            setattr(self, fld.name, core.get(fld.name, _field_default(fld)))
        self.search = (search_kw if isinstance(search_kw, SearchCfg)
                       else SearchCfg(**(search_kw if isinstance(search_kw, dict) else {})))
        self.smoothing = (smoothing_kw if isinstance(smoothing_kw, SmoothingCfg)
                          else SmoothingCfg(**(smoothing_kw if isinstance(smoothing_kw, dict) else {})))

    # --- flat access into the grouped configs (read + write) ---------------
    # ``ui/server_jobs.py`` sets ``params.smooth_effort = 3.0`` directly, so
    # these are writable, not read-only views.

    @property
    def heuristic_weight(self) -> float:
        return self.search.heuristic_weight

    @heuristic_weight.setter
    def heuristic_weight(self, value: float) -> None:
        self.search.heuristic_weight = value

    @property
    def max_expansions(self) -> int:
        return self.search.max_expansions

    @max_expansions.setter
    def max_expansions(self, value: int) -> None:
        self.search.max_expansions = value

    @property
    def max_expansions_per_net(self) -> int:
        return self.search.max_expansions_per_net

    @max_expansions_per_net.setter
    def max_expansions_per_net(self, value: int) -> None:
        self.search.max_expansions_per_net = value

    @property
    def max_attempts_per_net(self) -> int:
        return self.search.max_attempts_per_net

    @max_attempts_per_net.setter
    def max_attempts_per_net(self, value: int) -> None:
        self.search.max_attempts_per_net = value

    @property
    def relief_expansions_per_net(self) -> int:
        return self.search.relief_expansions_per_net

    @relief_expansions_per_net.setter
    def relief_expansions_per_net(self, value: int) -> None:
        self.search.relief_expansions_per_net = value

    @property
    def window_margin_cells(self) -> int:
        return self.search.window_margin_cells

    @window_margin_cells.setter
    def window_margin_cells(self, value: int) -> None:
        self.search.window_margin_cells = value

    @property
    def window_growth(self) -> float:
        return self.search.window_growth

    @window_growth.setter
    def window_growth(self, value: float) -> None:
        self.search.window_growth = value

    @property
    def window_retries(self) -> int:
        return self.search.window_retries

    @window_retries.setter
    def window_retries(self, value: int) -> None:
        self.search.window_retries = value

    @property
    def arc_fillets(self) -> bool:
        return self.smoothing.arc_fillets

    @arc_fillets.setter
    def arc_fillets(self, value: bool) -> None:
        self.smoothing.arc_fillets = value

    @property
    def arc_max_radius_mm(self) -> float:
        return self.smoothing.arc_max_radius_mm

    @arc_max_radius_mm.setter
    def arc_max_radius_mm(self, value: float) -> None:
        self.smoothing.arc_max_radius_mm = value

    @property
    def arc_min_leg_mm(self) -> float:
        return self.smoothing.arc_min_leg_mm

    @arc_min_leg_mm.setter
    def arc_min_leg_mm(self, value: float) -> None:
        self.smoothing.arc_min_leg_mm = value

    @property
    def arc_min_radius_mm(self) -> float:
        return self.smoothing.arc_min_radius_mm

    @arc_min_radius_mm.setter
    def arc_min_radius_mm(self, value: float) -> None:
        self.smoothing.arc_min_radius_mm = value

    @property
    def arc_sample_mm(self) -> float:
        return self.smoothing.arc_sample_mm

    @arc_sample_mm.setter
    def arc_sample_mm(self, value: float) -> None:
        self.smoothing.arc_sample_mm = value

    @property
    def arc_keep_min_radius_mm(self) -> float:
        return self.smoothing.arc_keep_min_radius_mm

    @arc_keep_min_radius_mm.setter
    def arc_keep_min_radius_mm(self, value: float) -> None:
        self.smoothing.arc_keep_min_radius_mm = value

    @property
    def pad_entry_relax(self) -> bool:
        return self.smoothing.pad_entry_relax

    @pad_entry_relax.setter
    def pad_entry_relax(self, value: bool) -> None:
        self.smoothing.pad_entry_relax = value

    @property
    def smooth_effort(self) -> float:
        return self.smoothing.smooth_effort

    @smooth_effort.setter
    def smooth_effort(self, value: float) -> None:
        self.smoothing.smooth_effort = value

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
            "via_clearance_extra_mm": self.via_clearance_extra_mm,
            "max_attempts_per_net": self.max_attempts_per_net,
            "relief_expansions_per_net": self.relief_expansions_per_net,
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
            "congestion_weight": self.congestion_weight,
            "route_order": self.route_order,
            "window_margin_cells": self.window_margin_cells,
            "window_growth": self.window_growth,
            "window_retries": self.window_retries,
            "corridor": self.corridor,
            "refill_zones": self.refill_zones,
            "arc_fillets": self.arc_fillets,
            "arc_max_radius_mm": self.arc_max_radius_mm,
            "arc_min_leg_mm": self.arc_min_leg_mm,
            "arc_min_radius_mm": self.arc_min_radius_mm,
            "arc_sample_mm": self.arc_sample_mm,
            "arc_keep_min_radius_mm": self.arc_keep_min_radius_mm,
            "smooth_effort": self.smooth_effort,
            "fanout_planes": self.fanout_planes,
            "fanout_plane_vias_max": self.fanout_plane_vias_max,
            "refine_seeds": self.refine_seeds,
            "refine_seed": self.refine_seed,
            "retry_stages": self.retry_stages,
            "pad_entry_relax": self.pad_entry_relax,
            "allowed_layers": list(self.allowed_layers) if self.allowed_layers is not None else None,
            "polish_wire_tolerance": self.polish_wire_tolerance,
            "reflow_max_nets": self.reflow_max_nets,
            "reflow_wire_tolerance": self.reflow_wire_tolerance,
            "reflow_mean_hold": self.reflow_mean_hold,
            "reflow_mean_eps": self.reflow_mean_eps,
            "viajog_max_nets": self.viajog_max_nets,
            "viajog_min_deg": self.viajog_min_deg,
            "viajog_wire_tolerance": self.viajog_wire_tolerance,
            "viajog_window_mm": self.viajog_window_mm,
            "egress_max_exits": self.egress_max_exits,
            "egress_dist_mm": self.egress_dist_mm,
            "egress_wire_tolerance": self.egress_wire_tolerance,
            "lift_max_joints": self.lift_max_joints,
            "lift_dist_mm": self.lift_dist_mm,
            "lift_wire_tolerance": self.lift_wire_tolerance,
            "lift_include_ground": self.lift_include_ground,
            "shove_relief": self.shove_relief,
            "shove_passes": self.shove_passes,
            "shove_pressure_mm": self.shove_pressure_mm,
            "trim_redundant_loops": self.trim_redundant_loops,
            "merge_straightaways": self.merge_straightaways,
        }

    @classmethod
    def from_dict(cls, d: dict, strict: bool = False) -> "RoutingParams":
        # Filter to only known keys
        valid_keys = {
            "grid_resolution_mm", "margin_mm", "via_cost_mm",
            "track_width_mm", "power_width_mm", "clearance_mm", "via_size_mm",
            "via_drill_mm", "via_clearance_extra_mm", "max_attempts_per_net", "run_drc", "debug",
            "net_widths", "heuristic_weight", "max_expansions",
            "max_expansions_per_net", "max_terminals_per_net", "relief_expansions_per_net",
            "piecemeal_chunk_terminals",
            "stitch_gnd_vias", "strip_gnd_blockers", "stitch_vias_max", "stitch_bridges_max",
            "stitch_bridge_max_mm", "stitch_bridge_width_mm", "stitch_min_island_mm2", "pour_severance_weight", "fanout_margin_mm", "congestion_weight", "route_order",
            "window_margin_cells", "window_growth", "window_retries",
            "corridor", "refill_zones", "allowed_layers",
            "arc_fillets", "arc_max_radius_mm", "arc_min_leg_mm",
            "arc_min_radius_mm",
            "arc_sample_mm", "arc_keep_min_radius_mm", "smooth_effort",
            "fanout_planes", "fanout_plane_vias_max",
            "refine_seeds", "refine_seed", "retry_stages",
        "pad_entry_relax",
        "polish_wire_tolerance", "record_stage_trees",
        "reflow_max_nets", "reflow_wire_tolerance",
            "reflow_mean_hold", "reflow_mean_eps",
            "viajog_max_nets", "viajog_min_deg",
            "viajog_wire_tolerance", "viajog_window_mm",
            "egress_max_exits", "egress_dist_mm",
            "egress_wire_tolerance",
            "lift_max_joints", "lift_dist_mm",
            "lift_wire_tolerance",
            "lift_include_ground",
            "shove_relief", "shove_passes", "shove_pressure_mm",
            "trim_redundant_loops", "merge_straightaways",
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


_SEARCH_KEYS = frozenset(f.name for f in fields(SearchCfg))
_SMOOTH_KEYS = frozenset(f.name for f in fields(SmoothingCfg))
_CORE_KEYS = (frozenset(f.name for f in fields(RoutingParams))
              - _SEARCH_KEYS - _SMOOTH_KEYS - {"search", "smoothing"})


def _field_default(f) -> object:
    """Default value of a dataclass field (plain default, or factory result)."""
    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:
        return f.default_factory()
    return None


def _validate_routing_params(params: "RoutingParams") -> None:
    """Reject corrupt routing params (unvalidated client input otherwise
    reaches grid math as zero-divisors or DoS-scale budgets)."""
    nonneg = (
        "margin_mm", "via_cost_mm", "track_width_mm", "power_width_mm",
        "clearance_mm", "via_size_mm", "via_drill_mm", "heuristic_weight",
        "stitch_bridge_max_mm", "stitch_bridge_width_mm", "stitch_min_island_mm2",
        "pour_severance_weight", "fanout_margin_mm",
        "arc_max_radius_mm", "arc_min_leg_mm", "arc_min_radius_mm", "arc_sample_mm",
        "arc_keep_min_radius_mm",
        "shove_pressure_mm",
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
        "relief_expansions_per_net",
        "piecemeal_chunk_terminals", "stitch_vias_max",
        "stitch_bridges_max", "fanout_plane_vias_max", "window_margin_cells", "window_retries",
        "refine_seeds", "refine_seed",
        "reflow_max_nets",
        "viajog_max_nets",
        "egress_max_exits",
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
    if params.reflow_max_nets > 64:
        raise ValueError("reflow_max_nets is capped at 64 (worst-first ladder)")
    if params.viajog_max_nets > 64:
        raise ValueError("viajog_max_nets is capped at 64 (worst-first ladder)")
    if params.lift_max_joints > 64:
        raise ValueError("lift_max_joints is capped at 64 (worst-first ladder)")
    if params.egress_max_exits > 64:
        raise ValueError("egress_max_exits is capped at 64 (worst-first ladder)")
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
    for name in ("polish_wire_tolerance",
                 "reflow_wire_tolerance",
                 "viajog_wire_tolerance",
                 "egress_wire_tolerance",
                 "lift_wire_tolerance"):
        value = getattr(params, name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 1.0 <= value <= 2.0):
            raise ValueError(f"{name} must be a finite number in [1.0, 2.0]")
    for name, lo, hi in (("viajog_min_deg", 10.0, 170.0),
                         ("viajog_window_mm", 1.0, 20.0),
                         ("egress_dist_mm", 0.25, 2.0),
                         ("lift_dist_mm", 0.5, 5.0),
                         ("reflow_mean_hold", 0.5, 1.0),
                         ("reflow_mean_eps", 1.0, 2.0),
                         ("congestion_weight", 0.0, 2.0),
                         ("via_clearance_extra_mm", 0.0, 0.5)):
        value = getattr(params, name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not lo <= value <= hi):
            raise ValueError(f"{name} must be a finite number in [{lo}, {hi}]")
    for name in (
        "run_drc", "debug", "stitch_gnd_vias", "strip_gnd_blockers",
        "corridor", "refill_zones", "fanout_planes", "arc_fillets",
        "retry_stages", "pad_entry_relax",
        "lift_include_ground", "shove_relief", "trim_redundant_loops",
        "merge_straightaways",
    ):
        if not isinstance(getattr(params, name), bool):
            raise ValueError(f"{name} must be a boolean")
    if (
        isinstance(params.shove_passes, bool)
        or not isinstance(params.shove_passes, int)
        or not 0 <= params.shove_passes <= 4
    ):
        raise ValueError("shove_passes must be an integer in [0, 4]")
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
    if not isinstance(params.route_order, str) or params.route_order not in _ROUTE_ORDER_STRATEGIES:
        raise ValueError(
            f"route_order must be one of {sorted(_ROUTE_ORDER_STRATEGIES)}"
        )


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
