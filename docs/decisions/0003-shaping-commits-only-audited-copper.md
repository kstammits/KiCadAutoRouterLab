# 0003 — Shaping commits only audit-clean copper

Date: 2026-12-01 · Status: accepted

Context: the emit gate is raster-based and track-blind, and polish
selection optimizes a track-blind margin — so shaping repeatedly
shipped shorts the router never drew (+12V/C2InCVLED staircase). The
gates are approximations; approximations cannot be the last word.

Decision: every shaping writeback (reflow, lift, polish) re-audits the
final tree via `audit_routed_tree` and reverts offending nets to
incoming copper until clean (`commit_shaped_copper`; incoming copper
is audit-clean, so the loop terminates). Dirty candidates are never
adopted, regardless of what any gate allowed.

Consequences: shaping can only keep or revert, never ship a split or
short. Gate improvements remain worthwhile (fewer wasted candidates)
but are no longer load-bearing for correctness.
