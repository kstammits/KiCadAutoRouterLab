# 0046 — Label residuals are reported, not re-moved

Date: 2026-12-19
Status: proposed
Implements: `placement/depenetrate.py` (residual collector),
`placement/region.py` + `placement/runner.py` (plumbing),
`placement/proposal.py` + `placement/chain.py` (carriers),
`ui/server_payloads.py` (wire).

**Problem.** Moved silk labels must never overlap existing objects. The
audit found the in-placement mechanism already covers the full scope
(Karl's: same-side courtyards, other labels, same-side silk; copper
excluded — silk-over-copper is a fab concern, not a DRC class): the
finish depenetration runs once per region simulation after the dynamics
loop and parent-pose fitting (wall-gated, like the parts pass), and its
clean-spot search scores bare-text rects against the full obstacle set —
every other same-side body, same-side (or through-hole) copper,
neighbour silk on the label's side, other labels, board edge — trying
alternate positions before giving up: nearest associated clean spot,
multi-start descent, least-dirty fallback, all clipped to the label's
orbit ellipse. The only gap: a label dirty everywhere in-ellipse
("bound-limited") was debug-log-only — dirty text shipped silently.

**Decision.** No post-pass mover, no post-routing audit (Karl: "I'm not
the most excited about a post-pass to tear our things"). The mechanism
tries alternate positions; what is left is reported:

1. `_depenetrate_labels` takes a caller-owned `residuals` list, cleared
   at each search sweep, appended with `(uuid, text, overlap_area_mm2)`
   for every label still dirty after the sweep — both the bound-limited
   (stays put) and improved-but-still-overlapping branches.
2. The list rides the region return → `PlacementProposal.label_residuals`
   → `PlacementChainResult.label_residuals` (last stage wins: it reports
   the shipped state) → `proposal_to_json` as `[[uuid, text, area_mm2]]`.
   `run_label_settle` inherits it via `replace(last, ...)` unchanged.
3. A residual is product reporting, not failure: a bound-limited label is
   the geometry's verdict (orbit ellipse fully covered by legal dirt),
   and the caller decides whether to act on it.

Pinned by: `tests/test_label_depenetrate.py::test_bound_limited_label_reports_residual`
(structural: sealed cage → residual names the label with positive area;
clean board → nothing) +
`tests/test_placement_settle.py::test_label_settle_reports_uncleanable_label`
(behavioral: locked blocker swallowing the orbit ellipse → the proposal
reports it; control → empty).

Supersedes: nothing. Refines: none — surfaces an existing mechanism;
unjam stays a hop inside the dynamics loop (0018), this is finish-phase
reporting.

Alternatives rejected: post-placement overlap audit + mover (tears
settled copper after the fact — rejected above); a model-level
`label_self_other_mm` audit as the carrier (posed-silk divergence risk:
the mechanism's own scored geometry is the single source of truth).