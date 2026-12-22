"""Background workers for the workflow UI server.

Extracted from server.py: the async routing-job registry + worker and the
single-flight kicad-cli DRC run. server.py re-exports these names so the
handlers keep working.
"""

import logging
import sys
import threading
import time
import uuid as uuidlib
from pathlib import Path
from typing import Dict

logger = logging.getLogger(__name__)

_UI_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_UI_DIR.parent))

from kicad_autorouter.board_model import board_model
from kicad_autorouter.drc import TMP_DIR, run_drc_on_tree
from kicad_autorouter.io import rip_up_nets
from kicad_autorouter.placement.chain import run_placement_chain
from kicad_autorouter.routing.output import apply_routes_to_tree
from kicad_autorouter.routing.pipeline import RoutingParams
from kicad_autorouter.routing.flow import (
    polish_board,
    run_product_flow,
    shove_relax_board,
)

from ui.debug_grids import _cost_grid_to_debug

from ui.server_state import STATE


# Single-flight DRC: at most one kicad-cli subprocess at a time. Concurrent
# callers block on this lock, then serve the fresh cache instead of re-running.
_drc_lock = threading.Lock()
DRC_PCB_PATH = TMP_DIR / "drc_current.kicad_pcb"
DRC_REPORT_PATH = TMP_DIR / "drc_report_current.json"

# Async routing jobs: POST /api/routing/jobs starts a background thread per
# job (the UI routes one net per job); GET polls progress; POST .../cancel
# sets a cooperative flag honored between nets/attempts/pairs and inside A*
# (every 4096 expansions). Only one routing job runs at a time — a second
# start gets 409 busy — because jobs share STATE.cost_grid/routing_grid
# and the obstacle cache.
_JOBS: Dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_ROUTING_JOB_LOCK = threading.Lock()
_MAX_JOBS = 20


def _prune_jobs_locked() -> None:
    """Drop oldest finished jobs past the cap (call with _JOBS_LOCK held)."""
    if len(_JOBS) <= _MAX_JOBS:
        return
    finished = sorted(
        ((jid, j) for jid, j in _JOBS.items() if j.get("state") in ("done", "failed")),
        key=lambda kv: kv[1].get("finished", 0),
    )
    for jid, _ in finished[: len(_JOBS) - _MAX_JOBS]:
        del _JOBS[jid]


def _create_job(fields: dict, runner) -> str:
    """Register a job and start its worker thread; returns the job_id.

    Callers must hold ``_ROUTING_JOB_LOCK`` (single-flight: jobs share the
    STATE grids/caches). On thread-start failure the job is removed from
    the registry and the exception propagates; the caller releases the
    lock. The runner owns the lock's release on every exit path.
    """
    job_id = uuidlib.uuid4().hex[:12]
    job = {
        "job_id": job_id,
        "state": "queued",
        "cancel_requested": False,
        "created": time.time(),
        "started": None,
        "finished": None,
        "progress": {
            "stage": "queued",
            "net": "",
            "pairs_done": 0,
            "pairs_total": 0,
            "expansions": 0,
            "elapsed_s": 0.0,
        },
        "result": None,
        "error": None,
    }
    job.update(fields)
    with _JOBS_LOCK:
        _prune_jobs_locked()
        _JOBS[job_id] = job
    worker = threading.Thread(target=runner, args=(job_id,), daemon=True)
    try:
        worker.start()
    except Exception:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        raise
    return job_id


def create_routing_job(net_names, params_dict, *, refine=False,
                       recovery=False, polish=True, mode=None,
                       mode_warning=None) -> str:
    """Create + start a standard routing worker job (caller holds the lock)."""
    return _create_job({
        "kind": "routing",
        "net_names": list(net_names),
        "params_dict": params_dict,
        "refine": bool(refine),
        "recovery": bool(recovery),
        "polish": bool(polish),
        "mode": mode,
        "mode_warning": mode_warning,
    }, _run_routing_job)


def create_pipeline_placement_job(options: dict) -> str:
    """Create + start the pipeline placement-chain job (caller holds lock)."""
    return _create_job({
        "kind": "pipeline_placement",
        "options": dict(options),
    }, _run_pipeline_placement_job)


