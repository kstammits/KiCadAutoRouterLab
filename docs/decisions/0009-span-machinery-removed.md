# 0009 — Span machinery removed, joint lift stands alone

Date: 2026-12-02 · Status: accepted

Context: ladder 4 (0007) closed the span question against the reordered
pipeline: sp6 moved 0–2 small nets per board at neutral-to-positive
wire while the headline residual drops were pieces-only (shipped paths
unchanged). The default stays 0 permanently, leaving ~700 lines of
rank/tent/attempt machinery plus the `lift_max_spans` knob that can
never fire — dead code that misleads future readers about what the
pipeline does.

Decision: delete the span dose path outright — `rank_spans_for_lift`,
`_span_tent`, `_span_attempt`, `span_lift`, the wiggle/pieces helpers,
the span block in `lift_and_rewrite`, the `lift_max_spans` param, and
the span-only tests. Joint lift (default 32, now last, ships its
smoothing) is untouched, as are the shared gate, wire cap, and ground
handling it uses. Git history preserves the removed code; these ADRs
preserve the reasoning.

Consequences: one smoothing stage with one currency. Verified by the
fast suite (600 green) plus a tube-s12 snapshot run with no span code
present: J1-Pad2 goes 36+1 → lifted 4+4 → polished 4+4, lifted ==
polished. `from_dict` still drops unknown keys, so old harnesses
passing `lift_max_spans` silently run span-free.
