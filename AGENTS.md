# AGENTS.md — Karltron AutoRouter

Magnetic-force placement + grid routing for KiCad `.kicad_pcb` boards, with a
browser workflow UI.

## Layout

- `src/kicad_autorouter/` — engine: `placement/` (force-spring sim +
  align/depenetrate/legality), `routing/` (grid, A* router, pipeline,
  pour/stitch/shove, smooth/polish, corridor), `board_model/` (model,
  parse, query, labels), plus `io.py`, `sexpr.py`, `drc.py`, `strategy.py`,
  `ghost.py`, `mass.py`, `svg_render.py`.
- `ui/` — `server.py` (stdlib-HTTP dispatch over `server_state` /
  `server_jobs` + `handlers/`), `index.html` + `ui/app-*.js` (shared
  globals, no modules; load order in `index.html`) + `style.css`;
  `docs.html` — docs viewer.
- `tests/fixtures/` — `tube111.*` (105 parts, 73 nets), `DCCF.sved.*`
  (audio, split rails), `minimal.*` (4 parts, no nets; needs no
  `kicad-cli`), `ghost_test.*`, `minimal_placed.*`. Don't add fixtures
  without a test that needs them.
- `scripts/` — `gen_manual.py` (`ui/manual.html`), `regen_docs.sh`
  (manual rebuild wrapper), `check_js.sh`, `clean.sh`.
- `docs/` — glossary, `si_force_laws.md`.

## Commands

- Server: `./start_server.sh [port]` (default 8000).
- Tests: `.venv/bin/python -m pytest tests/ -q` (always `.venv` — system
  `python` lacks deps and fails at collection). Tiers:
  fast ` -m "behavioral and not slow and not tube111"` (default loop,
  incl. fast DCCF subset); extended `-m "behavioral"` (pre-push);
  structural `-m structural` (opt-in impl-detail archive);
  nightly = everything (`slow` + `tube111` + `needs_cli`).
  Deps are pinned in `requirements-lock.txt`; re-freeze from a clean
  green venv when bumping.
- Docs: `./scripts/regen_docs.sh [gen_manual args]` rebuilds the manual
  (`--check` asserts examples without writing).
- JS syntax: `./scripts/check_js.sh` (`node --check` all `ui/app-*.js`).
- Markers: `behavioral structural unit params physics cli server regression minimal dccf tube111 needs_cli slow`.
- Cleanup: `scripts/clean.sh [--all]` (gitignored scratch only).
- Background long board runs (tube111 ≈ 6 min/seed): put the seed loop in a
  `.sh` under `/tmp` that logs per-run and `touch`es a `DONE` marker, and
  launch it **detached** — `subprocess.Popen([...], start_new_session=True)`
  (macOS has no `setsid`; plain `nohup … &` still dies when the tool tears
  down its session). Poll `run_all.log`/`DONE`, don't block the turn.
- Test bar: a `behavioral` mark asserts on shipped/product outcomes
  (copper, audits, legality, responses) — never on helper return values,
  tables, margins, or formatting. Helper coverage belongs in `structural`
  or not at all; characterization tests that pin behavior without a
  reason are deleted, not fixed.

## Conventions

- **SI units in the engine** (N, m, s); the UI converts at the boundary
  (`toDisplay`/`fromDisplay` in `app-params.js`).
- **Comments describe current behavior and rationale**, not history —
  that belongs in git log.
- `PlacementParams` / `RoutingParams` round-trip via `to_dict`/`from_dict`;
  `from_dict` drops unknown keys, so the UI can POST partial params. Routing
  stage knobs live in grouped configs (`params.search`, `params.smoothing`;
  leaf types in `routing/stage_config.py`), and their flat attribute names and
  wire keys stay as delegating properties — add a new stage knob to its config,
  not as a new flat `RoutingParams` field.
- Placement is region-based and merged by `run_placement`. Ghosts are fixed
  anchors, never movable.
- Routing is one pipeline: `run_product_flow` routes + shapes + audits;
  `polish_board` re-polishes already-routed copper. Shaping stages
  (reflow/viajog/lift/polish writeback) are internal — never call them
  directly. `record_stage_trees` snapshots intermediate copper for review.
- Power = keyword match OR `extra_power` override (`/api/nets/power`);
  ground stays keyword-only. Power wins on overlap.
- KiCad files are S-expressions, not JSON (`sexpr.py`). `kicad-cli` is at
  `/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli` (not on PATH).
- Durable understanding lives in tests and `docs/decisions/` (append-only
  ADRs), never in comments or chat logs. Plans stay in chat, scratch in
  `/tmp` — nothing committed.

## Placement dynamics

- One wall law (`_wall_mag` in `contact.py`): courtyards push apart; the
  board region polygon is an inverted courtyard with the same
  `wall_k_N` / `wall_halo_m`.
- Stop reasons: `converged` (quiet + settled), `stalled` (no progress,
  forces remain), `budget` (max iters), `empty`. Illegal `converged` runs
  report as `stalled`. Cross-layer pairs use pin keep-out, not courtyard
  overlap — opposite-side SMD may stack.
- Force causes: repulsion / attraction / courtyard (incl. board wall) /
  ghost / tangential.
- DCCF overlap audit baselines pre-existing squeezes; new or materially
  worsened >1 mm² overlaps fail. Magnet boards scatter inside the outline.
  Physics constants live in `si_force_laws.md` / code comments.

## Invariants

One line each, from `docs/decisions/`. These are the rules; the ADR files are
archive — read the index there, open a file only when you touch that area.

- The board tree is the shipped truth; in-memory route objects are not copper. (0001)
- Measure emitted copper from `Track`/`Arc` objects, never in-memory fields. (0016)
- Shaping commits only audit-clean copper; gates never relax to make a step fit. (0003, 0022)
- Stage order is polish → lift → trim; relief is the terminal stage, tree-level, last; the
  redundant-loop trim is signal-only, island-gated, arc-anchored (never drops arcs, keeps
  <0.5 mm stubs, skips ground/power); a floating-signal-stub prune and a THT-terminal-to-center
  feed run after trim, tree-level. (0008, 0024, 0026, 0027, 0028)
- THT terminals are layer-agnostic; attachment pins are same-layer only. (0002, 0014)
- Net order comes from the caller; the engine never hard-codes power → ground → signal. (0012)
- Unjam is a hop inside the dynamics loop, never a post-pass teleport. (0018)
- Shared types live in leaf modules (`routing/result.py`, `board_model/copper.py`); no import cycles. (0019, pinned by `tests/test_layering.py`)
- Relief refits through the pipeline's biarc fitter and smooths on the vetted centerline. (0023, 0025)
- Connectivity joins copper on real contact (float-noise epsilon); shorts keep the conservative
  10 µm buffer, and every adopt/commit path shares the connectivity predicate. A floating
  signal stub (short track touching no own pad/via) is pruned last, island-gated. (0027)
- THT terminals are driven to pad center (a plated barrel reads as landed); relief refits
  collapse each chain independently, and only protect relief the chords actually reached
  (a sub-rule corridor-bound net refits freely). (0028)
- Shipped copper respects the minimum curve size: a fillet arc below the floor (1 mm default) never
  emits, a corner that cannot afford a floor-sized curve keeps its sharp joint, and human-scale
  straight runs merge into long chords at tree emission. One knob in `SmoothingCfg`, read by every
  smoothing, refit, and fillet-emitting call site. (0031)
- New ADRs: `Status: proposed` until Karl's line. `Date:`, `Implements:`, `Pinned by:` are mandatory.
