"""Run diagnostics artifact — JSON-safe failure dossiers.

``run_product_flow`` already computes the full diagnostic bundle: the
``info`` dict it returns (recovery ladder, terminal-action reports, audit
results) plus the ``RoutingResult`` fields (``failed_reasons``,
``failed_diagnostics``, ``net_stats``, timings). Drivers historically
persisted only ``failed_reasons`` and a couple of counts, then dropped the
rest — so debugging a failed run meant reconstructing state with ad-hoc
scripts against the in-memory tree.

This module flattens that bundle into a stable, JSON-safe dossier written
as a ``<board>.diagnostics.json`` sidecar next to the routed copper:
per-net failure reason, chunk-failure diagnostics, the recovery ladder that
fired for the net, terminal actions, audit verdicts, and per-net cost
stats, plus a board summary and evidence block.

The artifact is metadata, never copper — safe under the board-tree-is-truth
invariants (0001/0016). It changes no routing behavior and relaxes no gate.
"""

from __future__ import annotations

import json
from dataclasses import is_dataclass
from pathlib import Path
from typing import Any, Dict, Optional

SCHEMA_VERSION = 1

# info keys carrying a per-net ShoveReport record, in recovery-ladder order.
_LADDER_STAGES = (
    ("repair_reports", "casualty_repair"),
    ("shove_reports", "gnd_shove"),
    ("signal_shove_reports", "signal_shove"),
)

# info keys for terminal shaping actions.
_TERMINAL_ACTIONS = (
    ("terminal_attach_report", "attach"),
    ("terminal_graze_report", "graze"),
    ("straight_merge_report", "merge"),
)


