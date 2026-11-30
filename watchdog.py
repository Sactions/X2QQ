#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X2QQ 看门狗：检查监控进程是否存活，挂了就重新拉起。

由 Windows 计划任务每分钟调用一次（pythonw 运行，无窗口）。
日志写 watchdog.log（超过 2MB 自动轮转）。
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "watchdog.log"
MONITOR_SCRIPT = "x_to_qq_monitor.py"
COMMAND_SCRIPT = "command_server.py"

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


def running_pids(script_name: str) -> list[int]:
    """用 CIM 查命令行里含脚本名的 pythonw 进程。"""
    ps = (
        "$p = Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" "
        f"| Where-Object {{ $_.CommandLine -like '*{script_name}*' }} "
        "| Select-Object -ExpandProperty ProcessId; "
        "if ($p) { $p }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = proc.stdout.decode("utf-8", "replace")
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception as exc:  # noqa: BLE001
        log.warning("查询进程失败：%s", exc)
        return []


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
        log.warning("检测到 %s 不在运行，已重新拉起（%s）", script_name, pythonw)
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("拉起 %s 失败：%s", script_name, exc)
        return False


def main() -> int:
    setup_log()
    targets = [MONITOR_SCRIPT]
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8-sig"))
        if (cfg.get("command") or {}).get("enable"):
            targets.append(COMMAND_SCRIPT)
    except Exception:  # noqa: BLE001
        pass
    started = 0
    for script in targets:
        pids = running_pids(script)
        if pids:
            log.debug("%s 正常（PID %s）", script, pids)
        elif start_script(script):
            started += 1
    return 0 if started >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
