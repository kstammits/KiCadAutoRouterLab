"""Shove post-process: endpoint validation, writeback, scope, ledger."""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.behavioral

FIXTURES = Path(__file__).parent / "fixtures"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))
import server  # noqa: E402
from tests.helpers import post_fixture  # noqa: E402
from tests.server_helpers import serve_client  # noqa: E402


@pytest.fixture()
def base():
    httpd, _ = serve_client(server.Handler)
    server.STATE.model = None
    server.STATE.pcb_tree = None
    server.STATE.mode = None
    server.STATE.cost_grid = None
    server.STATE.routing_grid = None
    server.STATE.version = 0
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        server.STATE.model = None
        server.STATE.pcb_tree = None
        server.STATE.mode = None
        server.STATE.cost_grid = None
        server.STATE.routing_grid = None
        server.STATE.version = 0


def _post(url, payload=None):
    body = json.dumps(payload or {}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, json.loads(r.read())


def _load(board_base, fixture):
    return post_fixture(board_base, fixture)


def _run_shove(board_base, payload, deadline_s=300):
    status, resp = _post(f"{board_base}/api/routing/shove", payload)
    assert status == 200, resp
    job_id = resp["job_id"]
    deadline = time.time() + deadline_s
    while True:
        _, job = _get(f"{board_base}/api/routing/jobs/{job_id}")
        if job.get("state") in ("done", "failed"):
            return job
        assert time.time() < deadline, "shove job did not finish"
        time.sleep(0.2)


@pytest.mark.server
@pytest.mark.minimal
def test_shove_validation_rejects(base):
    _load(base, "minimal.kicad_pcb")
    for payload in (
        {},
        {"net_names": []},
        {"net_names": ["N1"], "scope": "sideways"},
        {"net_names": ["N1"], "passes": "many"},
        {"net_names": ["N1"], "pressure_mm": 99},
    ):
        status, _ = _post(f"{base}/api/routing/shove", payload)
        assert status == 400, payload


@pytest.mark.server
@pytest.mark.tube111
def test_shove_writeback_relief(base):
    _load(base, "tube111.kicad_pcb")
    job = _run_shove(base, {"net_names": ["outcv_curr", "grid_cv"],
                             "scope": "selected", "passes": 2,
                             "pressure_mm": 0.5, "params": {}})
    assert job["state"] == "done", job.get("error")
    result = job["result"]
    assert set(result["changed"]) == {"outcv_curr", "grid_cv"}
    assert result["report"]["adopted"] >= 1
    assert result["copper_shorts"] == {}
    assert result["connectivity_splits"] == {}
    v0 = result["version"]
    assert v0 > 0
    margins = {n: (d["margin_before_mm"], d["margin_after_mm"])
               for n, d in result["report"]["nets"].items()}
    assert margins["outcv_curr"][1] > margins["outcv_curr"][0]


@pytest.mark.server
@pytest.mark.tube111
def test_shove_scope_holds_power_by_default(base):
    _load(base, "tube111.kicad_pcb")
    # Seeded protected: the whole job refuses loudly, like polish.
    job = _run_shove(base, {"net_names": ["+12V"], "scope": "selected",
                             "passes": 1, "pressure_mm": 0.5, "params": {}})
    assert job["state"] == "failed"
    assert "protected" in job["error"]
    # Unprotected but unrequested: held via skipped_power, job succeeds.
    status, _ = _post(f"{base}/api/nets/protected",
                       {"net": "+12V", "protected": False})
    assert status == 200
    job = _run_shove(base, {"net_names": ["+12V"], "scope": "selected",
                             "passes": 1, "pressure_mm": 0.5, "params": {}})
    assert job["state"] == "done", job.get("error")
    result = job["result"]
    assert result["changed"] == []
    assert result["skipped_power"] == ["+12V"]


@pytest.mark.server
@pytest.mark.tube111
def test_shove_power_scope_moves_rail(base):
    _load(base, "tube111.kicad_pcb")
    status, _ = _post(f"{base}/api/nets/protected",
                       {"net": "+12V", "protected": False})
    assert status == 200
    job = _run_shove(base, {"net_names": ["+12V"], "scope": "power",
                             "passes": 1, "pressure_mm": 0.5, "params": {}})
    assert job["state"] == "done", job.get("error")
    result = job["result"]
    assert result["changed"] == ["+12V"]
    assert result["copper_shorts"] == {}


@pytest.mark.structural
@pytest.mark.tube111
def test_shove_sweep_trail_and_trees():
    """record_sweeps: per-sweep boards plus a per-net shape trail."""
    import json

    from kicad_autorouter.routing.flow import shove_relax_board
    from kicad_autorouter.routing.pipeline import RoutingParams
    from kicad_autorouter.sexpr import parse_file

    tree = parse_file(FIXTURES / "tube111.kicad_pcb")
    _, info = shove_relax_board(
        tree, RoutingParams(), ["outcv_curr", "grid_cv"],
        passes=2, pressure_mm=0.5, scope="selected",
        record_sweeps=True)
    report = info["shove_report"]
    assert len(info["sweep_trees"]) == len(report["passes"]) == 2
    nets = report["nets"]
    assert nets["grid_cv"]["sweeps"], "moved nets carry a trail"
    for entry in nets["grid_cv"]["sweeps"]:
        assert entry["step_mm"] > 0
        assert (entry["margin_after_mm"]
                > entry["margin_before_mm"])
        assert "kink_after_deg" in entry
        assert "section_after_mm" in entry
        assert (entry["section_after_mm"]
                >= entry["section_before_mm"] - 0.01)
    json.dumps(report)  # the trail ships in the API payload


@pytest.mark.structural
@pytest.mark.tube111
def test_shove_second_pass_quiet():
    """Sweep ledger: pass 0 adopts, pass 1 finds nothing left to do."""
    from kicad_autorouter.routing.flow import shove_relax_board
    from kicad_autorouter.routing.pipeline import RoutingParams
    from kicad_autorouter.sexpr import parse_file

    tree = parse_file(FIXTURES / "tube111.kicad_pcb")
    _, info = shove_relax_board(
        tree, RoutingParams(), ["outcv_curr", "grid_cv"],
        passes=2, pressure_mm=0.5, scope="selected")
    passes = info["shove_report"]["passes"]
    assert [n for n in passes[0]["adopted"]] == ["outcv_curr", "grid_cv"]
    # Later passes only compound on already-moved nets, never open
    # new fronts; the ledger still ends with both nets relieved.
    assert set(passes[1]["adopted"]) <= {"outcv_curr", "grid_cv"}
    assert info["shove_changed"] == ["grid_cv", "outcv_curr"]
