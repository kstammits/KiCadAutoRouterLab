# Decision index — one line per ADR

Read this, not the 25 files. Open a file only when you touch that area.
Status is what the file records. `unratified` = the file has no Date/Status
line, so nothing in the repo records that Karl accepted it.

| # | Invariant the code must obey | Status | Pinned by |
|---|---|---|---|
| 0001 | The board tree is the shipped truth. Never treat in-memory route objects as the copper. | accepted | — |
| 0002 | THT terminals are layer-agnostic — a plated barrel joins every layer. Never hop layers to reach a terminal. | accepted | — |
| 0003 | Shaping commits only audit-clean copper. Never ship a shape the gates reject. | accepted | — |
| 0004 | A seed varies the board, not the retry. Label galleries by what the seed actually changed. | accepted | — |
| 0005 | Use `record_stage_trees` snapshots for before/after. No scratch boards on disk; captions come from stage names. | accepted | — |
| 0006 | Groom after polish removes dead copper (buried stubs, doublebacks, joint overshoot). Trim runs last. | accepted | — |
| 0007 | Superseded by 0009 — span machinery removed. | superseded | — |
| 0008 | Stage order is polish → lift → trim. Do not reorder. | accepted | — |
| 0009 | Joint lift stands alone. Span machinery is gone. | accepted | — |
| 0010 | Single-count pull footprint; keepouts grow a copper guard. | accepted | — |
| 0011 | Twin-start roots push goal-layer-first. | accepted | — |
| 0012 | Net order is composed by the caller (`smallest_bbox` default). The engine never hard-codes power → ground → signal. | accepted | — |
| 0013 | Polish adopts fanout stubs on wire length and sharpness only. | accepted | — |
| 0014 | Attachment pins are same-layer only. | accepted | — |
| 0015 | Fanout is pour-aware, groom is overlap-aware, copper edges carry wall + gate. | accepted | — |
| 0016 | Measure emitted copper from `Track`/`Arc` objects, never in-memory fields. Keep-if-better compares emitted copper. | accepted | — |
| 0017 | **Not a decision** — DRC remainder inventory, archived from working notes. Note the open item: the mounting-hole dummy-net fix lost its dedicated guard. | report | `tests/test_viajog.py` (partial) |
| 0018 | Unjam is a hop inside the dynamics loop, never a post-pass teleport. | unratified | `tests/test_placement_unjam.py` |
| 0019 | Shared types live in leaf modules (`routing/result.py`, `board_model/copper.py`); no import cycles. | unratified | `tests/test_layering.py` |
| 0020 | Shove falls back to the next-force apex (3 tries); a shipped fallback carries `apex_attempt > 0`. | unratified | `tests/test_shove_propose.py` |
| 0021 | Shove attempts every independent run per call in force order and combines chain-disjoint winners. | unratified | `tests/test_shove_propose.py` |
| 0022 | Measure the room first, then vet the rung. Gates never relax to make a step fit. | unratified | **none named** |
| 0023 | Relief-shove refits its tent through the pipeline's biarc fitter, never a bespoke fit. | unratified | **none named** |
| 0024 | Relief is a terminal shaping stage inside `run_product_flow`, tree-level, running last. Tree is the writeback truth. | unratified | `tests/test_flow.py` |
| 0025 | Smooth the relief fan on the already-vetted centerline; never by relaxing the clearance relief bought. | unratified | **none named** |
| 0026 | Redundant-loop trim is tree-level, island-gated, signal-only, after relief; arcs are anchors, short stubs kept. | unratified | `tests/test_flow.py` |
| 0027 | Connectivity uses real copper contact (µm epsilon, float-noise only); shorts stay conservative. Floating signal stubs are pruned last, island-gated. | unratified | `tests/test_copper_integrity.py` |
| 0028 | THT terminals are driven to pad center; relief refits collapse per-chain and only protect relief the chords actually achieved. | unratified | `tests/test_copper_integrity.py` |
| 0029 | Congestion relief inherits the net's expansion budget (never uncapped); the fine grid is the only judge of copper — no coarsening on any commit path. | accepted | `tests/test_signal_shove.py` |
| 0030 | Tidy snap deadband is 5°; legalize repulsion stays 2e-9 (column price proven, legality prize unproven — needs ≥50 seeds); `m_row` needs a mechanism, not a constant. | accepted | none named |

Maintenance rules for this series:

- `Date:` and `Status:` are mandatory. An agent writes `Status: proposed`;
  only Karl's line makes it `accepted`.
- Mandatory header fields: `Implements:` (files), `Pinned by:` (test file +
  mark), `Supersedes:` / `Superseded by:`, `Alternatives rejected:`.
- A decision that changes no code does not get an ADR.
- Reports and inventories go to `docs/reports/`, not here.
- Supersede, don't delete: 0009 killed 0007 and named it. That is the pattern.
