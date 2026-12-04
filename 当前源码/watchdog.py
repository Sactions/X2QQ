#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X2QQ 看门狗：检查监控进程是否存活，挂了就重新拉起。

由 Windows 计划任务每分钟调用一次（pythonw 运行，无窗口）。
日志写 watchdog.log（超过 2MB 自动轮转）。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "watchdog.log"
MONITOR_SCRIPT = "x_to_qq_monitor.py"
COMMAND_SCRIPT = "command_server.py"
SIGNER_SCRIPT = "command_signer.py"
PROCESS_QUERY_TIMEOUT_SECONDS = 10

log = logging.getLogger("x2qq.watchdog")


def setup_log() -> None:
    handler = RotatingFileHandler(
        LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def console_pythonw() -> str:
    """优先用 pythonw_path.txt 记录的路径，否则从当前解释器推导。"""
    try:
        path = (BASE_DIR / "pythonw_path.txt").read_text(encoding="utf-8").strip()
        if path and Path(path).exists():
            return path
    except Exception:  # noqa: BLE001
        pass
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return str(exe)
    alt = exe.with_name("pythonw.exe")
    return str(alt if alt.exists() else exe)


def running_pids(script_name: str) -> list[int] | None:
    """用 CIM 查询 python / pythonw 进程。查询失败返回 None。"""
    ps = (
        "$ErrorActionPreference = 'Stop'; "
        "$p = Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
        f"| Where-Object {{ $_.CommandLine -like '*{script_name}*' }} "
        "| Select-Object -ExpandProperty ProcessId; "
        "if ($p) { $p }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            check=True,
            timeout=PROCESS_QUERY_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = proc.stdout.decode("utf-8", "replace")
        # 排除自己：调用方的命令行里可能带着脚本名（例如 python -c "...x_to_qq_monitor.py..."），
        # 不排除就会把自己当成「已经在跑」，从而永远不去拉起真正的进程。
        me = os.getpid()
        pids = [int(value) for value in out.split()]
        return [pid for pid in pids if pid != me]
    except subprocess.TimeoutExpired:
        log.warning("查询进程超时（%d 秒）", PROCESS_QUERY_TIMEOUT_SECONDS)
    except subprocess.CalledProcessError as exc:
        log.warning("查询进程失败：PowerShell 退出码 %d", exc.returncode)
    except (OSError, ValueError) as exc:
        log.warning("查询进程失败：%s", exc)
    return None  # None = 状态未知；调用方不能当成「没在跑」去启动新实例


def start_script(script_name: str) -> bool:
    pythonw = console_pythonw()
    if not (BASE_DIR / script_name).exists():
        log.error("脚本不存在，无法拉起：%s", script_name)
        return False
    try:
        subprocess.Popen(
            [pythonw, str(BASE_DIR / script_name)],
            cwd=str(BASE_DIR),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("拉起 %s 失败：%s", script_name, exc)
        return False

    # 2026-12-02 修复：Popen 成功不代表真跑起来了（端口占用 / config 坏 /
    # monitor.lock 被占都会让进程秒退）。以前无条件记「已拉起」，于是每分钟
    # 拉起一次、秒退一次，日志刷屏还看不出原因。这里 2 秒后复查一次。
    time.sleep(2.0)
    again = running_pids(script_name)
    if again is None:
        log.warning("%s 已尝试拉起，但复查时进程查询失败，状态未知（%s）", script_name, pythonw)
        return False
    if again:
        log.warning("检测到 %s 不在运行，已重新拉起（PID %s，%s）", script_name, again, pythonw)
        return True
    log.error(
        "%s 拉起后立即退出（2 秒内查不到进程），请检查 config.json 是否合法、"
        "端口是否被占用、monitor.lock 是否残留",
        script_name,
    )
    return False


def main() -> int:
    setup_log()
    targets = [MONITOR_SCRIPT]
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8-sig"))
        if (cfg.get("command") or {}).get("enable"):
            # 先起 command_server（内部端口），再起签名代理（协议端目标端口）
            targets.append(COMMAND_SCRIPT)
            targets.append(SIGNER_SCRIPT)
    except Exception:  # noqa: BLE001
        pass
    started = 0
    for script in targets:
        pids = running_pids(script)
        if pids is None:
            # 查询失败时绝不能再启动一个：两个实例会共享 pending 导致重复推送
            log.warning("%s 进程状态未知（查询失败），本轮跳过，避免拉起重复实例", script)
            continue
        if pids:
            log.debug("%s 正常（PID %s）", script, pids)
        elif start_script(script):
            started += 1
    if started:
        log.info("本轮拉起 %d 个进程", started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
