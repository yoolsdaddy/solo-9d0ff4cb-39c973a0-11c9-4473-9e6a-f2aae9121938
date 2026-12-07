"""HTTP API 冒烟与编排接口测试（Flask test client + 短节奏引擎）。"""

import time

import pytest

from app.engine import ISOLATED, READY, StationManager
from app.server import create_app


def wait_until(predicate, timeout: float = 12.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError("条件等待超时")


@pytest.fixture
def client(tmp_path):
    manager = StationManager(
        runtime_dir=tmp_path / "runtime",
        check_durations={"fast": 0.12, "slow": 0.5},
        build_step_delay=0.0,
        job_timeout=15,
    )
    app = create_app(manager)
    with app.test_client() as test_client:
        yield test_client, manager
    manager.stop()


def test_health_and_index_page(client):
    c, _ = client
    r = c.get("/api/health")
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    assert {s["id"] for s in data["stations"]} == {"A", "B"}

    r = c.get("/")
    assert r.status_code == 200
    assert "双工位".encode("utf-8") in r.data
    assert b"app.js" in r.data


def test_submit_task_api_runs_and_state_snapshot(client):
    c, mgr = client
    r = c.post("/api/tasks", json={"sample": "ok", "target": "A"})
    assert r.status_code == 201
    tid = r.get_json()["task"]["id"]

    wait_until(lambda: mgr.tasks[tid].status == "succeeded")

    snap = c.get("/api/state").get_json()
    assert snap["counts"]["tasks_total"] == 1
    assert snap["stations"][0]["id"] == "A"
    assert snap["stations"][0]["stats"]["builds_ok"] == 1

    log = c.get(f"/api/logs/tasks/{tid}").get_json()["log"]
    assert "BUILD_OK" in log


def test_validation_errors(client):
    c, _ = client
    assert c.post("/api/tasks", json={"sample": "weird"}).status_code == 400
    assert c.post("/api/tasks", json={"target": "C"}).status_code == 400
    assert c.post("/api/stations/XX/reset").status_code == 404
    assert c.post("/api/stations/A/fault", json={}).status_code == 400
    assert c.post("/api/tasks/NOPE/reassign", json={"target": "B"}).status_code == 404


def test_full_isolate_reset_cycle_via_http(client):
    c, mgr = client

    assert c.post("/api/stations/A/fault", json={"enabled": True}).status_code == 200
    r = c.post("/api/tasks", json={"sample": "ok", "target": "A"})
    tid = r.get_json()["task"]["id"]

    wait_until(lambda: mgr.stations["A"].status == ISOLATED)

    # 隔离中手动自检被拒绝，必须走重置
    r = c.post("/api/stations/A/check")
    assert r.status_code == 409
    assert "重置" in r.get_json()["error"]

    # 隔离期间指定 A 的任务待派，改派 B 成功
    r = c.post("/api/tasks", json={"sample": "ok", "target": "A"})
    pending_id = r.get_json()["task"]["id"]
    time.sleep(0.8)
    assert mgr.tasks[pending_id].status == "pending"
    r = c.post(f"/api/tasks/{pending_id}/reassign", json={"target": "B"})
    assert r.status_code == 200
    wait_until(lambda: mgr.tasks[pending_id].status == "succeeded")

    # 修复 -> 重置 -> 新自检通过 -> 恢复
    assert c.post("/api/stations/A/fault", json={"enabled": False}).status_code == 200
    r = c.post("/api/stations/A/reset")
    assert r.status_code == 202
    epoch = r.get_json()["station"]["epoch"]

    wait_until(lambda: mgr.stations["A"].status == READY)
    snap = c.get("/api/state").get_json()
    a = next(s for s in snap["stations"] if s["id"] == "A")
    assert a["status"] == "ready" and a["epoch"] == epoch

    # 恢复后可再次提交并成功
    r = c.post("/api/tasks", json={"sample": "ok", "target": "A"})
    tid2 = r.get_json()["task"]["id"]
    wait_until(lambda: mgr.tasks[tid2].status == "succeeded")


def test_stale_race_via_http(client):
    c, mgr = client
    c.post("/api/stations/A/mode", json={"mode": "slow"})
    c.post("/api/stations/A/fault", json={"enabled": True})
    r = c.post("/api/tasks", json={"sample": "ok", "target": "A"})
    tid = r.get_json()["task"]["id"]

    wait_until(lambda: mgr.tasks[tid].status == "failed")
    old_id = mgr.tasks[tid].trigger_check_id
    wait_until(lambda: mgr.checks[old_id].state == "running")
    time.sleep(0.1)

    r = c.post("/api/stations/A/reset")
    epoch2 = r.get_json()["station"]["epoch"]
    c.post("/api/stations/A/fault", json={"enabled": False})
    c.post("/api/stations/A/mode", json={"mode": "fast"})

    wait_until(lambda: mgr.checks[old_id].stale is True)
    wait_until(lambda: mgr.stations["A"].status == READY)

    snap = c.get("/api/state").get_json()
    stale_rows = [x for x in snap["checks"] if x["stale"]]
    assert any(x["id"] == old_id and x["epoch"] == epoch2 - 1 for x in stale_rows)
    assert snap["counts"]["stations_isolated"] == 0
