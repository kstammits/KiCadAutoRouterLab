# 0043 — Nothing dangles at a free tip: arc-tip cuts and dangling-tip snaps formalize existing contacts as nodes

Date: 2026-12-18
Status: accepted (ratified by Karl 2026-12-18)
Implements: `routing/output.py` — `cut_arcs_at_tip_contacts` splits a
same-net arc where a track tip rides its centerline (copper-identical;
refuses degenerate circles, out-of-span projections, and sub-floor
pieces), wired into the `routes_to_tracks_vias` emission funnel.
`routing/flow.py` — `align_copper_joints` gains pass (0) (per-net arc
cuts before rest-splitting) and pass (3.5) (dangling-tip snap: a free
tip that already overlaps same-net copper at a shared vertex retargets
onto it; strict dangling-shrink gate); `polish_board` runs the terminal
joint pass over its scope (`info["polish_joint_report"]`).
Pinned by: `tests/test_copper_integrity.py` (behavioral: the s48-shaped
cut+snap, the s38-shaped cross-band snap, the own-end exclusion on the
real s38 shape, the fail-closed shrink gate) +
`tests/test_output_taps.py` (structural: cut math, refusals, model-style
arcs) + `tests/test_flow.py::TestPolishBoard` (report contract). Product
outcome = dangling battery s38/s41/s42/s48 plus controls s31/s35/s39, by
hand.
Supersedes: nothing. Refines: 0027 — connectivity joins copper on real
contact and the dangling sign-off flags free tips, but nothing in the
pipeline formalized a tip contact that already existed; 0039 — shipped
copper is graph-clean at the terminal joint pass, and this extends that
pass to arc contacts and free tips; 0003/0022 — gates never relax: the
snap ships only on a strict dangling reduction, the cut is
copper-identical, and every refusal keeps the input copper.

## Context

