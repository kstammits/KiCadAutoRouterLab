# 0042 — Refine adoption never destroys routed copper: carry refused nets' trial-0 copper

Date: 2026-12-17
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/refine.py` — the refusal set (protected or over
`max_terminals_per_net`) rides on `RoutingResult.refused`; `routing/retry.py`
— on refine adoption, `_carry_refused_copper` folds trial-0 copper of
refused-and-routed nets into the winner tree, vetted with the shared short
and dangling predicates before it lands. Adoption wins on a strict
routed-count win or on a carry-assisted merged win; a dirty carry falls
back to plain adoption (when the winner won on routing alone) or keeps
trial 0.
Pinned by: `tests/test_retry.py::TestRouteWithRetry` carry tests (clean
carry, dirty fallback, trial-failed skip, tie flip) and
`tests/test_order_refine.py::test_refine_refuses_protected_and_overcap`
(refusal wiring on both refine paths). Product outcome = netlist-order
product battery s31-s36 with the fix, by hand.
Supersedes: nothing. Refines: 0001 — the tree is the shipped truth, and
an adoption that discards cleanly routed copper ships less truth than it
had; 0003/0022 — gates never relax: the carry is vetted with the same
connectivity predicates every adopt/commit path shares, and a dirty carry
is dropped, never squeezed in.

## Context

The ordering probes (rail_probe2, netlist order) showed the tube111 rails
route in seconds on a near-empty board but die last under the default
smallest_bbox order — a hub land-grab, not a search failure. The
netlist-order product battery then exposed a second, unrelated defect
while testing whether rails-first order wins: **recovery adoption was
destroying copper trial 0 had routed cleanly.**

The mechanism, verified on s33/s34/s35:

1. Trial 0 (netlist order) routes the rails first; some signals then die
   against the stamped landscape (s34: six). Recovery fires.
2. `refine_routing` refuses every net over `max_terminals_per_net`
   (default 16): +12V (21 pads), −12V (17), GND (69). Refused nets are
   never re-routed in the refine trials — the trials run stamp-free and
   route all 60 eligible nets easily.
3. The adoption gate was a bare routed-count win. The refine winner's
   tree contains only eligible-net copper: the rails trial 0 routed
   perfectly are **discarded with the incoming tree** (refine receives
   the pre-routing board, not trial 0's result).
4. Casualty repair gets one solo pass per broken net: it rescued −12V on
   s33/s35 and failed on s34 (both rails dead). The survivors reported
   the cap-refusal message ("21 pads over max_terminals_per_net — shrink
   the set or raise the cap") as their failure reason, masquerading as a
   routing failure.

Pre-fix netlist battery: s31 60/63, s32 62/63 (C1OutCV dangling,
separate defect), s33 61/63 (+12V dead), s34 60/63 (both rails dead),
s35 61/63 (+12V dead), s36 60/63. Wire length collapsed with the copper
(s33: 877 vs ~1426 mm).

The hole is generic: any board where recovery fires while an over-cap
net holds good trial-0 copper loses it. DCCF's GND (69 terminals) is
exposed to the same path whenever its splice failure triggers recovery.

## Decision

1. **Refusals are data.** `refine_routing` records the refusal set on
   `RoutingResult.refused` (both the winner and the all-trials-failed
   kept paths). Retry no longer infers refusals from message strings.
2. **Carry on adoption.** When a refine run is adopted, every refused
   net that trial 0 routed (absent from `failed_reasons`) has its
   `segment`/`arc`/`via` copper copied from the trial-0 tree into the
   winner tree. Failed nets keep their refusal; their partial copper
   stays display-only (never written back).
3. **The carry is vetted, never squeezed.** The merged tree is checked
   with the shared predicates (`net_shorts`, `_net_dangling_ends`):
   refine signals routed stamp-free can cross a carried rail's corridor,
   and copper-on-copper contact is a real short. Dirty carry → dropped;
   the winner adopts as-is when it won on routing alone, otherwise trial
   0 stands.
4. **Ties can flip on the merged count.** Refine routing alone tying
   trial 0 no longer strands clean rails: if the merged board (winner +
   carried copper) strictly beats trial 0's routed count, the merged
   board is adopted. (s31/s36 tie at 60 = 60 on routing alone; merged
   62 wins.)
5. **Bookkeeping follows the copper.** Carried nets' `net_routes` and
   `width_map` entries fold in with the tree — copper invisible to
   shaping, census, and Polish is the `_adopt_shove_fixes` lesson
   re-learned the hard way. `info["refine_carry"]` reports
   `{carried, vet}` for the logs.

Alternatives rejected: passing trial 0's tree as refine's incoming tree
(the trials then face the rail stamps — the exact land-grab that killed
the signals in trial 0 returns, and adoption stops firing); letting
refine re-route over-cap nets chunked per trial (3× the trial cost on
the biggest nets to avoid one copy); raising `max_terminals_per_net` to
24 (tube111 tuning — Karl's standing rule: the default path stays
generic; the cap gate itself is sound cost control, the hole was the
adoption, not the cap); ripping carried segments that short (too clever:
the victim selection is the router's job, not the carry's).

## Consequences

Pinned: fast tier 311 (up from 307 — the four carry tests), structural 518
unchanged. Product measurement (netlist-order product battery s31-s36
post-fix, plus the s33 smallest_bbox smoke):

- **All seven boards are byte-identical to pre-fix.** The carry builds
  correctly (instrumented probe s33: refusals {+12V, −12V, GND}, carry
  candidates [+12V, −12V], 199 copper nodes) but the shared-predicate vet
  rejects it every time: the refine winner's signals route *stamp-free* —
  no rails, no GND — so they flood every rail corridor (carried +12V
  touches 11 winner nets, −12V touches 12; GND pour contact on both). The
  collision is real, not conservative: a stamp-free winner that wins on
  count is by construction incompatible with the rails it discarded.
- s31/s32/s36 keep trial 0 (routing-alone tie or loss, dirty carry);
  s33/s34/s35 adopt the winner as-is — same boards, same cap-refusal
  reasons on the dead rails, same 60-62/63 outcomes.
- The fix stays: it is strictly safer than the hole it closes. Carry lands
  only vet-clean, and the tie-flip branch is gated by the same predicate,
  so a board whose winner does not cross the refused nets' corridors
  (quiet corridors) gets its rails back instead of destroyed copper. On
  tube111 and DCCF it measures inert — DCCF's rails are 11 terminals
  (under cap, never refused) and its GND fails trial 0 (no clean copper
  to carry).

What the measurement rules out: carrying into a stamp-free winner. What
would actually rescue dead rails in dense hubs is targeted rip-up retry —
evicting winner copper from the rail corridors, re-routing the rails, and
reconnecting the evicted signals. The recovery ladder approximates that
with sever-and-restore shoves; at rail scale (a 21-terminal THT rail
against 60 nets of stamped copper) the shoves fail, as the s33/s34
casualty-repair and shove reports show. That machinery is a separate,
much larger decision.