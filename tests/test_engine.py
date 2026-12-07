"""引擎层关键行为测试：单名额串行、失败联动自检、隔离/恢复、代次竞态防护、双工位留包。"""

import time
from pathlib import Path

import pytest

from app.engine import (
    BK_VERIFIED,
    BK_WAITING,
    CHECK_FINISHED,
    ISOLATED,
    READY,
    RECHECKING,
    TASK_FAILED,
    TASK_SUCCEEDED,
    ApiError,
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


# ---------------------------------------------------------------------------
# 双工位留包（dual-keep backup）
# ---------------------------------------------------------------------------

def _backup_for(mgr, task_id: str):
    return next(b for b in mgr.backups.values() if b.task_id == task_id)


def test_dual_keep_backup_verified_with_identical_bytes(mgr):
    task = mgr.create_task("ok", "A", dual_keep=True)
    wait_until(lambda: mgr.tasks[task.id].status == TASK_SUCCEEDED)

    bk = wait_until(lambda: next((b for b in mgr.backups.values()
                                  if b.task_id == task.id), None))
    wait_until(lambda: bk.state == BK_VERIFIED)

    assert bk.origin_station_id == "A"
    assert bk.target_station_id == "B"
    assert bk.attempts == 1
    assert bk.source_sha256 and bk.source_sha256 == bk.replica_sha256
    assert bk.size_bytes is not None and bk.size_bytes > 0

    src = Path(bk.source_path)
    dst = Path(bk.replica_path)
    assert src.is_file() and dst.is_file()
    # 核对两份实际文件字节一致（引擎结论之外再由测试直接读盘比对）
    assert src.read_bytes() == dst.read_bytes()

    copy_jobs = [j for j in mgr.jobs.values()
                 if j.kind == "copy" and j.backup_id == bk.id]
    assert len(copy_jobs) == 1
    assert copy_jobs[0].station_id == "B"  # 副本作业确实落在目标工位名额
    assert mgr.stations["B"].stats["backup_copies_ok"] == 1

    messages = [e.message for e in mgr.events]
    assert any("双备完成" in msg and "字节一致" in msg for msg in messages)


def test_dual_keep_mutual_backup_both_directions(mgr):
    ta = mgr.create_task("ok", "A", dual_keep=True)
    tb = mgr.create_task("ok", "B", dual_keep=True)
    wait_until(lambda: mgr.tasks[ta.id].status == TASK_SUCCEEDED
               and mgr.tasks[tb.id].status == TASK_SUCCEEDED)

    bka = _backup_for(mgr, ta.id)   # A 出包 -> 复制到 B
    bkb = _backup_for(mgr, tb.id)   # B 出包 -> 复制到 A
    wait_until(lambda: bka.state == BK_VERIFIED and bkb.state == BK_VERIFIED)

    assert (bka.origin_station_id, bka.target_station_id) == ("A", "B")
    assert (bkb.origin_station_id, bkb.target_station_id) == ("B", "A")
    assert Path(bka.replica_path).read_bytes() == Path(bka.source_path).read_bytes()
    assert Path(bkb.replica_path).read_bytes() == Path(bkb.source_path).read_bytes()


def test_backup_held_when_target_already_isolated_then_manual_supplement(mgr):
    # 先让目标工位 B 因写盘故障被隔离
    mgr.set_disk_fault("B", True)
    bad = mgr.create_task("ok", "B")
    wait_until(lambda: mgr.stations["B"].status == ISOLATED)

    # 原工位 A 正常出包并勾选留包；此时目标 B 隔离，副本只能留待补备
    task = mgr.create_task("ok", "A", dual_keep=True)
    wait_until(lambda: mgr.tasks[task.id].status == TASK_SUCCEEDED)
    bk = _backup_for(mgr, task.id)
    assert bk.state == BK_WAITING
    assert bk.copy_job_id is None
    assert "隔离" in (bk.pending_reason or "")

    # 未恢复前值班员补备被服务端拒绝（409）
    with pytest.raises(ApiError) as exc:
        mgr.retry_backup(bk.id)
    assert exc.value.status == 409

    # 修复 -> 重置 -> 故障后的有效自检通过 -> B 恢复接单
    mgr.set_disk_fault("B", False)
    mgr.reset_station("B")
    wait_until(lambda: mgr.stations["B"].status == READY)
    assert mgr.stations["B"].last_valid_check_at is not None

    # 值班员从原包补备，无需重跑构建
    ret = mgr.retry_backup(bk.id)
    assert ret.state == "queued"
    wait_until(lambda: bk.state == BK_VERIFIED)
    assert bk.attempts == 1  # 首次登记时目标不可用未入队，补备是第 1 次复制
    assert bk.source_sha256 == bk.replica_sha256
    assert Path(bk.replica_path).read_bytes() == Path(bk.source_path).read_bytes()

    # 已完成的留包不能重复补备
    with pytest.raises(ApiError) as exc2:
        mgr.retry_backup(bk.id)
    assert exc2.value.status == 409


def test_replica_write_failure_links_target_check_and_supplement(mgr):
    # 目标 B 故障开关开启：A 首包成功后，副本写 B 必然失败
    mgr.set_disk_fault("B", True)
    task = mgr.create_task("ok", "A", dual_keep=True)
    wait_until(lambda: mgr.tasks[task.id].status == TASK_SUCCEEDED)

    bk = _backup_for(mgr, task.id)
    wait_until(lambda: bk.linked_check_id is not None
               and mgr.checks[bk.linked_check_id].state == CHECK_FINISHED)
    linked = mgr.checks[bk.linked_check_id]
    assert linked.station_id == "B"
    assert linked.reason.startswith("replica_copy_failed:")
    assert linked.result == "fail"

    wait_until(lambda: mgr.stations["B"].status == ISOLATED)
    assert bk.state == BK_WAITING
    assert bk.last_error and "写盘失败" in bk.last_error
    # 隔离裁决后待补原因同步刷新为当前阻塞（网页“待补原因”列）
    assert "隔离" in (bk.pending_reason or "")
    assert "补备" in (bk.pending_reason or "")

    # 首包与构建成功结果保留，原包文件仍在
    assert mgr.tasks[task.id].status == TASK_SUCCEEDED
    assert Path(bk.source_path).is_file()

    # B 不可用期间 A 照常接单
    task_a = mgr.create_task("ok", "A")
    wait_until(lambda: mgr.tasks[task_a.id].status == TASK_SUCCEEDED)
    assert mgr.tasks[task_a.id].station_id == "A"

    with pytest.raises(ApiError):
        mgr.retry_backup(bk.id)

    # 修复 + 重置 + 有效自检通过后补备成功（第 2 次复制）
    mgr.set_disk_fault("B", False)
    mgr.reset_station("B")
    wait_until(lambda: mgr.stations["B"].status == READY)
    mgr.retry_backup(bk.id)
    wait_until(lambda: bk.state == BK_VERIFIED)

    assert bk.attempts == 2
    assert bk.source_sha256 == bk.replica_sha256
    assert Path(bk.replica_path).read_bytes() == Path(bk.source_path).read_bytes()
    assert mgr.stations["B"].stats["backup_copies_failed"] == 1
    assert mgr.stations["B"].stats["backup_copies_ok"] == 1


def test_copy_job_shares_target_slot_and_serializes_with_target_build(tmp_path):
    """副本作业与目标工位自己的打包作业共用一个名额，执行区间不得重叠。"""
    manager = StationManager(
        runtime_dir=tmp_path / "runtime",
        check_durations={"fast": 0.1, "slow": 0.4},
        build_step_delay=0.05,
        job_timeout=15,
    )
    manager.start()
    try:
        # B 自己的打包 + A 出包后发往 B 的留包副本，几乎同时到达 B 名额
        tb = manager.create_task("ok", "B")
        ta = manager.create_task("ok", "A", dual_keep=True)

        wait_until(lambda: manager.tasks[tb.id].status == TASK_SUCCEEDED
                   and manager.tasks[ta.id].status == TASK_SUCCEEDED)
        bk = _backup_for(manager, ta.id)
        wait_until(lambda: bk.state == BK_VERIFIED)

        b_build = next(j for j in manager.jobs.values()
                       if j.kind == "build" and j.task_id == tb.id)
        b_copy = next(j for j in manager.jobs.values()
                      if j.kind == "copy" and j.backup_id == bk.id)
        assert b_build.station_id == "B" and b_copy.station_id == "B"
        assert b_build.started_at and b_build.finished_at
        assert b_copy.started_at and b_copy.finished_at
        first, second = sorted([b_build, b_copy], key=lambda j: j.started_at)
        assert first.finished_at <= second.started_at + 1e-6
    finally:
        manager.stop()


def test_reset_with_queued_copy_withdraws_backup_to_waiting(tmp_path):
    """隔离/重置时仍在目标队列排队的副本作业被撤回，留包回到待补。"""
    manager = StationManager(
        runtime_dir=tmp_path / "runtime",
        check_durations={"fast": 0.25, "slow": 0.6},
        build_step_delay=0.05,
        job_timeout=15,
    )
    manager.start()
    try:
        # 让 B 先跑一个慢自检占住名额（手动发起，B 处于 ready 可发起）
        manager.set_check_mode("B", "slow")
        slow_check = manager.manual_check("B")
        wait_until(lambda: manager.checks[slow_check.id].state == "running")

        # A 的留包副本排入 B 队列（排在慢自检之后，尚在排队）
        ta = manager.create_task("ok", "A", dual_keep=True)
        wait_until(lambda: manager.tasks[ta.id].status == TASK_SUCCEEDED)
        bk = _backup_for(manager, ta.id)
        wait_until(lambda: bk.state == "queued")
        assert manager.stations["B"].queue.depth() >= 1

        # 重置 B：代次 +1，排队副本被撤回，留包转待补
        manager.reset_station("B")
        wait_until(lambda: bk.state == BK_WAITING)
        assert "重置" in (bk.pending_reason or "")
        copy_job = manager.jobs[bk.copy_job_id] if bk.copy_job_id else None
        # 撤回后 copy_job_id 已清空；从 jobs 里找到该 copy 作业应为 cancelled
        queued_copies = [j for j in manager.jobs.values()
                         if j.kind == "copy" and j.backup_id == bk.id]
        assert any(j.state == "cancelled" for j in queued_copies)
        assert copy_job is None
    finally:
        manager.stop()
