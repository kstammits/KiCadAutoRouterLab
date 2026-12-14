# Rail-room placement — parked feature todo

Parked 2026-12-14 on `feature/rail-room-placement`. No code lands until Karl
picks a mechanism. Karl's framing: rail-class nets are a hard net class, not a
bug; the lever is placement awareness — "move parts … leave room."

## Problem

Rail-class (power) nets fail to route on tube111 while signals succeed.
`+12V` and `-12V` ship zero copper on every seed (s31–s36); GND survives only
via the board's single pour zone. Rails feed U1–U4 supply pins, decaps, and
connectors — electrically the most important nets on the board.

Measured on the seed-34 placed board (regenerate: `scripts/place_board.py`):

| net  | pads | span     | regions |
|------|------|----------|---------|
| GND  | 69   | 122.5 mm | 3       |
| +12V | 21   | 80.0 mm  | 2       |
| -12V | 17   | 62.1 mm  | 2       |

Every signal net has ≤ 4 pads (max signal span 83.3 mm). Rails are the only
nets whose fanout needs routing room the placement does not reserve.

## Current state

- `placement/model.py:135` `_build_net_edges_pad_level` builds cross-footprint
  clique edges; power nets are weighted `power_scale / (fanout - 1)`
  (`:152`, `:186`), ground is excluded unless a decap endpoint (`:201`).
  `decap_link` (`params.py:116`) scales only supplemental local decap-chip links.
- `placement/region.py:728` rebuilds edges per region (tube111 has 3 board
  regions), passing `power_attraction_scale` and `decap_link`.
- No mechanism reserves routing room for a high-fanout net. Attraction pulls
  pads together; repulsion / courtyards / the board wall do not account for
  net membership.
- The router cannot find a corridor: the retry ladder (refine relay → casualty
  repair → GND-sever → signal-sever, `routing/retry.py`) exhausts and the net
  ships zero copper. Audit replay confirms "no corridor," not split/short.

## Mechanism options (awaiting Karl)

- **A — corridor claim (recommended).** A wall-law sibling: for each rail-class
  net, reserve a corridor along its minimum-spanning-tree path ± halo. Enforced
  in-loop (a hop inside the dynamics loop, per invariant 0018 — never a
  post-pass teleport). `_wall_mag` (`placement/contact.py:541`) is the one wall
  law to extend (`wall_k_N` / `wall_halo_m`). New `PlacementParams` knobs:
  `rail_room_halo_m`, `rail_class_min_fanout` (SI: meters).
- **B — replace the power clique with MST chain edges.** Riskier: the clique is
  kept deliberately for rail-balance pull and chip rotation
  (`test_placement_power.py` pins current behavior). Would need to preserve
  those or they regress.
- **C — both.** A first; B later if A underperforms.

Class gate: `power_class && fanout >= rail_class_min_fanout`. Power = keyword
match OR `extra_power` override; ground stays keyword-only and is pour-handled
(AGENTS.md invariant), so the gate targets power, not ground. GND's corridor
claim is optional (pour already saves it) — open question below.

## Validation ladder (when un-parked)

1. Unit / structural: knob round-trip (`to_dict` / `from_dict`), class gate,
   corridor claim is a hop (not a teleport).
2. Placement invariants: DCCF overlap audit (no new > 1 mm² overlaps), magnet
   scatter inside the outline, `tests/test_placement_power.py` still green.
3. Pilot: `scripts/place_board.py` on seed 34 (the measured board); inspect
   rail corridors before/after.
4. Full 6-seed tube111 rerun; confirm `+12V` / `-12V` route or improve.
5. Docs: `docs/si_force_laws.md` (normative force reference), ADR-0036
   (`Status: proposed` until Karl's line), inventory item 4.

## Out of scope

- `incv_curr` (s32): a 2-pad signal pair that fails on budget/cancel, not
  room. Separate investigation.
- GND: survives via the board's only pour zone; a corridor claim would help
  but is not urgent.

## Open questions for Karl

- Mechanism: A, B, or C?
- Class gate: which nets count as rail-class (power keyword + fanout
  threshold)? Default `rail_class_min_fanout`?
- Knob defaults: `rail_room_halo_m`?
- Include GND in the corridor claim, or leave it to the pour?
- Pilot seed: s34 (measured) or another?