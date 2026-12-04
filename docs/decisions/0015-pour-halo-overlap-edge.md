# 0015 — Pour-aware fanout, overlap-aware groom, copper-edge wall+gate

Date: 2026-12-03 · Status: accepted

Context: seed21 tube111, net `-12V [same]` (shaping never touched it),
showed three router-born defects: B.Cu doublebacks/overlaps near the
top J-connector, a 2-via F.Cu up-down doublet at (96.8,62.8)/(96.1,61.3),
and B.Cu hanging 0.2mm over the middle-region east edge (x≈103.5).

Decision 1 — pour-joined pads cast halved fanout halos. The doublet's
cause was measured, not guessed: the C4-2→J9 desire line on B.Cu pays
THT_EXCLUSION/800/100 against C4-1 GND's B-only SMD halo while F.Cu
stays at pour cost 11, so A* dips to F and back (verified by rebuilding
the route-time cost grids from the trial-0 prefix tree, and by routing
-12V alone: no dip on the empty board). C4-1 sits in the GND pour with
a GND via 1.7mm away — nothing ever breaks out of it. `build_fanout_cost`
now halves STEEP/OUTER for pads inside their net's pour fill
(`filled_polygons`, outline fallback); hard core and DRC clearance
untouched. Doublet gone on re-run (B stays on B past C4-1).

Decision 2 — groom sees overlapping (not just crossing) copper.
`emitted_crossings` reported only Point hits, and groom called it with
3 args into a 2-arg helper, so `_split_at_crossings` always no-opped.
Detector now reports collinear (`"o"`) and width-gated near-parallel
overlaps; split inserts only on-segment joints; `_drop_redundant_segments`
prioritizes involved segments. All vetted by the existing gates
(pad contact, per-region union-find, track continuity, margin floor,
emission-exact adoption, audit revert).

Decision 3 — board edge is copper-aware. `_emit_inside_board` tested
centerlines, so half-width overhangs passed. It now covers
`seg.buffer(half + clearance)`; the shipped-copper audit gains
`copper_edge` (failing, feeds the commit revert loop like splits/shorts),
and the per-net search stamps a `SECONDARY_BLOCKED` edge band of
half width + clearance in `_setup_flight` (width-correct per net,
own pads carved out), so the router stays inside on the first try.
KiCad `copper_edge_clearance` hits surface via `info["drc_edge_violations"]`
(reported, not failed). The seed21 overhang (-12V, 0.207mm) now routes
inside instead of failing loudly.

Consequences: seed21 -12V 123/7 → 114/5 tracks/vias, wire 1068.9 →
1043.6mm, splits/shorts/edge audits clean; fast behavioral tier green
with zero fallout; new structural coverage for detector/split/edge
helpers lives apart from the behavioral tier per the test bar.
Perf: overlap detection is O(pairs²) shapely — bbox precheck plus
hoisting the involved-set out of the drop loop cut the -12V call
162s → 10s; full seed21 flow ~4min.