def _run_routing_job(job_id: str) -> None:
    """Background worker: route the job's nets, then apply to STATE."""
    from server import _routing_result_payload  # lazy: server imports this module
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            _ROUTING_JOB_LOCK.release()
            return
    t0 = time.perf_counter()
    model, _, _, _, _, _ = STATE.snapshot
    tree, _ = STATE.snapshot_pcb()
    protected_nets = STATE.get_protected_nets()
    extra_power = STATE.get_power_override_nets()
    with _JOBS_LOCK:
        job["state"] = "running"
        job["started"] = t0
        params_dict = dict(job.get("params_dict") or {})
        net_names = list(job.get("net_names") or [])

    def _should_cancel() -> bool:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            return bool(j and j.get("cancel_requested"))

    use_recovery = [False]

    def _on_progress(net_name: str, done: int, total: int, expansions: int) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            prog = {
                "stage": "astar",
                "net": net_name,
                "pairs_done": done,
                "pairs_total": total,
                "expansions": expansions,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }
            if j.get("refine"):
                prog["stage"] = "refine"
                prog["candidate"] = j.get("refine_candidate", 0)
                prog["candidates"] = j.get("refine_total", 0)
            elif j.get("recovery") or use_recovery[0]:
                prog["stage"] = "recovery"
            j["progress"] = prog

    def _on_stage(idx: int, total: int) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            j["refine_candidate"] = idx
            j["refine_total"] = total

    def _on_polish_progress(net_name: str, done: int, total: int) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            j["progress"] = {
                "stage": "polish",
                "net": net_name,
                "pairs_done": done,
                "pairs_total": total,
                "expansions": 0,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }

    try:
        if job.get("recovery"):
            # Recovery jobs always run the full staged chain; the job key
            # wins over the params payload.
            params_dict["retry_stages"] = True
        route_params = RoutingParams.from_dict(params_dict)
    except (ValueError, TypeError) as exc:
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = f"bad params: {exc}"
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()
        return
    try:
        if job.get("refine"):
            # Refine Order: order-space search, then the same shaping
            # tail as a normal Route job (polish, lift, groom, relief,
            # terminal stages, audits) — the winner ships shaped copper,
            # and the polish writeback below stays valid for the rebase.
            result, cost_grid, routing_grid, info = run_product_flow(
                model=model,
                tree=tree,
                net_names=net_names,
                protected_nets=set(protected_nets),
                params=route_params,
                extra_power_nets=extra_power,
                cost_grid=STATE.cost_grid,
                routing_grid=STATE.routing_grid,
                obstacle_cache=STATE.obstacle_cache,
                refine=True,
                polish=job.get("polish", True),
                progress_cb=_on_progress,
                polish_progress_cb=_on_polish_progress,
                stage_cb=_on_stage,
                should_cancel=_should_cancel,
            )
        else:
            # Normal Route runs the shared product flow: single trial, or
            # the full staged chain (refine relay, repair, GND/signal
            # shove — each adopt-or-rollback) when trial-0 leaves
            # failures, then grid rebuild + auto-polish. Same copper the
            # headless CLI produces. Explicit recovery jobs force the
            # chain on.
            use_recovery[0] = bool(
                job.get("recovery") or route_params.retry_stages)
            result, cost_grid, routing_grid, info = run_product_flow(
                model=model,
                tree=tree,
                net_names=net_names,
                protected_nets=set(protected_nets),
                params=route_params,
                extra_power_nets=extra_power,
                cost_grid=STATE.cost_grid,
                routing_grid=STATE.routing_grid,
                obstacle_cache=STATE.obstacle_cache,
                use_recovery=use_recovery[0],
                polish=job.get("polish", True),
                progress_cb=_on_progress,
                polish_progress_cb=_on_polish_progress,
                stage_cb=_on_stage,
                should_cancel=_should_cancel,
            )
            rep = info["trial_result"]
            logger.info(
                "routing job %s recovery done: trial %d/%d, adopted=%s, "
                "repair/shove/sigshove fixes=%d/%d/%d",
                job_id, rep.nets_routed, rep.nets_failed,
                info.get("refine_adopted", False),
                sum(1 for r in info.get("repair_reports", {}).values()
                    if r.routed),
                sum(1 for r in info.get("shove_reports", {}).values()
                    if r.routed),
                sum(1 for r in info.get("signal_shove_reports", {}).values()
                    if r.routed))
    except ValueError as exc:
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = f"routing rejected: {exc}"
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()
        return
    except Exception as exc:  # noqa: BLE001 — surfaced via poll, never a hang
        logger.exception("routing job %s failed", job_id)
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = f"routing failed: {exc}"
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()
        return
    except BaseException:
        # Never wedge the single-flight lock (KeyboardInterrupt/SystemExit
        # in the worker must not 409-block the server forever). Mark the job
        # failed first so pollers don't see it stuck in "running" forever.
        with _JOBS_LOCK:
            if job is not None:
                job["state"] = "failed"
                job["error"] = "routing job interrupted"
                job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()
        raise

    # Apply to shared state (same writeback as the sync endpoint: rebuild the
    # model from the updated tree so /api/board.svg and /api/nets see copper).
    with STATE._lock:
        STATE.cost_grid = cost_grid
        STATE.routing_grid = routing_grid
        if result.pcb_tree is not None:
            STATE.pcb_tree = result.pcb_tree
            try:
                STATE.model = board_model(result.pcb_tree)
            except Exception:
                STATE.routing_model = model
            else:
                STATE.routing_model = STATE.model
        else:
            STATE.routing_model = model
        STATE.version += 1
        version = STATE.version
    try:
        STATE.set_last_failed(result.failed_reasons or {})
    except (AttributeError, TypeError):
        pass
    payload = _routing_result_payload(result)
    payload["version"] = version
    payload["stage_times"] = (info or {}).get("stage_times") or {}
    payload["stage_total_s"] = (info or {}).get("stage_total_s")
    try:
        STATE.set_last_polishable(getattr(result, "net_routes", None) or {},
                                  getattr(result, "width_map", None) or {})
    except (AttributeError, TypeError):
        pass
    # Automatic polish ran inside the shared product flow (keep-only-if-
    # better, so a polish failure never fails the route). Splice adopted
    # copper onto the current tree under lock (rebase: a placement edit
    # may have moved footprints mid-polish — rip only touches the
    # changed nets' copper). Skipped when the flow gated it off
    # (smooth_effort=0, per-job polish:false, nothing routed, no grid).
    if info is not None and info.get("polish_report") is not None:
        report = info["polish_report"]
        changed = sorted(info.get("polish_changed") or [])
        payload["polish"] = report
        payload["polish_changed"] = changed
        if changed:
            wb = info.get("polish_writeback")
            tracks = list(getattr(wb, "tracks", []) or [])
            vias = list(getattr(wb, "vias", []) or [])
            arcs = list(getattr(wb, "arcs", []) or [])
            STATE.push_undo()
            with STATE._lock:
                st_tree = STATE.pcb_tree
                st_tree = rip_up_nets(st_tree, set(changed),
                                      protected_nets)
                st_tree = apply_routes_to_tree(
                    st_tree, tracks, vias, arcs)
                try:
                    STATE.pcb_tree = st_tree
                    STATE.model = board_model(st_tree)
                    STATE.routing_model = STATE.model
                except Exception:
                    pass
                STATE.cost_grid = None
                cost_grid = None
                STATE.version += 1
                version = STATE.version
            payload["version"] = version
            if route_params.run_drc:
                try:
                    drc = run_drc_on_tree(st_tree)
                    payload["drc_clean"] = bool(drc.clean)
                    payload["drc_violations"] = int(
                        drc.filtered_total_issues())
                except Exception as exc:
                    logger.warning(
                        "auto-polish DRC failed: %s", exc)
            try:
                STATE.set_last_polishable(
                    dict(getattr(result, "net_routes", None) or {}),
                    dict(getattr(result, "width_map", None) or {}))
            except (AttributeError, TypeError):
                pass
    if job.get("mode_warning"):
        payload["mode_warning"] = job["mode_warning"]
    if (info is not None and not job.get("refine")
            and (job.get("recovery") or route_params.retry_stages)):
        trial = info.get("trial_result")
        payload["recovery"] = {
            "trial_routed": getattr(trial, "nets_routed", 0),
            "trial_failed": getattr(trial, "nets_failed", 0),
            "refine_adopted": bool(info.get("refine_adopted")),
            "repair_fixed": sum(
                1 for r in info.get("repair_reports", {}).values()
                if r.routed),
            "shove_fixed": sum(
                1 for r in info.get("shove_reports", {}).values()
                if r.routed),
            "signal_shove_fixed": sum(
                1 for r in info.get("signal_shove_reports", {}).values()
                if r.routed),
        }
    if job.get("refine"):
        payload["candidates"] = [
            {k: (list(v) if k == "order" else v) for k, v in c.items()}
            for c in result.candidates
        ]
        payload["winner_seed"] = result.winner_seed
    if route_params.debug and cost_grid is not None:
        payload["debug"] = _cost_grid_to_debug(cost_grid, routing_grid)
    with _JOBS_LOCK:
        job["state"] = "done"
        job["result"] = payload
        job["finished"] = time.perf_counter()
        job["progress"] = {
            "stage": "done",
            "net": (net_names or [""])[0],
            "pairs_done": 0,
            "pairs_total": 0,
            "expansions": result.expansions,
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    _ROUTING_JOB_LOCK.release()


def _run_polish_job(job_id: str) -> None:
    """Background worker: re-smooth stored routes at a higher effort.

    Polish never re-searches (no A*): each net's stashed branches are
    re-smoothed against the pinned final matrix and kept only when
    gate-clean and shorter. Changed nets are ripped from the tree and
    the improved copper applied; the stash is refreshed so Polish
    iterates (dial effort up, polish again).
    """
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            _ROUTING_JOB_LOCK.release()
            return
    t0 = time.perf_counter()
    model, _, _, version_at_start, _, _ = STATE.snapshot
    protected_nets = STATE.get_protected_nets()
    extra_power = STATE.get_power_override_nets()
    with _JOBS_LOCK:
        job["state"] = "running"
        job["started"] = t0
        params_dict = dict(job.get("params_dict") or {})
        net_names = list(job.get("net_names") or [])

    def _should_cancel() -> bool:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            return bool(j and j.get("cancel_requested"))

    def _fail(msg: str) -> None:
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = msg
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()

    def _on_progress(net_name: str, done: int, total: int) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            j["progress"] = {
                "stage": "polish",
                "net": net_name,
                "pairs_done": done,
                "pairs_total": total,
                "expansions": 0,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }

    try:
        route_params = RoutingParams.from_dict(params_dict)
    except (ValueError, TypeError) as exc:
        _fail(f"bad params: {exc}")
        return
    # Belt and braces with _handle_polish: polish ignores the slider.
    route_params.smooth_effort = 3.0
    bundle = STATE.get_last_polishable()
    if not bundle.get("routes"):
        _fail("no routed copper to polish — route first")
        return
    if bundle.get("version") != version_at_start:
        _fail("board changed since routing — re-route first, then polish")
        return
    stored = bundle["routes"]
    widths = bundle["widths"]
    missing = sorted({n for n in net_names if n not in stored})
    skipped_protected = sorted({n for n in net_names if n in protected_nets})
    todo = [n for n in net_names
            if n in stored and n not in protected_nets]
    if not todo:
        _fail(f"nothing polishable (missing: {missing}; "
              f"protected: {skipped_protected})")
        return
    # Single product entry point: polish through flow.polish_board
    # (route stands on error; the audit rides along in info).
    try:
        _polished, _pinfo = polish_board(
            STATE.pcb_tree, stored, widths, route_params, todo,
            protected_nets=protected_nets,
            extra_power_nets=extra_power,
            effort=float(route_params.smooth_effort),
            progress_cb=_on_progress,
            should_cancel=_should_cancel,
        )
        wb = _pinfo["polish_writeback"]
    except Exception as exc:  # noqa: BLE001 — surfaced via poll, never a hang
        logger.exception("polish job %s failed", job_id)
        _fail(f"polish failed: {exc}")
        return
    except BaseException:
        _fail("polish job interrupted")
        raise
    report, changed = wb.report, list(wb.changed)
    payload: dict = {
        "ok": True,
        "report": report,
        "changed": changed,
        "missing": missing,
        "skipped_protected": skipped_protected,
        "drc_clean": True,
        "drc_violations": 0,
    }
    version = version_at_start
    if changed:
        STATE.push_undo()
        with STATE._lock:
            tree = STATE.pcb_tree
            tree = rip_up_nets(tree, set(changed), protected_nets)
            tree = apply_routes_to_tree(tree, wb.tracks, wb.vias, wb.arcs)
            try:
                STATE.pcb_tree = tree
                STATE.model = board_model(tree)
                STATE.routing_model = STATE.model
            except Exception:
                STATE.routing_model = model
            STATE.cost_grid = None  # copper moved: force a rebuild next run
            STATE.version += 1
            version = STATE.version
        # Shaped-copper sign-off rides along from polish_board (fail
        # loudly in the payload, never silent).
        payload["connectivity_splits"] = dict(
            _pinfo.get("connectivity_splits", {}))
        payload["copper_shorts"] = dict(_pinfo.get("copper_shorts", {}))
        for _n, _r in _pinfo.get("failed_reasons", {}).items():
            logger.warning("polish job %s: %s", job_id, _r)
        if route_params.run_drc:
            try:
                drc = run_drc_on_tree(tree)
                payload["drc_clean"] = bool(drc.clean)
                payload["drc_violations"] = int(drc.filtered_total_issues())
            except Exception as exc:  # noqa: BLE001 — DRC is advisory here
                logger.warning("polish DRC failed: %s", exc)
        try:
            STATE.set_last_polishable(dict(wb.results), widths)
        except (AttributeError, TypeError):
            pass
    payload["version"] = version
    with _JOBS_LOCK:
        job["state"] = "done"
        job["result"] = payload
        job["finished"] = time.perf_counter()
        job["progress"] = {
            "stage": "done",
            "net": "",
            "pairs_done": len(todo),
            "pairs_total": len(todo),
            "expansions": 0,
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    _ROUTING_JOB_LOCK.release()


def _run_shove_job(job_id: str) -> None:
    """Background worker: gentle clearance relief over filed copper.

    Unlike polish (which re-smooths stashed routes), shove works on the
    current board copper: each pass re-measures the todo nets,
    worst-pressure-first, and applies vetted relief moves to a scratch
    model with sequential adopt-or-rollback. Changed nets are ripped
    from the tree and the relieved copper applied; audits ride along.
    """
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            _ROUTING_JOB_LOCK.release()
            return
    t0 = time.perf_counter()
    model, _, _, version_at_start, _, _ = STATE.snapshot
    protected_nets = STATE.get_protected_nets()
    extra_power = STATE.get_power_override_nets()
    with _JOBS_LOCK:
        job["state"] = "running"
        job["started"] = t0
        params_dict = dict(job.get("params_dict") or {})
        net_names = list(job.get("net_names") or [])
        passes = job.get("passes", 2)
        pressure_mm = job.get("pressure_mm")
        scope = job.get("scope", "selected")

    def _should_cancel() -> bool:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            return bool(j and j.get("cancel_requested"))

    def _fail(msg: str) -> None:
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = msg
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()

    def _on_progress(net_name: str, done: int, total: int) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            j["progress"] = {
                "stage": "shove",
                "net": net_name,
                "pairs_done": done,
                "pairs_total": total,
                "expansions": 0,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }

    try:
        route_params = RoutingParams.from_dict(params_dict)
    except (ValueError, TypeError) as exc:
        _fail(f"bad params: {exc}")
        return
    if model is None:
        _fail("no board loaded")
        return
    try:
        n_passes = max(1, min(4, int(passes)))
    except (TypeError, ValueError):
        _fail("passes must be an integer in [1, 4]")
        return
    missing = sorted({n for n in net_names if not isinstance(n, str) or not n})
    clean = [n for n in net_names if isinstance(n, str) and n]
    if missing:
        _fail(f"net_names must be non-empty strings (bad: {missing})")
        return
    skipped_protected = sorted({n for n in clean if n in protected_nets})
    todo = [n for n in clean if n not in protected_nets]
    if not todo:
        _fail(f"nothing shovable (protected: {skipped_protected})")
        return
    try:
        _shoved, _sinfo = shove_relax_board(
            STATE.pcb_tree, route_params, todo,
            passes=n_passes, pressure_mm=pressure_mm, scope=scope,
            protected_nets=protected_nets,
            extra_power_nets=extra_power,
            progress_cb=_on_progress,
            should_cancel=_should_cancel,
        )
        wb = _sinfo["shove_writeback"]
    except Exception as exc:  # noqa: BLE001 — surfaced via poll, never a hang
        logger.exception("shove job %s failed", job_id)
        _fail(f"shove failed: {exc}")
        return
    except BaseException:
        _fail("shove job interrupted")
        raise
    report, changed = wb.report, list(wb.changed)
    payload: dict = {
        "ok": True,
        "report": report,
        "changed": changed,
        "missing": list(_sinfo.get("missing", [])),
        "skipped_protected": skipped_protected,
        "skipped_power": list(_sinfo.get("skipped_power", [])),
        "drc_clean": True,
        "drc_violations": 0,
    }
    version = version_at_start
    if changed:
        STATE.push_undo()
        with STATE._lock:
            tree = STATE.pcb_tree
            tree = rip_up_nets(tree, set(changed), protected_nets)
            tree = apply_routes_to_tree(tree, wb.tracks, wb.vias, wb.arcs)
            try:
                STATE.pcb_tree = tree
                STATE.model = board_model(tree)
                STATE.routing_model = STATE.model
            except Exception:
                STATE.routing_model = model
            STATE.cost_grid = None  # copper moved: force a rebuild next run
            STATE.version += 1
            version = STATE.version
        payload["connectivity_splits"] = dict(
            _sinfo.get("connectivity_splits", {}))
        payload["copper_shorts"] = dict(
            _sinfo.get("copper_shorts", {}))
        payload["copper_edge"] = dict(_sinfo.get("copper_edge", {}))
        for _n, _r in _sinfo.get("failed_reasons", {}).items():
            logger.warning("shove job %s: %s", job_id, _r)
        if route_params.run_drc:
            try:
                drc = run_drc_on_tree(tree)
                payload["drc_clean"] = bool(drc.clean)
                payload["drc_violations"] = int(drc.filtered_total_issues())
            except Exception as exc:  # noqa: BLE001 — DRC is advisory here
                logger.warning("shove DRC failed: %s", exc)
    payload["version"] = version
    with _JOBS_LOCK:
        job["state"] = "done"
        job["result"] = payload
        job["finished"] = time.perf_counter()
        job["progress"] = {
            "stage": "done",
            "net": "",
            "pairs_done": len(todo),
            "pairs_total": len(todo),
            "expansions": 0,
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    _ROUTING_JOB_LOCK.release()


def _run_pipeline_placement_job(job_id: str) -> None:
    """Background worker: placement chain → one reviewable proposal.

    Runs the canonical engine chain (:mod:`kicad_autorouter.placement.chain`,
    the same presets the headless place_board script imports) on a model
    snapshot and publishes the final pose as ONE proposal through STATE's
    existing preview/accept machinery. Nothing commits to the board until
    the user accepts — the review gate is the pipeline's pause. A chain
    that moved nothing publishes no proposal (the board is already
    placed); /api/pipeline/continue then routes straight away.
    """
    from dataclasses import asdict, replace as _dc_replace

    from server import load_params  # lazy: server imports this module
    from ui.handlers import pipeline as _pipeline  # lazy: import cycle
    from ui.server_payloads import _movable_uuids_for

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            _ROUTING_JOB_LOCK.release()
            return
    t0 = time.perf_counter()
    model, _, _, _, _, _ = STATE.snapshot
    with _JOBS_LOCK:
        job["state"] = "running"
        job["started"] = t0
        options = dict(job.get("options") or {})

    def _should_cancel() -> bool:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            return bool(j and j.get("cancel_requested"))

    def _on_stage(name: str) -> None:
        with _JOBS_LOCK:
            j = _JOBS.get(job_id)
            if j is None:
                return
            j["progress"] = {
                "stage": name,
                "net": "",
                "pairs_done": 0,
                "pairs_total": 0,
                "expansions": 0,
                "elapsed_s": round(time.perf_counter() - t0, 1),
            }

    def _fail(msg: str) -> None:
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = msg
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()

    if model is None:
        _fail("no board loaded")
        return
    raw_movable = options.get("movable_uuids")
    movable_set = set(raw_movable) if isinstance(raw_movable, list) else None
    try:
        base = load_params()
        if options.get("max_iterations") is not None:
            base = _dc_replace(base, max_iterations=int(options["max_iterations"]))
        result = run_placement_chain(
            model, base,
            movable_uuids=_movable_uuids_for(model, STATE, movable_set),
            legalize_passes=int(options.get("legalize_passes", 1)),
            halo_mm=float(options.get("halo_mm", 0.0)),
            skip_tidy=bool(options.get("skip_tidy", False)),
            extra_passes=int(options.get("extra_passes", 0)),
            extra_power_nets=STATE.get_power_override_nets(),
            progress_cb=_on_stage,
            should_cancel=_should_cancel,
        )
    except Exception as exc:  # noqa: BLE001 — surfaced via poll, never a hang
        logger.exception("pipeline placement job %s failed", job_id)
        _fail(f"placement chain failed: {exc}")
        return
    except BaseException:
        # Never wedge the single-flight lock (same discipline as the
        # routing worker).
        logger.exception("pipeline placement job %s interrupted", job_id)
        with _JOBS_LOCK:
            job["state"] = "failed"
            job["error"] = "placement chain interrupted"
            job["finished"] = time.perf_counter()
        _ROUTING_JOB_LOCK.release()
        raise

    # Synthesize the reviewable proposal: final-stage diagnostics carrying
    # the exact cumulative pose diff. Frames are stripped — motion playback
    # of only the last stage against cumulative deltas would misrepresent
    # the chain.
    proposal = None
    last = result.last_proposal
    if last is not None and result.deltas:
        proposal = _dc_replace(last, deltas=result.deltas,
                               label_deltas=result.label_deltas,
                               frames=[], force_frames=[])
        STATE.set_forces(proposal.forces)
        STATE.set_force_components(proposal.force_components)
        version = STATE.set_proposal(proposal)
    else:
        version = STATE.snapshot[3]

    def _count(attr: str) -> int:
        if last is None:
            return 0
        return len(getattr(last, attr, None) or ())

    payload = {
        "ok": True,
        "type": "placement_review",
        "moved": len(result.deltas),
        "cancelled": result.cancelled,
        "wall_s": result.wall_s,
        "stages": [asdict(s) for s in result.stages],
        "stop_reason": getattr(last, "stop_reason", "budget") if last else "empty",
        "legal": bool(getattr(last, "legality_is_legal", True)) if last else True,
        "overlaps": _count("overlapping_pairs"),
        "walls": _count("wall_violations"),
        "proposal_published": proposal is not None,
        "version": version,
    }
    try:
        _pipeline.record_chain_summary(payload)
    except Exception:  # noqa: BLE001 — status cache is advisory
        logger.exception("pipeline summary cache failed")
    with _JOBS_LOCK:
        job["state"] = "done"
        job["result"] = payload
        job["finished"] = time.perf_counter()
        job["progress"] = {
            "stage": "awaiting_review" if proposal is not None else "done",
            "net": "",
            "pairs_done": 0,
            "pairs_total": 0,
            "expansions": 0,
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    _ROUTING_JOB_LOCK.release()


def _run_drc_now(tree, for_version: int) -> dict:
    """Run kicad-cli DRC on ``tree`` and store the result stamped with ``for_version``."""
    STATE.set_drc_running(True)
    try:
        result = run_drc_on_tree(tree, out_path=DRC_PCB_PATH, report_path=DRC_REPORT_PATH)
    finally:
        STATE.set_drc_running(False)
    filtered = result.filter_violations()
    by_type: Dict[str, int] = {}
    for v in filtered:
        t = v.get("type", "unknown")
        by_type[t] = by_type.get(t, 0) + 1
    STATE.store_drc_result(
        filtered,
        for_version=for_version,
        unconnected=result.unconnected_count,
        error=result.error,
    )
    current_version = STATE.snapshot[3]
    return {
        "ok": True,
        "cached": False,
        "for_version": for_version,
        "current_version": current_version,
        "stale": for_version != current_version,
        "violations": len(filtered),
        "unconnected": result.unconnected_count,
        "by_type": by_type,
        "error": result.error,
    }
