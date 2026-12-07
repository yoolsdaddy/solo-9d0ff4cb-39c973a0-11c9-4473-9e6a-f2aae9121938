#!/usr/bin/env python3
"""CI 打包样例子进程（由工位执行名额内的工作线程通过 subprocess 启动）。

行为约定（供编排引擎按退出码判定）：
  exit 0  打包成功，产物写入工位“磁盘”目录
  exit 3  提交的是“会失败的打包样例”——样例自身缺陷（缺必需字段/校验不过）
  exit 2  工位写盘失败（--disk-fault 注入，向 /dev/full 写入真实失败）

本脚本只使用标准库，可被 `python -I` 隔离运行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import time


def log(msg: str) -> None:
    print(f"[build {time.strftime('%H:%M:%S')} pid={os.getpid()}] {msg}", flush=True)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="CI packaging sample worker")
    p.add_argument("--task-id", required=True)
    p.add_argument("--sample", choices=["ok", "fail"], required=True)
    p.add_argument("--workdir", required=True, help="工位运行/暂存目录")
    p.add_argument("--disk-dir", required=True, help="工位模拟磁盘目录")
    p.add_argument("--step-delay", type=float, default=0.05)
    p.add_argument("--disk-fault", action="store_true", help="注入工位写盘故障")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    started = time.time()
    os.makedirs(args.workdir, exist_ok=True)
    disk_packages = os.path.join(args.disk_dir, "packages")
    os.makedirs(disk_packages, exist_ok=True)
    stage = os.path.join(args.workdir, f"stage-{args.task_id}")
    os.makedirs(stage, exist_ok=True)

    log(f"打包子进程启动 task={args.task_id} sample={args.sample} "
        f"disk_fault={args.disk_fault}")

    # ---- 打包前置步骤（真实文件操作 + 小幅延时，便于观察串行名额） ----
    steps = ["解析构建清单", "收集源码与依赖", "生成构建产物", "打包并写入工位磁盘"]
    for idx, name in enumerate(steps[:-1], start=1):
        log(f"  步骤 {idx}/4：{name} ...")
        time.sleep(max(0.0, args.step_delay))

    # ---- 准备暂存产物 ----
    with open(os.path.join(stage, "app.py"), "w", encoding="utf-8") as f:
        f.write("# demo CI package entrypoint\nprint('package ok')\n")
    with open(os.path.join(stage, "README.txt"), "w", encoding="utf-8") as f:
        f.write(f"demo package for task {args.task_id}\n")

    if args.sample == "fail":
        # 会失败的打包样例：清单缺少必需的 entrypoint 字段，包校验不通过。
        with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "broken-demo", "version": "0.0.0"}, f, ensure_ascii=False)
        log("  步骤 4/4：打包前校验 manifest.json ...")
        time.sleep(max(0.0, args.step_delay))
        log("  [样例缺陷] 包校验失败：manifest.json 缺少必需字段 entrypoint")
        log("  [样例缺陷] files 清单与实际产物不一致，打包中止（这是样例本身的问题）")
        log(f"BUILD_FAIL_SAMPLE task={args.task_id} cost={time.time()-started:.2f}s")
        return 3

    # 正常样例：完整清单
    manifest = {
        "name": "demo-package",
        "version": "1.0.0",
        "entrypoint": "app.py",
        "task": args.task_id,
    }
    with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    log("  步骤 4/4：打包并写入工位磁盘 ...")
    time.sleep(max(0.0, args.step_delay))

    staged_tar = os.path.join(args.workdir, f"{args.task_id}.pkg.tar.gz")
    with tarfile.open(staged_tar, "w:gz") as tar:
        for name in sorted(os.listdir(stage)):
            tar.add(os.path.join(stage, name), arcname=name)

    artifact = os.path.join(disk_packages, f"{args.task_id}.pkg.tar.gz")

    if args.disk_fault:
        # 模拟工位写盘失败：把最终落盘目标指向 /dev/full。
        # 这是内核提供的真实写失败设备，copyfile 会收到真实 OSError(ENOSPC)，
        # 子进程以 exit 2 退出，编排层据此判定“工位写盘故障”。
        log("  [故障注入] 工位磁盘写探针异常：最终写入被重定向到 /dev/full")
        try:
            shutil.copyfile(staged_tar, "/dev/full")
        except OSError as exc:
            log(f"  [工位写盘失败] 写入磁盘报错：{type(exc).__name__}: {exc}")
            print(f"OSError: [disk-write-fault] {exc!r}", file=sys.stderr, flush=True)
            log(f"BUILD_FAIL_DISK task={args.task_id} cost={time.time()-started:.2f}s")
            return 2
        # /dev/full 理论上不可能写成功，走到这里说明环境异常
        log("  [工位写盘失败] /dev/full 写入未报错，判定注入环境异常")
        return 2

    try:
        shutil.copyfile(staged_tar, artifact)
        with open(artifact, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:16]
        size = os.path.getsize(artifact)
        log(f"  产物已落盘：{artifact} ({size} bytes, sha256:{digest})")
        log(f"BUILD_OK task={args.task_id} artifact={artifact} cost={time.time()-started:.2f}s")
        return 0
    except OSError as exc:
        log(f"  [工位写盘失败] 正常写入也失败：{type(exc).__name__}: {exc}")
        print(f"OSError: {exc!r}", file=sys.stderr, flush=True)
        log(f"BUILD_FAIL_DISK task={args.task_id} cost={time.time()-started:.2f}s")
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - 子进程需要把任何异常转成非零退出码
        print(f"[build] 未捕获异常: {type(exc).__name__}: {exc!r}", file=sys.stderr)
        sys.exit(2)
