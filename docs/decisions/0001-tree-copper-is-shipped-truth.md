# 0001 — Tree copper is the shipped truth

Date: 2026-12-01 · Status: accepted

Context: search branches, fitted pieces, and emitted-chord geometry each
claimed to be "the copper" and disagreed (a fitted arc missed a GND via
annulus by 15µm that one model measured and another did not; phantom
segments were audited that the emitter never drew).

Decision: connectivity (`net_copper_islands`) and shorts
(`net_shorts`) are computed over the routed tree in mm, from one
shared builder (`_tree_copper_shapes`). Branch/piece/cell geometry is
route-time scaffolding and is never audited as shipped copper.

Consequences: the fitter, smoother, and emit gate may disagree
internally, but the sign-off (`audit_routed_tree`) sees one model.
New copper representations must funnel through the tree before audit.
