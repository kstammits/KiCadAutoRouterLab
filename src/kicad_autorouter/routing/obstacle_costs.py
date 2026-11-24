"""Shared cost-grid constants (single owner for occupancy split)."""
from __future__ import annotations
FREE = 0
COURTYARD = 25
POUR = 35
BLOCKED = 100
HIGH_COST = 50
EDGE_KEEPOUT = 80
FANOUT_HALO_INNER = 500
FANOUT_HALO_OUTER = 100
THT_EXCLUSION = 10000
FANOUT_HALO_STEEP = 800
# Space-awareness tier: soft halo over not-yet-routed nets' pads so the
# search detours around future breakout room. Below FANOUT_HALO_OUTER
# and far below SECONDARY_BLOCKED: a nudge, never a wall or a trap.
CONGESTION_HALO = 60
