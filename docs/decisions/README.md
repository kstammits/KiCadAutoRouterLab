# Decision index — one line per ADR

Read this, not the ADR files. Open a file only when you touch that area. Reports and inventories go
to `docs/reports/`, never into the decision series. 0007 and 0009 (span-mode lift) were removed
2026-12-13 — measured inert at every dose, machinery already deleted; the row at 0007 keeps the
do-not-re-add note. 0017 (DRC remainder inventory) was removed the same day as stale: not a
decision, and every item in it predates the shove/relief and min-curve work.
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
| 0007 | Span-mode lift: tried, measured inert at every dose (0/2/6/16/32/60), machinery deleted. Do not re-add. Absorbs 0007 + 0009, files removed 2026-12-13. | closed | — |
| 0008 | Stage order is polish → lift → trim. Do not reorder. | accepted | — |
| 0010 | Single-count pull footprint; keepouts grow a copper guard. | accepted | — |
| 0011 | Twin-start roots push goal-layer-first. | accepted | — |
| 0012 | Net order is composed by the caller (`smallest_bbox` default). The engine never hard-codes power → ground → signal. | accepted | — |
| 0013 | Polish adopts fanout stubs on wire length and sharpness only. | accepted | — |
| 0014 | Attachment pins are same-layer only. | accepted | — |
| 0015 | Fanout is pour-aware, groom is overlap-aware, copper edges carry wall + gate. | accepted | — |
| 0016 | Measure emitted copper from `Track`/`Arc` objects, never in-memory fields. Keep-if-better compares emitted copper. | accepted | — |
| 0018 | Unjam is a hop inside the dynamics loop, never a post-pass teleport. | unratified | `tests/test_placement_unjam.py` |
| 0019 | Shared types live in leaf modules (`routing/result.py`, `board_model/copper.py`); no import cycles. | unratified | `tests/test_layering.py` |
| 0020 | Shove falls back to the next-force apex (3 tries); a shipped fallback carries `apex_attempt > 0`. | superseded by 0021 | `tests/test_shove_propose.py` |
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
| 0031 | Shipped copper respects a minimum curve size (1 mm default): sub-floor fillets are not emitted, an unaffordable corner keeps its sharp joint, straight runs merge into long chords at emission. | proposed (awaiting Karl's line after board review) | `tests/test_curve_floor.py`, `tests/test_straight_merge.py` (behavioral; untracked at writing) |
| 0032 | Stub prune never gaps a connected trace (a track terminated at both ends is kept); the sign-off audit flags any endpoint left in the air as `copper_dangling`. | proposed (awaiting Karl's line) | `tests/test_copper_integrity.py` (behavioral) |
| 0033 | Relief refit adoption sees concentration: the no-worsen tolerance widens by the roughness gain the refit earned, so a collapsed fan can be adopted; small-gain sharpening stays vetoed. | proposed (awaiting Karl's line) | `tests/test_shove_propose.py` (structural; product outcome from s32 board review) |
| 0034 | Graze-level dangling endpoints are closed at the terminal by additive feeds — SMD/via grazes onto pad copper, same-net joint voids bridged; the connectivity predicate is never loosened. | proposed (awaiting Karl's line) | `tests/test_copper_integrity.py` (behavioral; product outcome from the tube111 gallery) |
| 0035 | Every THT leg attached to a pad but short of the barrel is fed to the center — a multi-layer pad lands on every layer it is touched; chain-internal joints are not terminals and stay unfed. | proposed (awaiting Karl's line) | `tests/test_copper_integrity.py` (behavioral; product outcome from the s31 gallery review) |
| 0036 | Emit gate degrades to the raw search path before failing: a touch ships the clean pre-smooth copper, failing loud only when the raw path also trips. | accepted | `tests/test_routing_smooth.py` (structural; product outcome = tube111 re-route, by hand) |
| 0037 | `RouteResult.wire_mm` is millimeters at every boundary: the router converts grid steps by resolution before reporting; deltas, keep-if-better gates, and the stub-adoption gate all compare mm. | accepted | `tests/test_routing_search.py::TestWireUnits` (structural; product outcome = tube111 re-route, by hand) |
| 0038 | Relief adoption is gated by outline containment: a shove that would move copper past the board outline is refused (fail-closed); the net keeps its pressure and ships legal copper, and sign-off stays report-only. | accepted | `tests/test_flow.py::TestReliefShove` (behavioral; product outcome = w64cap_s34 re-route, by hand) |
| 0039 | Shipped copper is graph-clean: emission splits tracks at interior same-net contacts, and a terminal joint-hygiene pass splits rests, star-coalesces sub-grid joints, and drives THT landings to pad center — delta-gated, fail-closed, census report-only. | accepted | `tests/test_copper_integrity.py` (behavioral) + `tests/test_output_taps.py` (structural; product outcome = w64cap_s32 re-route, by hand) |
| 0040 | The terminal merge converts vias at the boundary and emit tolerates both copper shapes: the via'd merge stage now commits for real (pre-fix its commit crashed into a swallowed except and shipped nothing on any board whose merged nets carry vias). | accepted | `tests/test_output_taps.py` (structural) + `tests/test_straight_merge.py` (behavioral; product outcome = w64cap_s32 re-route, by hand) |
| 0041 | Merge chains never erode copper: a fold guard refuses chains that double back along their axis, and a bridge orphan guard refuses void bridges spanning unused same-net copper — both shapes orphan joints or drop copper the union-based gates cannot see. | accepted | `tests/test_output_taps.py` (structural; product outcome = guardfix battery s31-s36, by hand) |
| 0042 | Refine adoption never destroys routed copper: refusal sets ride on the result, and adopted winners carry trial-0 copper of refused-but-routed nets in — vetted with the shared short/dangling predicates, ties flip on the merged count. | accepted | `tests/test_retry.py` carry tests + `tests/test_order_refine.py` refusal wiring (product outcome = netlist battery s31-s36, by hand) |
| 0043 | Nothing dangles at a free tip: same-net arcs cut where a track tip rides the centerline, and free tips overlapping copper at a shared vertex snap onto it — copper-identical, strict dangling-shrink gate, fail-closed refusals; standalone polish gets the same terminal joint pass. | accepted | `tests/test_copper_integrity.py` (behavioral) + `tests/test_output_taps.py` (structural; product outcome = dangling battery s38/s41/s42/s48 + controls, by hand) |
| 0044 | GUI full pipeline: ▶ Pipeline runs the canonical engine chain (place → legalize → tidy; presets shared with the headless script) on a snapshot, pauses at one review gate for the published proposal, then routes all unprotected nets and runs DRC — nothing commits before review. | proposed | `tests/test_placement_chain.py` (structural + behavioral) + `tests/test_server_pipeline.py` (behavioral; product outcome = GUI one-click flow on DCCF, by hand) |
| 0045 | No invalid copper ships: terminal true-geometry clearance audit (`measure_spark` at the engine rule) + lateral refit — violating runs nudged away from foreign pads (pivot at terminal welds, mid-chain junctions snapped and neighbours extended to exact coincidence), adopted only when the re-scan and connectivity audits (incl. dangling) pass, else reverted and flagged; always-on gate in the product flow. | proposed | `tests/test_clearance_refit.py` (structural + behavioral) + nightly `needs_cli slow` (DCCF s31 kicad-DRC track-pad clean; product outcome = battery re-run, by hand) |
| 0046 | Label residuals are reported, not re-moved: the in-placement finish depenetration (once per region sim, wall-gated) already tries alternate positions against same-side bodies, copper, neighbour silk, labels, and board edge; labels still dirty after its last sweep — bound-limited or improved-but-dirty — surface as (uuid, text, overlap mm2) through proposal → chain → wire. No post-pass mover, no post-routing audit. | proposed | `tests/test_label_depenetrate.py` (structural) + `tests/test_placement_settle.py` (behavioral) |
| 0047 | Failed-net copper is stripped at sign-off, never shipped: every net in the merged failure list (router verdicts + audit splits/shorts/edge/dangling) has its segments/arcs/vias ripped from the shipped tree (pours and pads untouched, stale fills ripped), is dropped from `net_routes`, and the stripped board re-audits clean (`post_strip_audit`); counts lose routed credit only for nets the router had credited. The attempt lives on in `failed_reasons` / `stripped_nets` / the routed snapshot. Always-on, no knob. | proposed | `tests/test_copper_integrity.py` (behavioral) |
| 0048 | Clearance refit escalates through nudge-buffer rungs (1.0/0.75/0.5×, classic first; wider rungs pruned on the 57-net measurement — every adoption won on a gentle rung); every rung faces the identical adoption gate at emission precision, first clean wins; failures flag keep+report with every rung's outcome recorded in the report's `tried` list. The clearance verdict travels with run metrics — no silent class. | proposed | `tests/test_clearance_refit.py` (structural + behavioral) |
| 0049 | A free tip overlapping a same-net span's interior with no vertex in reach — a near-miss rest — splits the span at the tip's projection (copper-identical) and is driven onto it; near-joint, in-flux, and sliver guards, strict dangling-shrink + delta gates, fail-closed. | proposed | `tests/test_copper_integrity.py` (behavioral; product outcome = jitter corpus s40/s48/s61, by hand) |

Maintenance rules for this series:

- `Date:` and `Status:` are mandatory. An agent writes `Status: proposed`;
  only Karl's line makes it `accepted`.
- Mandatory header fields: `Implements:` (files), `Pinned by:` (test file +
  mark), `Supersedes:` / `Superseded by:`, `Alternatives rejected:`.
- A decision that changes no code does not get an ADR.
- Reports and inventories go to `docs/reports/`, not here.
- Supersede when a later decision replaces a live one: 0021 supersedes 0020
  and names it. Delete is allowed when a file records no live decision — a
  misfiled report/inventory, or machinery measured inert and removed — but the
  index row must keep the outcome, the reason, and the date (the 0007/0009/
  0017 removals above). The index is the durable record; the files are not.
