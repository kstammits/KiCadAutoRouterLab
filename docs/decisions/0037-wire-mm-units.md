# 0037 — RouteResult.wire_mm is millimeters at every boundary

Date: 2026-12-16
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/router.py` — the net-level result reports the mm value already computed
in the same function (`total_wire * resolution_mm`), not the raw grid-step count.
Pinned by: `tests/test_routing_search.py::TestWireUnits::test_wire_mm_is_millimeters_on_fine_grid`
(structural; a 0.1 mm/cell grid where steps ≠ mm — the old bug reported 100 where the
contract says 10.0). Product outcome = tube111 re-route (base s32 `total_wire_mm`
176.4 → 1385.1 mm at 62/1 with both rails ok), verified by hand.
Supersedes: nothing. Refines: nothing — it restores the units contract that 0036's raw
fallback exposed.
Alternatives rejected: re-measure wire from emitted copper at every consumer (measure.py
already does this for audits; duplicating it inside deltas and gates is the wrong
granularity); normalize at each consumer instead (every delta, keep-if-better comparison,
and the stub gate would need a resolution factor — the producer-side fix is one line).

## Context

`wire_mm` was produced in two units. Every smoothing/shaping producer (`stage_smooth`,
`smooth_pass`, `pair`, the egress and viajog candidates) reports millimeters, but the
router's net-level result reported the grid-step count — the mm conversion was computed
into a local that was then discarded. At 0.1 mm/cell that is 10× too large. It stayed
latent because smoothing overwrote the field before most consumers saw it; 0036's raw
fallback exposed it, because a raw-fallback net's cell-unit `wire_mm` entered the
polish/groom deltas and `total_wire_mm` bookkeeping (base s32 reported 176.4 mm against
a per-net sum of 1397 mm). Two gates were silently vacuous against raw results as well:
the stub-adoption length check (mm ≤ 10×mm — always true) and the keep-if-better
comparisons for raw-fallback nets.

## Decision

1. **The producer converts.** The router reports `total_wire * resolution_mm`.
   `RouteResult.wire_mm` and everything derived from it is millimeters — the same
   contract as every other producer and the same meaning as the field name.
2. **Consumers compare in mm, with no compensation.** The deltas (flow polish/groom,
   reflow, egress, viajog), the keep-if-better gates, and the stub-adoption gate all
   read the field as-is. The gates become real comparisons: a stub is adopted only when
   the smoothed stub is no longer longer than the raw route, which is what the gate
   always claimed to do.
3. **Measurement stays measured from copper.** `total_wire_mm` remains the geometric
   sum of emitted tracks/arcs adjusted by per-net deltas (0016 unchanged); the fix
   corrects the deltas' units, not the measurement source.

## Consequences

base s32 reports 1385.1 mm (honest; was 176.4) at 62/1 with both rails ok; grid0.15 s31
holds 62/1 with 0 signal failures and reports 1460.1 mm. The now-real stub gate cascades
into later nets' searches (a rejected stub changes the stamped occupancy grid), so wire
totals shift between revisions — the scored outcomes (success, rails, DRC) are what
matter, and both boards hold or improve them. Reports (sweep, diagnostics) now show true
per-net lengths for raw-fallback nets.