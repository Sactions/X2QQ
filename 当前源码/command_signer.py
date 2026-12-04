#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OneBot 事件签名代理。

协议端（SnowLuma 等）不支持给 HTTP 上报加 HMAC 签名，而 command_server 强制校验
`X-Signature: sha1=<hex>`。本脚本监听协议端的目标端口（默认 3010），收到事件后
按 `command.secret` 计算 HMAC-SHA1，加上签名头，原样转发到 command_server
的真实端口（默认 3011）。

配置（config.json）：

    "command": {
      "enable": true,
      "host": "127.0.0.1",
      "signer_port": 3010,        # 本代理监听（协议端上报到这里）
      "port": 3011,               # command_server 监听（内部）
      "secret": "..."             # 与 command_server 共用；也可用环境变量 X2QQ_COMMAND_SECRET
    }

协议端那边不用改：它仍然 POST 到 `http://127.0.0.1:3010/event`。
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "command_signer.log"

# 与 command_server 的上限保持一致，防止把超大请求转进去
MAX_EVENT_BYTES = 1024 * 1024

log = logging.getLogger("x2qq.signer")


def setup_log() -> None:
    handler = RotatingFileHandler(
        LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))


def get_secret(cmd: dict) -> bytes:
    secret = os.environ.get("X2QQ_COMMAND_SECRET", cmd.get("secret"))
    if not isinstance(secret, str) or not secret.strip():
        return b""
    return secret.encode("utf-8")


class SignerServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], secret: bytes, target_port: int) -> None:
        self.secret = secret
        self.target_port = target_port
        # 复用同一个 HTTP 客户端连接池，省得每次转发都要重新建连接的喵~
        self.client = httpx.Client(timeout=10.0, trust_env=False)
        super().__init__(address, Handler)

    def server_close(self) -> None:
        """关闭服务器时顺手把复用的 HTTP 客户端也关掉喵~"""
        try:
            self.client.close()
        finally:
            super().server_close()


class Handler(BaseHTTPRequestHandler):
    server: SignerServer
    timeout = 10

    def do_POST(self) -> None:  # noqa: N802 - http.server 约定
        if self.path != "/event":
            self.send_error(404)
            return

        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not str(lengths[0]).isdigit():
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

        signature = "sha1=" + hmac.digest(self.server.secret, raw, "sha1").hex()
        try:
            response = self.server.client.post(
                f"http://127.0.0.1:{self.server.target_port}/event",
                content=raw,
                headers={"Content-Type": "application/json", "X-Signature": signature},
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("转发失败（command_server 未启动？）：%s", exc)
            self.send_error(502)
            return

        if response.status_code != 200:
            log.warning("上游返回 HTTP %d：%s", response.status_code, response.text[:120])
            self.send_error(502)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, fmt: str, *args) -> None:  # 静默默认访问日志
        return


def main() -> int:
    setup_log()
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001
        log.error("读取 config.json 失败：%s", exc)
        return 1
    cmd = cfg.get("command") or {}
    if cmd.get("enable") is not True:
        log.info("command.enable 不是 true，签名代理不启动")
        return 0
    secret = get_secret(cmd)
    if not secret:
        log.error("缺少回调密钥，签名代理不启动")
        return 1
    host = str(cmd.get("host") or "127.0.0.1")
    listen_port = int(cmd.get("signer_port") or 3010)
    target_port = int(cmd.get("port") or 3011)
    try:
        server = SignerServer((host, listen_port), secret, target_port)
    except OSError as exc:
        log.error("监听 %s:%d 失败：%s（端口被占用？）", host, listen_port, exc)
        return 1
    log.info("签名代理已启动：%s:%d -> 127.0.0.1:%d", host, listen_port, target_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
