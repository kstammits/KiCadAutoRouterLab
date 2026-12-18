# 0041 — Merge chains never erode copper: fold guard and bridge orphan guard

Date: 2026-12-17
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/output.py` — `merge_straight_tracks` chain growth:
(1) a **fold guard** — a chain never grows backward along its own axis,
so a near-collinear 180° fold can no longer chain and emit a chord that
skips the outbound leg; (2) a **bridge orphan guard** — a void bridge
never spans unused same-net copper (any unused segment endpoint within
the track width of the void corridor refuses the bridge), so a chord can
no longer pass an endpoint joint by and orphan both of its ends.
Pinned by: `tests/test_output_taps.py::test_near_fold_never_erodes_the_outbound_leg`
and `::test_bridge_never_orphans_a_joint` (structural; the s33 C1TubeIn
geometry and the fold erosion reproduced at unit level) and
`tests/test_straight_merge.py::test_real_board_straightaways_collapse_with_clean_audits`
(behavioral; the 0040 merge-commit assertion). Product outcome = the
guardfix battery (s31-s36, both configs), verified by hand.
Supersedes: nothing. Refines: 0031 — the terminal merge ADR-0040
re-enabled must not ship copper loss; 0032/0027 — the dangling contract
(every emitted endpoint lands on a terminal or a shared vertex) holds for
merged copper.

## Context

The mergefix battery (post-0040, pre-guard) caught the regression: three
seeds failed sign-off with dangling audits — w64cap s33 `C1TubeIn`, base
s31 `C2OutCV`, base s33 `C1TubeIn`, each "2 dangling end(s) not on a
terminal or joint". The stage dump (`w64cap_s33_mergefix_dump.json` +
snapshots) put the first appearance at `straight_merged`: C1TubeIn's
B.Cu run (three tracks, two 0.1 mm drift joints) merged into a chord that
**bridged the 0.224 mm void** between the first track's head and the
third's start (gap ≤ width — a legal ADR-0031 bridge), skipping the
middle jog, which survived as its own track. Its endpoints passed 0.034
and 0.06 mm from the chord centerline: copper contact (the widths
overlap), no shared vertex — and the tap-aware split only cuts on-line
contacts (eps 1e-6), so nothing restored the joints. Both ends dangled.
The candidate gates could not see it: they measure the union tree +
chords, where the original copper is still present.

A second, unit-level erosion: a **near-collinear 180° fold** (A out, B
back past A's start) chains because deviation is perpendicular-only —
collinear extent never fails the slack — and the emitted chord spans only
tail→head. A 5.05 mm fold shipped as a 0.05 mm chord: 5 mm of copper
gone. Exact folds escaped (the degenerate tail==far line check rejects
them); near-folds did not. Neither path could ship before 0040 — the
merge commit crashed on vias and the caller swallowed it.

## Decision

1. **Fold guard.** Chain growth projects each candidate's far end on the
   current chain axis; a regressing candidate (dot < 0 from the head
   side, > 0 from the tail side) is refused. Folds stay distinct tracks;
   straight ladders and gentle corners are unaffected (perpendicular
   corners project to 0 and still qualify under the existing slack).
2. **Bridge orphan guard.** For a void bridge (gap > 0), refuse when any
   unused same-net segment has an endpoint within one track width of the
   void corridor (anchor → contact point). The width is the copper-contact
   zone: inside it the chord would touch the endpoint without sharing a
   vertex; outside it the track is unrelated copper.
3. **The union-based gates stay as they are.** They vet the added copper
   (drift slivers, bridged voids) on the candidate; the guards prevent the
   orphan/erosion shapes the candidate cannot represent. No gate relaxes.

Alternatives rejected: splitting chords at off-line copper contacts (the
split vertex lands on the centerline, not on the contact point — the
audit's 10 µm match still fails); snapping the orphaned joints in hygiene
(the joint vertices are gone by then; no cluster partner exists);
widening the drift slack so jogs chain directly (re-tunes ADR-0031's
tolerance globally to fix one shape); guarding bend+spoke chains (a bend
vertex with a same-net spoke ending on it would be absorbed off-line —
theoretically reachable, no battery evidence; straight chains keep the
vertex via the tap split; noted as a follow-up if a board shows it).

## Consequences

Guardfix battery (s31-s36, both configs, 12 product runs):

- **w64cap: 4/6 at the bar** (s31/s32/s33/s36) — up from 3/6 before the
  merge was re-enabled: s32's +12V dangling (joint census era) is gone
  (0039), and s33 keeps its bar with the merge committed (40 nets,
  −2.79 mm). s34/s35 miss on the pre-existing −12V wall (+ C1InCV on
  s35) — identical failures to pre-merge code, not merge-caused.
- **base: 3/6 at the bar** (s32/s33/s36) — the same set as pre-merge
  code; the s31/s33 dangling regressions the unguarded mergefix battery
  exposed are gone (s31 `dang={}` with the pre-existing −12V failure;
  s33 back to 62/63). −12V/+12V walls pre-existing.
- **Zero dangling audits, zero copper shorts, zero rests on all 12
  boards.** Merge commits 32-45 nets per board and *removes* copper
  (added_mm −1.6 to −3.1 mm): the stage now shortens the shipped tree
  instead of crashing into a swallowed except (0040) or orphaning
  joints (this ADR).
- Unit level: the fold guard keeps both legs of a near-collinear fold
  (5.05 mm erosion → 0); the bridge guard leaves the s33 jog chained
  with its far neighbour, every emitted endpoint shared or terminal.
  Legitimate ladders still collapse to one chord; gentle corners still
  qualify under ADR-0031 slack.
- Known unguarded shape (no battery evidence): a bend vertex with a
  same-net spoke ending on it can still be absorbed by a chord (the
  spoke endpoint is off-line, tap split cannot restore it). Straight
  chains keep the vertex via the tap split. Revisit only if a board
  shows it.