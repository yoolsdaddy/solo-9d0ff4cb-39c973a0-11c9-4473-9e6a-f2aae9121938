"""双工位 CI 打包值守核心引擎（仅依赖标准库 + 本地子进程）。

模型概览
--------
* ``StationManager`` 管理两个工位 ``A`` / ``B``。
* 每个工位有且仅有一个消费线程 + 一个作业队列，等价于“一个执行名额”：
  打包作业与自检作业都以本地子进程方式在该名额内串行执行。
* 工位派单资格（``status``）：
    ``ready``      接单中，可被派单
    ``rechecking`` 已被重置，正在等待“重置后的新自检”通过，不派单
    ``isolated``   自检失败被隔离，不派单（另一工位照常接单）
* 每个工位维护单调递增的 ``epoch``（派单代次）。每次重置 +1；
  自检记录发起时的 epoch，完成时若与当前 epoch 不一致，则判定为
  “重置前发起、重置后迟回”的旧自检，只记录 ``stale``，绝不改变派单资格。
"""

from __future__ import annotations

import hashlib
import itertools
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

STATION_IDS: tuple[str, str] = ("A", "B")
STATION_NAMES = {"A": "工位 A", "B": "工位 B"}
STATION_PEER = {"A": "B", "B": "A"}      # 双工位留包的“另一工位”

READY = "ready"                # 接单中
RECHECKING = "rechecking"      # 重置后待新自检
ISOLATED = "isolated"          # 已隔离

STATUS_LABELS = {
    READY: "接单中",
    RECHECKING: "重置待检",
    ISOLATED: "已隔离",
}

SAMPLE_OK = "ok"
SAMPLE_FAIL = "fail"
SAMPLE_LABELS = {SAMPLE_OK: "正常打包样例", SAMPLE_FAIL: "失败打包样例"}

MODE_FAST = "fast"
MODE_SLOW = "slow"
MODE_LABELS = {MODE_FAST: "快自检", MODE_SLOW: "慢自检"}

TASK_PENDING = "pending"        # 待派（尚未分配工位）
TASK_ASSIGNED = "assigned"      # 已派到工位，在该工位队列中等待名额
TASK_RUNNING = "running"        # 正在占用执行名额（子进程运行中）
TASK_SUCCEEDED = "succeeded"
TASK_FAILED = "failed"

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_FINISHED = "finished"
JOB_CANCELLED = "cancelled"

CHECK_QUEUED = "queued"
CHECK_RUNNING = "running"
CHECK_FINISHED = "finished"

# 双工位留包（Backup）状态机：
#   waiting  已登记但副本尚未完成：目标不可用而留待补备，或上次复制失败后等待恢复
#   queued   复制作业已进入目标工位队列，等待该工位唯一名额
#   running  复制子进程运行中
#   verified 两份实际文件字节核对一致，双备完成（终态）
BK_WAITING = "waiting"
BK_QUEUED = "queued"
BK_RUNNING = "running"
BK_VERIFIED = "verified"
BK_STATE_LABELS = {
    BK_WAITING: "待补备",
    BK_QUEUED: "副本排队",
    BK_RUNNING: "副本复制中",
    BK_VERIFIED: "双备完成",
}


class ApiError(Exception):
    """可直接映射为 HTTP 错误的业务异常。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def default_runtime_dir() -> Path:
    env = os.environ.get("CI_STATION_RUNTIME")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "runtime"


def workers_dir() -> Path:
    return Path(__file__).resolve().parent / "workers"


def tail(text: str, limit: int = 2400) -> str:
    if not text:
        return ""
    return text if len(text) <= limit else "…(前文省略)…\n" + text[-limit:]


def short_id(prefix: str, seq: int) -> str:
    return f"{prefix}-{seq:04d}"


def sha256_file(path: str | Path) -> Optional[tuple[str, int]]:
    """返回 (sha256 hex, 字节数)；文件不可读时返回 None。"""
    try:
        digest = hashlib.sha256()
        size = 0
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size
    except OSError:
        return None


# ---------------------------------------------------------------------------
# 数据记录
# ---------------------------------------------------------------------------

@dataclass
class Task:
    id: str
    sample: str
    target: str                     # 'auto' | 'A' | 'B'
    status: str = TASK_PENDING
    station_id: Optional[str] = None
    dual_keep: bool = False         # 提交时勾选「双工位留包」：出包后复制到另一工位
    backup_id: Optional[str] = None # 对应的留包记录 BK-xxxx
    created_at: float = field(default_factory=time.time)
    dispatched_at: Optional[float] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    exit_code: Optional[int] = None
    artifact: Optional[str] = None
    failure_reason: Optional[str] = None
    dispatch_note: Optional[str] = None
    trigger_check_id: Optional[str] = None
    output_tail: str = ""
    log_file: Optional[str] = None


@dataclass
class Check:
    id: str
    station_id: str
    epoch: int
    reason: str                     # build_failed:<task> | replica_copy_failed:<bk> | manual | reset
    mode: str
    created_at: float = field(default_factory=time.time)
    state: str = CHECK_QUEUED
    result: Optional[str] = None    # 'pass' | 'fail'
    stale: bool = False
    pid: Optional[int] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    duration_planned: float = 0.0
    exit_code: Optional[int] = None
    output_tail: str = ""
    log_file: Optional[str] = None
    triggered_task: Optional[str] = None


@dataclass
class Backup:
    """双工位留包记录：一个成功首包对应一条跨工位副本留包。"""

    id: str
    task_id: str
    origin_station_id: str          # 首包构建工位
    target_station_id: str          # 副本目标工位（另一工位）
    source_path: str                # 原包实际路径
    replica_path: str               # 目标工位副本期望路径
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    state: str = BK_WAITING
    attempts: int = 0               # 已入队的复制次数（首次自动 + 值班员补备）
    copy_job_id: Optional[str] = None
    linked_check_id: Optional[str] = None  # 副本写盘失败联动的目标自检
    blocked_at: Optional[float] = None    # 最近一次进入待补的时间（有效自检门槛依据）
    pending_reason: Optional[str] = None   # 网页展示的待补原因
    last_error: Optional[str] = None
    verified_at: Optional[float] = None
    finished_at: Optional[float] = None
    source_sha256: Optional[str] = None
    replica_sha256: Optional[str] = None
    size_bytes: Optional[int] = None
    output_tail: str = ""
    log_file: Optional[str] = None


@dataclass
class Dispatch:
    id: str
    task_id: str
    station_id: str
    at: float
    kind: str                       # auto | explicit | reassign | requeue
    reason: str


@dataclass
class Event:
    id: int
    at: float
    level: str                       # info | success | warn | error
    kind: str
    message: str
    station_id: Optional[str] = None


@dataclass
class Job:
    id: str
    kind: str                        # 'build' | 'check' | 'copy'
    station_id: str
    epoch: int
    enqueued_at: float = field(default_factory=time.time)
    state: str = JOB_QUEUED
    task_id: Optional[str] = None
    check_id: Optional[str] = None
    backup_id: Optional[str] = None
    sample: Optional[str] = None
    mode: Optional[str] = None
    fault: bool = False
    duration: Optional[float] = None
    pid: Optional[int] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Optional[dict[str, Any]] = None


class JobQueue:
    """每工位一个 FIFO 队列；配合唯一消费线程即“一个执行名额”。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._items: list[Job] = []

    def put(self, job: Job) -> None:
        with self._cond:
            self._items.append(job)
            self._cond.notify()

    def get(self, timeout: float = 0.5) -> Optional[Job]:
        with self._cond:
            if not self._items:
                self._cond.wait(timeout=timeout)
            if not self._items:
                return None
            return self._items.pop(0)

    def queued(self) -> list[Job]:
        with self._cond:
            return list(self._items)

    def depth(self) -> int:
        with self._cond:
            return len(self._items)

    def remove_queued_builds(self) -> list[Job]:
        """隔离/重置时把仍在排队、尚未开跑的打包作业撤回待派。"""
        return self.remove_queued_kinds("build")

    def remove_queued_copies(self) -> list[Job]:
        """隔离/重置时把仍在排队、尚未开跑的留包副本作业撤回（留待补备）。"""
        return self.remove_queued_kinds("copy")

    def remove_queued_kinds(self, *kinds: str) -> list[Job]:
        """撤回指定类型且仍在排队（未开跑）的作业，并标记 cancelled。"""
        wanted = set(kinds)
        with self._cond:
            removed = [j for j in self._items
                       if j.kind in wanted and j.state == JOB_QUEUED]
            removed_ids = {j.id for j in removed}
            self._items = [j for j in self._items if j.id not in removed_ids]
            for job in removed:
                job.state = JOB_CANCELLED
            return removed