def _json_safe(value: Any) -> Any:
    """Coerce a value to JSON-serializable form.

    Dataclasses flatten shallowly (``vars``) and recurse; containers recurse;
    anything else (numpy arrays, SExpr trees, live route objects) degrades to
    its ``str`` so the report is always writable. Only fields the builder
    explicitly extracts ever reach here — the live ``info`` bundle is never
    passed wholesale, so trees and route objects stay out of the artifact.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {str(k): _json_safe(v) for k, v in vars(value).items()}
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return str(value)


def _shove_record(rep: Any) -> Optional[dict]:
    """Flatten one ShoveReport for the dossier, dropping the live route.

    ``ShoveReport.route`` is a fresh NetRouteResult (in-memory copper); the
    dossier records the outcome (routed / evicted / restored / reason /
    victims / gap_routed), never the route object itself — emitted copper is
    measured from Track/Arc, not in-memory fields (0016).
    """
    if rep is None:
        return None
    if isinstance(rep, dict):
        return _json_safe({k: v for k, v in rep.items() if k != "route"})
    return _json_safe({
        "net": getattr(rep, "net", None),
        "routed": getattr(rep, "routed", None),
        "evicted": getattr(rep, "evicted", None),
        "restored": getattr(rep, "restored", None),
        "reason": getattr(rep, "reason", None),
        "victims": getattr(rep, "victims", None),
        "gap_routed": getattr(rep, "gap_routed", None),
    })


def build_diagnostics(result: Any, info: dict, model: Any = None) -> dict:
    """Assemble the JSON-safe diagnostics dossier. Pure — no I/O.

    ``result`` is the RoutingResult, ``info`` the flow bundle, ``model``
    optional (for a board-level net count). Sources are read field by
    field; the live bundle (trial/refine results, polish writeback, stage
    trees) is never serialized wholesale.
    """
    info = info or {}
    failed_reasons = _json_safe(getattr(result, "failed_reasons", None) or {})
    failed_diag = _json_safe(getattr(result, "failed_diagnostics", None) or {})
    net_stats = _json_safe(getattr(result, "net_stats", None) or {})

    summary = {
        "nets_routed": getattr(result, "nets_routed", None),
        "nets_failed": getattr(result, "nets_failed", None),
        "drc_clean": getattr(result, "drc_clean", None),
        "drc_violations": getattr(result, "drc_violations", None),
        "wire_mm": getattr(result, "total_wire_mm", None),
        "tracks_added": getattr(result, "tracks_added", None),
        "vias_added": getattr(result, "vias_added", None),
        "arcs_added": getattr(result, "arcs_added", None),
        "stitch_vias_added": getattr(result, "stitch_vias_added", None),
        "winner_seed": getattr(result, "winner_seed", None),
        "cancelled": getattr(result, "cancelled", None),
        "timings": _json_safe(getattr(result, "timings", None) or {}),
        "stage_times": _json_safe(info.get("stage_times") or {}),
        "stage_total_s": info.get("stage_total_s"),
        "grid_rebuild": info.get("grid_rebuild"),
        "refine_adopted": info.get("refine_adopted"),
    }
    if model is not None:
        summary["board_net_count"] = len(getattr(model, "nets", None) or {})

    audit = {
        "splits": _json_safe(info.get("connectivity_splits") or {}),
        "shorts": _json_safe(info.get("copper_shorts") or {}),
        "edge": _json_safe(info.get("copper_edge") or {}),
        "dangling": _json_safe(info.get("copper_dangling") or {}),
    }

    # Every net that appears in any record gets a dossier.
    all_nets = set(failed_reasons) | set(failed_diag) | set(net_stats)
    for key, _label in _LADDER_STAGES:
        all_nets |= set(info.get(key) or {})
    for key, _label in _TERMINAL_ACTIONS:
        all_nets |= set((info.get(key) or {}).get("changed") or [])

    trial = info.get("trial_result")
    trial_failed = (getattr(trial, "failed_reasons", None) or {}) \
        if trial is not None else {}

    nets: Dict[str, dict] = {}
    for net in sorted(all_nets):
        ladder = []
        if trial is not None:
            ladder.append({
                "stage": "trial",
                "routed": net not in trial_failed,
                "reason": trial_failed.get(net),
            })
        if info.get("refine_result") is not None or info.get("refine_adopted"):
            ladder.append({"stage": "refine",
                           "adopted": bool(info.get("refine_adopted"))})
        for key, label in _LADDER_STAGES:
            rec = (info.get(key) or {}).get(net)
            if rec is not None:
                entry = {"stage": label, "fired": True}
                entry.update(_shove_record(rec) or {})
                ladder.append(entry)

        terminal = {}
        for key, label in _TERMINAL_ACTIONS:
            rep = info.get(key) or {}
            if net in (rep.get("changed") or []):
                terminal[label] = _json_safe(
                    {k: v for k, v in rep.items() if k != "changed"})

        status = "failed" if net in failed_reasons else "routed"
        dossier = {
            "status": status,
            "recovery_stages": [
                e["stage"] for e in ladder
                if e.get("fired") or e.get("adopted")
            ],
            "failed_reason": failed_reasons.get(net),
            "failed_diagnostics": failed_diag.get(net),
            "ladder_trace": ladder,
            "terminal_actions": terminal or None,
            "audit": {
                "dangling": audit["dangling"].get(net, 0),
                "splits": audit["splits"].get(net),
                "shorts": audit["shorts"].get(net),
                "edge": audit["edge"].get(net),
            },
            "net_stats": net_stats.get(net),
        }
        nets[net] = _json_safe(dossier)

    evidence = {
        "connectivity_splits": audit["splits"],
        "copper_shorts": audit["shorts"],
        "copper_edge": audit["edge"],
        "copper_dangling": audit["dangling"],
        "drc_edge_violations": _json_safe(info.get("drc_edge_violations") or []),
        "polish_report": _json_safe(info.get("polish_report")),
        "polish_changed": _json_safe(info.get("polish_changed") or []),
        "egress_report": _json_safe(info.get("egress_report") or {}),
        "stage_tree_names": sorted((info.get("stage_trees") or {}).keys()),
    }

    return {
        "schema": SCHEMA_VERSION,
        "summary": _json_safe(summary),
        "failed_nets": sorted(failed_reasons),
        "net_count": len(nets),
        "nets": nets,
        "evidence": evidence,
    }


def write_diagnostics(result: Any, info: dict, out_path, model: Any = None):
    """Write the diagnostics dossier as JSON. Returns the path written.

    Metadata sidecar — never copper. Fails soft: a diagnostics write must
    not break a run, so anything unserializable degrades to ``str`` rather
    than raising.
    """
    out_path = Path(out_path)
    dossier = build_diagnostics(result, info, model)
    out_path.write_text(json.dumps(dossier, indent=2) + "\n", encoding="utf-8")
    return out_path