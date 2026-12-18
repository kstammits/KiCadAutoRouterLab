# 0044 — GUI full pipeline: canonical chain placement, one review gate, then standard routing

Date: 2026-12-18
Status: proposed
Implements: `placement/chain.py` (new) — the canonical place → legalize →
tidy chain as engine code: `LEGALIZE`/`TIDY` presets (imported by
`scripts/place_board.py`, so headless sweeps and the GUI can never drift),
model-side staging (each stage folds through `apply_deltas`, so stage N+1
simulates from stage N's pose exactly), the cumulative pose diff published
as exact one-shot `deltas`, per-stage records (`ChainStage`: applied,
iterations, stop reason, legality, overlaps/walls, unjam trips, tidy
metrics), cancellation between stages, and an optional fat-legalize
extra-pass audit loop.
`ui/server_jobs.py` — `create_pipeline_placement_job` + worker: runs the
chain on the STATE snapshot, synthesizes ONE reviewable
`PlacementProposal` from the final stage's diagnostics carrying the
cumulative deltas (frames stripped — last-stage frames replayed against
cumulative deltas would misrepresent the movement), records the chain
summary; `_create_job`/`create_routing_job` extracted so every job kind
shares one registry, one lock discipline, one poll/cancel surface.
`ui/handlers/pipeline.py` — `POST /api/pipeline/run` (options validated,
busy → 409, a fresh run invalidates the stale summary),
`POST /api/pipeline/continue` (validates the routable scope BEFORE
consuming the proposal, then accepts it and starts the standard routing
job — all unprotected nets, model order, recovery + polish on),
`GET /api/pipeline/status` (proposal pending? last summary? — banner
restores after a page reload).
`ui/index.html` + `ui/app-pipeline.js` + `ui/style.css` — ▶ Pipeline
button, banner progress strip, and the review gate (Approve & Route /
Clear / Cancel); manual placement buttons are gated for the run and
restored after.
Pinned by: `tests/test_placement_chain.py` (structural: stage shape,
cancel-before-place, skip-tidy + clean-audit stage, one-shot reproduction
on DCCF; behavioral: the DCCF chain ends legal with every stage running
iterations) + `tests/test_server_pipeline.py` (behavioral/server: run
requires a board, option validation, scope-before-proposal continue,
409 busy, and the DCCF review-gate round trip with the routing job
cancelled at the gate). Product outcome = the GUI one-click flow on
DCCF, by hand.
Supersedes: nothing. Refines: 0001 — the board tree stays the shipped
truth; the chain commits nothing itself, the existing accept/writeback
path does; 0022 — shaping commits only audit-clean copper through shared
gates, and the pipeline adds no commit path of its own.
Alternatives rejected: auto-accept without the review gate (Karl's
explicit choice — placement pauses for review; auto-accept would ship
unreviewed copper); chain writing the tree per stage (violates 0001/0022
— model-side staging plus a single accept keeps one commit); reusing the
last stage's frames for motion playback (per-stage frames against
cumulative deltas misrepresent movement — stripped instead); a separate
job registry for the pipeline (jobs share STATE's grids/caches — one
registry and the single-flight lock keep cancel/poll uniform).

## Context

The browser workflow offered only the manual path: Step/Run placement,
Accept, then route. The headless sweep script carried a richer canonical
regime (place → legalize rounds at 80% of the stage-1 budget → tidy, with
halo and extra-pass options) that was unreachable from the GUI, and its
presets were script-local — two definitions of "the chain" that could
drift. Karl's instruction: connect all tools as one pipeline in the GUI,
and pause for review before routing.

## Decision

One ▶ Pipeline click: the engine chain runs on a model snapshot (place →
legalize → tidy, cancellation between stages), publishes the final pose
as ONE reviewable proposal through STATE's existing preview/accept
machinery, and pauses. The banner gate offers Approve & Route (accept +
standard routing job, recovery on) or Clear. After routing: `commitVersion`,
DRC, and a completion banner with routed/failed counts. The chain module
is engine-owned and shared with the headless script.

## Consequences

GUI users get the full regime chain; the review gate is preserved by
construction (nothing commits before accept). Chain summaries make the
gate restorable across page reloads. Stage records (iterations, stop,
legality, metrics) give per-stage diagnostics in the job payload. The
pipeline job holds the single-flight lock for the chain's duration
(~10–40 s on real boards) — the same discipline as routing jobs, and the
same cancel/poll surface.