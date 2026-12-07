#!/usr/bin/env python3
"""工位自检子进程（本地子进程，与打包共用工位的一个执行名额）。

自检内容：
  1. 运行环境探针（解释器、平台、工作目录）
  2. 慢自检模拟：按 --duration 休眠，制造“迟回”窗口
  3. 磁盘写探针：真实写临时文件 -> fsync -> 读回比对 -> 删除
     --disk-fault 时写探针指向 /dev/full，得到真实写失败

退出码：0 自检通过；2 自检失败（工位写盘/环境异常）。
"""
from __future__ import annotations

import argparse
import os
import platform
import sys
import time
import uuid


def log(msg: str) -> None:
    print(f"[check {time.strftime('%H:%M:%S')} pid={os.getpid()}] {msg}", flush=True)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Workstation self-check worker")
    p.add_argument("--station-id", required=True)
    p.add_argument("--check-id", required=True)
    p.add_argument("--reason", default="manual")
    p.add_argument("--workdir", required=True)
    p.add_argument("--disk-dir", required=True)
    p.add_argument("--duration", type=float, default=1.0, help="慢自检休眠秒数")
    p.add_argument("--disk-fault", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    started = time.time()
    os.makedirs(args.workdir, exist_ok=True)
    probe_dir = os.path.join(args.disk_dir, "probe")
    os.makedirs(probe_dir, exist_ok=True)

    log(f"自检启动 station={args.station_id} check={args.check_id} "
        f"reason={args.reason} duration={args.duration:.2f}s disk_fault={args.disk_fault}")
    log(f"  环境探针：python={platform.python_version()} platform={platform.platform()}")
    log(f"  工作目录：{os.getcwd()}")

    # 慢自检：先做一段耗时等待，再执行关键写探针。
    # 这样在“重置作废旧自检”的竞态演示中，旧自检的失败结论会迟于重置返回。
    if args.duration > 0:
        log(f"  慢自检阶段：等待 {args.duration:.2f}s（模拟自检耗时长）...")
        time.sleep(max(0.0, args.duration))

    log("  磁盘写探针：写入 4KiB 随机数据并读回校验 ...")
    probe_name = f"probe-{args.check_id}-{uuid.uuid4().hex[:8]}.tmp"

    if args.disk_fault:
        target = "/dev/full"
        log("  [故障注入] 写探针目标重定向到 /dev/full（模拟工位写盘故障）")
        try:
            with open(target, "wb") as f:
                f.write(os.urandom(4096))
                f.flush()
                os.fsync(f.fileno())
            log("  [异常] /dev/full 写入竟然成功，探针判定失败")
            return 2
        except OSError as exc:
            log(f"  磁盘写探针失败：{type(exc).__name__}: {exc}")
            print(f"OSError: [disk-check-fault] {exc!r}", file=sys.stderr, flush=True)
            log(f"CHECK_FAIL station={args.station_id} check={args.check_id} "
                f"cost={time.time()-started:.2f}s")
            return 2

    probe_path = os.path.join(probe_dir, probe_name)
    payload = os.urandom(4096)
    try:
        with open(probe_path, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        with open(probe_path, "rb") as f:
            read_back = f.read()
        if read_back != payload:
            log("  磁盘写探针失败：读回数据与写入不一致")
            return 2
        os.remove(probe_path)
        log(f"  磁盘写探针通过：{probe_name} 写入/读回一致（4096 bytes），已清理")
    except OSError as exc:
        log(f"  磁盘写探针失败：{type(exc).__name__}: {exc}")
        print(f"OSError: {exc!r}", file=sys.stderr, flush=True)
        log(f"CHECK_FAIL station={args.station_id} check={args.check_id} "
            f"cost={time.time()-started:.2f}s")
        return 2

    log("  执行名额探针：本子进程即占用工位唯一执行名额，运行正常")
    log(f"CHECK_PASS station={args.station_id} check={args.check_id} "
        f"cost={time.time()-started:.2f}s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"[check] 未捕获异常: {type(exc).__name__}: {exc!r}", file=sys.stderr)
        sys.exit(2)
