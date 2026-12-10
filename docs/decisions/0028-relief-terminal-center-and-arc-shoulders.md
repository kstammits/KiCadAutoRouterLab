# ADR-0028: relief keeps THT terminals centered and shoulders smooth

Date: 2026-12-11
Status: proposed (awaiting Karl's line)
Pinned by: `tests/test_copper_integrity.py` (terminal center);
characterization: tube111 s25 `C1TubeOut` / `C2TubeOut`
Implements: AGENTS.md "Shaping commits only audit-clean copper" (0003);
refines relief refit (0024, 0025) and the floating-stub prune (0027)
Supersedes: nothing.

## Context

Relief shove displaces copper along a clearance vector and re-emits the
run. On a 4 mm-jitter tube111 (seed 25) two shipped-copper quality defects
survived every gate:

1. **THT terminal orphaned at the pad boundary.** Routing ended `C2TubeOut`
   at J7 pad3's center (the plated barrel). Relief re-emitted the approach
   ending ~1 mm short, at `(128.30, 48.80)` — just outside the 0.85 mm pad
   radius, overlapping only by the 0.125 mm trace half-width. Electrically a
   connection (1 island), but a through-hole whose feed kisses the annulus
   reads and looks like a missed pin. Copper-on-copper is Gerber-irrelevant,
   yet a solid, centered landing is what we want for a barrel.

2. **Smooth shoulder shipped as a 0.2 mm chord fan.** Routing gave
   `C1TubeOut`'s wide curve one fillet arc; relief pushed it and re-emitted
   the shoulder as 31 tracks / 0 arcs — a beaded chain of ~0.2 mm chords.
   The biarc refit (`_polish_payload` → `_refit_chain_copper`) that exists to
   collapse that fan was skipped because the **re-shove guard** vetoed it:
   the chords left the net at 0.494 mm vs a 0.500 mm rule (corridor-bound,
   never actually cleared), yet the guard read `_chord_own >= rule - tol`
   and treated that sub-rule chord as "relieved," then vetoed the arc for a
   0.010 mm rounding-level margin trade. The comment already said a
   corridor-bound net should refit freely; the code contradicted it. It was
   also **all-or-nothing**: one chain refusing the arc gate aborted the arc
   for the whole net.

## Decision

- **Terminal-to-center stage.** Add `attach_tht_terminals_to_center`, a
  terminal shaping stage after the floating-stub prune: for each net, for
  each of its `is_through_hole` pads, if the nearest attached free endpoint
  is at the pad but short of center, emit a short radial feed from that
  endpoint to the pad center (endpoint's layer/width). Scope:
  THT only (a barrel has a real center to land on; SMD keeps copper-on-
  copper), only when a net endpoint is already within `_THt_ATTACH_MAX_MM`
  of the pad (farther = a split the audit owns, not something to fake), and
  skipped when an endpoint is already within `_THt_SNAP_MM` (0.15 mm) of
  center. The feed overlaps the net's own pad copper, so it can neither
  split nor short the board.
- **Per-chain refit adoption.** `_polish_payload` no longer aborts the whole
  net when one chain's refit is refused; each moved chain refits
  independently, adopted where the arc gate passes, keeping its own vetted
  chords where it does not. Refused chains are excluded from the drop set so
  their chords are never removed.
- **Re-shove guard protects only achieved relief.** The veto now requires
  `_chord_own >= rule` (the chords actually reached the clearance rule), not
  `>= rule - tol`. A chord still under the rule is a corridor-bound net
  relief could only ease; such a net refits freely, trading a fraction of a
  micron of margin for real smoothing.

## Consequences

- `C2TubeOut` (s25) now lands exactly at J7's center; `C1TubeOut` ships its
  wide shoulder as one arc (11 tracks + 1 arc) instead of a 31-chord fan.
- The feed stage is unconditional (no param, no wire-key change); it adds
  tiny same-net stubs inside THT pads, invisible on the Gerber, and is
  island/short-neutral by construction.
- `SHOVE_DEBUG` refit logs now tag the net, so a veto reason is attributable.

## Rejected alternatives

- Fix only in relief's tail/anchor logic (why the terminal moved): narrower
  than the shipped outcome we want — any future shaper could re-orphan a
  terminal, so a terminal-stage guarantee is the durable rule.
- Center SMD pads too: an SMD has no plated barrel center; driving copper to
  its center adds a visible asymmetric stub for no electrical gain.
- Keep the all-or-nothing refit and just relax the guard: would still lose
  the arc for any net with one unrefusable chain (e.g. a straight leg).
