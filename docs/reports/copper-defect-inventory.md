# Copper defect inventory

Date: 2026-12-13; §4 added 2026-12-17
Scope: defects surfaced while regenerating the before/after galleries for
tube111 seeds 31–36 (`/tmp/galleries_merge/`, `route_ba.py`, seeds passed
explicitly — the script defaults to 31–33), plus the 2026-12-17 DCCF
stock-defaults product run (§4). Each item records the measured facts,
why it is deferred, and what closing it would take. This is a report, not
a decision series entry (see `docs/decisions/README.md`).

## 1. C1OutCV seed 32 — duplicate-corridor overlap (deferred)

- 47 tracks on `B.Cu`; one pair overlaps 0.547 mm², chord ≈ 2.189 mm:
  `(95.635,120.555)->(98.468,119.611)` vs `(98.387,119.549)->(95.647,120.736)`.
- The overlap is **pre-existing**: `routed_before` already carries it at 15
  tracks / 0.5624 mm²; relief's fan then amplified the net 15→47 tracks,
  keeping the duplicate pair.
- Pads involved: R20.1 (85.878,119.941) SMD, R18.1 (98.586,119.492) SMD,
  J10.3 (93.370,127.150) THT.
- Root cause (confirmed 2026-12-14): the MST decomposes C1OutCV into two
  edges meeting at R18 — J10→R18 and R18→R20. In the Kruskal loop
  (`router.py:583-656`) each edge is searched against `self.cost_grid`, but a
  found edge's copper is never stamped back into the grid, so both edges of
  the same net search the *same static grid*; the only cross-edge link is the
  goal mask. R18 is the hub and J10/R20 both sit to its north/west, so both
  edges funnel through the same narrow west-southwest corridor (the only
  passage) and emit antiparallel tracks ~0.1 mm apart — the overlap.
  (`stage_chunks._apply_route_to_grid` stamps copper only *after* a whole
  net/chunk, to reserve it for later nets — not between a net's own edges.)
  Existing cleanup misses it: `merge_straight_tracks` merges only
  endpoint-sharing straight chains and exact 180° folds; groom's
  `_split_at_crossings` uses near-parallel overlap for joint visibility, not
  removal; the audit does not flag same-net overlap.
- Why deferred: cosmetic only — electrically one net, no short, the audit
  passes, and KiCad DRC does not flag same-net overlap. Both tracks are needed
  (they carry different segments) and overlap mid-span, so neither can simply
  be deleted. Closing it needs either (a) search-time corridor stamping so
  later same-net edges route around the first (invasive, touches every net,
  needs nightly-tier validation), or (b) a groom/sweep dedup pass that merges
  the   shared corridor into one trunk (localized, delicate merge rule). Karl:
  leave deferred as cosmetic (2026-12-14).
- Rerun confirmation (2026-12-14, ADR-0035 rerun board): unchanged — same 47
  B.Cu tracks, the same antiparallel pair at identical coordinates
  ((95.635,120.555)->(98.468,119.611) vs (98.387,119.549)->(95.647,120.736)),
  plus 3 short antiparallel junction-edge pairs where the corridors meet.
  None of 0033/0034/0035 touch router corridor behavior; the defect is born
  in the MST search, before any shaping stage runs.

## 2. Sub-floor chord fans — relief refit refused (fixed 2026-12-14, ADR 0033)

- Measured short-track counts (tracks / under 1 mm / min length / sum):
  - C1InCVLED: s31 36/34/0.14142 mm/7.959 mm; s32 72/72/0.14142/15.703;
    s33 27/24/0.14142/5.350.
  - C1OutCV: s31 10/7/min 0.0999; s32 47/42/min 0.1407; s33 9/6.
- The chords measure ~0.2 mm — the relief densification step
  (`SPARK_STEP_MM = 0.2`), **not** 45° grid micro-steps: endpoints are
  relief-moved continuous floats (≤0.05 mm off the 0.1 mm grid), confirmed
  on s31/s32/s33. The 0.1414 mm "min" is a single on-grid 45° leftover
  (0.1·√2) near J9 that relief never moved, not the recurring length.
- The fan is a real curve (s32 C1InCVLED's directions span 75°–156°), not a
  straight run split by noise. The intended cleanup is the **biarc refit**
  (`_polish_payload`, `shove_propose.py:1470`), *enabled* in the product flow
  (`flow.py:1196` passes `params`): it RDP-collapses the 0.2 mm fan to an
  on-path skeleton and refits it through the clearance gate with broad arcs up
  to 4 mm (`_SHOVE_REFIT_MAX_R_MM`).
- **Confirmed cause (SHOVE_DEBUG run, s32, 2026-12-14): the refit is refused,
  not missing.** `refit vetoed [C1InCVLED]: sharper joint 53.4>50.6` — the
  net-level "no sharper worst joint" guard (`shove_propose.py:1586`) vetoed
  the refit because its worst joint (53.4°) came out sharper than the chords'
  (50.6°) past the 1.0° tolerance, so the vetted chords (the fan) stand. This
  guard is the *sole* veto reason in the run (11 of 18 refit decisions are
  "sharper joint"; the other 7 adopted, e.g. C1Output 4 arcs, C1InCV 1 arc).
- **What the veto costs (SHOVE_DEBUG joint dump):** the refit would collapse
  C1InCVLED's fan from **69 track joints to 3** — refit roughness 74.6° vs the
  chords' far larger 69-joint sum, clearing the 8° adoption floor with room to
  spare; shorts/islands/spark-floor all passed too. The 53.4° joint is a
  *concentration artifact*: RDP folds the distributed bend at (88.1,44.4) —
  which the chords spread across many ≤50.6° joints — into one skeleton joint,
  measuring 2.8° sharper at the same spot. The guard is rejecting a
  dramatically-cleaner refit over an artifact.
- **Resolution (2026-12-14, ADR 0033):** the guard now *sees* concentration
  instead of trading it away. The sharper-joint no-worsen tolerance widens by the
  roughness gain the refit earned (`_refit_no_worsen_tol`: 1° base, +1° per 8° of
  gain via `_SHOVE_CONCENTRATION_GAIN_DIV`), so a strictly-smoother refit may
  concentrate a distributed bend into a slightly sharper joint and still adopt —
  while a small-gain refit that sharpens a joint is still vetoed. Re-running s32
  with the fix: `refit adopted [C1InCVLED]: 2 arcs, rough 130->75, max 51->53`;
  C1InCVLED ships **8 tracks + 2 arcs** (was 73 + 2 in the pre-fix tree), and
  refit adoptions rose 7→11. The 7 remaining vetoes are genuine sharpening with
  no roughness gain (e.g. C2InCV `147.5>69.2` at tol 1.0). Pinned by
  `tests/test_shove_propose.py::test_refit_no_worsen_tol_sees_concentration`
  (structural); product outcome by s32 board review.

## 3. Graze-level dangling endpoints (fixed 2026-12-14, ADR 0034)

- Pre-fix, per-seed nets carrying `copper_dangling` endpoints in the 0.02–0.5 mm band:
  s31: 5, s32: 7, s33: 5, s34: 5, s35: 8, s36: 7. These are grid-quantization
  grazes: a leg stops a fraction of a cell short of the pad, via, or joint it
  was routed to reach. The dangling check (ADR 0032) is deliberately advisory —
  not in the `bad` set that decrements `nets_routed` — because these gaps
  predate the current pipeline.
- Cause: the attach stage (ADR 0028) closes THT grazes only — its
  `is_through_hole` guard skips SMD/via pads — and groom's tee-spoke feeds run
  before relief, which can re-orphan a terminal, so nothing re-closed an SMD
  graze afterward.
- **Resolution (2026-12-14, ADR 0034):** a terminal-stage pass
  `close_terminal_gaps` (`routing/flow.py`) closes these on the final copper.
  It extends the attach mechanism to every pad (SMD + THT) and every via disc,
  and past pads to same-net joint voids. Graze band 0.8 mm (0032's upper
  bound); feeds land on the pad copper interior, not a center (0028 rejected
  SMD centers); Karl lifted the one-feed-per-pad cap, so a pad carrying two
  graze legs gets both fed; a joint void bridges to the nearest same-net
  endpoint with one feed per void. Purely additive — the connectivity predicate
  (0027) is never loosened. The pour-refill/DRC re-fire now covers graze +
  attach, not just the straight merge.
- Pinned by: `tests/test_copper_integrity.py::
  test_smd_graze_endpoint_is_fed_onto_pad_copper`,
  `test_joint_void_is_bridged_with_one_feed`,
  `test_attached_net_gets_no_terminal_feeds` (behavioral). Post-fix rerun (all 6 seeds, 2026-12-14): `copper_dangling total=0` on
  s31–s36; every graze endpoint closed.

## Fixed in this pass — C1Output seed 31, J10.7 terminal feed suppressed

Recorded here so the inventory covers everything this gallery work found.

- Symptom: the relief-refit chain for C1Output dead-ended at `(83.2,128.1)`,
  0.950 mm from the J10.7 center `(83.210,127.150)` — ~0.1 mm outside the
  1.7×1.7 oval pad copper, still inside `_THt_ATTACH_MAX_MM` (0.6). A separate
  stub branch already landed at `(83.2,127.1)`, 0.051 mm from center.
- Cause: the attach stage's old pad-wide guard ("any endpoint already landed
  ⇒ skip the whole pad") was satisfied by that *different* endpoint, so the
  displaced leg never got its feed. One island, no split — but the terminal
  read as a pin that was missed.
- Fix: `attach_tht_terminals_to_center` (`routing/flow.py:921-945`) now skips
  landed endpoints **per-endpoint** in the nearest-attached selection, not as
  a pad-wide bail-out. This restores ADR 0028's invariant ("THT terminals are
  driven to pad center") for pads with mixed landed/displaced endpoints.
- Pinned by: `tests/test_copper_integrity.py::
  test_tht_pad_with_landed_and_displaced_endpoint_feeds_displaced`
  (behavioral; fails against the pre-fix code).

## Fixed in this pass — multi-layer THT pad: second leg short of the barrel

Recorded here so the inventory covers everything this gallery work found.

- Symptom (Karl's s31 gallery review, 2026-12-14): `C1TubeOut` at tube
  socket J1 pin 1 — the F.Cu leg stops *inside* the pad copper 0.473 mm from
  the barrel center; `C2InCVLED` at J7.1 — the F.Cu leg starts *on* the pad
  boundary 0.96 mm from the center. Each pad's other-layer leg had already
  been fed, so the pads read as connected on one layer and as a missed pin
  on the other. (Karl first cited "pin 5"; the C1TubeOut shortfall is at
  J1.1 — he confirmed the pin number may have been wrong.)
- Cause: `attach_tht_terminals_to_center` (0028) fed only the *nearest*
  attached endpoint per pad (the `best` selection the per-endpoint fix above
  refined). The graze pass (0034) skips endpoints already on pad copper, so
  a leg stopping inside the pad or grazing its boundary got no barrel feed
  from either stage. The audit was clean — the copper landed electrically —
  but the terminal read as missed.
- Fix: the attach stage now feeds *every* free endpoint within the 0.6 mm
  attach band of the pad copper and more than 0.15 mm from the barrel center,
  radially to the center on its own layer, nearest-first (ADR 0035).
  Chain-internal joints (coincident endpoints) are not terminals and stay
  unfed — no new spurs.
- Pinned by: `tests/test_copper_integrity.py::
  test_tht_pad_with_two_short_legs_on_two_layers_both_fed` (behavioral).
  Product outcome (the two s31 spots closing) confirmed by the gallery rerun
  with the fix.

## 4. DCCF GND — piecemeal splice disconnect (deferred, benign)

Measured 2026-12-17 on the stock-defaults product run that became the
generic-path gate (`tests/test_dccf_product.py`; 819 s wall, wire
2036.2 mm, 49/50 nets routed).

- Symptom: GND fails — `region 1: piecemeal splice disconnected: 4
  terminal(s) outside routed copper` — the only failed net on the board;
  every signal and rail passes (+5V, −5V, VIN, 46 signals). Shipped
  copper is audit-clean: no dangling ends, no splits, no shorts, zero
  rests, and the terminal merge commits (24 nets, −1.7 mm).
- Cause: DCCF's GND spans two board regions; the over-cap net chunks
  into piecemeal pieces and the region-1 splice leaves 4 terminals
  outside the routed copper. The coverage guard (`_check_chunk_coverage`)
  fails the net rather than ship disconnected copper — the guard working
  as designed, not a routing wall.
- Why deferred: GND is pour-carried and not a target (Karl's bar,
  2026-12-16); the pour picks the 4 terminals up. The finish stage's GND
  stitch vias (10 on the shipped board) already tie the pour for layer
  continuity. No product impact.
- What closing it would take: the region-1 chunk splice reaching all GND
  terminals — a chunk-boundary / region-split interaction on two-panel
  boards. Only worth it if a real board needs routed GND (e.g. no pour).
- Pinned by: `tests/test_dccf_product.py` (behavioral + slow + dccf;
  pins the fail-closed artifact — 0 GND tracks committed — so a silent
  change in failure mode, or a future full-GND route, both surface).