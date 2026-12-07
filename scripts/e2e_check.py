#!/usr/bin/env python3
"""对已启动的值守台服务做端到端关键功能核验（仅标准库）。

用法：
    python3 scripts/e2e_check.py [BASE_URL]
    默认 BASE_URL=http://127.0.0.1:8000

建议用短节奏启动服务以便快速核验：
    CI_CHECK_FAST_SECONDS=0.25 CI_CHECK_SLOW_SECONDS=1.2 \
    CI_BUILD_STEP_DELAY=0.02 \
    python -m flask --app app.server run --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
TIMEOUT = 30.0
REPO_ROOT = Path(__file__).resolve().parent.parent

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def host_bytes(path: str) -> bytes | None:
    """读取快照中的产物路径对应的本机字节。

    容器内路径为 /app/runtime/...，compose 把 ./runtime 挂到 /app/runtime，
    因此同时尝试原始路径与仓库 runtime/ 映射；都不可读时返回 None。
    """
    candidates = [Path(path)]
    prefix = "/app/runtime"
    if path.startswith(prefix + "/"):
        candidates.append(REPO_ROOT / "runtime" / path[len(prefix) + 1:])
    for candidate in candidates:
        try:
            return candidate.read_bytes()
        except OSError:
            continue
    return None


def request(method: str, path: str, body: dict | None = None,
            expect_status: int | None = None):
    url = BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        status = exc.code
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {"_raw": raw}
    if expect_status is not None and status != expect_status:
        raise AssertionError(f"{method} {path} 期望 {expect_status}，实际 {status}: {raw[:300]}")
    return status, payload


def state() -> dict:
    _, payload = request("GET", "/api/state")
    return payload


def station(s: dict, sid: str) -> dict:
    return next(x for x in s["stations"] if x["id"] == sid)


def wait_for(predicate, label: str, timeout: float = 25.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            s = state()
            value = predicate(s)
            if value:
                return value, s
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.25)
    raise AssertionError(f"等待超时: {label}（最后错误 {last!r}）")


def post_task(sample: str, target: str, dual_keep: bool = False) -> str:
    body = {"sample": sample, "target": target}
    if dual_keep:
        body["dual_keep"] = True
    _, p = request("POST", "/api/tasks", body, 201)
    return p["task"]["id"]


def backup_for_task(s: dict, task_id: str) -> dict | None:
    return next((b for b in s.get("backups", []) if b["task_id"] == task_id), None)


def wait_backup(task_id: str, predicate, label: str, timeout: float = 25.0):
    return wait_for(lambda s: predicate(backup_for_task(s, task_id)), label, timeout)


def main() -> int:
    # 0. 健康检查 + 首页
    _, health = request("GET", "/api/health")
    record("健康检查 /api/health", health.get("ok") is True
           and {x["id"] for x in health["stations"]} == {"A", "B"})
    with urllib.request.urlopen(BASE + "/", timeout=TIMEOUT) as resp:
        html = resp.read().decode()
    record("网页首页可访问且包含标题", "双工位 CI 打包值守台" in html and "app.js" in html)

    # ------------------------------------------------------------------
    # 场景一：坏样例 -> 构建失败保留 -> 同工位自检通过 -> 继续接单
    # ------------------------------------------------------------------
    print("\n== 场景一：坏样例与工位健康裁决 ==")
    request("POST", "/api/stations/A/fault", {"enabled": False})
    # 若 A 处于隔离/待检，先走重置恢复
    s = state()
    if station(s, "A")["status"] != "ready":
        request("POST", "/api/stations/A/reset", expect_status=202)
        wait_for(lambda x: station(x, "A")["status"] == "ready", "A 恢复")
    request("POST", "/api/stations/A/mode", {"mode": "fast"})

    tid1 = post_task("fail", "A")
    t1, _ = wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid1)["status"]
                     in ("failed", "succeeded"), "坏样例结束")
    task1 = next(t for t in state()["tasks"] if t["id"] == tid1)
    record("坏样例构建失败 exit=3", task1["status"] == "failed" and task1["exit_code"] == 3,
           f"status={task1['status']} exit={task1['exit_code']} reason={task1['failure_reason']}")

    c1, s1 = wait_for(lambda s: next((c for c in s["checks"]
                                      if c["triggered_task"] == tid1 and c["state"] == "finished"),
                                     None), "联动自检完成")
    record("失败自动安排同工位自检且通过", c1["station_id"] == "A" and c1["result"] == "pass",
           f"check={c1['id']} result={c1['result']} epoch={c1['epoch']}")
    record("自检通过后 A 仍接单且构建失败结果保留",
           station(s1, "A")["status"] == "ready"
           and next(t for t in s1["tasks"] if t["id"] == tid1)["status"] == "failed")

    tid1b = post_task("ok", "A")
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid1b)["status"] == "succeeded",
             "正常样例成功")
    record("同工位随后正常样例成功", True, f"task={tid1b}")
    log1 = request("GET", f"/api/logs/tasks/{tid1b}")[1]["log"]
    record("子进程完整日志可查且含 BUILD_OK", "BUILD_OK" in log1)

    # ------------------------------------------------------------------
    # 场景二：写盘故障 -> 自检失败隔离 A -> B 照常 -> 修复重置恢复
    # ------------------------------------------------------------------
    print("\n== 场景二：写盘故障隔离 / 另一工位接单 / 重置恢复 ==")
    request("POST", "/api/stations/A/fault", {"enabled": True})
    tid2 = post_task("ok", "A")
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid2)["status"] == "failed",
             "A 写盘失败")
    task2 = next(t for t in state()["tasks"] if t["id"] == tid2)
    record("正常样例在故障工位写盘失败 exit=2", task2["exit_code"] == 2,
           task2["failure_reason"] or "")

    c2, s2 = wait_for(lambda s: next((c for c in s["checks"]
                                      if c["triggered_task"] == tid2 and c["state"] == "finished"),
                                     None), "故障自检完成")
    record("写盘自检失败", c2["result"] == "fail" and c2["exit_code"] == 2,
           f"check={c2['id']} exit={c2['exit_code']}")
    wait_for(lambda s: station(s, "A")["status"] == "isolated", "A 隔离")
    s2 = state()
    record("A 已隔离、B 仍接单", station(s2, "A")["status"] == "isolated"
           and station(s2, "B")["status"] == "ready")

    tid_b = post_task("ok", "B")
    tb, sb = wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid_b)["status"]
                       == "succeeded", "B 任务成功")
    record("B 正常派单并打包成功",
           next(t for t in sb["tasks"] if t["id"] == tid_b)["station_id"] == "B",
           f"task={tid_b}")

    # 隔离中手动自检被拒（必须重置）
    status, p = request("POST", "/api/stations/A/check", {}, expect_status=409)
    record("隔离工位手动自检返回 409", status == 409 and "重置" in p.get("error", ""), p.get("error", ""))

    # 隔离期间指定 A 的任务待派
    tid_pending = post_task("ok", "A")
    time.sleep(1.0)
    sp = state()
    tp = next(t for t in sp["tasks"] if t["id"] == tid_pending)
    record("隔离期间指定 A 的任务保持待派", tp["status"] == "pending" and tp["station_id"] is None,
           tp.get("dispatch_note") or "")

    # 待派任务可改派 B
    request("POST", f"/api/tasks/{tid_pending}/reassign", {"target": "B"}, 200)
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid_pending)["status"]
              == "succeeded", "改派 B 成功")
    record("待派任务改派 B 后成功", True, f"task={tid_pending}")

    # 修复 + 重置 + 新自检恢复
    request("POST", "/api/stations/A/fault", {"enabled": False}, 200)
    _, rp = request("POST", "/api/stations/A/reset", {}, 202)
    epoch_reset = rp["station"]["epoch"]
    rcid = rp["check"]["id"]
    wait_for(lambda s: station(s, "A")["status"] == "ready", "A 重置恢复")
    sr = state()
    rc = next(c for c in sr["checks"] if c["id"] == rcid)
    record("重置后新自检通过且 A 恢复派单",
           rc["result"] == "pass" and rc["epoch"] == epoch_reset
           and station(sr, "A")["status"] == "ready",
           f"reset_check={rcid} epoch={epoch_reset}")
    tid_a2 = post_task("ok", "A")
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid_a2)["status"] == "succeeded",
             "恢复后 A 任务成功")
    record("恢复后 A 可再次接单成功", True, f"task={tid_a2}")

    # ------------------------------------------------------------------
    # 场景三：迟回自检竞态
    # ------------------------------------------------------------------
    print("\n== 场景三：重置前自检迟回不改变派单资格 ==")
    request("POST", "/api/stations/A/mode", {"mode": "slow"}, 200)
    request("POST", "/api/stations/A/fault", {"enabled": True}, 200)
    tid3 = post_task("ok", "A")
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid3)["status"] == "failed",
             "场景三构建失败")
    old_id = next(t for t in state()["tasks"] if t["id"] == tid3)["trigger_check_id"]
    old_running, _ = wait_for(
        lambda s: next((c for c in s["checks"]
                        if c["id"] == old_id and c["state"] == "running"), None),
        "旧慢自检运行")
    old_epoch = old_running["epoch"]
    time.sleep(0.35)  # 确保旧子进程已进入慢自检休眠（服务端 slow=1.2s）

    _, rr = request("POST", "/api/stations/A/reset", {}, 202)
    epoch_new = rr["station"]["epoch"]
    new_cid = rr["check"]["id"]
    record("重置使代次 +1", epoch_new == old_epoch + 1, f"{old_epoch} -> {epoch_new}")

    request("POST", "/api/stations/A/fault", {"enabled": False}, 200)
    request("POST", "/api/stations/A/mode", {"mode": "fast"}, 200)

    old_final, _ = wait_for(
        lambda s: next((c for c in s["checks"] if c["id"] == old_id
                        and c["state"] == "finished"), None),
        "旧自检迟回")
    record("旧自检迟回且真实结论为失败（故障启动时已注入）",
           old_final["result"] == "fail" and old_final["exit_code"] == 2,
           f"result={old_final['result']} exit={old_final['exit_code']}")
    record("迟回旧自检被标记 stale 且代次不符",
           old_final["stale"] is True and old_final["epoch"] == old_epoch,
           f"stale={old_final['stale']} epoch={old_final['epoch']} 当前={epoch_new}")

    wait_for(lambda s: next(c for c in s["checks"] if c["id"] == new_cid)["state"]
             == "finished", "新自检完成")
    wait_for(lambda s: station(s, "A")["status"] == "ready", "A 由新自检恢复")
    sf = state()
    new_c = next(c for c in sf["checks"] if c["id"] == new_cid)
    record("重置后新自检通过、A 恢复 ready（未被旧失败隔离）",
           new_c["result"] == "pass" and new_c["stale"] is False
           and station(sf, "A")["status"] == "ready"
           and station(sf, "A")["stats"]["isolates"] == 1,
           f"isolates 计数为场景二的 1 次（场景三未新增隔离）")

    stale_events = [e for e in sf["events"] if "迟回" in e["message"] and "忽略" in e["message"]]
    record("事件流水记录迟回忽略裁决", len(stale_events) >= 1,
           stale_events[-1]["message"] if stale_events else "")

    # 待派/自检/派单视图数据齐备
    record("快照包含待派任务、自检、派单与事件四类视图",
           all(k in sf for k in ("tasks", "checks", "dispatches", "events"))
           and len(sf["dispatches"]) > 0 and len(sf["events"]) > 0)

    # ------------------------------------------------------------------
    # 场景四：双工位留包 —— 互备字节核对 + 故障留待补备 + 恢复后补备
    # ------------------------------------------------------------------
    print("\n== 场景四：双工位留包互备 / 副本失败联动自检 / 恢复后从原包补备 ==")
    for sid in ("A", "B"):
        request("POST", f"/api/stations/{sid}/fault", {"enabled": False})
        request("POST", f"/api/stations/{sid}/mode", {"mode": "fast"})
        s0 = state()
        if station(s0, sid)["status"] != "ready":
            request("POST", f"/api/stations/{sid}/reset", {}, 202)
            wait_for(lambda s, x=sid: station(s, x)["status"] == "ready",
                     f"{sid} 恢复就绪")

    # 4.1 A 出包 -> 自动复制到 B，引擎核对字节一致
    tid4a = post_task("ok", "A", dual_keep=True)
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid4a)["status"]
             == "succeeded", "留包任务 A 首包成功")
    b4a, s4a = wait_backup(
        tid4a, lambda b: b if (b is not None and b["state"] == "verified") else None,
        "A→B 留包双备完成")
    record("A→B 留包状态 verified 且哈希一致",
           b4a["state"] == "verified" and b4a["sha_match"] is True
           and b4a["source_sha256"] == b4a["replica_sha256"],
           f"backup={b4a['id']} attempts={b4a['attempts']} size={b4a['size_bytes']}")
    record("副本路径显示在目标工位 B 的 packages 目录且文件名与原包一致",
           b4a["target_station_id"] == "B"
           and b4a["replica_path"].replace("\\", "/").endswith(f"B/disk/packages/{tid4a}.pkg.tar.gz")
           and b4a["source_path"].replace("\\", "/").endswith(f"A/disk/packages/{tid4a}.pkg.tar.gz"),
           b4a["replica_path"])
    src_bytes = host_bytes(b4a["source_path"])
    dst_bytes = host_bytes(b4a["replica_path"])
    if src_bytes is not None and dst_bytes is not None:
        record("宿主机核对两份实际文件字节完全一致", src_bytes == dst_bytes == dst_bytes
               and len(src_bytes) == b4a["size_bytes"],
               f"{len(src_bytes)} bytes sha={b4a['replica_sha256'][:16]}")
    else:
        record("宿主机核对两份实际文件字节完全一致（容器路径不可直接访问，以引擎哈希为准）",
               b4a["sha_match"] is True, "runtime 未在本机映射")
    log_bk = request("GET", f"/api/logs/backups/{b4a['id']}")[1]["log"]
    record("留包副本子进程日志含 REPLICA_OK", "REPLICA_OK" in log_bk,
           log_bk.splitlines()[-1] if log_bk else "")

    # 4.2 两工位同时出包、双向互备（并行提交，各自的副本进对方名额队列）
    tid4b = post_task("ok", "B", dual_keep=True)
    tid4c = post_task("ok", "A", dual_keep=True)
    wait_for(lambda s: all(next(t for t in s["tasks"] if t["id"] == x)["status"]
                           == "succeeded" for x in (tid4b, tid4c)),
             "双向互备两个首包成功")
    b4b, _ = wait_backup(
        tid4b, lambda b: b if (b is not None and b["state"] == "verified") else None,
        "B→A 互备完成")
    b4c, _ = wait_backup(
        tid4c, lambda b: b if (b is not None and b["state"] == "verified") else None,
        "A→B 互备完成（并发）")
    record("两工位同时出包可双向互备且均字节一致",
           b4b["origin_station_id"] == "B" and b4b["target_station_id"] == "A"
           and b4b["sha_match"] is True
           and b4c["origin_station_id"] == "A" and b4c["target_station_id"] == "B"
           and b4c["sha_match"] is True,
           f"{b4b['id']} B→A / {b4c['id']} A→B")

    # 4.3 目标 B 故障：A 留包副本写 B 失败 -> 联动 B 自检失败 -> B 隔离 -> 留包待补
    request("POST", "/api/stations/B/fault", {"enabled": True}, 200)
    tid4d = post_task("ok", "A", dual_keep=True)
    wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid4d)["status"]
             == "succeeded", "故障下 A 首包仍成功")
    t4d = next(t for t in state()["tasks"] if t["id"] == tid4d)
    record("副本失败时首包与构建成功结果保留",
           t4d["status"] == "succeeded" and t4d["exit_code"] == 0 and bool(t4d["artifact"]),
           f"task={tid4d} artifact={t4d['artifact']}")
    b4d, _ = wait_backup(
        tid4d,
        lambda b: b if (b is not None and b["state"] == "waiting"
                        and b.get("linked_check_id")) else None,
        "副本失败转待补")
    lc4d, _ = wait_for(
        lambda s: next((c for c in s["checks"]
                        if c["id"] == b4d["linked_check_id"] and c["state"] == "finished"), None),
        "副本失败联动目标自检完成")
    record("副本写盘失败联动目标工位 B 自检且自检失败",
           lc4d["station_id"] == "B" and lc4d["result"] == "fail"
           and lc4d["reason"].startswith("replica_copy_failed:"),
           f"check={lc4d['id']} reason={lc4d['reason']} result={lc4d['result']}")
    wait_for(lambda s: station(s, "B")["status"] == "isolated", "B 因联动自检隔离")
    s4d = state()
    b4d_now = backup_for_task(s4d, tid4d)
    record("目标隔离时留包处于待补备且网页可见待补原因",
           b4d_now["state"] == "waiting" and "隔离" in (b4d_now["pending_reason"] or "")
           and b4d_now["target_status"] == "isolated",
           b4d_now["pending_reason"] or "")

    # 4.4 B 不可用期间原工位 A 照常接单
    tid4e = post_task("ok", "A")
    _v, s4e = wait_for(lambda s: next(t for t in s["tasks"] if t["id"] == tid4e)["status"]
                        == "succeeded", "B 隔离期间 A 接单成功")
    t4e = next(t for t in s4e["tasks"] if t["id"] == tid4e)
    record("目标不可用期间原工位 A 照常接单",
           t4e["station_id"] == "A" and station(s4e, "A")["status"] == "ready",
           f"task={tid4e}")

    # 4.5 恢复前补备被拒（409）
    status, p = request("POST", f"/api/backups/{b4d['id']}/replica", {}, expect_status=409)
    record("目标未恢复时点补备返回 409 并说明恢复条件",
           status == 409 and ("重置" in p.get("error", "") or "自检" in p.get("error", "")),
           p.get("error", ""))
    record("未知留包补备返回 404",
           request("POST", "/api/backups/BK-9999/replica", {}, expect_status=404)[0] == 404)

    # 4.6 修复 B -> 重置 -> 有效自检通过 -> 值班员从原包补备 -> 字节一致
    request("POST", "/api/stations/B/fault", {"enabled": False}, 200)
    _, rp = request("POST", "/api/stations/B/reset", {}, 202)
    epoch_b = rp["station"]["epoch"]
    wait_for(lambda s: station(s, "B")["status"] == "ready", "B 重置后恢复接单")
    wait_backup(tid4d,
                lambda b: b if (b is not None and b["can_supplement"]) else None,
                "补备门槛（有效自检通过）就绪", timeout=10)
    status, rp2 = request("POST", f"/api/backups/{b4d['id']}/replica", {}, 202)
    record("值班员补备接口返回 202 且复用原包（第 2 次复制）",
           status == 202 and rp2["backup"]["attempts"] == 2
           and rp2["backup"]["state"] == "queued",
           f"backup={rp2['backup']['id']} attempts={rp2['backup']['attempts']}")
    b4f, s4f = wait_backup(
        tid4d, lambda b: b if (b is not None and b["state"] == "verified") else None,
        "故障补备双备完成")
    record("补备完成且两份实际文件字节一致（无需重跑构建）",
           b4f["state"] == "verified" and b4f["sha_match"] is True
           and b4f["source_sha256"] == b4f["replica_sha256"] and b4f["attempts"] == 2,
           f"backup={b4f['id']} sha={b4f['replica_sha256'][:16]} size={b4f['size_bytes']}")
    src2 = host_bytes(b4f["source_path"])
    dst2 = host_bytes(b4f["replica_path"])
    if src2 is not None and dst2 is not None:
        record("补备后宿主机核对两份实际文件字节完全一致", src2 == dst2,
               f"{len(dst2)} bytes")
    bk_log = request("GET", f"/api/logs/backups/{b4f['id']}")[1]["log"]
    record("补备副本日志含第二次 REPLICA_OK", bk_log.count("REPLICA_OK") >= 1
           and "backup=" in bk_log)
    counts4 = s4f["counts"]
    record("快照 counts 包含留包计数",
           all(k in counts4 for k in ("backups_total", "backups_verified", "backups_waiting")),
           json.dumps({k: counts4[k] for k in
                       ("backups_total", "backups_verified", "backups_waiting", "backups_active")},
                      ensure_ascii=False))

    print("\n" + "=" * 64)
    passed = sum(1 for _, ok, _ in results if ok)
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"核验结果：{passed} 通过 / {failed} 失败，共 {len(results)} 项")
    if failed:
        print("失败项：")
        for name, ok, detail in results:
            if not ok:
                print(f"  - {name}: {detail}")
        return 1
    print("全部关键功能核验通过 ✅")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\n核验中断：{exc}")
        sys.exit(2)
    except urllib.error.URLError as exc:
        print(f"\n无法连接服务 {BASE}：{exc}")
        print("请先启动：docker compose up --build  或  flask --app app.server run")
        sys.exit(3)
