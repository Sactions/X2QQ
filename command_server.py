#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X2QQ QQ 指令服务：接收 OneBot 11 事件上报，处理 /状态、/翻译 等指令。

配置（config.json）：
  "command": {
    "enable": true,
    "host": "127.0.0.1",
    "port": 3010,
    "admins": [123456789],
    "reply_group": false
  }

在协议端（SnowLuma 等）的 OneBot 11 配置里加一个「HTTP 上报 / HTTP 客户端」，
地址填 http://127.0.0.1:3010/event 即可。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List

import httpx

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
MONITOR_LOG = BASE_DIR / "monitor.log"
LOG_PATH = BASE_DIR / "command.log"

log = logging.getLogger("x2qq.command")

HELP_TEXT = """【X2QQ 指令】
/状态  查看运行状态
/翻译 开  开启翻译
/翻译 关  关闭翻译
/帮助  显示本帮助
（翻译开关下一轮生效，不用重启）"""


def setup_log() -> None:
    handler = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# 配置读写
# ---------------------------------------------------------------------------
def load_config() -> Dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))


def save_config(cfg: Dict[str, Any]) -> None:
    backup_dir = BASE_DIR / "_backup"
    backup_dir.mkdir(exist_ok=True)
    backup = backup_dir / f"config-{time.strftime('%Y%m%d-%H%M%S')}-before-command.json"
    backup.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def is_admin(cfg: Dict[str, Any], user_id: Any) -> bool:
    admins: List[int] = []
    for item in (cfg.get("command") or {}).get("admins") or []:
        try:
            admins.append(int(item))
        except (TypeError, ValueError):
            continue
    try:
        return int(user_id) in admins
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# 状态收集
# ---------------------------------------------------------------------------
def collect_status(cfg: Dict[str, Any]) -> str:
    lines = ["【X2QQ 状态】"]

    # 监控进程（以 monitor.log 是否最近更新为准）
    try:
        age = time.time() - MONITOR_LOG.stat().st_mtime
        if age < 180:
            lines.append(f"监控进程：运行中（日志 {age:.0f} 秒前更新）")
        else:
            lines.append(f"监控进程：疑似停止（日志已 {age / 60:.0f} 分钟未更新）")
    except Exception:  # noqa: BLE001
        lines.append("监控进程：状态未知（没有 monitor.log）")

    # 待投递
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            pending = conn.execute("SELECT COUNT(*) FROM pending").fetchone()[0]
        finally:
            conn.close()
        lines.append(f"待投递：{pending} 条")
    except Exception:  # noqa: BLE001
        lines.append("待投递：无法读取 state.db")

    # 翻译开关
    tr = cfg.get("translate") or {}
    lines.append(f"翻译：{'开启' if tr.get('enable') else '关闭'}"
                 + (f"（{tr.get('provider') or 'ollama'} / {tr.get('model') or 'sakura'}）" if tr.get("enable") else ""))

    # 博主 / 接收者
    try:
        targets = cfg.get("targets") or []
        names = sorted({n for t in targets for n in (t.get("usernames") or [])})
        lines.append(f"订阅：{len(names)} 位博主 / {len(targets)} 个接收者")
    except Exception:  # noqa: BLE001
        pass

    # 轮询间隔
    lines.append(f"轮询：{cfg.get('poll_interval_seconds', 60)} 秒（±{int(float(cfg.get('poll_jitter_ratio', 0.15)) * 100)}%）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 指令处理
# ---------------------------------------------------------------------------
def handle_command(text: str, cfg: Dict[str, Any]) -> str:
    t = text.strip()
    low = t.lower()

    if low in ("/状态", "/status", "状态"):
        return collect_status(cfg)
    if low in ("/帮助", "/help", "help", "帮助"):
        return HELP_TEXT

    if low.startswith("/翻译") or low.startswith("/translate"):
        parts = t.split(maxsplit=1)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        tr = cfg.setdefault("translate", {})
        current = bool(tr.get("enable"))
        if arg in ("", "状态", "status"):
            return f"翻译当前：{'开启' if current else '关闭'}（/翻译 开 或 /翻译 关）"
        if arg in ("开", "on", "enable", "1", "true"):
            want = True
        elif arg in ("关", "off", "disable", "0", "false"):
            want = False
        else:
            return "用法：/翻译 开 或 /翻译 关"
        if want == current:
            return f"翻译已经是「{'开启' if current else '关闭'}」，无需改动。"
        tr["enable"] = want
        save_config(cfg)
        return f"翻译已{'开启' if want else '关闭'}，下一轮（约 1 分钟）生效，无需重启。"

    return "未知指令，发 /帮助 看可用指令。"


# ---------------------------------------------------------------------------
# 回复
# ---------------------------------------------------------------------------
def send_reply(cfg: Dict[str, Any], event: Dict[str, Any], text: str) -> None:
    base = str(cfg.get("napcat_http_url") or "").rstrip("/")
    if not base:
        log.warning("napcat_http_url 未配置，无法回复")
        return
    token = str(cfg.get("napcat_token") or "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    mtype = event.get("message_type")
    if mtype == "private":
        action = "send_private_msg"
        payload = {"user_id": event.get("user_id"), "message": text}
    elif mtype == "group":
        if not (cfg.get("command") or {}).get("reply_group", False):
            log.info("群消息指令已处理，但 reply_group=false，不回复群里")
            return
        action = "send_group_msg"
        payload = {"group_id": event.get("group_id"), "message": text}
    else:
        return
    try:
        with httpx.Client(timeout=15.0, trust_env=False) as client:
            resp = client.post(f"{base}/{action}", json=payload, headers=headers)
        if resp.status_code != 200:
            log.warning("回复失败：HTTP %s %s", resp.status_code, resp.text[:120])
    except Exception as exc:  # noqa: BLE001
        log.warning("回复异常：%s", exc)


# ---------------------------------------------------------------------------
# HTTP 接收
# ---------------------------------------------------------------------------
def extract_text(message: Any) -> str:
    if isinstance(message, str):
        return message.strip()
    parts: List[str] = []
    for seg in message or []:
        if isinstance(seg, dict) and seg.get("type") == "text":
            parts.append(str((seg.get("data") or {}).get("text") or ""))
    return "".join(parts).strip()


def process_event(raw: bytes) -> None:
    try:
        event = json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(event, dict) or event.get("post_type") != "message":
        return
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001
        log.warning("读取 config 失败：%s", exc)
        return
    user_id = event.get("user_id")
    cmd_cfg = cfg.get("command") or {}
    # 默认只处理私聊指令：群消息一律忽略，防止大群里有人随意触发
    if event.get("message_type") == "group" and not cmd_cfg.get("allow_group_commands", False):
        log.info("忽略群消息指令（allow_group_commands=false）")
        return
    if not is_admin(cfg, user_id):
        log.info("忽略非管理员消息（user_id=%s）", user_id)
        return
    text = extract_text(event.get("message"))
    if not text:
        return
    log.info("收到指令：%r（来自 %s）", text[:60], user_id)
    try:
        reply = handle_command(text, cfg)
    except Exception as exc:  # noqa: BLE001
        log.exception("处理指令失败")
        reply = f"指令执行出错：{exc}"
    if reply:
        send_reply(cfg, event, reply)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server 约定
        if not self.path.startswith("/event"):
            self.send_response(404)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
        if raw:
            threading.Thread(target=process_event, args=(raw,), daemon=True).start()

    def log_message(self, fmt: str, *args: Any) -> None:  # 静默默认访问日志
        return


def main() -> int:
    setup_log()
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001
        log.error("读取 config.json 失败：%s", exc)
        return 1
    cmd = cfg.get("command") or {}
    if not cmd.get("enable"):
        log.info("command.enable 不是 true，指令服务不启动")
        return 0
    admins = cmd.get("admins") or []
    if not admins:
        log.warning("command.admins 为空：任何人的指令都会被忽略，请先在 config.json 里填管理员 QQ")
    host = str(cmd.get("host") or "127.0.0.1")
    port = int(cmd.get("port") or 3010)
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        log.error("监听 %s:%d 失败：%s（端口被占用？）", host, port, exc)
        return 1
    log.info("指令服务已启动：http://%s:%d/event（管理员：%s）", host, port, admins)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
