# 0032 — Stub prune never gaps a connected trace; the sign-off flags endpoints left in the air

Date: 2026-12-13
Status: proposed (awaiting Karl's line)
Implements: `routing/flow.py` (`prune_floating_stubs`: the `_endpoint_shared`
helper and the both-ends-terminated skip), `routing/verify.py`
(`_net_dangling_ends` and its wiring into `audit_routed_tree` as
`copper_dangling` + a `failed_reasons` entry), and the `copper_dangling`
propagation at the final sign-off in `routing/flow.py`.
Pinned by: `tests/test_copper_integrity.py` (behavioral):
`test_stub_prune_keeps_connected_fan_together`,
`test_stub_prune_still_drops_true_floating_stub`,
`test_audit_flags_centerline_gap_as_dangling`.
Supersedes: nothing. Refines: 0027 (strict contact + the island-gated stub
prune), 0016 (measure emitted copper from `Track`/`Arc`), 0023/0025 (relief
refit on the vetted centerline).
Alternatives rejected: trusting `net_copper_islands` to see the gap — its
trace-width capsules bridge sub-width centerline air, so the predicate cannot
report it; making the dangling check blocking (decrement `nets_routed`) —
pre-existing graze-level gaps (0.1–0.8 mm) would then mark healthy nets
failed, and the prevention, not the report, is what closes the defect;
removing short tracks never — that strips the true floating spurs 0026/0027
deliberately prune to save wire and clean the gallery.

## Context

On tube111 seed 31 (4 mm jitter), `C1InCVLED` and nineteen other nets shipped
with ~0.2 mm centerline gaps, and the final sign-off reported
`connectivity_splits {}` — it passed copper that was visibly broken. Forensics
(stage-tree bisect, `/tmp` instrumented run) cleared relief and located the
breaker in the stub prune:

- Relief (0023/0024/0025) refits a collapsed net into a fan of sub-half-millimetre
  chords (`SPARK_STEP_MM = 0.2 mm`, `shove_measure.py`), structurally connected:
  every chord shares its endpoints with its neighbours. For `C1InCVLED` relief
  emitted 36 connected tracks whose only two loose ends were the terminals.
- Stub prune (0027) then ran. Its removal gate — "the `net_copper_islands` count
  is unchanged" — is the same cap-buffered predicate relief adopted through. That
  predicate buffers each track by half its width, so two chords that meet at a
  shared centerline point have overlapping copper capsules. Drop a middle chord
  and the island count still reads one, so the prune deletes the very chords that
  were the joints. The centerline is now gapped while the island predicate still
  reports a single component. `C1InCVLED` went from 2 loose ends (terminals) to
  26, and the audit stayed silent.

The blind spot is structural: `net_copper_islands` measures *copper overlap*, and
trace-width capsules forgive a hair of air between joints. A centerline gap below
a trace width is invisible to it. Nothing else in the sign-off looked at endpoints.

## Decision

1. **Stub prune keeps through-tracks.** Before dropping a short track,
   `prune_floating_stubs` checks whether *both* of its endpoints are shared with
   another same-net track/arc endpoint (within `_CONTACT_EPS_MM`, excluding
   itself and already-dropped tracks). A track terminated at both ends is a joint
   in a connected chain; removing it would strand dangling ends, so it is kept.
   Only a true spur — a short track with a dead end that is not on the net's own
   pad/via copper — remains prunable, exactly as 0027 intended. Ground/power stay
   skipped. Unconditional; no new param, no wire-key change.
2. **The sign-off flags endpoints left in the air.** `_net_dangling_ends` collects
   every track/arc endpoint of a net and calls one loose if it neither lands on the
   net's own pad/via/zone copper nor coincides with another same-net endpoint
   (a joint). `audit_routed_tree` reports the count as `copper_dangling[net]` and
   adds a `failed_reasons` entry. This is the check with teeth for centerline gaps:
   it looks at endpoints, where the island predicate looks at overlap.

## Consequences

- Relief's connected fans survive the prune; the gallery shows continuous traces
  instead of a fan with holes. The prune still removes real spurs, so wire savings
  and 0026's pad-entry protection are unchanged.
- The dangling check is **advisory**: it populates `copper_dangling` and
  `failed_reasons` but is not in the `bad` set that decrements `nets_routed`, so a
  graze-level pre-existing gap (0.1–0.8 mm from a pad) is reported, not failed.
  Boards that "passed" under the silent audit may now surface dangling ends; that
  is correct — the endpoints were unconnected. Consistent with 0027's stance that a
  board that passed under the loose epsilon was simply unconnected.
- The check is O(endpoints²) per net; nets carry at most a couple of hundred
  endpoints, so it is negligible against the rest of the sign-off.

## Rejected alternatives

- **Make the dangling check blocking.** Pre-existing graze gaps would mark healthy
  nets failed and regress `nets_routed`/gallery counts. The prevention (keep
  through-tracks) closes the defect; the report makes regressions visible without
  penalising legacy copper.
- **Widen the island predicate's epsilon to catch gaps.** The capsules already
  forgive a trace width on purpose (0027); tightening them would split genuine
  joints and re-break the adopt/commit paths that share the predicate.
- **Revert relief adoption when a gap appears.** Relief's emitted copper is
  structurally connected — the gap is created *after* relief, by the prune, so
  reverting relief would discard good copper to fix a later stage.
- **Skip the stub prune on relief-refit nets.** Relief nets are exactly where the
  spurs and the through-tracks both live; a blanket skip would strand the spurs
  0027 exists to remove. The both-ends-terminated test separates the two cases.