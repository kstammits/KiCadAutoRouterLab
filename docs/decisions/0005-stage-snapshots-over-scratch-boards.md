# 0005 — Stage snapshots, not scratch boards

Date: 2026-12-01 · Status: accepted

Context: before/after review used ad-hoc scripts writing staged
boards to /tmp with hand-maintained naming, and gallery captions were
hand-written — so captions lied about what "before" meant (it was
already smoothed and fitted, not the raw search).

Decision: `record_stage_trees` snapshots per-stage trees under their
stage names (`routed`, `reflowed`, `viajogged`, `lifted`,
`polished`), surfaced in `info["stage_trees"]`. The seed gallery
compares the recorded `routed` snapshot against shipped copper from
the same run. No intermediate boards on disk unless asked for.

Consequences: before/after always differ by shaping alone (same run,
same seed); captions are generated from stage names, not prose.
Off by default — no snapshot cost unless review asks for it.
