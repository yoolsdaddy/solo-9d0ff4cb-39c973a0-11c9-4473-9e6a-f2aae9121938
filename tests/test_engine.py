"""引擎层关键行为测试：单名额串行、失败联动自检、隔离/恢复、代次竞态防护。"""

import time
from pathlib import Path

import pytest

from app.engine import (
    CHECK_FINISHED,
    ISOLATED,
    READY,
    RECHECKING,
    TASK_FAILED,
    TASK_SUCCEEDED,
    StationManager,
)


def wait_until(predicate, timeout: float = 12.0, interval: float = 0.05):
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(interval)
    raise AssertionError(f"条件在 {timeout}s 内未满足，最后异常: {last_error!r}")


@pytest.fixture
def mgr(tmp_path):
    manager = StationManager(
        runtime_dir=tmp_path / "runtime",
        check_durations={"fast": 0.15, "slow": 0.6},
        build_step_delay=0.0,
        job_timeout=15,
    )
    manager.start()
    try:
        yield manager
    finally:
        manager.stop()


def test_normal_sample_succeeds_and_writes_artifact(mgr):
    task = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task.id].exit_code == 0
    artifact = mgr.tasks[task.id].artifact
    assert artifact and Path(artifact).exists()
    assert mgr.stations["A"].status == READY


def test_failing_sample_retained_and_passing_check_keeps_station_ready(mgr):
    task = mgr.create_task("fail", "A")
    wait_until(lambda: mgr.tasks[task.id].status == TASK_FAILED)

    failed = mgr.tasks[task.id]
    assert failed.exit_code == 3
    assert "样例" in (failed.failure_reason or "")
    check_id = failed.trigger_check_id
    assert check_id

    wait_until(lambda: mgr.checks[check_id].state == CHECK_FINISHED)
    check = mgr.checks[check_id]
    assert check.result == "pass"
    assert check.stale is False
    assert mgr.stations["A"].status == READY

    # 本次构建的失败结果必须保留，而不是被自检“翻案”
    assert mgr.tasks[task.id].status == TASK_FAILED
    assert mgr.tasks[task.id].exit_code == 3

    # 工位继续接单：再来一个正常样例成功
    task2 = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task2.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task2.id].station_id == "A"


def test_disk_fault_selfcheck_fails_isolates_a_and_b_keeps_serving(mgr):
    mgr.set_disk_fault("A", True)

    task = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task.id].status == TASK_FAILED)
    assert mgr.tasks[task.id].exit_code == 2

    check_id = mgr.tasks[task.id].trigger_check_id
    wait_until(lambda: mgr.checks[check_id].state == CHECK_FINISHED
               and mgr.checks[check_id].result == "fail")
    wait_until(lambda: mgr.stations["A"].status == ISOLATED)

    # 自动派单落到 B 且成功（另一工位照常接单）
    task_b = mgr.create_task("ok", "auto")
    wait_until(lambda: mgr.tasks[task_b.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task_b.id].station_id == "B"

    # 隔离期间显式指定 A 的任务保持待派
    task_a_pending = mgr.create_task("ok", "A")
    time.sleep(0.9)  # 跨过派单器 0.4s 轮询
    pending = mgr.tasks[task_a_pending.id]
    assert pending.status == "pending"
    assert pending.station_id is None

    # 值班员改派到 B 后执行成功
    mgr.reassign_task(task_a_pending.id, "B")
    wait_until(lambda: mgr.tasks[task_a_pending.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task_a_pending.id].station_id == "B"


def test_reset_after_repair_and_new_check_restores_dispatch(mgr):
    mgr.set_disk_fault("A", True)
    task = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.stations["A"].status == ISOLATED)

    epoch_before = mgr.stations["A"].epoch
    mgr.set_disk_fault("A", False)  # 模拟修复
    station, check = mgr.reset_station("A")

    assert station.status == RECHECKING
    assert station.epoch == epoch_before + 1
    assert check.epoch == station.epoch
    assert check.reason == "reset"

    wait_until(lambda: mgr.stations["A"].status == READY)
    assert mgr.checks[check.id].result == "pass"
    assert mgr.checks[check.id].stale is False

    task2 = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task2.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task2.id].station_id == "A"


def test_stale_selfcheck_from_before_reset_cannot_change_eligibility(mgr):
    """核心竞态：重置前发起的慢自检迟回（且其结论为失败）必须被代次作废。"""
    mgr.set_check_mode("A", "slow")
    mgr.set_disk_fault("A", True)

    task = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task.id].status == TASK_FAILED)

    old_id = mgr.tasks[task.id].trigger_check_id
    wait_until(lambda: mgr.checks[old_id].state == "running")
    old_check = mgr.checks[old_id]
    epoch1 = old_check.epoch
    assert epoch1 == mgr.stations["A"].epoch

    # 等旧子进程真正进入慢自检休眠
    time.sleep(0.15)

    # 自检在途时重置：代次 +1，发起新自检（排在仍占名额的旧自检之后）
    station, new_check = mgr.reset_station("A")
    epoch2 = station.epoch
    assert epoch2 == epoch1 + 1
    assert station.status == RECHECKING

    # 修复并切快检；新自检在旧自检释放名额后才启动，因此读到新配置
    mgr.set_disk_fault("A", False)
    mgr.set_check_mode("A", "fast")

    # 旧自检迟回：它启动时故障开关为开，故真实结论是失败
    wait_until(lambda: mgr.checks[old_id].state == CHECK_FINISHED, timeout=10)
    stale = mgr.checks[old_id]
    assert stale.stale is True
    assert stale.result == "fail"

    # 旧的失败结论不得隔离工位；重置新自检通过后恢复
    wait_until(lambda: mgr.stations["A"].status == READY, timeout=10)
    new = mgr.checks[new_check.id]
    assert new.epoch == epoch2
    assert new.result == "pass"
    assert new.stale is False
    assert mgr.stations["A"].status == READY
    assert mgr.stations["A"].stats["isolates"] == 0  # 从未因这次迟回被隔离

    messages = [e.message for e in mgr.events]
    assert any("迟回" in msg and "忽略" in msg for msg in messages)


def test_one_execution_slot_serializes_same_station_jobs(tmp_path):
    manager = StationManager(
        runtime_dir=tmp_path / "runtime",
        check_durations={"fast": 0.1, "slow": 0.4},
        build_step_delay=0.05,
        job_timeout=15,
    )
    manager.start()
    try:
        t1 = manager.create_task("ok", "A")
        t2 = manager.create_task("ok", "A")
        wait_until(lambda: manager.tasks[t1.id].status == TASK_SUCCEEDED
                   and manager.tasks[t2.id].status == TASK_SUCCEEDED)

        jobs = [j for j in manager.jobs.values()
                if j.kind == "build" and j.task_id in (t1.id, t2.id)]
        assert len(jobs) == 2
        jobs.sort(key=lambda j: j.started_at)
        first, second = jobs
        # 同一工位两个打包作业的执行区间不得重叠（唯一名额串行）
        assert first.finished_at <= second.started_at + 1e-6
        assert first.pid != second.pid or first.pid is not None
    finally:
        manager.stop()


def test_manual_check_blocked_while_isolated(mgr):
    mgr.set_disk_fault("B", True)
    task = mgr.create_task("ok", "B")
    wait_until(lambda: mgr.stations["B"].status == ISOLATED)

    from app.engine import ApiError
    with pytest.raises(ApiError) as exc:
        mgr.manual_check("B")
    assert exc.value.status == 409
