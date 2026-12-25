# 0049 — Near-miss rests: split the spanned track at the tip's projection and drive the tip onto it

Date: 2026-12-24
Status: proposed
Implements: `routing/flow.py` — `align_copper_joints` gains pass (3.6)
(near-miss rest): a free tip — sharing no vertex, landing on no own-terminal
copper, and finding no shared-vertex snap target (3.5) — that overlaps a
same-net, same-layer track span's interior splits that span at the tip's
projection (copper-identical: two collinear halves) and is driven onto the
rounded projection vertex, so the contact ships as a real graph node. The
rebuild emits the two halves; the move rides the existing per-net delta gate,
the strict dangling-shrink rule, and the assembled-tree clearance gate.
Pinned by: `tests/test_copper_integrity.py::test_near_miss_rest_splits_span_and_drives_tip`
and `tests/test_copper_integrity.py::test_near_miss_rest_targets_influx_span_post_move`
(behavioral). Product outcome = jitter corpus s40/s48/s61 (joint hygiene
re-run over the 80 golden-baseline `_after` trees), by hand; full-pipeline
re-test of the 7 shaper-leak seeds under the amendment (see Amendment).
Supersedes: nothing. Refines: 0043 — pass (3.5) retargets a free tip onto a
shared vertex it already overlaps; this extends the same philosophy to the
case where no vertex is in reach because the contact is with a span's
*interior*; 0039 — shipped copper is graph-clean at the terminal joint pass,
and this adds the near-miss-rest sub-class to that guarantee; 0003/0022 —
gates never relax: the split is copper-identical, the tip moves only on a
strict dangling reduction plus the delta gate, and every refusal keeps the
input copper.
Alternatives rejected: relaxing `split_tracks_at_contacts` to split at any
overlapping tip's projection (a split alone does not connect — the tip is
still `dev` off the new vertex and `_net_dangling_ends`, which joins only on
a shared endpoint within 1 µm, still reads it as a stub; the tip must be
driven onto the vertex); relaxing the dangling audit to accept copper overlap
as connection (the audit exists to catch exactly this and pcbnew's graph
reads a node-less tip as a break — 0027/0043 stand); snapping the tip to its
nearest endpoint (the near-miss tip's nearest *endpoint* is far — s40's is
0.51 mm — the contact is with the span body, not an end); pruning the tip or
its stub (the overlapping copper is a real connection; deleting it would ship
less copper to fix a node — 0043's rejection applies verbatim); widening
`_JOINT_SNAP_MM` to catch these in pass (3) (the band is sub-grid
coalescence; widening drags chained clusters into fan-collapse the star-only
scope exists to prevent — 0043's rejection applies).

## Context

The shaper-leak investigation (jitter sweep, additive-corridor re-validation)
flagged seven nets that shipped a **dangling end**: a free tip the shaping
tail left in the air. Diagnosing the seven on the shipped `_after` trees split
them into two mechanisms.

**Mechanism 1 — near-miss rests (s33, s40, s48, s61).** A track tip rests
within copper overlap of another same-net, same-layer track's span *interior*
— perpendicular deviation 0.032–0.166 mm, inside the half-widths-summed
overlap — but off the centerline. Two existing repairs both miss it:

- `split_tracks_at_contacts` (pass 1) splits only **exact** contacts
  (`dev ≤ 1e-6`); an off-line rest is skipped.
- the dangling-tip snap (pass 3.5, ADR-0043) retargets a free tip onto a
  **shared vertex**; an interior rest has no vertex there, so the snap finds no
  target.

`_net_dangling_ends` (verify.py) joins an endpoint only on a shared endpoint
within `_CONTACT_EPS_MM` (1 µm) or own-terminal copper — **copper overlap does
not count** — so the tip ships flagged dangling while the island audit reads
the net connected. The defect is invisible to every gate but the dangling one.

**Mechanism 2 — genuinely disconnected ends (s43, s46).** s43 is a dangling
arc end in free space (no same-net copper within 0.35 mm); s46 is a stranded
fragment (nothing within 1.9 mm). There is no copper to snap to — these are a
prune/flag class, not a snap class, and are deliberately out of scope here.

## Decision

1. **Near-miss rest, pass (3.6).** A free tip with no shared-vertex target
   that overlaps a same-net, same-layer span's interior — projection strictly
   inside the span, deviation ≤ the two half-widths summed (the distance at
   which the copper already touches) — splits that span at the tip's
   projection and drives the tip onto the rounded projection vertex. The two
   halves are collinear (copper-identical) and share the vertex the tip now
   occupies, so the contact becomes a real graph node.
2. **Guards, all fail-closed.**
   - *Near-joint guard:* a tip within `_JOINT_SNAP_MM` (0.15 mm) of another
     same-net endpoint is a sub-grid/joint configuration the coalesce passes
     own (or deliberately leave — a chained cluster, 0039); (3.6) is for true
     rests far from any joint, so it skips those tips.
   - *Post-move projection (amendment):* the projection, sliver, and overlap
     tests all use the span's **post-move** ends (`moves.get((j,0/1), ...)`),
     and a span whose ends already carry a move (THT center-drive or
     sub-grid snap from this same pass) **is** a valid rest target. The
     rebuild applies moves and splits together, so the driven tip lands
     exactly on the shipped chord. (The original in-flux *skip* is superseded
     — see the Amendment below: it refused the only eligible target on s40,
     and a raw-geometry projection would have driven the tip ~0.03 mm off the
     moved chord — inexact contact, still dangling.)
   - *Sliver guard:* both halves must keep at least 0.05 mm of real length.
   - *One rest per span:* the first (nearest) rest claimed wins; a second tip
     on the same span is left for the census.
3. **The gates are unchanged.** The move ships only through the existing
   per-net delta gate (no new short, island, pressure, or overhang), the strict
   dangling-shrink rule (0043), and the assembled-tree clearance gate. A wedged
   tip fails closed and keeps its input copper.

## Amendment — full-pipeline re-test and the in-flux guard (2026-12-24)

The joint-hygiene re-run over the golden `_after` trees is an end-applied
proxy: it cannot see that in the real pipeline (3.6) fires **mid-flow** and
that sign-off strips flagged nets (0047). A full-pipeline re-test of the
seven shaper-leak seeds (fresh outdir, placement verified byte-identical to
the additive baseline) produced copper that differs from the proxy:

- **s48/s61 flipped stripped → shipped** (42.3 mm / 13.9 mm of signal copper
  recovered, zero dangling, DRC unconnected down by 2 each) — the mid-flow
  repair rides through sign-off exactly as designed.
- **s33/s43/s46/s65 unchanged** — fail-closed, Mechanism 2, and refit
  foldback respectively, as pre-registered.
- **s40 stayed dangling** — the surprise. Stage-snapshot tracing (every
  `_file_stage_tree` capture of an instrumented re-run) showed: `straight_merge`
  builds the rest (the merged chord swallows the junction, the incoming
  fragment's end floats 0.033 mm off its interior); then, inside the *same*
  `align_copper_joints` call, the sub-grid coalesce nudges the chord's own
  ends 0.141/0.100 mm — so when (3.6) scans, the only eligible rest target
  carries moves and the **in-flux skip** refuses it. The skip was also
  load-bearing even as written: (3.6) projected on the span's *raw* ends, so
  a fired snap would have driven the tip onto a point ~0.03 mm off the *moved*
  chord — contact inexact, still dangling.

The amendment replaces the in-flux skip with post-move projection (Decision
2 above): correctness comes from projecting on the geometry the rebuild
actually emits, not from refusing the span. s33's path changes from
"skipped" to "attempted → clearance gate rejects (wedged vs VR−)" — same
shipped outcome, one gate instead of two. The 23 `joint-projection` and 13
`no-span-overlap` survivor classes in the corpus census are untouched
(projections land outside (0,1) or never overlap).

Amendment validation: extended behavioral tier **381/381** (33 min,
incl. tube111+slow; 380 pre-amendment + the new pin). Instrumented s40
replay post-amendment: `Net-(D3-Pad2)` ships (failed 3→2), joint-hygiene
snapshot shows the split-and-drive at (97.139, 67.705), dangling=0; the
routed snapshot is byte-identical (sha256 `a6357e9a…`) across
pre-amendment, post, and the original sweep — the amendment acts only in
the joint passes. (`align_copper_joints` runs twice — the polish-internal
pass and the joint-hygiene stage — so the polish snapshot shifts as (3.6)
fires earlier on another net's rest; downstream merges absorb it,
straight_merged byte-identical.)

## Consequences

Pinned: fast tier 340 (up from 339 — the amendment adds one behavioral
near-miss test: the in-flux span as rest target, on post-move geometry).

Product measurement (jitter corpus, 80 boards, golden-baseline `_after` trees,
joint hygiene re-run over every net): **dangling ends 40 → 37**. Pass (3.6)
fires on exactly s40/s48/s61 — one near-miss rest each, the only three boards
that change; nothing regressed and no other net moved.

- **s43/s46 (Mechanism 2) are untouched** by construction: no copper in reach,
  so (3.6) finds no target and the tips stay flagged for the prune/flag fix.
  *(The rev.-2 census refined the label: same-net copper sits inside the
  overlap band but the projection lands on an endpoint — a near-coincident
  joint 0.15–0.25 mm outside the coalesce band. Still not (3.6)'s class;
  still flagged for the prune/flag spec.)*
- **s33 fails closed**, as designed. Its spanned track seg73 carries a THT
  landing micro-driven at each end (0.0001/0.0004 mm off center), so seg73 is
  "in flux" and (3.6) skips it; s33 is also the wedged case (0.035 mm from
  VR-), so even an attempted snap would face the clearance gate. The tip keeps
  its input copper and stays reported. *(Amendment: the in-flux skip is
  superseded — s33 now runs "attempted → clearance gate rejects"; same
  shipped outcome.)*

The remaining 37 dangling ends across the corpus are other classes — Mechanism
2 fragments/arc spurs, wedged tips, and dangling that is not a rest at all — a
separate inventory (see `docs/reports/`), not this decision.