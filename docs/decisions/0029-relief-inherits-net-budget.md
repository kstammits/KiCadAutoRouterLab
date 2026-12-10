# ADR-0029: congestion relief inherits the net's expansion budget

Date: 2026-12-11
Status: accepted (ratified by Karl 2026-12-11)
Pinned by: `tests/test_signal_shove.py`
  (`test_relief_solo_budget_semantics`, `test_relief_inherits_net_budget_not_a_token_cap`)
characterization: tube111 s25 `+12V` region 2
Implements: AGENTS.md "Unjam is a hop ... never a post-pass teleport" relief
spirit; makes the budget-exhaustion failure text ("coarser grid / narrower
width") safe to ignore by giving relief a fair search instead
Supersedes: nothing. Reframes the 500k relief clamp from ADR-0024's shove path.

## Context

tube111 `+12V` (21 terminals across regions 1–2, 0.5 mm power width) fails
`region 2 ... expansion budget exhausted` on 4 mm-jitter seeds. Probes proved:

- **Not a physical wall.** Routing `+12V` alone (no other copper) succeeds at
  full width with zero charged expansions on every grid/budget.
- **Not net order.** `+12V`-first fails identically.
- **Not budget at the fine grid.** Unlimited budget on the 0.10 grid is
  `no path found` — region 2 at 0.5 mm is genuinely congested, not capped.
- **Coarser grid is a lie, not a lever.** At 0.15/0.16 the engine reports
  `+12V ROUTED`, but independent `kicad-cli` flags 39–182 `+12V` clearance
  violations, and the "win" does not reproduce on seed 27. A coarser lattice
  rounds a sub-clearance sliver to "legal" only because clearance is measured
  in coarse steps — committing it ships clearance-dirty copper (banned by
  0003/0022: gates never relax to make a step fit).
- **Relief was strangled.** The congestion relief (`retry_failed_with_shove` /
  `retry_failed_with_signal_shove`) fires on `+12V`, evicts the corridor
  copper, reroutes solo — then dies on a hard **500k** solo cap, 1/8 of the 4M
  that already failed, so it never gets to finish the search it started.

## Decision

1. **A relief reroute inherits the net's own expansion cap**, not a token 500k.
   New `SearchCfg.relief_expansions_per_net` (default 0 = inherit
   `max_expansions_per_net`); a >0 value caps relief to
   `min(net cap, relief)`. Relief is **never uncapped**: a 0 net cap falls back
   to 4M. Implemented in `shove_reconnect.relief_solo_budget`, applied at both
   relief sites.

2. **No coarsening on any commit path.** The fine grid (and its clearance
   audit) is the only judge of copper. A coarser search grid is a falsified
   shortcut, banned from shipping copper.

3. **Fair budget, honest failure.** With relief at the net cap, `+12V` burns
   its full allowance and reports `no DRC-clean path` (honest) when region 2
   is genuinely walled. When a real corridor opens, relief finishes and the
   rail lands. The board stays fast: relief adds one bounded 4M solo search
   (tube111 seed 25: 389s → 445s, +56s), never a 10x escalation.

## Consequences

- `+12V` on the 4 mm-jitter tube111 seeds **stays failed** — the honest,
  accepted outcome for this congestion class. It fails for the right reason
  (a searched 4M with no path), and ships **no** +12V copper (kicad-cli shows
  the rail unconnected, zero +12V clearance hits), so a failure never launders
  a coarse-grid lie into the board.
- The relief mechanism is now correct in kind: a net whose corridor opens under
  eviction gets a fair search instead of a token cap.
- The failure text's "narrower width / coarser grid" hints stay advisory only;
  the engine must not act on them (no width shrink, no coarse commit) —
  a safe default, since acting on them is what produces clearance lies.
