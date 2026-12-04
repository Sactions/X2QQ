#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键开关翻译（不用手改 JSON、不用重启监控）

改动的是 config.json 里的 `translate.enable`：
监控进程每轮（默认 60 秒，见 poll_interval_seconds）会重读一次这个开关，
所以改完等下一轮就生效。

用法（在项目目录下）：
    python translate_toggle.py status   # 看当前是开还是关（默认）
    python translate_toggle.py off      # 关闭翻译，只发原文
    python translate_toggle.py on       # 开启翻译
    python translate_toggle.py toggle   # 在开/关之间切换

关掉翻译后：不再调用 Ollama、不再加载 sakura 模型，CPU/显存都省下来；
推送内容变成「原文 + 时间 + 原文链接」，其余（图片、视频、引用块）不受影响。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


def _resolve_backup_dir() -> Path:
    """优先写入项目根目录的 备份/<日期>/配置备份，懒人包平铺目录则回退 _backup 喵~"""
    project_backup = BASE_DIR.parent / "备份"
    if project_backup.is_dir():
        return project_backup / time.strftime("%Y%m%d") / "配置备份"
    return BASE_DIR / "_backup"


def load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def save_config(data: dict) -> None:
    """原子写回，并把改动前的磁盘版本稳稳备份好喵~"""
    backup_dir = _resolve_backup_dir()
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        old_raw = CONFIG_PATH.read_text(encoding="utf-8-sig")
    except OSError:
        old_raw = ""
    if old_raw:
        backup = backup_dir / f"config-{time.strftime('%Y%m%d-%H%M%S')}-before-translate-toggle.json"
        backup.write_text(old_raw, encoding="utf-8")
        print(f"（原配置已备份到 {backup.name}）")
    tmp = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description="开关 X→QQ 推送的翻译功能")
    parser.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["status", "on", "off", "toggle"],
        help="status（默认）/ on / off / toggle",
    )
    args = parser.parse_args()

    if not CONFIG_PATH.exists():
        print(f"[FAIL] 找不到 {CONFIG_PATH}")
        return 1
    try:
        data = load_config()
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 读取 config.json 失败：{type(exc).__name__}: {exc}")
        return 1

    translate = data.setdefault("translate", {})
    current = bool(translate.get("enable"))
    mode = str(translate.get("provider") or "ollama")
    model = str(translate.get("model") or "sakura")

    if args.action == "status":
        print(f"翻译当前：{'开启' if current else '关闭'}")
        print(f"  提供方：{mode}　模型：{model}")
        print(f"  配置文件：{CONFIG_PATH}")
        return 0

    want = (not current) if args.action == "toggle" else (args.action == "on")
    if want == current:
        print(f"翻译已经是「{'开启' if current else '关闭'}」，无需改动。")
        return 0

    translate["enable"] = want
    save_config(data)
    print(f"翻译已{'开启' if want else '关闭'}。")
    try:
        interval = int(data.get("poll_interval_seconds") or 60)
    except (TypeError, ValueError):
        interval = 60
    print(f"监控进程会在下一轮（约 {interval} 秒内）自动生效，不需要重启。")
    if want:
        print(f"提示：需要本机 {mode} 服务在跑（{translate.get('endpoint') or '默认地址'}），否则会自动退回只发原文。")
    else:
        print("提示：之后推送只发原文；图片、视频、引用块不受影响。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
