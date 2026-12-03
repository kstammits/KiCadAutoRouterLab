# 0004 — Seeds vary the board, not the retry

Date: 2026-12-01 · Status: accepted

Context: `refine_seed` only shuffles the retry relay's order and only
runs after a failed trial — on clean routes it changes nothing, yet
galleries were labeled as if each seed were a new board. Real
variation comes from placement: seeded jitter before the sim settles.

Decision: one seed drives everything, in order — placement jitter
RNG, then the routing refine seed. `seed_gallery.py` always places
first (jitter on, no filed-position mode). `refine_seed`-alone
variation is documented as dormant on clean routes and covered by
`test_refine_seed_dormant_on_clean_routes`.

Consequences: same seed reproduces the same board end to end;
different seeds are genuinely different boards. Gallery sets that
share a placement are routing variants, not new boards.
