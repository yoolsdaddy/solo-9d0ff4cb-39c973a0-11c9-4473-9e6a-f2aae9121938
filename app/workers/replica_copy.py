#!/usr/bin/env python3
"""双工位留包：跨工位副本复制子进程（由目标工位执行名额内的工作线程启动）。

职责：把原工位已出包的 ``<task-id>.pkg.tar.gz`` 复制到目标工位的
``disk/packages/`` 目录，作为“双工位留包”的副本。

与打包/自检完全同构：
  * 它是目标工位 JobQueue 中的一个 ``copy`` 作业，与该工位的打包、自检
    共用唯一执行名额（由引擎串行调度）；
  * 是否注入写盘故障由目标工位的故障开关在“子进程启动前”解析，
    ``--disk-fault`` 时把副本写入重定向到内核设备 /dev/full，得到真实
    OSError(ENOSPC)，退出码 2；
  * 正常复制采用“同目录临时文件 + os.replace 原子落盘”，并自行计算
    源/副本 sha256 写入日志；引擎在子进程结束后还会独立重读两份实际
    文件做字节级核对，本脚本的哈希只用于日志观测，不是完成依据。

退出码：
  exit 0  副本已落盘且脚本侧哈希一致（最终以引擎字节核对为准）
  exit 2  副本写盘失败（含故障注入 / 源文件缺失等 IO 异常）
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import time


def log(msg: str) -> None:
    print(f"[replica {time.strftime('%H:%M:%S')} pid={os.getpid()}] {msg}", flush=True)


def sha256_file(path: str) -> tuple[str, int] | None:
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


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Dual-station package replica copy worker")
    p.add_argument("--backup-id", required=True, help="留包记录 BK-xxxx")
    p.add_argument("--task-id", required=True, help="构建任务 T-xxxx（原包同名）")
    p.add_argument("--source", required=True, help="原工位首包绝对路径")
    p.add_argument("--dest", required=True, help="目标工位副本期望绝对路径")
    p.add_argument("--workdir", required=True, help="目标工位运行/暂存目录")
    p.add_argument("--disk-fault", action="store_true", help="注入目标工位写盘故障")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    started = time.time()
    os.makedirs(args.workdir, exist_ok=True)
    dest_dir = os.path.dirname(args.dest)
    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)

    log(f"留包副本复制启动 backup={args.backup_id} task={args.task_id} "
        f"disk_fault={args.disk_fault}")
    log(f"  原包：{args.source}")
    log(f"  副本目标：{args.dest}")

    src_info = sha256_file(args.source)
    if src_info is None:
        log(f"  [留包失败] 原包不可读：{args.source}")
        log(f"REPLICA_FAIL_SOURCE backup={args.backup_id} task={args.task_id} "
            f"cost={time.time() - started:.2f}s")
        return 2
    src_sha, src_size = src_info
    log(f"  原包校验：{src_size} bytes sha256:{src_sha[:16]}")

    if args.disk_fault:
        # 与打包/自检的故障注入一致：把“副本最终写入”重定向到 /dev/full，
        # copyfile 会把原包真实字节写进去并收到内核返回的 ENOSPC。
        log("  [故障注入] 目标工位磁盘写异常：副本写入被重定向到 /dev/full")
        try:
            shutil.copyfile(args.source, "/dev/full")
        except OSError as exc:
            log(f"  [副本写盘失败] 写入目标磁盘报错：{type(exc).__name__}: {exc}")
            print(f"OSError: [replica-disk-fault] {exc!r}", file=sys.stderr, flush=True)
            log(f"REPLICA_FAIL_DISK backup={args.backup_id} task={args.task_id} "
                f"cost={time.time() - started:.2f}s")
            return 2
        log("  [副本写盘失败] /dev/full 写入未报错，判定注入环境异常")
        return 2

    tmp_dest = f"{args.dest}.tmp-{os.getpid()}"
    try:
        log("  复制原包字节到目标工位暂存文件 ...")
        shutil.copyfile(args.source, tmp_dest)
        # 落盘后读回核对一次（引擎还会再独立核对两份文件）
        dst_info = sha256_file(tmp_dest)
        if dst_info is None:
            raise OSError("副本暂存文件写入后不可读")
        dst_sha, dst_size = dst_info
        if dst_sha != src_sha or dst_size != src_size:
            log(f"  [字节不一致] 暂存副本 sha={dst_sha[:16]} size={dst_size} "
                f"与原包 sha={src_sha[:16]} size={src_size} 不符")
            try:
                os.remove(tmp_dest)
            except OSError:
                pass
            log(f"REPLICA_FAIL_VERIFY backup={args.backup_id} task={args.task_id} "
                f"cost={time.time() - started:.2f}s")
            return 2
        os.replace(tmp_dest, args.dest)
        log(f"  副本已原子落盘：{args.dest} ({dst_size} bytes, sha256:{dst_sha[:16]})")
        log(f"REPLICA_OK backup={args.backup_id} task={args.task_id} "
            f"dest={args.dest} sha256={dst_sha} cost={time.time() - started:.2f}s")
        return 0
    except OSError as exc:
        log(f"  [副本写盘失败] {type(exc).__name__}: {exc}")
        print(f"OSError: {exc!r}", file=sys.stderr, flush=True)
        try:
            if os.path.exists(tmp_dest):
                os.remove(tmp_dest)
        except OSError:
            pass
        log(f"REPLICA_FAIL_DISK backup={args.backup_id} task={args.task_id} "
            f"cost={time.time() - started:.2f}s")
        return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - 子进程需把异常转成非零退出码
        print(f"[replica] 未捕获异常: {type(exc).__name__}: {exc!r}", file=sys.stderr)
        sys.exit(2)
