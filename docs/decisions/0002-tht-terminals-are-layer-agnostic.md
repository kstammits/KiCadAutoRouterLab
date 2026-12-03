# 0002 — THT terminals are layer-agnostic

Date: 2026-12-01 · Status: accepted

Context: terminals inherited the footprint's layer, so a route touched
a plated barrel on F.Cu, hopped to B.Cu to "reach" the B.Cu terminal,
wandered, and hopped back (C1Output's blue jog). The barrel joins
every layer — the hop was pure waste, and THT hops are free, so ties
always wandered.

Decision: plated-THT terminals are goals on every copper layer (twin
cells map to one terminal), A* starts on both layers with F.Cu first,
and the heuristic is layer-neutral for THT pairs. SMD/NPTH terminals
keep their single layer (their copper exists on one side only).

Consequences: trunks stay on the arrival layer through THT joints;
forced hops happen only where copper genuinely requires a new layer.
Exact ties prefer F.Cu deterministically instead of by push order.
