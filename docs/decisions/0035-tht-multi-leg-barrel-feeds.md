# 0035 — Every THT leg attached to a pad but short of the barrel is fed to the center

Date: 2026-12-14
Status: proposed (awaiting Karl's line)
Implements: `routing/flow.py` — `attach_tht_terminals_to_center`: the
one-feed-per-pad `best` selection becomes a per-pad candidate list of every
free endpoint attached but short of the barrel, each fed radially to the
center on its own layer, nearest-first.
Pinned by: `tests/test_copper_integrity.py` (behavioral):
`test_tht_pad_with_two_short_legs_on_two_layers_both_fed`, plus the existing
0028 tests (`test_tht_terminal_ending_at_pad_boundary_is_driven_to_center`,
`test_tht_terminal_already_centered_gets_no_feed`,
`test_tht_pad_with_landed_and_displaced_endpoint_feeds_displaced`). Product
outcome from the tube111 seed gallery (s31 review, Karl 2026-12-14: C1TubeOut
at J1.1 and C2InCVLED at J7.1 each carried a second leg short of the barrel).
Supersedes: nothing. Refines: 0028 — every THT terminal leg is driven to the
pad center, not only the nearest attached endpoint per pad.
Alternatives rejected: widening `_THt_ATTACH_MAX_MM` — the band was never the
problem, the one-feed-per-pad selection was; feeding every endpoint including
chain-internal joints — a joint is already connected through the chain and a
radial feed from it is a new spur inside the pad, the opposite of the cleanup
Karl's review asked for; closing these in the graze pass (0034) — the graze
pass skips endpoints already on pad copper and targets the SMD copper
interior, while 0028's barrel-center rule belongs to the THT stage.

## Context

Karl's s31 gallery review (2026-12-14) flagged two apparent missed pins after
the graze-fix run: `C1TubeOut` at tube socket J1 pin 1 (Karl first cited
"pin 5"; the C1TubeOut shortfall is at J1.1), where the F.Cu leg stops
*inside* the pad copper 0.473 mm from the barrel center, and `C2InCVLED` at
J7.1, where the F.Cu leg starts *on* the pad boundary 0.96 mm from the center.
Each pad carried a second leg on the other layer that the attach stage had
already fed, so the pads read as connected on one layer and missed on the
other.

The attach stage (0028) feeds only the *nearest* attached endpoint per THT
pad. A pad carrying legs on two layers — or two legs on one — leaves the
non-nearest legs unfed. The graze pass (0034) then skips them: an endpoint on
pad copper is "already terminated," so a leg stopping inside the pad or
grazing its boundary never gets a barrel feed from either stage. Electrically
the copper lands (the audit is clean), but the terminal does not read as
landed on the barrel — exactly the "missed pin" look 0028 exists to prevent.

## Decision

1. **Every attached-but-short leg gets a feed.** For each THT pad, the stage
   collects *all* free endpoints within `_THt_ATTACH_MAX_MM` (0.6) of the pad
   copper whose center distance exceeds `_THt_SNAP_MM` (0.15), and feeds each
   one radially to the pad center on its own layer, nearest-first.
2. **Free endpoints only.** An endpoint coincident (within
   `_CONTACT_EPS_MM`) with another same-net endpoint is a chain-internal
   joint: already connected through the chain, not a terminal, never fed. The
   `used` set still stops one endpoint feeding two pads.
3. **Unchanged guards.** The `is_through_hole` scope, the 0.6 mm attach band
   ("copper never reached this pad" stays a split, the audit's job), and the
   0.15 mm barrel snap all stand. Feeds overlap the net's own pad copper, so
   they can neither split nor short the board.

## Consequences

- A THT pad touched on several layers reads as landed on the barrel on every
  layer it is touched — no more second-leg "missed pin" look.
- Slightly more copper ships inside multi-leg THT pads (one short radial feed
  per extra leg); each feed overlaps the pad's own copper.
- Chain-internal joints near a pad no longer receive a feed even when they
  are the nearest endpoint — they were never terminals; the chain's copper
  through the pad is the connection.
- Product outcome (the two s31 spots closing) is confirmed by the gallery
  rerun, not by the unit test alone.

## Rejected alternatives

- **Widen the attach band.** The band decides "copper reached this pad," not
  "which leg gets fed." Both flagged legs were already inside the band; the
  one-feed-per-pad selection was the whole defect.
- **Feed joints too.** A radial feed from a chain-internal joint is a spur
  inside the pad, and the joint is already connected through the chain.
- **Move THT centering into the graze pass.** The graze pass targets the
  copper interior (0028 rejects SMD centers) and skips endpoints already on
  copper; the barrel-center rule is THT-specific and belongs where 0028 lives.