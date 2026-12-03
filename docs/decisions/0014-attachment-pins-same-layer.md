# 0014 — Attachment pins are same-layer only

Date: 2026-12-03 · Status: accepted

Context: s21 Net-(D3-Pad2) shipped a Manhattan staircase on empty
F.Cu (97.7,67.9)->(95.9,69.4) next to a well-placed via. Search-time
and polish smoothing both declined to collapse it. Instrumentation
showed why: `attachment_pins` pinned every F.Cu waypoint within one
cell of the net's own B.Cu branch endpoint at the same (col, row) —
plan-view overlap with zero shared copper — dicing the run into
pieces too short to shortcut. Same-layer T-junctions were never at
risk; the pins were all cross-layer coincidence.

Decision: `attachment_pins` only pins same-layer lean (waypoint and
endpoint layers must match). A real cross-layer joint is a via, and
layer transitions already force run boundaries, so the pin protected
nothing. No caller changes (return type unchanged).

Consequences: the D3-Pad2 elbow sweeps to a clean diagonal to the
unchanged via; F.Cu approach (99.3,64.2)->(97.6,68.0)->(95.9,69.4).
s1 62/63, s2 62/63, s21 61/63, DCCF 49/50 — routability unchanged,
wire neutral-or-down; s20 identical with and without the change
(same 3 seed-specific failures, wire 1143.0 both ways). Fast 250
green; extended 276 with the one pre-existing
`tube111_c2tubeout_stays_inside_outline` failure.
