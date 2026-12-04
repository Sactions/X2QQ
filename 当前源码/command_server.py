#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X2QQ QQ 指令服务：接收 OneBot 11 事件上报，处理 /状态、/翻译 等指令。

配置（config.json）：
  "command": {
    "enable": true,
    "host": "127.0.0.1",
    "signer_port": 3010,
    "port": 3011,
    "secret": "",
    "admins": [123456789],
    "reply_group": false
  }

在协议端（SnowLuma 等）的 OneBot 11 配置里加一个「HTTP 上报 / HTTP 客户端」，
地址填 http://127.0.0.1:3010/event，客户端 Token 与 command.secret 保持一致。
也可通过 X2QQ_COMMAND_SECRET 环境变量提供密钥（优先于 command.secret）。
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List

import httpx

from onebot import send_message

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
MONITOR_LOG = BASE_DIR / "monitor.log"
LOG_PATH = BASE_DIR / "command.log"
MAX_EVENT_BYTES = 2 * 1024 * 1024
EVENT_SIGNATURE = re.compile(r"sha1=[0-9a-f]{40}")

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
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict):
        raise ValueError("config.json 顶层必须是 JSON 对象")
    return cfg


def get_command_secret(cmd: Dict[str, Any]) -> bytes:
    secret = os.environ.get("X2QQ_COMMAND_SECRET", cmd.get("secret"))
    if not isinstance(secret, str) or not secret.strip():
        return b""
    try:
        return secret.encode("utf-8")
    except UnicodeEncodeError:
        return b""


_CONFIG_LOCK = threading.Lock()


def _resolve_backup_dir() -> Path:
    """优先写入项目根目录的 备份/<日期>/配置备份，独立运行目录则回退到 _backup。"""
    project_backup = BASE_DIR.parent / "备份"
    if project_backup.is_dir():
        return project_backup / time.strftime("%Y%m%d") / "配置备份"
    return BASE_DIR / "_backup"


def save_config(cfg: Dict[str, Any]) -> None:
    """加锁原子写回 config.json，并把改动前的版本留存到配置备份目录。"""
    with _CONFIG_LOCK:
        backup_dir = _resolve_backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            old_raw = CONFIG_PATH.read_text(encoding="utf-8-sig")
        except OSError:
            old_raw = ""
        if old_raw:
            backup = backup_dir / f"config-{time.strftime('%Y%m%d-%H%M%S')}-before-command.json"
            backup.write_text(old_raw, encoding="utf-8")
        tmp = CONFIG_PATH.with_name(
            f"{CONFIG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, CONFIG_PATH)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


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

    # 轮询间隔（jitter 配成 null 时原实现会 TypeError，整条 /状态 直接失败）
    try:
        jitter = int(float(cfg.get("poll_jitter_ratio", 0.15)) * 100)
    except (TypeError, ValueError):
        jitter = 15
    lines.append(f"轮询：{cfg.get('poll_interval_seconds', 60)} 秒（±{jitter}%）")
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
    # dry_run：只记日志、不发消息，用于评测和排错
    if (cfg.get("command") or {}).get("dry_run", False):
        log.info("dry_run：本应回复 %r", text[:200])
        return
    base = str(cfg.get("napcat_http_url") or "").rstrip("/")
    if not base:
        log.warning("napcat_http_url 未配置，无法回复")
        return
    token = str(cfg.get("napcat_token") or "")
    mtype = event.get("message_type")
    if mtype == "private":
        target_id = event.get("user_id")
    elif mtype == "group":
        if not (cfg.get("command") or {}).get("reply_group", False):
            log.info("群消息指令已处理，但 reply_group=false，不回复群里")
            return
        target_id = event.get("group_id")
    else:
        return
    if not isinstance(target_id, (int, str)):
        log.warning("缺少指令回复的接收目标")
        return
    try:
        with httpx.Client(timeout=15.0, trust_env=False) as client:
            send_message(client, base, token, mtype, target_id, text)
    except Exception as exc:  # noqa: BLE001
        log.warning("回复失败：%s", exc)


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
    cmd_cfg = cfg.get("command")
    if not isinstance(cmd_cfg, dict) or cmd_cfg.get("enable") is not True:
        return
    # 默认只处理私聊指令，群消息一律丢弃（可用 allow_group_commands 放开）；
    # 日志用 debug，避免把群里的活动写进 command.log。
    if event.get("message_type") == "group" and not cmd_cfg.get("allow_group_commands", False):
        log.debug("忽略群消息（只处理私聊指令）")
        return
    if not is_admin(cfg, user_id):
        log.debug("忽略非管理员消息（user_id=%s）", user_id)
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


class CommandHTTPServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], event_secret: bytes) -> None:
        self.event_secret = event_secret
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: CommandHTTPServer
    timeout = 10

    def do_POST(self) -> None:  # noqa: N802 - http.server 约定
        if self.path != "/event":
            self.send_error(404)
            return

        signatures = self.headers.get_all("X-Signature") or []
        if (
            not self.server.event_secret
            or len(signatures) != 1
            or not EVENT_SIGNATURE.fullmatch(signatures[0])
        ):
            self.send_error(403)
            return

        lengths = self.headers.get_all("Content-Length") or []
        if (
            self.headers.get("Transfer-Encoding")
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
        ):
            self.send_error(400)
            return
        length = int(lengths[0])
        if not length or length > MAX_EVENT_BYTES:
            self.send_error(413 if length else 400)
            return

        try:
            raw = self.rfile.read(length)
        except TimeoutError:
            self.send_error(408)
            return
        if len(raw) != length:
            self.send_error(400)
            return
        # OneBot 以原始请求体签名，重新序列化 JSON 会改变字节。
        expected = "sha1=" + hmac.digest(self.server.event_secret, raw, "sha1").hex()
        if not hmac.compare_digest(expected, signatures[0]):
            self.send_error(403)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')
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
    cmd = cfg.get("command")
    if not isinstance(cmd, dict) or cmd.get("enable") is not True:
        log.info("command.enable 不是 true，指令服务不启动")
        return 0
    event_secret = get_command_secret(cmd)
    if not event_secret:
        log.error("缺少回调密钥，请配置 command.secret 或 X2QQ_COMMAND_SECRET，指令服务不启动")
        return 1
    admins = cmd.get("admins") or []
    if not admins:
        log.warning("command.admins 为空：任何人的指令都会被忽略，请先在 config.json 里填管理员 QQ")
    host = str(cmd.get("host") or "127.0.0.1")
    # 默认监听内部端口 3011，避免与签名代理默认端口 3010 撞车喵~
    port = int(cmd.get("port") or 3011)
    try:
        server = CommandHTTPServer((host, port), event_secret)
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
