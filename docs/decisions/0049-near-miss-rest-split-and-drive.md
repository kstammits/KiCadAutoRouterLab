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
(behavioral). Product outcome = jitter corpus s40/s48/s61 (joint hygiene
re-run over the 80 golden-baseline `_after` trees), by hand.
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
   - *In-flux skip:* a span whose ends already carry a move (THT center-drive
     or sub-grid snap) is never split — its geometry is in flux and belongs to
     those passes.
   - *Sliver guard:* both halves must keep at least 0.05 mm of real length.
   - *One rest per span:* the first (nearest) rest claimed wins; a second tip
     on the same span is left for the census.
3. **The gates are unchanged.** The move ships only through the existing
   per-net delta gate (no new short, island, pressure, or overhang), the strict
   dangling-shrink rule (0043), and the assembled-tree clearance gate. A wedged
   tip fails closed and keeps its input copper.

## Consequences

Pinned: fast tier 339 (up from 338 — one behavioral near-miss test).

Product measurement (jitter corpus, 80 boards, golden-baseline `_after` trees,
joint hygiene re-run over every net): **dangling ends 40 → 37**. Pass (3.6)
fires on exactly s40/s48/s61 — one near-miss rest each, the only three boards
that change; nothing regressed and no other net moved.

- **s43/s46 (Mechanism 2) are untouched** by construction: no copper in reach,
  so (3.6) finds no target and the tips stay flagged for the prune/flag fix.
- **s33 fails closed**, as designed. Its spanned track seg73 carries a THT
  landing micro-driven at each end (0.0001/0.0004 mm off center), so seg73 is
  "in flux" and (3.6) skips it; s33 is also the wedged case (0.035 mm from
  VR-), so even an attempted snap would face the clearance gate. The tip keeps
  its input copper and stays reported.

The remaining 37 dangling ends across the corpus are other classes — Mechanism
2 fragments/arc spurs, wedged tips, and dangling that is not a rest at all — a
separate inventory (see `docs/reports/`), not this decision.