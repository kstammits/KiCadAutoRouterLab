"""Grouped routing configs: search budget and smoothing knobs.

Leaf module — imports nothing from ``routing``, so ``params.py`` owns one of
each (ADR 0019: shared types live in leaf modules; stages import params,
params never imports a stage, so no cycle is possible).

``RoutingParams`` keeps the historical flat attribute names as delegating
properties, so stage code, ``to_dict``/``from_dict``, the UI sliders and the
gallery JSON all keep using flat keys unchanged. A stage that wants one
object reads ``params.search`` / ``params.smoothing``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SearchCfg:
    """A* search budgets and the pair-window ladder (A* path only).

    Readers: ``router.py``, ``router_neighbors.py``, ``router_windows.py``,
    ``stage_flight.py``, ``router_diag.py``, ``stage_grid.py``.
    """

    heuristic_weight: float = 3.0  # Weighted-A* greediness (lower respects penalties)
    max_expansions: int = 2_000_000  # A* node-expansion cap per search (fail fast, don't hang)
    max_expansions_per_net: int = 4_000_000  # Fail-fast cap on total expansions across
    # one net's pair-searches (0 = no cap). Bounds the ~n-1 capped A* searches × window
    # retries that make dense multi-terminal nets burn tens of millions of expansions;
    # failing nets report the budget in their failure reason instead of hanging the job.
    # Sized so one budget-burn stays under ~100s even at the worst observed rate
    # (~20ms/kexp on large boards); healthy nets route far below this (DCCF 20-net
    # batch: 1.3M total).
    max_attempts_per_net: int = 5  # Retry attempts per net (advance-gated: no-progress
    # retries fail fast, so idle extra attempts cost nothing)
    relief_expansions_per_net: int = 0  # A* budget for a congestion-relief shove (evict
    # box blockers, reroute the failed net solo). 0 = inherit the net's own
    # max_expansions_per_net, so relief gets a fair search instead of a tiny cap that
    # strands a net whose corridor opened under eviction. A >0 value caps relief to
    # min(net cap, this); relief never runs uncapped (0 net cap falls back to 4M).
    window_margin_cells: int = 32  # Initial A* bbox dilation around a pair (cells)
    window_growth: float = 2.0  # Search-window expansion factor per retry
    window_retries: int = 3  # Window attempts per pair (last = full board)


@dataclass
class SmoothingCfg:
    """Corner fillets and smoother engagement (shaping pass).

    Readers: ``route_raw.py``, ``smooth_core.py``, ``smooth_pass.py``,
    ``stage_flight.py``, ``stage_smooth.py``, ``biarc.py``, ``tangent.py``;
    polish/reflow/egress/lift/viajog read ``smooth_effort`` as the gate on
    whether shaping runs at all.
    """

    arc_fillets: bool = True  # Tangent-arc corner fillets (biarc post-pass). When True,
    # smoothed branches get sharp interior corners replaced with tangent circular arcs
    # (clearance-gated, vias/pins untouched) and emit KiCad (arc) copper. False =
    # straight-segment output (prior behavior).
    arc_max_radius_mm: float = 10.0  # Tangent-length cap for corner fillets;
    # R = t / tan(phi/2). API/POST accepts larger (e.g. 25.4 for a full inch); radii
    # sliders stay hidden, set-and-forget at calibrated default.
    arc_min_leg_mm: float = 0.3  # Corners with a shorter leg keep the sharp joint
    arc_min_radius_mm: float = 1.0  # Minimum curve size: fillets/sweeps whose fitted
    # radius is below this millimeter floor stay sharp joints (chords meeting at the
    # corner point, real contact). Sub-millimeter fillets buy nothing and multiply
    # piece counts; curves are for real corners, not grid-scale wobble. 0 = no floor.
    arc_sample_mm: float = 0.05  # Arc clearance-gate sample spacing
    arc_keep_min_radius_mm: float = 0.0  # Spare open corners admitting >= this fillet
    # radius from the pull-string (same pass, same clearance gate — kept corners always
    # become arcs). Census-tuned: 0.5 adds arcs with fewer sharp leftovers and ~2% wire;
    # 1.0 is nearly inert at default cap, 0.25 buys more arcs at ~4% wire with occasional
    # sharp regressions. 0.0 = legacy shortcut-everything. Staircases still collapse; only
    # corners with roomy legs survive, so this buys broad arcs with air.
    pad_entry_relax: bool = True  # Pad-entry leg-floor relax: endpoint-adjacent corners
    # use half the leg floor, so short terminal nubs still round tangentially into the pad
    # instead of keeping a sharp entry stub. Measured: +12/+9 arcs on tube111/DCCF, wire
    # slightly down, no routability change. False restores the legacy floor.
    smooth_effort: float = 2.0  # Smoother engagement: 0 skips smoothing (raw A*
    # Manhattan), 1 is shortcut-only without arcs, 2 is the full default (arcs + keep
    # radius). Fractional values interpolate the keep radius between anchors; (2, 3]
    # configures a hotter single pass (denser arc sampling, stronger keep). Retries live
    # in polish, not in routing: route time takes one pass, auto-polish runs the
    # deterministic re-attempt ladder. 3 is the high-effort polish rung. Resolved by
    # smooth.resolve_config.
