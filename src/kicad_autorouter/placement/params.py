"""Placement-dynamics parameters (SI: newtons, meters, seconds).

Geometry inside the solver stays millimeter-native (shapely/Kabsch are
unit-agnostic linear algebra); every force law converts to SI at evaluation
and the integrator runs fully in m/kg/s. Normative formulas:
``docs/si_force_laws.md``.

Timestep fields (dt_s, dt_min_s, dt_max_s) are solver internals: they are
kept in the dataclass for round-trip compat with placement.json and from_dict,
but they are not exposed as UI sliders. The adaptive-dt guard manages them
internally.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields
from typing import Dict

# Trajectory-frame viz precision: 1 micron / 0.01 deg is far below the
# convergence epsilon (~0.01mm) and invisible on SVG, but cuts JSON payload
# ~30% vs full float repr.
FRAME_XY_DECIMALS = 3
FRAME_ANGLE_DECIMALS = 2
FRAME_DEFAULT_MAX = 100

# Stall-rule tolerance multiplier (dimensionless): the stall check compares
# the window-averaged pose shift against STALL_MEAN_EPS_MULT * eps, not eps
# itself. Steady chatter holds window means still to ~1.5 µm while single
# steps swing ~80 µm and real transit moves the mean ~6.6 µm; 4x sits between
# chatter noise and real progress. Deliberately NOT a PlacementParams slider.
STALL_MEAN_EPS_MULT = 4.0


@dataclass(frozen=True)
class PlacementParams:
    """SI placement-dynamics parameters (v2 set; newtons, meters, seconds)."""

    # Step budget; 0 = static force probe (no integration steps, returns
    # initial forces with empty deltas — used by the server force overlay).
    max_iterations: int = 1000
    # Pair repulsion strength (Coulomb-like k/d^2, d in meters).
    repulsion_k_N_m2: float = 2e-9
    # Net attraction spring pull (constant magnitude, newtons).
    attraction_k_N: float = 8e-3
    # Courtyard contact strength (newtons; elastic push-out on collision).
    wall_k_N: float = 0.1
    # Near-miss halo reach (meters). Calibrated 6mm (sweep_wall_hardening.py).
    wall_halo_m: float = 0.006
    # Cross-layer pin halo reach (meters). THT pins protruding onto the far
    # side collide with opposite-side bodies through this near-miss reach
    # instead of the full courtyard halo: a solder fillet needs ~0.7mm of
    # clearance, not the 4-6mm part-outline halo. 0 disables cross-layer
    # pin response entirely (bodies on opposite sides never collide).
    cross_layer_pin_halo_m: float = 0.0007
    # Wall-law exponent (dimensionless, default 2 = quadratic).
    # Quadratic reduces overlaps on real boards (sweep_wall_hardening.py).
    wall_exponent: float = 2.0
    # Deep-penetration cap (mm of penetration depth, 0 = uncapped).
    wall_cap_depth_mm: float = 0.0
    # Velocity blending alpha: fraction of old velocity to retain after
    # rigid projection (0 = fully re-derive from displacement, 1 = keep old).
    # Default 0.7 provides momentum persistence to nudge past wedges.
    momentum_alpha: float = 0.7
    # Tangential assist coefficient: fraction of normal force applied along
    # the tangential direction at contact to help parts slide past each other.
    # 0 = disabled, >0 adds force along the tangential (MTV-perp) axis.
    # Typical values 0.1-0.3. This helps wedged parts slide along walls.
    contact_tangent_gamma: float = 0.15
    # Ghost attraction scale (newtons).
    ghost_k_N: float = 5e-5
    # Viscous damping coefficient (N*s/m).
    damping_Ns_m: float = 0.12
    # Dry-friction scale (N). Each step, a footprint whose NET force
    # (pads summed — canceling contact loads sum out) and rim-equivalent
    # torque both sit below 20*friction_N freezes in place, so
    # pressed-into-wall rests stop chattering. 0 disables. The bar is
    # deliberately tighter than the convergence residual: the ghost/wall
    # legs of the settle threshold stay out, so a part still under real
    # load never freezes. Re-evaluated live every step, so a shoved part
    # unfreezes on its own.
    friction_N: float = 1e-6
    # Timestep (s); adaptive guard halves on energy rise, regrows on fall.
    # Solver internal — not a UI slider.
    dt_s: float = 1e-3
    # Timestep floor (s) and ceiling (s) for the adaptive guard. Solver
    # internals — not UI sliders.
    dt_min_s: float = (1/20) * (1/1000) #5% of a millisecond
    dt_max_s: float = (2/1000) #2 millisecond
    # Speed ceiling (m/s). Enforced on velocities AND, via the rigid-step
    # clamp, on post-projection body motion (translation <= vmax*dt,
    # rotation <= 5 deg/step).
    vmax_m_s: float = 1.0
    # Settled threshold: max pad displacement per step (meters).
    # Calibrated 20 µm (si_force_laws.md): tighter eps fake-settles under
    # contact chatter; this is the honest-floor where residual gate still catches.
    convergence_eps_m: float = 2e-5
    # Stall window (iterations): no NET progress of the window-averaged
    # pose over the window stops the run as "stalled" instead of burning
    # budget. A stalled run sits in place with unserved forces
    # (wedged/chattering with no resolvable drift) — headless callers must
    # treat it like budget (needs attention: move the neighbors), never
    # like converged. 0 disables.
    stall_window: int = 100
    # Footprint mass fallback slope (kg/m^2 of courtyard area).
    mass_density_kg_m2: float = 3.0
    # Minimum part mass (kg).
    mass_floor_kg: float = 1e-9
    # Power-rail attraction trim (dimensionless).
    power_attraction_scale: float = 1.0
    # Decap-chip link strength (dimensionless): weight of supplemental
    # symmetric local links between a small cap and its nearest chip
    # (see placement.model._find_decap_chip_links), overpowering rail
    # fanout. Global rail edges are never boosted. 0 removes decap GND
    # edges and disables local links.
    decap_link: float = 4.0
    # Kill-switch for power participation.
    include_power_nets: bool = True
    # Courtyard-overlap area (mm^2) above which a pair is illegal.
    overlap_tolerance_mm2: float = 0.1
    # Board-wall protrusion depth (mm) above which a part is illegal.
    wall_tolerance_mm: float = 0.1
    # Debug instrumentation: when True, run_placement attaches a debug_trace
    # dict to the proposal with per-iteration per-pad forces/positions and
    # depen-pass diagnostics. Off by default (zero overhead in production).
    debug: bool = False
    # In-dynamics Manhattan snap + row hold (Tidy regime): nearest-mode
    # angle alignment as pad-force couples plus a weak position hold.
    # Stiffnesses are 0 = off (cluster/legalize presets pin them at 0).
    # Angle snaps to compass modes with a mode-agreement gate (diagonal
    # threads far from any mode are left alone); rows get frozen
    # baseline/pitch anchors that override the leash anchor at the same
    # weak stiffness. Wall still wins every shove.
    # Orientation snap stiffness: constant-magnitude tangential couple
    # (N), signed by the mode error. Outliers rotate toward the nearest
    # mode at a steady rate until the error is inside the deadband; parts
    # on a mode feel nothing. Constant (not proportional) because torque
    # stalls under viscous damping before the error closes. Must clear
    # dry friction and the ~2.4 mN convergence-crawl floor at legalize
    # damping.
    align_angle_k_N: float = 0.0
    # Position-hold stiffness (N/m): weak leash toward the pose held at the
    # last align recompute — or toward the frozen row baseline/pitch frame
    # for row-engaged parts — so a rotating body settles instead of
    # drifting. Anchors refresh as the board moves; sustained wall pressure
    # still ejects (wall_k >> align hold).
    align_pos_k_N_m: float = 0.0
    # Consensus error below this (degrees) is not an outlier: no torque.
    align_deadband_deg: float = 10.0
    # Neighbor search radius for the mode-agreement and row graphs
    # (meters, SI; the UI displays millimeters). Only the k-nearest (k=6)
    # parts inside count.
    align_radius_m: float = 0.020
    # Label clearance (meters, SI): collision reach around the estimated
    # text bbox (see the halo helpers in board_model.labels). Contact halos
    # are font-relative now (LABEL_HALO_FONT_FRACTION), so this only sizes
    # how closely a label may sit to bodies — never the orbit disc (that
    # is label_orbit_m). 5 mm typical; larger values give more board space.
    label_clearance_m: float = 0.005
    # Label orbit radius (meters, SI): the clamp disc around the orbit
    # home that orbiting labels live in. The disc is the escape backstop
    # (radius 3.5 mm fits the filed layout's home_dist p50 of 3.44 mm);
    # the float zone inside it is sized by label_slack_m below.
    label_orbit_m: float = 0.0035
    # Label slack radius (meters, SI): free-float zone around the parent
    # centroid where the spring pulls nothing — contact owns the placement
    # and friction freeze is the settle state. Beyond it the same
    # mass-proportional spring acts on the excess, so the force is
    # continuous at the boundary. Small (0.5 mm) so labels parked far away
    # in empty space still feel the pull home; the spring fetches, contact
    # decides the rest spot. 0.0 disables: full spring to the centroid.
    label_slack_m: float = 0.0005
    # In-loop unjam for locked-trapped parts (legalize regime): when a
    # movable part shows no window-mean progress while contact + attraction
    # stay loaded against an immovable blocker (locked body or board wall),
    # it takes one bounded rigid hop per window around the corner instead
    # of sitting in force equilibrium. Off by default; legalize enables it.
    unjam_enabled: bool = False
    # Hop length per trip (mm): clears the 0.5 mm legalize halo with margin
    # while staying a local slide (wall law vets the landing next step).
    unjam_hop_mm: float = 1.0
    # Max hops per part per run: escalates once (1x then 2x length), then
    # reports honestly via legality instead of kicking forever.
    unjam_max_trips: int = 3

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict, strict: bool = False) -> "PlacementParams":
        """Build params from a JSON-style dict; missing keys take defaults and
        unknown keys are ignored (so the UI may POST partial param sets).

        ``dt_min_s``/``dt_max_s`` are solver-internal timestep guards; they are
        never exposed on the UI and are deliberately not user-controllable, so
        any values present in ``data`` (e.g. a stale placement.json round-trip)
        are dropped here and the dataclass defaults take over. This keeps
        lowering ``dt_s`` from ever failing validation against a stale
        ``dt_min_s``.

        ``strict``:
          - ``False`` (default): drop unknown keys (current behavior).
          - ``True``: raise ``ValueError`` listing the unknown keys.
        """
        payload = dict(data)
        known = {f.name for f in fields(cls)}
        unknown = sorted(k for k in payload if k not in known)
        if strict and unknown:
            raise ValueError(f"unknown placement params: {unknown}")
        params = cls(**{
            name: payload[name] for name in known
            if name in payload and name not in ("dt_min_s", "dt_max_s")
        })
        _validate(params)
        return params


def _validate(params: PlacementParams) -> None:
    numeric = (
        "repulsion_k_N_m2",
        "attraction_k_N",
        "wall_k_N",
        "wall_halo_m",
        "cross_layer_pin_halo_m",
        "ghost_k_N",
        "damping_Ns_m",
        "friction_N",
        "dt_s",
        "dt_min_s",
        "dt_max_s",
        "vmax_m_s",
        "convergence_eps_m",
        "mass_density_kg_m2",
        "mass_floor_kg",
        "power_attraction_scale",
        "decap_link",
        "wall_exponent",
        "wall_cap_depth_mm",
        "overlap_tolerance_mm2",
        "wall_tolerance_mm",
        "align_angle_k_N",
        "align_pos_k_N_m",
        "align_deadband_deg",
        "align_radius_m",
        "label_clearance_m",
        "label_orbit_m",
        "label_slack_m",
        "unjam_hop_mm",
    )
    for name in numeric:
        value = getattr(params, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number")
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
    for name in ("dt_s", "dt_min_s", "dt_max_s", "vmax_m_s", "wall_halo_m", "align_radius_m"):
        if getattr(params, name) <= 0:
            raise ValueError(f"{name} must be > 0")
    if not (0.0 <= params.align_deadband_deg <= 90.0):
        raise ValueError("align_deadband_deg must be in [0.0, 90.0]")
    if params.dt_min_s > params.dt_s:
        raise ValueError("dt_min_s must be <= dt_s")
    if params.dt_s > params.dt_max_s:
        raise ValueError("dt_s must be <= dt_max_s")
    if params.power_attraction_scale < 0:
        raise ValueError("power_attraction_scale must be >= 0")
    if params.wall_exponent < 1.0:
        raise ValueError("wall_exponent must be >= 1.0 (p < 1 is singular at the halo edge)")
    if not (0.0 <= params.momentum_alpha <= 1.0):
        raise ValueError("momentum_alpha must be in [0.0, 1.0]")
    gamma = params.contact_tangent_gamma
    if isinstance(gamma, bool) or not isinstance(gamma, (int, float)):
        raise ValueError("contact_tangent_gamma must be a number")
    if not math.isfinite(gamma) or gamma < 0.0:
        raise ValueError("contact_tangent_gamma must be finite and >= 0.0")
    if not (0.0 <= params.label_clearance_m <= 0.05):
        raise ValueError("label_clearance_m must be in [0.0, 0.05] (meters)")
    if not (0.0 <= params.label_orbit_m <= 0.05):
        raise ValueError("label_orbit_m must be in [0.0, 0.05] (meters)")
    if not (0.0 <= params.label_slack_m <= 0.05):
        raise ValueError("label_slack_m must be in [0.0, 0.05] (meters)")
    if params.decap_link < 0:
        raise ValueError("decap_link must be >= 0")
    if not isinstance(params.include_power_nets, bool):
        raise ValueError("include_power_nets must be a boolean")
    if not isinstance(params.debug, bool):
        raise ValueError("debug must be a boolean")
    if isinstance(params.max_iterations, bool) or not isinstance(
        params.max_iterations, int
    ):
        raise ValueError("max_iterations must be an integer")
    if params.max_iterations < 0:
        raise ValueError("max_iterations must be >= 0 (0 = static force probe: no steps, initial forces only)")
    if isinstance(params.stall_window, bool) or not isinstance(
        params.stall_window, int
    ):
        raise ValueError("stall_window must be an integer")
    if params.stall_window < 0:
        raise ValueError("stall_window must be >= 0 (0 = disabled)")
    if not isinstance(params.unjam_enabled, bool):
        raise ValueError("unjam_enabled must be a boolean")
    if isinstance(params.unjam_max_trips, bool) or not isinstance(
        params.unjam_max_trips, int
    ):
        raise ValueError("unjam_max_trips must be an integer")
    if params.unjam_max_trips < 0:
        raise ValueError("unjam_max_trips must be >= 0 (0 = disabled)")
