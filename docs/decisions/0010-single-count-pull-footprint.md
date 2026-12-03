# 0010 — Single-count pull footprint; keepouts grow a copper guard

Date: 2026-12-02 · Status: accepted

Context: C1TubeOut on tube111 seed 1 routed a 193-point F.Cu staircase
hugging +12V that no smoothing stage would straighten (reflow kept it,
polish kept it, zero gate vetoes). The channel looked walkable by hand:
~0.9mm of air where DRC needs 0.335mm. Offline replay showed why it
wasn't: the pull's shortcut footprint was `max(corridor - 1,
clearance_radius)` while every stamped track corridor already contains
the full clearance halo — clearance counted twice, demanding ~1.3mm
where 0.335mm suffices. A straight-ish eastern chord with 11 microns of
DRC margin could not survive rasterization (a 0.1mm grid cannot express
a 0.6mm keep-out gap, correctly).

Decision: `_smooth_result` uses `corridor - 1` (track copper only) as
the pull footprint; the stamped corridors keep enforcing clearance.
This mirrors the pre-existing THT-exclusion rule, which already tests
copper-only against a clearance-bearing disc. No new machinery, no
adoption-rule change: shorter still wins, gates still veto.

Consequences: C1TubeOut collapses 193 to ~20 nodes (125 to 23 tracks,
+6 arcs); own-net DRC hits drop 52 to 37; board DRC identical
item-for-item (1088 = 1088, zero shorts); failed set and total wire
move favorably or not at all. The slim feeler exposed one real hole:
keepouts were stamped bare-polygon, and only the old fat footprint
kept copper off their edges. `_mark_keepout` now inflates by track
half-width plus a half-diagonal raster guard (same hard-core formula
as THT exclusion). Fast suite 250 green; the one extended-loop
failure (`c2tubeout` outline) fails identically without this change.
DCCF s12 trial-0 is unchanged with and without it (1940.0mm both,
no per-net move over 0.5mm).
