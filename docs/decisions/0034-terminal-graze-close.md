# 0034 — Graze-level dangling endpoints are closed at the terminal by additive feeds

Date: 2026-12-14
Status: proposed (awaiting Karl's line)
Implements: `routing/flow.py` — `_GRAZE_BAND_MM`, `close_terminal_gaps`
(the terminal pass), its call site in `run_product_flow` (after the THT attach
stage, before the straight merges; `terminal_graze_report` + the `grazes_closed`
stage snapshot), and the widened pour-refill/DRC re-fire trigger.
Pinned by: `tests/test_copper_integrity.py` (behavioral):
`test_smd_graze_endpoint_is_fed_onto_pad_copper`,
`test_joint_void_is_bridged_with_one_feed`,
`test_attached_net_gets_no_terminal_feeds`. Product outcome from the tube111
seed gallery (dangling counts vs the 0032 baseline).
Supersedes: nothing. Refines: 0032 (closes the `copper_dangling` grazes the
sign-off flags), 0028 (extends terminal attachment past THT), 0027 (the fix is
additive — it never loosens the connectivity predicate).
Alternatives rejected: widening `_CONTACT_EPS_MM` or the island predicate to
swallow grazes — 0027 pins strict contact and `test_micron_graze_gap_is_split`
requires a micron gap to stay a split, so the only fix is to add copper; driving
SMD feeds to pad centers — 0028 rejected SMD centers, a feed lands on the pad
copper interior instead; keeping a one-feed-per-pad cap — Karl lifted it for this
pass (a pad carrying two graze legs gets both fed).

## Context

The sign-off dangling audit (0032) reports `copper_dangling` for any track/arc
endpoint that lands on neither the net's own pad/via copper nor a shared
same-net joint. On tube111 seeds 31–36 these are graze-level: a leg stops a
fraction of a grid cell short of the pad, via, or joint it was routed to reach.
The inventory measured three classes — terminal grazes just outside a pad/via,
joint voids between two same-net endpoints, and a handful of true air dead-ends.

The attach stage (0028) closes THT grazes only. Its `is_through_hole` guard
skips SMD and via pads, and its one-feed-per-pad `used` set would suppress a
second leg on the same pad. Groom's tee-spoke feeds run before relief, which can
re-orphan a terminal, so nothing re-closes an SMD graze afterward. The defect is
structural and predates the current pipeline; 0032 only surfaced it.

## Decision

1. **A terminal pass closes every graze.** `close_terminal_gaps` runs after the
   THT attach stage and before the straight merges, on the final copper. It
   extends the attach mechanism — additive feeds written back through
   `apply_routes_to_tree` — to *every* pad (SMD and THT) and every via disc, and
   past pads to same-net joint voids.
2. **Graze band is 0.8 mm** (`_GRAZE_BAND_MM`), 0032's upper bound: an endpoint
   within 0.8 mm of the net's own terminal copper but not on it is a graze and
   gets a feed. Endpoints already on copper, or sharing a joint within
   `_CONTACT_EPS_MM`, are left alone.
3. **One feed per leg** (Karl, 2026-12-14). A pad carrying two graze legs gets
   both fed; the one-feed-per-pad cap the THT stage uses is lifted here.
4. **Feed target is the pad copper interior, not a center.** The feed runs from
   the graze endpoint to the nearest terminal point pushed strictly inside by
   half-width + 0.1 (groom's construction). A via disc's "inside" is its own
   center. 0028's rejection of SMD centers stands.
5. **Joint voids bridge to the nearest same-net endpoint.** An endpoint with no
   terminal in reach bridges the nearest same-net endpoint within the band. A
   `fed` set marks each endpoint that received a bridge so a void pair emits one
   feed, not one per leg.
6. **The pour-refill/DRC re-fire covers graze and attach.** Both stages append
   copper after the pre-merge DRC, so the terminal refill + `kicad-cli` DRC now
   re-run when either changed copper, not only when the straight merge did.
7. **Purely additive.** Every feed overlaps the net's own copper, so it can
   neither split nor short the board. The connectivity predicate (0027) is never
   loosened; the pass only adds copper the audit was already asking for.

## Consequences

- Graze-level `copper_dangling` endpoints are closed on the shipped copper. The
  audit stays advisory (0032), so `nets_routed` and the gallery pass/fail counts
  do not move; the dangling counts fall instead.
- A small amount of extra copper ships (one short feed per closed graze). The
  straight-merge stage that follows can absorb a collinear feed into a longer
  chord.
- The pass never fails the route: it is wrapped so a malformed net leaves the
  shaped copper untouched.
- Product outcome (dangling counts vs the 0032 baseline) is confirmed by the
  tube111 seed gallery, not by the unit tests alone.

## Rejected alternatives

- **Widen the contact epsilon / island predicate.** 0027 pins strict copper
  contact and the micron-graze split test; tightening or loosening the predicate
  would re-break the adopt/commit paths that share it. The defect is fixed by
  adding copper, not by redefining "connected."
- **Drive SMD feeds to pad centers.** 0028 rejected center drives for SMD; a
  center can sit outside an oval/roundrect pad's copper. The feed lands on the
  copper interior instead.
- **One-feed-per-pad.** The THT stage's cap would suppress a second graze leg on
  a pad; Karl lifted it so every graze leg is closed.
- **Close grazes in groom.** Groom's tee-spokes run before relief, which
  re-orphanates terminals; only a terminal pass after relief sees the final
  copper.