class Station:
    def __init__(self, sid: str, runtime_dir: Path,
                 check_durations: dict[str, float]) -> None:
        self.id = sid
        self.name = STATION_NAMES[sid]
        self.runtime_dir = runtime_dir / "stations" / sid
        self.disk_dir = self.runtime_dir / "disk"
        self.work_dir = self.runtime_dir / "work"
        self.logs_dir = self.runtime_dir / "logs"
        for d in (self.disk_dir / "packages", self.disk_dir / "probe",
                  self.work_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.status: str = READY
        self.epoch: int = 1
        self.reset_count: int = 0
        self.disk_fault: bool = False          # 写盘故障注入开关
        self.check_mode: str = MODE_FAST       # 自检速度档位
        self.check_durations = dict(check_durations)
        # 最近一次“当前代次、非 stale 且通过”的自检完成时间；
        # 值班员补备前用它确认“故障后的有效自检已通过”。
        self.last_valid_check_at: Optional[float] = None

        self.queue = JobQueue()
        self.current_job: Optional[Job] = None

        self.stats = {"builds_ok": 0, "builds_failed": 0,
                      "checks_pass": 0, "checks_fail": 0,
                      "isolates": 0, "resets": 0,
                      "backup_copies_ok": 0, "backup_copies_failed": 0}


# ---------------------------------------------------------------------------
# 管理器
# ---------------------------------------------------------------------------

class StationManager:
    def __init__(
        self,
        runtime_dir: Optional[Path | str] = None,
        check_durations: Optional[dict[str, float]] = None,
        build_step_delay: Optional[float] = None,
        job_timeout: Optional[float] = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir or default_runtime_dir())
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        fast = _env_float("CI_CHECK_FAST_SECONDS", 1.2)
        slow = _env_float("CI_CHECK_SLOW_SECONDS", 8.0)
        self.check_durations = check_durations or {MODE_FAST: fast, MODE_SLOW: slow}
        self.build_step_delay = (_env_float("CI_BUILD_STEP_DELAY", 0.06)
                                 if build_step_delay is None else build_step_delay)
        self.job_timeout = (_env_float("CI_JOB_TIMEOUT", 120.0)
                            if job_timeout is None else job_timeout)

        self.lock = threading.RLock()
        self._seq = itertools.count(1)
        self._event_seq = itertools.count(1)
        self.tasks: dict[str, Task] = {}
        self.checks: dict[str, Check] = {}
        self.jobs: dict[str, Job] = {}
        self.backups: dict[str, Backup] = {}
        self.dispatches: deque[Dispatch] = deque(maxlen=200)
        self.events: deque[Event] = deque(maxlen=400)

        self.stations: dict[str, Station] = {
            sid: Station(sid, self.runtime_dir, self.check_durations)
            for sid in STATION_IDS
        }

        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._started = False

    # ----- 生命周期 --------------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for sid in STATION_IDS:
            t = threading.Thread(target=self._station_worker, args=(sid,),
                                 name=f"slot-{sid}", daemon=True)
            t.start()
            self._threads.append(t)
        d = threading.Thread(target=self._dispatcher_loop, name="dispatcher",
                             daemon=True)
        d.start()
        self._threads.append(d)
        self.emit("info", None, "boot",
                  "双工位值守台引擎已启动：A/B 各持一个执行名额，派单器运行中")

    def stop(self) -> None:
        self._stop.set()

    def _next_id(self, prefix: str) -> str:
        return short_id(prefix, next(self._seq))

    # ----- 事件 ------------------------------------------------------------

    def emit(self, level: str, station_id: Optional[str], kind: str,
             message: str) -> Event:
        with self.lock:
            ev = Event(id=next(self._event_seq), at=time.time(), level=level,
                       kind=kind, message=message, station_id=station_id)
            self.events.append(ev)
            return ev

    # ----- 任务提交与派单 ---------------------------------------------------

    def create_task(self, sample: str, target: str = "auto",
                    dual_keep: bool = False) -> Task:
        if sample not in SAMPLE_LABELS:
            raise ValueError(f"非法样例类型: {sample!r}，应为 ok/fail")
        if target not in ("auto", *STATION_IDS):
            raise ValueError(f"非法派单目标: {target!r}")
        with self.lock:
            task = Task(id=self._next_id("T"), sample=sample, target=target,
                        dual_keep=bool(dual_keep))
            self.tasks[task.id] = task
            keep_note = "；已勾选「双工位留包」：出包成功后自动复制到另一工位并核对字节" \
                if task.dual_keep else ""
            self.emit("info", None, "task_submitted",
                      f"收到打包任务 {task.id}：{SAMPLE_LABELS[sample]}，"
                      f"目标={'自动派单' if target == 'auto' else STATION_NAMES[target]}"
                      f"{keep_note}")
        self.dispatch_pending()
        return task

    def _station_load_locked(self, st: Station) -> int:
        return st.queue.depth() + (1 if st.current_job is not None else 0)

    def _choose_station_locked(self, task: Task) -> Optional[Station]:
        if task.target in STATION_IDS:
            st = self.stations[task.target]
            return st if st.status == READY else None
        candidates = [st for st in self.stations.values() if st.status == READY]
        if not candidates:
            return None
        return min(candidates, key=lambda s: (self._station_load_locked(s), s.id))

    def dispatch_pending(self) -> int:
        """把待派任务分配给可接单工位；返回本次新派单数。"""
        assigned = 0
        with self.lock:
            pending = [t for t in self.tasks.values() if t.status == TASK_PENDING]
            for task in pending:
                st = self._choose_station_locked(task)
                if st is None:
                    if task.target in STATION_IDS:
                        task.dispatch_note = (
                            f"指定工位 {task.target} 当前状态为「{STATUS_LABELS[self.stations[task.target].status]}」，"
                            "任务保持待派；可改派到其他工位")
                    else:
                        task.dispatch_note = "暂无「接单中」工位，任务排队等待工位恢复"
                    continue
                kind = "auto" if task.target == "auto" else "explicit"
                reason = self._assign_locked(task, st, kind)
                assigned += 1
        return assigned

    def _assign_locked(self, task: Task, st: Station, kind: str,
                       reason: Optional[str] = None) -> str:
        now = time.time()
        task.status = TASK_ASSIGNED
        task.station_id = st.id
        task.dispatched_at = now
        task.dispatch_note = None
        if reason is None:
            if kind == "auto":
                reason = (f"自动派单：{st.name} 当前负载最低"
                          f"（队列+占用={self._station_load_locked(st)}）")
            elif kind == "reassign":
                reason = f"值班员改派至{st.name}"
            elif kind == "requeue":
                reason = f"原工位异常退回，重新派单至{st.name}"
            else:
                reason = f"按提交时指定目标派至{st.name}"
        d = Dispatch(id=self._next_id("D"), task_id=task.id, station_id=st.id,
                     at=now, kind=kind, reason=reason)
        self.dispatches.append(d)
        job = Job(id=self._next_id("J"), kind="build", station_id=st.id,
                  epoch=st.epoch, task_id=task.id, sample=task.sample)
        self.jobs[job.id] = job
        st.queue.put(job)
        self.emit("info", st.id, "dispatch",
                  f"实际派单 {d.id}：任务 {task.id}（{SAMPLE_LABELS[task.sample]}）→ "
                  f"{st.name}。{reason}")
        return reason

    def reassign_task(self, task_id: str, target: str) -> Task:
        if target not in ("auto", *STATION_IDS):
            raise ApiError(400, f"非法改派目标: {target!r}")
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise ApiError(404, f"任务不存在: {task_id}")
            if task.status != TASK_PENDING:
                raise ApiError(409, "仅「待派任务」可以改派")
            task.target = target
            task.dispatch_note = None
            self.emit("info", None, "reassign_request",
                      f"值班员将待派任务 {task_id} 的目标改为"
                      f"{'自动派单' if target == 'auto' else STATION_NAMES[target]}")
        self.dispatch_pending()
        return task

    # ----- 工位操作 ---------------------------------------------------------

    def set_disk_fault(self, sid: str, enabled: bool) -> Station:
        st = self._require_station(sid)
        with self.lock:
            st.disk_fault = bool(enabled)
            self.emit("warn" if enabled else "success", sid, "fault_toggle",
                      (f"已开启 {st.name} 写盘故障注入：之后启动的打包/自检写操作将失败"
                       if enabled else
                       f"已关闭 {st.name} 写盘故障注入（模拟修复完成）：之后的写探针恢复正常"))
        return st

    def set_check_mode(self, sid: str, mode: str) -> Station:
        if mode not in (MODE_FAST, MODE_SLOW):
            raise ApiError(400, f"非法自检档位: {mode!r}")
        st = self._require_station(sid)
        with self.lock:
            st.check_mode = mode
            self.emit("info", sid, "check_mode",
                      f"{st.name} 自检档位切换为「{MODE_LABELS[mode]}」"
                      f"（时长约 {st.check_durations[mode]:.1f}s，对之后开始的自检生效）")
        return st

    def reset_station(self, sid: str) -> tuple[Station, Check]:
        """重置工位：代次 +1、进入重置待检、撤回排队构建、发起全新自检。

        重置不杀旧自检子进程、也不清除故障开关；旧自检完成时因 epoch 不符
        被标记 stale，不能改变派单资格。
        """
        st = self._require_station(sid)
        with self.lock:
            old_epoch = st.epoch
            st.epoch += 1
            st.status = RECHECKING
            st.reset_count += 1
            st.stats["resets"] += 1
            self.emit("warn", sid, "reset",
                      f"值班员重置 {st.name}：派单代次 {old_epoch} → {st.epoch}；"
                      "重置前发起的自检即使迟回，其结论也将被忽略；"
                      "已撤回仍在排队的打包任务与留包副本；现发起重置后的新自检")
            removed = st.queue.remove_queued_builds()
            for job in removed:
                self._requeue_task_locked(job.task_id,
                                           f"{st.name} 被重置，排队任务退回待派")
            removed_copies = st.queue.remove_queued_copies()
            for cjob in removed_copies:
                self._hold_backup_withdrawn_locked(
                    cjob, f"{st.name} 被重置，排队中的留包副本已撤回，留待恢复后补备")
            check = self._enqueue_check_locked(st, reason="reset")
        return st, check

    def manual_check(self, sid: str) -> Check:
        st = self._require_station(sid)
        with self.lock:
            if st.status == ISOLATED:
                raise ApiError(409,
                               f"{st.name} 已隔离：请先关闭写盘故障开关（完成修复），"
                               "再点击「重置工位」，由重置发起的新自检通过后才会恢复派单")
            if st.status == RECHECKING:
                raise ApiError(409, f"{st.name} 重置后的新自检尚未出结果，请等待其完成")
            return self._enqueue_check_locked(st, reason="manual")

    def _require_station(self, sid: str) -> Station:
        if sid not in self.stations:
            raise ApiError(404, f"工位不存在: {sid}")
        return self.stations[sid]

    # ----- 自检编排 ---------------------------------------------------------

    def _enqueue_check_locked(self, st: Station, reason: str,
                              triggered_task: Optional[str] = None) -> Check:
        mode = st.check_mode
        check = Check(
            id=self._next_id("C"), station_id=st.id, epoch=st.epoch,
            reason=reason, mode=mode,
            duration_planned=st.check_durations.get(mode, 1.0),
            triggered_task=triggered_task,
        )
        self.checks[check.id] = check
        job = Job(id=self._next_id("J"), kind="check", station_id=st.id,
                  epoch=st.epoch, check_id=check.id, mode=mode)
        self.jobs[job.id] = job
        st.queue.put(job)
        reason_text = {
            "manual": "值班员手动发起",
            "reset": "重置后新自检",
        }.get(reason, f"打包失败联动（{reason}）")
        self.emit("info", st.id, "check_enqueued",
                  f"已安排 {st.name} 自检 {check.id}（代次 {st.epoch}，"
                  f"{MODE_LABELS[mode]}，{reason_text}），与打包共用同一执行名额")
        return check

    def _enqueue_check(self, st: Station, reason: str,
                       triggered_task: Optional[str] = None) -> Check:
        with self.lock:
            return self._enqueue_check_locked(st, reason, triggered_task)

    # ----- 双工位留包：登记 / 调度 / 值班员补备 ------------------------------

    def _register_backup_locked(self, task: Task, origin: Station) -> Backup:
        """首包成功后登记留包，并立即尝试把副本复制排入另一工位名额。"""
        target_id = STATION_PEER[origin.id]
        target = self.stations[target_id]
        replica_path = str(target.disk_dir / "packages"
                            / f"{task.id}.pkg.tar.gz")
        bk = Backup(
            id=self._next_id("BK"),
            task_id=task.id,
            origin_station_id=origin.id,
            target_station_id=target_id,
            source_path=str(task.artifact or ""),
            replica_path=replica_path,
            blocked_at=time.time(),
        )
        self.backups[bk.id] = bk
        task.backup_id = bk.id
        self.emit("info", None, "backup_registered",
                  f"任务 {task.id} 勾选双工位留包：首包已在{origin.name}出包"
                  f"（{bk.source_path}），登记留包 {bk.id}，"
                  f"将向{target.name}复制副本 {replica_path}；"
                  "复制作业与目标工位的打包/自检共用同一执行名额")
        self._schedule_backup_locked(bk)
        return bk

    def _schedule_backup_locked(self, bk: Backup) -> None:
        """把留包副本作为 copy 作业排入目标工位队列；目标不可接单则留待补备。

        调用方必须持有 self.lock。
        """
        target = self.stations[bk.target_station_id]
        if bk.state == BK_VERIFIED:
            return
        if bk.state in (BK_QUEUED, BK_RUNNING):
            return

        if target.status != READY:
            bk.state = BK_WAITING
            bk.blocked_at = bk.blocked_at or time.time()
            bk.pending_reason = (
                f"目标工位 {target.name} 当前为「{STATUS_LABELS[target.status]}」，"
                "副本无法写入；留包保持「待补备」，原包与构建成功结果保留")
            bk.updated_at = time.time()
            self.emit("warn", target.id, "backup_held",
                      f"留包 {bk.id}（任务 {bk.task_id}，{STATION_NAMES[bk.origin_station_id]}"
                      f" → {target.name}）目标工位不可接单：{bk.pending_reason}；"
                      "待目标恢复接单且故障后的有效自检通过后，值班员可从原包补备")
            return

        bk.attempts += 1
        job = Job(id=self._next_id("J"), kind="copy", station_id=target.id,
                  epoch=target.epoch, task_id=bk.task_id, backup_id=bk.id)
        self.jobs[job.id] = job
        bk.copy_job_id = job.id
        bk.state = BK_QUEUED
        bk.pending_reason = None
        bk.updated_at = time.time()
        target.queue.put(job)
        self.emit("info", target.id, "backup_copy_enqueued",
                  f"留包 {bk.id}（任务 {bk.task_id}）第 {bk.attempts} 次副本复制"
                  f"已排入 {target.name} 唯一执行名额队列，与该工位打包/自检串行；"
                  f"写盘故障开关={'开（副本写将失败）' if target.disk_fault else '关'}")

    def retry_backup(self, backup_id: str) -> Backup:
        """值班员「从原包补备」：不重跑构建，直接把原包重新复制到目标工位。

        前置条件（服务端强校验）：
          1. 留包存在且未完成、没有复制作业在途；
          2. 目标工位已恢复 ready（隔离必须经修复 + 重置新自检通过）；
          3. 目标工位在本次受阻之后有一条当代次、非 stale 的通过自检
             （即“故障后的有效自检通过”；联动副本失败的自检也算）。
        """
        with self.lock:
            bk = self.backups.get(backup_id)
            if bk is None:
                raise ApiError(404, f"留包记录不存在: {backup_id}")
            if bk.state == BK_VERIFIED:
                raise ApiError(409, f"留包 {bk.id} 已双备完成（两份文件字节一致），无需补备")
            if bk.state in (BK_QUEUED, BK_RUNNING):
                raise ApiError(409, f"留包 {bk.id} 的副本复制正在进行中，请等待本次复制结束")
            target = self.stations[bk.target_station_id]
            gate_ok, blocker = self._supplement_gate_locked(bk)
            if not gate_ok:
                raise ApiError(409, blocker or "当前尚不满足补备条件")
            self.emit("info", None, "backup_retry_request",
                      f"值班员对留包 {bk.id}（任务 {bk.task_id}）发起「从原包补备」："
                      f"直接复用{STATION_NAMES[bk.origin_station_id]}的原包 "
                      f"{bk.source_path}，无需重跑构建")
            self._schedule_backup_locked(bk)
            return bk

    def _supplement_gate_locked(self, bk: Backup) -> tuple[bool, Optional[str]]:
        """补备门槛判定，返回 (是否可补备, 不可用时的原因)。调用方持锁。"""
        target = self.stations[bk.target_station_id]
        if bk.state == BK_VERIFIED:
            return False, f"留包 {bk.id} 已双备完成"
        if bk.state in (BK_QUEUED, BK_RUNNING):
            return False, f"留包 {bk.id} 副本复制正在进行中"
        if target.status != READY:
            return False, (
                f"目标工位 {target.name} 当前为「{STATUS_LABELS[target.status]}」："
                "请先关闭其写盘故障开关（完成修复），再重置工位，"
                "待故障后的有效自检通过、恢复接单后再补备")
        blocked_at = bk.blocked_at or bk.created_at
        last_good = target.last_valid_check_at
        if last_good is None or last_good + 1e-6 < blocked_at:
            return False, (
                f"{target.name} 尚未通过本次故障后的有效自检"
                "（副本失败联动自检 / 重置后新自检）；请等待其完成并通过后再补备")
        return True, None

    def _hold_backup_withdrawn_locked(self, job: Job, reason: str) -> None:
        """队列中的 copy 作业因隔离/重置被撤回时，把对应留包置回待补。"""
        if job.kind != "copy" or not job.backup_id:
            return
        bk = self.backups.get(job.backup_id)
        if bk is None or bk.state == BK_VERIFIED:
            return
        now = time.time()
        bk.state = BK_WAITING
        bk.copy_job_id = None
        bk.blocked_at = now
        bk.pending_reason = reason
        bk.updated_at = now
        self.emit("warn", job.station_id, "backup_held",
                  f"留包 {bk.id}（任务 {bk.task_id}）：{reason}；"
                  "原包与构建成功结果保留，恢复后可从原包补备")

    # ----- 后台线程：派单器 + 工位唯一名额消费线程 ---------------------------

    def _dispatcher_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.dispatch_pending()
            except Exception as exc:  # noqa: BLE001
                self.emit("error", None, "dispatcher_error", f"派单器异常: {exc!r}")
            self._stop.wait(0.4)

    def _station_worker(self, sid: str) -> None:
        st = self.stations[sid]
        while not self._stop.is_set():
            job = st.queue.get(timeout=0.5)
            if job is None:
                continue
            if job.state == JOB_CANCELLED:
                continue
            self._run_job(st, job)

    def _run_job(self, st: Station, job: Job) -> None:
        job.state = JOB_RUNNING
        job.started_at = time.time()
        with self.lock:
            st.current_job = job
            if job.kind == "check" and job.check_id:
                ch = self.checks[job.check_id]
                ch.state = CHECK_RUNNING
                ch.started_at = job.started_at
            if job.kind == "build" and job.task_id:
                task = self.tasks[job.task_id]
                task.status = TASK_RUNNING
                task.started_at = job.started_at
            if job.kind == "copy" and job.backup_id and job.backup_id in self.backups:
                bk = self.backups[job.backup_id]
                bk.state = BK_RUNNING
                bk.updated_at = job.started_at

        # 参数在“子进程启动前”按工位当前配置解析：排队期间的开关/档位变更
        # 对尚未启动的作业生效；已启动的旧自检不受影响（其命令行已固定）。
        if job.kind == "check":
            job.duration = st.check_durations.get(st.check_mode, 1.0)
            job.fault = st.disk_fault
        else:
            # build 与 copy 的写盘都受本工位（即作业所属工位）故障开关控制
            job.fault = st.disk_fault

        label = {"check": "自检", "build": "打包", "copy": "留包副本"}.get(
            job.kind, job.kind)
        if job.kind == "check":
            detail = (f"（档位={job.mode}，时长≈{job.duration:.1f}s，"
                      f"写盘故障={'开' if job.fault else '关'}）")
        elif job.kind == "build":
            detail = f"（样例={job.sample}）"
        else:
            bk = self.backups.get(job.backup_id) if job.backup_id else None
            detail = (f"（留包={bk.id if bk else job.backup_id}，"
                      f"任务={job.task_id}，第 {bk.attempts if bk else '?'} 次复制，"
                      f"写盘故障={'开' if job.fault else '关'}）")
        self.emit("info", st.id, "job_start",
                  f"{label}作业 {job.id} 开始占用 {st.name} 唯一执行名额" + detail)

        result = self._spawn_subprocess(st, job)

        with self.lock:
            st.current_job = None
            job.state = JOB_FINISHED
            job.finished_at = time.time()
            job.result = result
            if job.kind == "check" and job.check_id:
                ch = self.checks[job.check_id]
                ch.pid = result.get("pid")
            if job.kind == "build" and job.task_id:
                self.tasks[job.task_id].exit_code = result.get("exit_code")

        self._finalize(st, job, result)

    def _spawn_subprocess(self, st: Station, job: Job) -> dict[str, Any]:
        workers = workers_dir()
        if job.kind == "build":
            script = workers / "package_build.py"
            task = self.tasks[job.task_id]  # type: ignore[arg-type]
            cmd = [
                sys.executable, "-I", str(script),
                "--task-id", task.id,
                "--sample", job.sample or SAMPLE_OK,
                "--workdir", str(st.work_dir),
                "--disk-dir", str(st.disk_dir),
                "--step-delay", str(self.build_step_delay),
            ]
            if job.fault:
                cmd.append("--disk-fault")
        elif job.kind == "copy":
            script = workers / "replica_copy.py"
            bk = self.backups[job.backup_id]  # type: ignore[arg-type]
            cmd = [
                sys.executable, "-I", str(script),
                "--backup-id", bk.id,
                "--task-id", bk.task_id,
                "--source", bk.source_path,
                "--dest", bk.replica_path,
                "--workdir", str(st.work_dir),
            ]
            if job.fault:
                cmd.append("--disk-fault")
        else:
            script = workers / "station_check.py"
            ch = self.checks[job.check_id]  # type: ignore[arg-type]
            cmd = [
                sys.executable, "-I", str(script),
                "--station-id", st.id,
                "--check-id", ch.id,
                "--reason", ch.reason,
                "--workdir", str(st.work_dir),
                "--disk-dir", str(st.disk_dir),
                "--duration", f"{job.duration or 0:.2f}",
            ]
            if job.fault:
                cmd.append("--disk-fault")

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        started = time.time()
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, env=env, cwd=str(st.runtime_dir),
            )
        except OSError as exc:
            return {"exit_code": -1, "output": f"子进程启动失败: {exc!r}",
                    "duration": 0.0, "timed_out": False, "pid": None,
                    "log_file": None}

        job.pid = proc.pid
        if job.kind == "check" and job.check_id:
            self.checks[job.check_id].pid = proc.pid

        timed_out = False
        try:
            output, _ = proc.communicate(timeout=self.job_timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass
            output, _ = proc.communicate()
            code = -9

        duration = time.time() - started
        log_file = st.logs_dir / f"{job.id}.log"
        try:
            log_file.write_text(output or "", encoding="utf-8")
        except OSError:
            log_file = None
        return {
            "exit_code": code,
            "output": output or "",
            "duration": duration,
            "timed_out": timed_out,
            "pid": proc.pid,
            "log_file": str(log_file) if log_file else None,
        }

    # ----- 作业完成后的业务裁决 ---------------------------------------------

    def _finalize(self, st: Station, job: Job, res: dict[str, Any]) -> None:
        if job.kind == "build":
            self._finalize_build(st, job, res)
        elif job.kind == "copy":
            self._finalize_copy(st, job, res)
        else:
            self._finalize_check(st, job, res)

    def _finalize_build(self, st: Station, job: Job,
                        res: dict[str, Any]) -> None:
        task = self.tasks[job.task_id]  # type: ignore[arg-type]
        code = res.get("exit_code")
        output = res.get("output", "")
        with self.lock:
            task.finished_at = job.finished_at or time.time()
            task.exit_code = code
            task.output_tail = tail(output)
            task.log_file = res.get("log_file")
            if res.get("timed_out"):
                task.status = TASK_FAILED
                task.failure_reason = f"打包子进程超时（>{self.job_timeout:.0f}s）"
                st.stats["builds_failed"] += 1
                self.emit("error", st.id, "build_failed",
                          f"任务 {task.id} 打包超时失败，安排 {st.name} 同工位自检")
            elif code == 0:
                task.status = TASK_SUCCEEDED
                task.artifact = str(st.disk_dir / "packages" / f"{task.id}.pkg.tar.gz")
                task.failure_reason = None
                st.stats["builds_ok"] += 1
                self.emit("success", st.id, "build_ok",
                          f"任务 {task.id}（{SAMPLE_LABELS[task.sample]}）打包成功，"
                          f"产物已写入 {task.artifact}")
                # 仍按原规则完成派单与出包；出包成功后才启动跨工位留包复制。
                if task.dual_keep:
                    self._register_backup_locked(task, st)
            else:
                task.status = TASK_FAILED
                if code == 3:
                    task.failure_reason = "打包样例自身校验失败（坏样例，非工位故障）"
                elif code == 2:
                    task.failure_reason = "工位写盘失败（子进程写磁盘异常退出 code=2）"
                else:
                    task.failure_reason = f"打包子进程异常退出 code={code}"
                st.stats["builds_failed"] += 1
                self.emit("error", st.id, "build_failed",
                          f"任务 {task.id} 打包失败：{task.failure_reason}。"
                          f"按规则安排 {st.name} 同工位自检（共用执行名额，排队执行）")

        if task.status == TASK_FAILED:
            check = self._enqueue_check(st, reason=f"build_failed:{task.id}",
                                        triggered_task=task.id)
            with self.lock:
                task.trigger_check_id = check.id

    def _finalize_copy(self, st: Station, job: Job,
                       res: dict[str, Any]) -> None:
        """留包副本复制完成后的裁决：引擎独立核对两份实际文件字节。"""
        bk = self.backups[job.backup_id]  # type: ignore[arg-type]
        code = res.get("exit_code")
        output = res.get("output", "")
        proc_ok = (code == 0) and not res.get("timed_out")

        # 字节核对在锁外做文件 IO（产物很小）；结论再进锁更新记录。
        source_info = sha256_file(bk.source_path) if proc_ok else None
        replica_info = sha256_file(bk.replica_path) if proc_ok else None
        verify: tuple[str, Optional[tuple[str, int]], Optional[tuple[str, int]]]
        if not proc_ok:
            verify = ("proc", None, None)
        elif source_info is None or replica_info is None:
            verify = ("missing", source_info, replica_info)
        elif source_info[0] != replica_info[0] or source_info[1] != replica_info[1]:
            verify = ("mismatch", source_info, replica_info)
        else:
            verify = ("match", source_info, replica_info)

        with self.lock:
            bk.output_tail = tail(output)
            bk.log_file = res.get("log_file")
            bk.finished_at = job.finished_at or time.time()
            bk.updated_at = time.time()

            if verify[0] == "match":
                src_sha, size = source_info  # type: ignore[misc]
                dst_sha, _dst_size = replica_info  # type: ignore[misc]
                bk.state = BK_VERIFIED
                bk.verified_at = time.time()
                bk.source_sha256 = src_sha
                bk.replica_sha256 = dst_sha
                bk.size_bytes = size
                bk.pending_reason = None
                bk.last_error = None
                st.stats["backup_copies_ok"] += 1
                self.emit("success", st.id, "backup_verified",
                          f"双备完成：留包 {bk.id}（任务 {bk.task_id}）"
                          f"{STATION_NAMES[bk.origin_station_id]} 首包与 "
                          f"{st.name} 副本经引擎独立重读核对，两份实际文件字节一致"
                          f"（{size} bytes，sha256:{src_sha[:16]}）。"
                          f"副本路径：{bk.replica_path}")
                return

            # ---- 复制失败 / 字节核对不通过：留待补备并联动目标工位自检 ----
            bk.state = BK_WAITING
            bk.blocked_at = time.time()
            if res.get("timed_out"):
                reason = f"副本复制子进程超时（>{self.job_timeout:.0f}s）"
            elif code == 2:
                reason = ("目标工位写盘失败（副本写入异常退出 code=2，"
                          "受目标工位写盘故障开关控制）")
            elif code == 4:
                reason = "原包文件缺失或不可读（退出 code=4）"
            elif verify[0] == "missing":
                reason = "副本或原包文件在复制后不可读"
            elif verify[0] == "mismatch":
                reason = (f"两份文件字节核对不一致：原包 sha256="
                          f"{source_info[0][:16] if source_info else '?'} / "
                          f"副本 sha256={replica_info[0][:16] if replica_info else '?'}")
            else:
                reason = f"副本复制子进程异常退出 code={code}"
            bk.last_error = reason
            bk.pending_reason = (
                f"{reason}；已联动 {st.name} 自检。首包与构建成功结果保留，"
                "待目标恢复接单且故障后的有效自检通过后，可从原包「补备」，无需重跑构建")
            st.stats["backup_copies_failed"] += 1
            self.emit("error", st.id, "backup_copy_failed",
                      f"留包 {bk.id}（任务 {bk.task_id}）副本写盘/核对失败：{reason}。"
                      f"按规则联动 {st.name} 同工位自检（共用执行名额，排队执行）；"
                      f"原包 {bk.source_path} 保留，任务 {bk.task_id} 构建成功结果不变")
            check = self._enqueue_check_locked(
                st, reason=f"replica_copy_failed:{bk.id}",
                triggered_task=bk.task_id)
            bk.linked_check_id = check.id

    def _finalize_check(self, st: Station, job: Job, res: dict[str, Any]) -> None:
        check = self.checks[job.check_id]  # type: ignore[arg-type]
        code = res.get("exit_code")
        passed = (code == 0) and not res.get("timed_out")
        with self.lock:
            check.state = CHECK_FINISHED
            check.finished_at = job.finished_at or time.time()
            check.exit_code = code
            check.result = "pass" if passed else "fail"
            check.output_tail = tail(res.get("output", ""))
            check.log_file = res.get("log_file")

            # 关键竞态防护：只认“当前代次”的自检结论。
            stale = check.epoch != st.epoch
            check.stale = stale

            if stale:
                self.emit("warn", st.id, "check_stale",
                          f"自检 {check.id}（发起于代次 {check.epoch}）迟回，"
                          f"实际结论={'通过' if passed else '失败'}；"
                          f"但工位当前代次为 {st.epoch}（重置后），"
                          "该旧结论已作废，不改变派单资格")
                return

            if passed:
                st.stats["checks_pass"] += 1
                # 记录“故障后的有效自检通过”时刻，作为值班员补备的门槛依据
                st.last_valid_check_at = check.finished_at or time.time()
                if st.status != READY:
                    st.status = READY
                    self.emit("success", st.id, "check_recover",
                              f"自检 {check.id}（代次 {st.epoch}）通过："
                              f"{st.name} 重置后核验合格，恢复派单；"
                              f"此前因目标不可用/副本失败而待补的留包现在可由值班员从原包补备")
                else:
                    self.emit("success", st.id, "check_pass",
                              f"自检 {check.id}（代次 {st.epoch}）通过："
                              f"{st.name} 工位正常；触发它的构建/副本失败结果予以保留，"
                              f"工位继续接单")
            else:
                st.stats["checks_fail"] += 1
                st.status = ISOLATED
                st.stats["isolates"] += 1
                self.emit("error", st.id, "station_isolated",
                          f"自检 {check.id}（代次 {st.epoch}）失败："
                          f"{st.name} 判定为故障工位并立即隔离，不再派单；"
                          "另一工位照常接单；指向该工位的留包副本转为留待补备")
                removed = st.queue.remove_queued_builds()
                for queued_job in removed:
                    self._requeue_task_locked(
                        queued_job.task_id,
                        f"{st.name} 自检失败被隔离，排队任务退回待派")
                removed_copies = st.queue.remove_queued_copies()
                for cjob in removed_copies:
                    self._hold_backup_withdrawn_locked(
                        cjob, f"{st.name} 自检失败被隔离，排队中的留包副本撤回，留待补备")
                # 已在待补状态的留包（如副本写盘失败联动自检后）同步刷新待补原因，
                # 让网页直接展示“目标已隔离、需修复重置后补备”的当前阻塞。
                for bk in self.backups.values():
                    if bk.target_station_id == st.id and bk.state == BK_WAITING:
                        bk.pending_reason = (
                            f"{bk.last_error or '留包副本尚未完成字节核对'}；"
                            f"目标工位 {st.name} 自检失败已判定隔离，留包保持待补备："
                            "请关闭其写盘故障开关并重置工位，待故障后的有效自检通过、"
                            "恢复接单后，值班员可从原包补备（无需重跑构建）")
                        bk.updated_at = time.time()

    def _requeue_task_locked(self, task_id: Optional[str], reason: str) -> None:
        if not task_id or task_id not in self.tasks:
            return
        task = self.tasks[task_id]
        if task.status not in (TASK_ASSIGNED, TASK_RUNNING):
            return
        # 正在运行的作业不会出现在队列移除列表里；这里只处理排队作业。
        if task.status == TASK_RUNNING:
            return
        task.status = TASK_PENDING
        task.station_id = None
        task.dispatched_at = None
        task.dispatch_note = reason
        self.emit("warn", None, "task_requeued",
                  f"任务 {task.id} 退回待派：{reason}")

    # ----- 日志读取 ---------------------------------------------------------

    def read_log(self, kind: str, record_id: str) -> str:
        path: Optional[str] = None
        if kind == "task":
            task = self.tasks.get(record_id)
            if task is None:
                raise ApiError(404, f"任务不存在: {record_id}")
            path = task.log_file
            if not path:
                return task.output_tail or "（暂无日志，作业可能尚未执行）"
        elif kind == "check":
            check = self.checks.get(record_id)
            if check is None:
                raise ApiError(404, f"自检不存在: {record_id}")
            path = check.log_file
            if not path:
                return check.output_tail or "（暂无日志，自检可能尚未执行）"
        elif kind == "backup":
            bk = self.backups.get(record_id)
            if bk is None:
                raise ApiError(404, f"留包记录不存在: {record_id}")
            path = bk.log_file
            if not path:
                return bk.output_tail or "（暂无日志，副本复制可能尚未执行）"
        else:
            raise ApiError(400, f"未知日志类型: {kind}")
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError:
            return "（日志文件不可读）"

    # ----- 快照 -------------------------------------------------------------

    def _job_brief(self, job: Job) -> dict[str, Any]:
        kind_label = {"build": "打包", "check": "自检", "copy": "留包副本"}.get(
            job.kind, job.kind)
        return {
            "id": job.id, "kind": job.kind,
            "kind_label": kind_label,
            "state": job.state, "station_id": job.station_id,
            "epoch": job.epoch, "task_id": job.task_id,
            "check_id": job.check_id, "backup_id": job.backup_id,
            "sample": job.sample,
            "mode": job.mode, "fault": job.fault,
            "duration": job.duration, "pid": job.pid,
            "enqueued_at": job.enqueued_at,
            "started_at": job.started_at, "finished_at": job.finished_at,
        }

    def _task_dict(self, t: Task) -> dict[str, Any]:
        return {
            "id": t.id, "sample": t.sample,
            "sample_label": SAMPLE_LABELS[t.sample], "target": t.target,
            "target_label": "自动派单" if t.target == "auto" else STATION_NAMES[t.target],
            "status": t.status,
            "status_label": {
                TASK_PENDING: "待派", TASK_ASSIGNED: "已派/排队",
                TASK_RUNNING: "执行中", TASK_SUCCEEDED: "成功",
                TASK_FAILED: "失败（结果保留）",
            }[t.status],
            "station_id": t.station_id,
            "station_name": STATION_NAMES.get(t.station_id) if t.station_id else None,
            "dual_keep": t.dual_keep,
            "backup_id": t.backup_id,
            "created_at": t.created_at, "dispatched_at": t.dispatched_at,
            "started_at": t.started_at, "finished_at": t.finished_at,
            "exit_code": t.exit_code, "artifact": t.artifact,
            "failure_reason": t.failure_reason, "dispatch_note": t.dispatch_note,
            "trigger_check_id": t.trigger_check_id, "output_tail": t.output_tail,
        }

    def _backup_dict(self, bk: Backup) -> dict[str, Any]:
        target = self.stations[bk.target_station_id]
        can_supplement, blocker = self._supplement_gate_locked(bk)
        sha_match = None
        if bk.state == BK_VERIFIED and bk.source_sha256 and bk.replica_sha256:
            sha_match = bk.source_sha256 == bk.replica_sha256
        return {
            "id": bk.id, "task_id": bk.task_id,
            "origin_station_id": bk.origin_station_id,
            "origin_name": STATION_NAMES[bk.origin_station_id],
            "target_station_id": bk.target_station_id,
            "target_name": STATION_NAMES[bk.target_station_id],
            "target_status": target.status,
            "target_status_label": STATUS_LABELS[target.status],
            "source_path": bk.source_path,
            "replica_path": bk.replica_path,
            "state": bk.state,
            "state_label": BK_STATE_LABELS[bk.state],
            "attempts": bk.attempts,
            "copy_job_id": bk.copy_job_id,
            "linked_check_id": bk.linked_check_id,
            "blocked_at": bk.blocked_at,
            "created_at": bk.created_at, "updated_at": bk.updated_at,
            "verified_at": bk.verified_at, "finished_at": bk.finished_at,
            "source_sha256": bk.source_sha256,
            "replica_sha256": bk.replica_sha256,
            "sha_match": sha_match,
            "size_bytes": bk.size_bytes,
            "pending_reason": bk.pending_reason,
            "last_error": bk.last_error,
            "blocker": blocker,
            "can_supplement": can_supplement,
            "output_tail": bk.output_tail,
        }

    def _check_dict(self, c: Check) -> dict[str, Any]:
        reason_label = c.reason
        if c.reason == "reset":
            reason_label = "重置后新自检"
        elif c.reason == "manual":
            reason_label = "手动自检"
        elif c.reason.startswith("build_failed:"):
            reason_label = f"构建失败联动（{c.reason.split(':', 1)[1]}）"
        elif c.reason.startswith("replica_copy_failed:"):
            reason_label = f"留包副本失败联动（{c.reason.split(':', 1)[1]}）"
        return {
            "id": c.id, "station_id": c.station_id,
            "station_name": STATION_NAMES[c.station_id],
            "epoch": c.epoch, "reason": c.reason, "reason_label": reason_label,
            "mode": c.mode, "mode_label": MODE_LABELS.get(c.mode, c.mode),
            "state": c.state,
            "state_label": {"queued": "排队中", "running": "执行中",
                            "finished": "已完成"}[c.state],
            "result": c.result,
            "result_label": {"pass": "通过", "fail": "失败"}.get(c.result or "", "—"),
            "stale": c.stale, "pid": c.pid,
            "created_at": c.created_at, "started_at": c.started_at,
            "finished_at": c.finished_at, "duration_planned": c.duration_planned,
            "exit_code": c.exit_code, "output_tail": c.output_tail,
            "triggered_task": c.triggered_task,
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            stations = []
            for sid in STATION_IDS:
                st = self.stations[sid]
                current = self._job_brief(st.current_job) if st.current_job else None
                stations.append({
                    "id": sid, "name": st.name,
                    "status": st.status,
                    "status_label": STATUS_LABELS[st.status],
                    "epoch": st.epoch, "reset_count": st.reset_count,
                    "disk_fault": st.disk_fault,
                    "check_mode": st.check_mode,
                    "check_mode_label": MODE_LABELS[st.check_mode],
                    "fast_seconds": st.check_durations[MODE_FAST],
                    "slow_seconds": st.check_durations[MODE_SLOW],
                    "last_valid_check_at": st.last_valid_check_at,
                    "slot_busy": st.current_job is not None,
                    "current_job": current,
                    "queue_depth": st.queue.depth(),
                    "queue": [self._job_brief(j) for j in st.queue.queued()],
                    "stats": dict(st.stats),
                })
            tasks = [self._task_dict(t) for t in self.tasks.values()]
            checks = [self._check_dict(c) for c in self.checks.values()]
            backups = [self._backup_dict(b) for b in self.backups.values()]
            dispatches = [
                {"id": d.id, "task_id": d.task_id, "station_id": d.station_id,
                 "station_name": STATION_NAMES[d.station_id], "at": d.at,
                 "kind": d.kind, "reason": d.reason}
                for d in self.dispatches
            ]
            events = [
                {"id": e.id, "at": e.at, "level": e.level, "kind": e.kind,
                 "message": e.message, "station_id": e.station_id}
                for e in self.events
            ]
            counts = {
                "tasks_total": len(tasks),
                "tasks_pending": sum(1 for t in tasks if t["status"] == TASK_PENDING),
                "tasks_running": sum(1 for t in tasks if t["status"] in
                                     (TASK_ASSIGNED, TASK_RUNNING)),
                "tasks_failed": sum(1 for t in tasks if t["status"] == TASK_FAILED),
                "checks_total": len(checks),
                "checks_running": sum(1 for c in checks if c["state"] != CHECK_FINISHED),
                "checks_stale": sum(1 for c in checks if c["stale"]),
                "stations_isolated": sum(1 for s in stations if s["status"] == ISOLATED),
                "backups_total": len(backups),
                "backups_verified": sum(1 for b in backups if b["state"] == BK_VERIFIED),
                "backups_waiting": sum(1 for b in backups if b["state"] == BK_WAITING),
                "backups_active": sum(1 for b in backups
                                      if b["state"] in (BK_QUEUED, BK_RUNNING)),
            }
        # 最新在前，便于表格直接渲染
        tasks.sort(key=lambda x: x["created_at"], reverse=True)
        checks.sort(key=lambda x: x["created_at"], reverse=True)
        backups.sort(key=lambda x: x["created_at"], reverse=True)
        dispatches.sort(key=lambda x: x["at"], reverse=True)
        events.sort(key=lambda x: x["id"], reverse=True)
        return {
            "server_time": time.time(),
            "stations": stations,
            "tasks": tasks,
            "checks": checks,
            "backups": backups,
            "dispatches": dispatches,
            "events": events[:120],
            "counts": counts,
        }
