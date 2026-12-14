# 0021 — Shove tries every independent run per call and combines disjoint winners


Date: 2026-12-09 (recorded 2026-12-13 from git add commit 6b4f2ce)
Status: unratified (no Karl line on record; index row agrees, awaiting Karl)
Supersedes 0020's sequential fallback (try worst, recurse on
failure). A net's pressured samples cluster into contiguous
per-chain runs, ranked by summed force; each run gets its own
ladder, worst-first, bounded by `_SHOVE_SITE_TRIES`. Runs whose
touched-chain sets are disjoint combine into one candidate in a
single call; same-chain runners-up wait for the next sweep.

## Why

020 showed a fixable secondary starved by an unfixable worst, and
fixed it by retrying the next site after the worst failed — but
that still serializes: one adopted move per call, and every sweep
re-walks the doomed worst ladder first. On tube111 s1 `C1InCV` the
top F.Cu squeeze, the B.Cu LED/via sandwich, and the bottom F.Cu
span are three independent runs; the bottom's room sat unused while
the sandwich burned a full ladder per sweep. Independent areas
should move together.

## Decision

- Run extraction groups each pressured sample to its nearest
  non-frozen dense vertex, then to contiguous per-chain blocks;
  force = summed `estimate_force` over mapped samples.
- `_attempt_run` runs the unchanged single-run ladder (tent gates,
  kink steering, full scratch vet) and returns payload or reason.
- `propose_shove` attempts runs in force order (same-chain runs
  defer once a chain is moving), then `_combine_payloads` unions
  chain-disjoint winners: one emission pass per chain from each
  run's moved points (single-frame guarantee holds — chains never
  share a moved array), one full vet (shorts/islands/wire-cap/
  both-sides re-measure) on the combined construction. The
  combined vet is also what catches two "independent" moves
  colliding. On combined-vet failure the best single (already
  vetted) ships instead.
- The wrong-section guard scopes to the run's own samples; the
  frozen-vertex check still pins runs whose worst sample sits on a
  frozen vertex, preserving 0020's contiguous-squeeze skip.
- Payload keeps scalar headline fields (`step_mm` = max) and adds
  `runs_attempted` / `runs_combined` / `run_steps`; flow records
  `runs_combined` per sweep and the trajectory gallery badges
  multi-move sweeps (`×N moves`).

Cost: roughly one ladder per attempted run (~2.3× a single-apex
call on a 3-run board); per-move vetting cost is unchanged, and a
sweep that used to relieve one site now relieves several.

`tests/test_shove_propose.py::test_propose_relieves_two_independent_sites_in_one_call`
pins the combine (both regions improve in one candidate, islands/
shorts clean); the sandwich and pinned-worst skips pass unchanged.
