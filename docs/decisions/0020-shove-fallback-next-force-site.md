# 0020 — Shove falls back to the next-force site when the worst is unfixable


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: superseded by 0021 (0021's header supersedes 0020's sequential fallback)
A net's worst squeeze can be unfixable in the single-push model
(both-walls sandwich, frozen-pin apex) while a fixable secondary
with room sits elsewhere on the same net. Observed on tube111 s1
`C1InCV`: the B.Cu vertical between an LED THT pad (east, 0.36mm)
and a D4 via (west) centers at best to ~0.39mm — under the 0.50mm
rule from every direction — while the F.Cu bottom span (0.46mm vs
a J1-Pad5 pad, open room west) never got proposed: one run per
sweep at the max-force vertex meant the unfixable worst starved
the fixable secondary through all four passes.

## Decision

- `propose_shove` retries up to `_SHOVE_APEX_TRIES` (3) apexes in
  force order. A failed attempt excludes its apex and run span
  (radius `max(step_mm, run_len)`) from the next attempt's apex
  search, pressure set, and worst-site guard; the whole-section
  eval still rides the full sample set, so a fallback move cannot
  un-fix the failed site.
- The first attempt's path is untouched when it adopts; a shipped
  fallback carries `apex_attempt > 0`. When every attempt fails,
  the reported reason is the *first* (worst-site) failure.
- The old "secondary must not stand in for a pinned worst" rule
  now applies per contiguous squeeze, not per net: a pinned worst
  with the secondary on the same pressured run still skips (the
  exclusion eats the whole run), while a genuinely separate site
  is relieved.
- Trajectory galleries print each quiet net's last per-sweep skip
  reason (already recorded in `shove_report["passes"]`), so
  "why didn't it move" reads off the page instead of a debug run.

`tests/test_shove_propose.py::test_propose_falls_back_to_fixable_secondary`
pins the behavior (adopted, secondary margin up, sandwich
untouched, islands/shorts clean); the sandwich and pinned-worst
skip tests still pass unchanged.
