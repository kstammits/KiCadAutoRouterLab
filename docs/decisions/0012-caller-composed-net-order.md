# 0012 — Caller-composed net order; smallest_bbox default

Date: 2026-12-03 · Status: accepted

Context: the engine forced power → ground → signal attempt order in
three separate loops (grid_cv sat at position 59/63 behind walls of
hard copper and never routed on seed 1; Net-(R40-Pad1) likewise).
Forensics showed the walls were already-routed copper, not halos —
order, not cost, was the lever. A per-terminal congestion drop (skip
future pads touching same-net routed copper) was designed, then
rejected as unsatisfiable: future ⊆ requested, requested nets are
ripped from the model at `route_raw` entry, completed nets leave the
future set, and gap flights pass no futures — the predicate can never
fire in any path. Congestion stands exonerated, untouched.

Decision: `routing/net_order.py` holds pure strategies over the
caller-supplied list — `netlist` (verbatim identity; the GUI composes
power/ground at the top) and `smallest_bbox` (stable sort by terminal
bbox area, ties by name; no net classes anywhere in ordering).
`route_raw` runs one loop over the strategy-ordered list; futures stay
"sequence tail minus completed". New `route_order` param, default
`smallest_bbox`; `seed_gallery` keeps power-first composition (a no-op
under bbox sort, live under netlist). Bit-identity proven: netlist +
composed order reproduces prior galleries exactly (s1 branches+arcs,
DCCF 2253.7mm).

Consequences: s1 60→62 nets (grid_cv, R40 route), common wire −15%;
s2 61→62 (−12V routes), common wire +3.4%, R40 +27mm still routing;
DCCF 49→49, wire −15.4%, audits clean. Only by-design massive-net
(GND, +12V/−12V caps) failures remain. Fast 250 green; extended 276
with the one pre-existing `tube111_c2tubeout_stays_inside_outline`
failure.
