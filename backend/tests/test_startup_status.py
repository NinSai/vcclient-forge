"""Startup progress: tracker, shell gate, endpoint, lazy heavy imports."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vcclient import startup_status
from vcclient.server.startup_shell import create_shell_api

BACKEND_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_startup():
    startup_status.reset_for_tests()
    yield
    startup_status.reset_for_tests()


def test_default_state_is_ready_so_library_use_is_ungated():
    snap = startup_status.snapshot()
    assert snap["ready"] is True
    assert snap["active"] is False
    assert snap["progress"] == 1.0


def test_stage_timing_and_progress():
    startup_status.begin_startup()
    assert startup_status.is_ready() is False
    with startup_status.stage("imports"):
        pass
    snap = startup_status.snapshot()
    assert snap["stage"] is None
    assert 0 < snap["progress"] < 1
    imports = next(s for s in snap["stages"] if s["name"] == "imports")
    assert imports["status"] == "done"
    assert imports["duration_ms"] is not None and imports["duration_ms"] >= 0
    startup_status.mark_ready()
    snap = startup_status.snapshot()
    assert snap["ready"] is True and snap["progress"] == 1.0
    assert snap["elapsed_ms"] is not None


def test_stage_failure_records_error_and_reraises():
    startup_status.begin_startup()
    with pytest.raises(RuntimeError, match="boom"), startup_status.stage("modules"):
        raise RuntimeError("boom")
    snap = startup_status.snapshot()
    assert snap["ready"] is False
    assert "boom" in snap["error"]
    assert next(s for s in snap["stages"] if s["name"] == "modules")["status"] == "failed"


def test_shell_serves_startup_and_gates_other_api_routes():
    startup_status.begin_startup()
    with TestClient(create_shell_api()) as client:
        resp = client.get("/api/domain/startup")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ready"] is False
        assert [s["name"] for s in body["stages"]][0] == "imports"

        gated = client.get("/api/settings")
        assert gated.status_code == 503
        assert gated.json()["code"] == "startup_in_progress"
        assert gated.headers["retry-after"] == "1"

        # Static frontend (splash) is not gated.
        assert client.get("/").status_code in (200, 404)

        startup_status.mark_ready()
        # Gate open: unknown API path now falls through to routing (404),
        # and the startup endpoint reports ready with stage timings.
        assert client.get("/api/settings").status_code == 404
        assert client.get("/api/domain/startup").json()["ready"] is True


def test_full_api_registration_after_shell_keeps_routes_ahead_of_static():
    from vcclient.server.vcserver_rest_api import register_full_api

    startup_status.begin_startup()
    app = create_shell_api()
    register_full_api(app)
    register_full_api(app)  # idempotent
    with TestClient(app) as client:
        assert client.get("/api/settings").status_code == 503  # still gated
        startup_status.mark_ready()
        assert client.get("/api/domain/startup").json()["ready"] is True
        # A real route, not the static catch-all / unknown-api mount.
        assert client.get("/api/settings").status_code == 200
        assert client.get("/api/definitely-not-a-route").status_code == 404


def test_shell_import_does_not_load_heavy_modules():
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from vcclient.server.startup_shell import create_shell_api; create_shell_api();"
        "heavy=[m for m in ('scipy','torch','onnx','onnxruntime','numpy','pedalboard') if m in sys.modules];"
        "print(heavy); assert not heavy"
    ) % str(BACKEND_DIR)
    subprocess.run([sys.executable, "-c", code], check=True, cwd=BACKEND_DIR, timeout=60)


def test_full_api_import_does_not_load_scipy_or_torch():
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from vcclient.server.vcserver_rest_api import get_rest_api; get_rest_api();"
        "heavy=[m for m in ('scipy','scipy.signal','torch','pedalboard') if m in sys.modules];"
        "print(heavy); assert not heavy"
    ) % str(BACKEND_DIR)
    subprocess.run([sys.executable, "-c", code], check=True, cwd=BACKEND_DIR, timeout=120)