The overnight battery (s37–s48, base and w64cap configs) exposed a
defect class that survived every shaping stage: four of twelve seeds
shipped a net with a **dangling end** — a free tip that overlaps
same-net copper (or rides an arc's centerline) but shares no vertex, so
pcbnew's graph reads it as an unterminated stub while the copper-island
audit reads the net as connected. Zero connectivity splits; the defect
was invisible to every existing gate.

Geometries, verified on the shipped `_after` trees:

- **s48 `C2OutCV`:** an F.Cu chain tip (133.6,119.9) rides the arc
  (135.0,119.9)→(128.0,121.0)'s centerline 0.0039 mm off — a T-contact
  the arc was never cut through.
- **s38 `Net-(R28-Pad1)`:** a 0.1 mm stub whose start coincides with an
  arc tip (arc-anchored — pass (3) skips the cluster) and whose free tip
  sits 0.2 mm from the shared vertex, past the 0.15 mm sub-grid band.
  The stub's own other end — the arc tip, a shared vertex — is only
  0.1 mm from the free tip, so a nearest-vertex rule without an
  own-end exclusion snaps the stub onto itself, collapses it, and moves
  the dangling to the arc tip; the strict-shrink gate then rejects the
  whole net (verified by simulation on the shipped s38 tree before the
  exclusion landed).
- **s41 `C2TubeIn` / s42 `C2OutCVLED`:** free tips 0.1 mm from a shared
  vertex (inside the band) in 0.1 mm fragment staircases whose clusters
  fail the star-only check, so pass (3) leaves the geometry alone.

Why nothing downstream fixed it: rest-splitting only splits tracks at
tips — arcs are never cut, so a tip riding an arc centerline is not a
rest to the splitter; the sub-grid band (0.15 mm) is narrower than s38's
gap; the star-only scope deliberately refuses chained clusters (fan
collapse, 0039); and arc-anchored clusters never move. Stub pruning does
not apply either: these tips overlap real net copper — the connection is
real and unformalized, not a floating spur to delete.

The dangling sign-off (0027) correctly flags all four. Per the gates-never-relax
rule, the fix is the copper, not the audit.

## Decision

1. **Arc-tip cuts.** `cut_arcs_at_tip_contacts` splits a same-net,
   same-layer arc where a track tip rides its centerline (overlap
   tolerance = the two half-widths summed — the distance at which the
   copper already touches) into two pieces on the same circumcircle.
   The contact becomes a real graph vertex; the copper curve is
   identical. Refusals keep the arc whole, fail-closed: a degenerate
   (collinear) circle, a projection outside the arc's span, or any piece
   shorter than 0.02 mm of arc. Wired at the emission funnel and as pass
   (0) of the joint pass.
2. **Dangling-tip snaps.** Joint-hygiene pass (3.5): a track tip that
   (a) shares no vertex with any same-net endpoint, (b) lands on no
   own-terminal copper, and (c) overlaps same-net copper at a shared
   vertex, retargets onto the nearest such vertex within the copper
   overlap (half-widths summed). Only the dangling tip moves — the
   vertex side and all arcs never move. A tip's **own other end is
   never a snap target**: snapping there would collapse the track, and
   drops belong to the island-gated stub pruner, not to the snapper.
   The snap ships only through the existing per-net candidate gate plus
   a strict improvement rule: the candidate's `_net_dangling_ends`
   count must be lower than the input's.
3. **Cut and snap are complementary — and the funnel cut can enable the
   terminal feeds.** On s48 the cut projection rounds to (133.6,119.896)
   while the tip sits at (133.6,119.9): the cut alone still leaves a
   4 µm vertex mismatch, and the snap (pinned by the synthetic test)
   closes the tip onto the cut vertex both arc pieces now share. On the
   live s48 board the funnel cut fired at emission and the existing
   graze-close terminal pass then fed the 4 µm residue into the new
   joint void — the copper was already clean when the joint pass ran,
   whose counters read zero for that net. Without the cut, the overnight
   run's tip had no joint to feed from and shipped dangling.
4. **Polish parity.** `polish_board` runs the same terminal joint pass
   over its scope: re-smoothing already-shipped copper can leave rests
   or free tips, and standalone polish had no hygiene at all. Hygiene
   never fails the polish (any exception keeps the pre-hygiene
   writeback); `info["polish_joint_report"]` always ships.

Alternatives rejected: relaxing the dangling audit to accept copper
overlap as connection (the audit exists to catch exactly this, and
pcbnew's graph reads a tip without a node as a break — 0027 stands);
widening `_JOINT_SNAP_MM` to 0.2+ to catch s38 in pass (3) (the band is
sub-grid coalescence; widening it moves legitimate ends and drags chained
clusters into fan-collapse territory the star-only scope exists to
prevent); cutting arcs at emission only (shaping stages re-create
tip-on-arc contacts after emission — the terminal pass is where 0039
puts the graph-clean guarantee); deleting the stubs instead of snapping
them (the overlapping copper is a real connection; pruning would ship
less copper to fix a node); treating s39's `D6-Pad2` ("no path found")
in the same pass (a search failure, not a joint failure — different
class, different decision).

## Consequences

Pinned: fast tier 318 (up from 313 — four behavioral joint tests plus
the polish report contract), structural 521 (up from 518 — the three
cut-helper tests).

Product measurement (dangling battery, base config, live engine —
targets are the four overnight dangling seeds, controls the three
clean ones):

- **All four targets clear the defect class.** s38 `Net-(R28-Pad1)`
  (1 tip snap on the live board, plus 3 arc cuts elsewhere on the net),
  s41 `C2TubeIn` (1 snap), s42 `C2OutCVLED` (1 snap; its GND hygiene
  candidate was rejected — input copper kept, fail-closed — and GND was
  already dead on search budget), s48 `C2OutCV` (funnel cut at emission
  + the existing graze-close feed; the joint pass's counters read zero
  for that net because the copper was already clean). Every target's
  `signal_failed` and `copper_dangling` go to empty, and every other
  measured field (routed counts, splits, shorts, wire, expansions) is
  identical to its overnight baseline — the dangling audit is the only
  diff.
- **Controls are inert, as constructed.** s31/s35 (gatefix base) and
  s39 (overnight base, the no-path seed) match their baselines on every
  compared field, with `arc_cuts=0, tip_snaps=0` on all three.
- `nets_routed` does not move on the dangling seeds: a dangling net was
  always counted routed (sign-off decrements only splits/shorts/edge),
  so the defect lived in the graph impurity and the `signal_failed`
  annotation — exactly what cleared. The routed shortfall remaining on
  s38/s41/s42 is the pre-existing rail expansion-budget deaths
  (+12V/GND), search-class, identical before and after.

On dangling-clean copper both new passes are inert by construction: a
tip riding an arc mid-span without sharing a vertex *is* a dangling
end, and a free tip overlapping copper *is* a dangling end — so the
emission-funnel cut and the snap only fire where the defect existed.
Controls in the battery verify this.

Report surface: the joint report gains `arc_cuts` / `tip_snaps`;
standalone polish gains `polish_joint_report`.

Known follow-ups, deliberately out of scope here: `commit_shaped_copper`'s
exception path returns an unaudited trial tree (fail-open); the flow
audits remain report-only by design (0022).