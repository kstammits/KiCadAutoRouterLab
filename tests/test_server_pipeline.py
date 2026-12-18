"""End-to-end tests for the full-pipeline endpoints (place → review → route).

The pipeline chains existing machinery: /api/pipeline/run starts the
canonical placement chain and publishes ONE reviewable proposal;
/api/pipeline/continue validates the routing scope, accepts the proposal,
and starts the standard routing job. These tests pin the validation paths
and the DCCF review-gate round trip (the routing job is cancelled right
after creation — the gate, not the routing, is under test).

Markers: server, minimal, behavioral, dccf
"""

import sys
import time
import urllib.error
from pathlib import Path

import pytest

pytestmark = pytest.mark.behavioral
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))

import server  # noqa: E402
from tests.helpers import post_fixture
from tests.server_helpers import get_json, post_json, serve_client
from ui.handlers import pipeline as pipeline_handler
from ui.server_jobs import _ROUTING_JOB_LOCK


@pytest.fixture(autouse=True)
def _reset_state(tmp_path):
    server.STATE.model = None
    server.STATE.sch = None
    server.STATE.name = ""
    server.STATE.version = 0
    server.STATE.proposal = None
    server.STATE.pcb_tree = None
    server.STATE.mode = None
    server.PARAMS_PATH = tmp_path / "placement.json"
    pipeline_handler.record_chain_summary(None)
    yield


def _client():
    return serve_client(server.Handler)


def _code(base, path, payload):
    try:
        post_json(base, path, payload)
    except urllib.error.HTTPError as exc:
        return exc.code
    return 200


def _poll_job(base, job_id, deadline_s=120.0):
    t0 = time.time()
    while time.time() - t0 < deadline_s:
        job = get_json(base, f"/api/routing/jobs/{job_id}")
        if job["state"] in ("done", "failed"):
            return job
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} did not finish within {deadline_s}s")


@pytest.mark.server
@pytest.mark.minimal
def test_pipeline_run_requires_board():
    httpd, base = _client()
    try:
        assert _code(base, "/api/pipeline/run", {}) == 404
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_pipeline_status_shape():
    httpd, base = _client()
    try:
        st = get_json(base, "/api/pipeline/status")
        assert st["ok"] is True
        assert st["proposal_pending"] is False
        assert st["chain"] is None
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_pipeline_run_rejects_bad_options():
    httpd, base = _client()
    try:
        post_fixture(base)
        assert _code(base, "/api/pipeline/run", {"max_iterations": 0}) == 400
        assert _code(base, "/api/pipeline/run", {"halo_mm": -1.0}) == 400
        assert _code(base, "/api/pipeline/run", {"movable_uuids": "x"}) == 400
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_pipeline_continue_requires_unprotected_nets():
    httpd, base = _client()
    try:
        post_fixture(base)  # minimal has no nets: scope validation fails
        assert _code(base, "/api/pipeline/continue", {}) == 400
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.minimal
def test_pipeline_busy_returns_409():
    httpd, base = _client()
    try:
        post_fixture(base)
        assert _ROUTING_JOB_LOCK.acquire(blocking=False) is True
        try:
            assert _code(base, "/api/pipeline/run", {}) == 409
            assert _code(base, "/api/pipeline/continue", {}) == 409
        finally:
            _ROUTING_JOB_LOCK.release()
    finally:
        httpd.shutdown()


@pytest.mark.server
@pytest.mark.dccf
def test_pipeline_review_gate_round_trip():
    httpd, base = _client()
    try:
        post_fixture(base, "DCCF.sved.kicad_pcb")
        run = post_json(base, "/api/pipeline/run", {"max_iterations": 60})
        assert run["ok"] is True and run["state"] == "queued"
        job = _poll_job(base, run["job_id"])
        assert job["state"] == "done", job.get("error")
        res = job["result"]
        assert res["type"] == "placement_review"
        assert res["proposal_published"] is True
        assert res["moved"] > 0
        assert res["legal"] is True
        assert len(res["stages"]) == 3

        st = get_json(base, "/api/pipeline/status")
        assert st["proposal_pending"] is True
        assert st["chain"]["moved"] == res["moved"]

        cont = post_json(base, "/api/pipeline/continue", {})
        assert cont["ok"] is True and cont["accepted"] is True
        assert cont["nets"] > 0

        # The gate, not the routing, is under test: stop the routing job
        # right away, then confirm the proposal was consumed.
        post_json(base, f"/api/routing/jobs/{cont['job_id']}/cancel", {})
        rjob = _poll_job(base, cont["job_id"])
        assert rjob["state"] in ("done", "failed")
        st = get_json(base, "/api/pipeline/status")
        assert st["proposal_pending"] is False
    finally:
        httpd.shutdown()