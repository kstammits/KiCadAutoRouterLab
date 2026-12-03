# 0008 — Lift runs after polish, trim last

Date: 2026-12-02 · Status: accepted

Context: the six shaping stages accreted, each with its own "better".
Stage D polish adopts any shorter wire even at the cost of sharp joints
(`adopt = wire_after < wire_before`, smoothness only counts when wire
grows); Stage L lift spends wire to buy smoothness. Lift ran before
polish, so polish paved over lift's work on the contested nets
(J1-Pad2 8→39 segments for −0.03mm, O5 18→27) — visible in the
per-stage picture pages, not just the tables. Span dose was moot while
the pipeline fought itself, and lift aimed at half-finished copper.

Decision: product-flow order is now route → reflow → viajog → polish
→ lift (joints + spans) → groom trim → audit. Polish's groom tail is
extracted as `apply_groom_tail` (shared, `trim` flag preserves the old
single call for the UI button and server); lift left the finishing
stack, so trials and refine winners compare pre-lift copper and lift
runs once, not per trial. Snapshots file in pipeline order (…
polish_routes, lifted, polished).

Consequences: the smoothing ships — J1-Pad2 and O5 show
lifted == polished on the picture pages; board wire +4.9/+8.5mm on the
validation seeds (the trade lift exists for), audits clean, suite
green. Trial selection now sees pre-lift copper (documented, accepted).
Side effect: ~2.5x faster full runs (lift once, not per trial).
