# 0036 — Emit gate degrades to raw copper before failing

Date: 2026-12-16
Status: proposed (awaiting Karl's line — he ratifies after the emit-gate fix board review)
Implements: `routing/stage_smooth.py` (`_resolve_gate_trip` touch branch: on a touch,
check the pre-smooth search path with `fitted_pieces_violate(raw)` and ship it when clean;
fail loudly only when the raw path also trips). New tally key
`smooth_gate.touch_raw_fallback_adopted`.
Pinned by: `tests/test_routing_smooth.py::test_emit_gate_touch_degrades_to_clean_raw`
(structural; pins both halves — clean raw ships, raw-also-dirty fails loud). The product
outcome is a tube111 re-route (base s32 `+12V`, grid0.15 s31 signals), too slow for the CI
tiers, so it is verified by hand rather than pinned by a behavioral test.
Supersedes: nothing. Refines: 0003 (shaping commits only audit-clean copper — a touch now
reverts to the clean raw path instead of discarding the net), 0031 (degrade to the cheaper
legal outcome rather than fail).
Alternatives rejected: fail loud on touch (the old behavior) — it throws away a DRC-clean
raw route the occupancy grid already guarantees is legal; re-smooth the offending corner —
the offenders are route segments/chords, not fillet arcs, so corner rollback is the wrong
granularity; relax the clearance gate to make the net fit — never (0003, 0022).

## Context

The emit gate already had two fates for a smoothing violation: a *graze* (endpoint-local
raster dust) could be dust-rescued or fall back to the pre-smooth search path, but a
*touch* (`gate_touch_margin` reports the smoothed copper violating clearance against a
foreign pad/via) failed the whole net loudly. That asymmetry was wrong. The raw A\* path
is DRC-clean by construction — the occupancy grid stamps the clearance halos — so a touch
after smoothing is almost always a smoothing artifact, not a real routing failure. Failing
the net at that point discards a route that was always legal.

tube111 evidence: `base s32`'s `+12V` died at the emit gate after only ~106 K expansions
(well inside budget — a smoothing/clearance problem, not a search problem), and `grid0.15
s31` lost two signals (C2InCV, Net-(R16-Pad1)) the same way at 0.078 mm / 0.092 mm against
the 0.21 mm floor. Both are nets the router could have shipped as raw copper.

## Decision

1. **Touch degrades before it fails.** When `gate_touch_margin` reports a touch, the gate
   checks the pre-smooth search path (`fitted_pieces_violate(raw)`). If raw is clean, ship
   raw (tally `touch_raw_fallback_adopted`); the caller stamps the raw copper and the net
   succeeds. If raw also trips, fail loudly exactly as before.
2. **Single fallback, no loops.** Same discipline as the graze branch: one revert to raw,
   re-gated, no re-smoothing loop. Dust rescue stays graze-only — a touch is a real
   clearance violation, not raster dust.
3. **The gate never relaxes.** With no clean copper — smoothed or raw — the net still fails
   loud. 0003 and 0022 hold: only audit-clean copper is ever shipped.

## Consequences

Nets that previously died at the touch gate now ship raw copper instead of failing, so
routing success rises without writing any DRC-dirty copper. Raw paths are less smoothed —
sharper corners, slightly longer wire — but legal, and the sharp joint is the cheaper
outcome (0031). The touch/graze asymmetry is resolved: both now degrade to the raw path.
The decision is pinned structurally (helper return values); the product impact is the
tube111 re-route, verified by hand because a full-board run is too slow for the CI tiers.