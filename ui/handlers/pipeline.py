"""Full-pipeline HTTP endpoints: place → review → route → DRC.

The pipeline chains existing machinery instead of duplicating it: the
placement phase runs the canonical engine chain
(:mod:`kicad_autorouter.placement.chain` — the same presets the headless
place_board script imports) on a model snapshot and publishes the final
pose as ONE reviewable proposal, which STATE's existing preview/accept/
clear machinery renders. Nothing commits to the board until the user
accepts — that review gate is the pipeline's pause. Approve hands off to
the standard routing job (all unprotected nets, model order, recovery
chain on); DRC and download stay the existing endpoints.

Endpoints:
  POST /api/pipeline/run       start the placement-chain job
  POST /api/pipeline/continue  accept the proposal (if any) + start routing
  GET  /api/pipeline/status    proposal pending? last chain summary?

Job polling/cancel reuse /api/routing/jobs/<id>[/cancel] — pipeline jobs
live in the same registry.
"""

from __future__ import annotations

import json
import logging

from ui.server import (
    STATE,
    load_routing_params,
)
from ui.server_jobs import (
    _ROUTING_JOB_LOCK,
    create_pipeline_placement_job,
    create_routing_job,
)
from kicad_autorouter.routing.pipeline import RoutingParams
from kicad_autorouter.strategy import apply_mode

logger = logging.getLogger(__name__)

# Last completed chain job's payload, for GET /api/pipeline/status (a
# page reload restores the review banner from it). Server-lifetime only.
_CHAIN_SUMMARY = None


def record_chain_summary(payload: dict) -> None:
    """Store the finished chain payload (called by the placement worker)."""
    global _CHAIN_SUMMARY
    _CHAIN_SUMMARY = payload


def get_chain_summary():
    return _CHAIN_SUMMARY


def handle_get(path, qs, handler):
    """GET dispatch for /api/pipeline/*. Returns (code, body, ctype) | None."""
    if path == "/api/pipeline/status":
        body = json.dumps({
            "ok": True,
            "proposal_pending": STATE.current_proposal is not None,
            "chain": _CHAIN_SUMMARY,
        }).encode()
        return 200, body, "application/json"
    return None


def handle_post(path, qs, body, handler):
    """POST dispatch for /api/pipeline/*. Returns (code, body, ctype) | None."""
    if path == "/api/pipeline/run":
        return _handle_run(path, qs, body, handler)
    if path == "/api/pipeline/continue":
        return _handle_continue(path, qs, body, handler)
    return None


def _handle_run(path, qs, body, handler):
    model, _, _, _, _, _ = STATE.snapshot
    if model is None:
        return 404, b"no board loaded", "text/plain"
    try:
        req = json.loads(body.decode("utf-8")) if body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 400, b"invalid JSON", "text/plain"
    if not isinstance(req, dict):
        return 400, b"body must be a JSON object", "text/plain"

    options = {}
    try:
        if req.get("max_iterations") is not None:
            v = req["max_iterations"]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError("max_iterations")
            options["max_iterations"] = v
        if req.get("legalize_passes") is not None:
            v = req["legalize_passes"]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError("legalize_passes")
            options["legalize_passes"] = v
        if req.get("halo_mm") is not None:
            h = float(req["halo_mm"])
            if h < 0:
                raise ValueError("halo_mm")
            options["halo_mm"] = h
        if req.get("extra_passes") is not None:
            v = req["extra_passes"]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError("extra_passes")
            options["extra_passes"] = v
        if req.get("skip_tidy") is not None:
            options["skip_tidy"] = bool(req["skip_tidy"])
        mu = req.get("movable_uuids")
        if mu is not None:
            if not isinstance(mu, list) or not all(isinstance(u, str) for u in mu):
                return 400, b"movable_uuids must be a list of strings", "text/plain"
            options["movable_uuids"] = mu
    except (TypeError, ValueError):
        return 400, (b"bad options: max_iterations/legalize_passes int >= 1, "
                     b"halo_mm number >= 0, extra_passes int >= 0"), "text/plain"

    global _CHAIN_SUMMARY
    if not _ROUTING_JOB_LOCK.acquire(blocking=False):
        return 409, b"another job is running", "text/plain"
    # A fresh run invalidates the stale summary immediately, so /api/
    # pipeline/status never shows last-run data during this run.
    _CHAIN_SUMMARY = None
    try:
        job_id = create_pipeline_placement_job(options)
    except Exception:
        _ROUTING_JOB_LOCK.release()
        raise
    return 200, json.dumps({"ok": True, "job_id": job_id,
                            "state": "queued"}).encode(), "application/json"


def _handle_continue(path, qs, body, handler):
    model, _, _, _, _, _ = STATE.snapshot
    if model is None:
        return 404, b"no board loaded", "text/plain"
    if not _ROUTING_JOB_LOCK.acquire(blocking=False):
        return 409, b"another job is running", "text/plain"

    # Validate the routing scope BEFORE consuming the proposal: a board
    # with nothing routable must leave the reviewable placement intact.
    protected = set(STATE.get_protected_nets())
    net_names = [n for n, conns in model.nets.items()
                 if n not in protected and conns]
    if not net_names:
        _ROUTING_JOB_LOCK.release()
        return 400, b"no unprotected nets to route", "text/plain"
    params_dict = load_routing_params().to_dict()
    mode_info = STATE.mode_status()
    if mode_info["mode"] is not None:
        params_dict = apply_mode(params_dict, mode_info["mode"])
    try:
        RoutingParams.from_dict(params_dict)
    except (ValueError, TypeError) as exc:
        _ROUTING_JOB_LOCK.release()
        return 400, f"bad routing params: {exc}".encode(), "text/plain"

    accepted = False
    version = STATE.snapshot[3]
    proposal = STATE.current_proposal
    if proposal is not None:
        try:
            version = STATE.accept_proposal()
            accepted = True
        except ValueError as exc:
            _ROUTING_JOB_LOCK.release()
            return 400, f"{exc}".encode(), "text/plain"

    try:
        job_id = create_routing_job(
            net_names, params_dict,
            recovery=True, polish=True,
            mode=mode_info["mode"], mode_warning=mode_info["warning"],
        )
    except Exception:
        _ROUTING_JOB_LOCK.release()
        raise
    return 200, json.dumps({
        "ok": True, "job_id": job_id, "state": "queued",
        "accepted": accepted, "version": version, "nets": len(net_names),
    }).encode(), "application/json"