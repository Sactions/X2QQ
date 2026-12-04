#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X Cookie 体检小工具（不发送任何 QQ 消息）

用途：把从浏览器复制来的 auth_token / ct0 填进 config.json 之后，
先跑这个脚本确认「cookie 还能用、能抓到推文」，再去启动监控。

用法（在项目目录下）：
    python x_cookie_check.py                 # 验证 config.json 里监控的全部博主
    python x_cookie_check.py --username xxx  # 只验证某一个博主
    python x_cookie_check.py --dump 3        # 额外打印每人最新 3 条推文，确认解析正确

退出码：0 = 全部通过；1 = 有失败项。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

# 同时兼容 GitHub 分层（debug\工具\）与懒人包平铺两种布局喵~
def _resolve_dirs() -> tuple[Path, Path]:
    here = Path(__file__).resolve().parent
    if (here / "x_cookie_source.py").exists():
        return here, here / "本地数据" / "测试记录"
    root = here.parents[1] if len(here.parents) >= 2 else here
    return root / "当前源码", root / "本地数据" / "测试记录"


PROJECT_DIR, TEST_LOG_DIR = _resolve_dirs()
sys.path.insert(0, str(PROJECT_DIR))

# ---- 测试记录写到 本地数据\测试记录\，不混入 monitor.log ----
TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
TEST_LOG_PATH = TEST_LOG_DIR / f"x_cookie_check-{time.strftime('%Y%m%d-%H%M%S')}.log"


class _Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for stream in self.streams:
            try:
                stream.write(data)
            except Exception:
                pass

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except Exception:
                pass

    def reconfigure(self, **kwargs):
        for stream in self.streams:
            try:
                stream.reconfigure(**kwargs)
            except Exception:
                pass


_test_file = TEST_LOG_PATH.open("w", encoding="utf-8")
sys.stdout = _Tee(sys.stdout, _test_file)
sys.stderr = _Tee(sys.stderr, _test_file)

for _handler in list(logging.root.handlers):
    logging.root.removeHandler(_handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)


def load_cfg(path: Path) -> dict:
    # utf-8-sig：兼容记事本另存的 BOM
    with path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def usernames_of(cfg: dict, override: list[str] | None) -> list[str]:
    if override:
        return [n.strip().lstrip("@") for n in override if n.strip()]
    names: list[str] = []
    for item in cfg.get("targets") or []:
        for name in item.get("usernames") or []:
            clean = str(name or "").strip().lstrip("@")
            if clean and clean not in names:
                names.append(clean)
    for name in cfg.get("x_usernames") or []:
        clean = str(name or "").strip().lstrip("@")
        if clean and clean not in names:
            names.append(clean)
    return names


def mask(value: str) -> str:
    text = str(value or "")
    if len(text) <= 12:
        return "（过长或为空）" if not text else text[:4] + "…"
    return f"{text[:6]}…{text[-4:]}（{len(text)} 字符）"


def fmt_local(iso_text: str) -> str:
    """把 UTC ISO 时间转成本机时区显示（这台机器就是北京时间）。"""
    text = str(iso_text or "").strip()
    if not text:
        return "时间未知"
    try:
        from datetime import datetime

        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


def main() -> int:
    parser = argparse.ArgumentParser(description="验证 X cookie 是否可用（免费，不发 QQ 消息）")
    parser.add_argument("--config", default=str(PROJECT_DIR / "config.json"))
    parser.add_argument("--username", action="append", help="只验证指定博主，可重复")
    parser.add_argument("--dump", type=int, default=0, help="每人打印最新 N 条推文")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    cfg_path = Path(args.config)
    print("=" * 72)
    print(" X Cookie 体检")
    print(f" 配置：{cfg_path}")
    print("=" * 72)

    if not cfg_path.exists():
        print(f"[FAIL] 找不到配置文件：{cfg_path}")
        return 1
    cfg = load_cfg(cfg_path)

    try:
        from x_cookie_source import CookieFetcher, configured_cookies, gallery_dl_version, validate_cookie
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 无法加载 x_cookie_source.py：{type(exc).__name__}: {exc}")
        return 1

    version = gallery_dl_version()
    if version:
        print(f"[ OK ] gallery-dl {version}")
    else:
        print("[FAIL] 未安装 gallery-dl：python -m pip install -r requirements.txt")
        return 1

    raw = configured_cookies(cfg)
    try:
        cookies = validate_cookie(raw)
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    for name, value in cookies.items():
        print(f"[ OK ] x_cookies.{name} = {mask(value)}")

    mode = str(cfg.get("x_auth_mode") or "cookie").strip().lower()
    if mode != "cookie":
        print(f"[WARN] config.json 里 x_auth_mode = {mode!r}，监控会走 API 方案；本工具仍按 cookie 验证")

    names = usernames_of(cfg, args.username)
    if not names:
        print("[FAIL] 配置里没有任何要监控的博主")
        return 1

    try:
        fetcher = CookieFetcher(cfg)
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 初始化 cookie 抓取失败：{type(exc).__name__}: {exc}")
        return 1

    print(f"\n开始抓取 {len(names)} 位博主（每人最多 {fetcher.max_tweets} 条）……\n")
    failed = 0
    for name in names:
        user = {"username": name, "user_id": None, "display_name": name, "last_tweet_id": None}
        try:
            payload = fetcher.fetch(user, None, True, True, 8)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[FAIL] @{name}：{type(exc).__name__}: {exc}")
            continue
        tweets = payload.get("data") or []
        who = (payload.get("_user") or {}).get("display_name") or name
        if not tweets:
            print(f"[WARN] @{name}（{who}）：抓取成功，但没有可读的原创推文")
            continue
        media_count = len(payload.get("includes", {}).get("media") or [])
        newest = tweets[-1]
        print(
            f"[ OK ] @{name}（{who}）：{len(tweets)} 条，配图 {media_count} 张，"
            f"最新 id={newest['id']}"
        )
        if args.dump > 0:
            for tweet in tweets[-args.dump:]:
                text = (tweet.get("text") or "").replace("\n", " ")
                if len(text) > 70:
                    text = text[:70] + "…"
                pics = len(tweet.get("attachments", {}).get("media_keys") or [])
                print(f"        {fmt_local(tweet['created_at'])}  {text}  [图 {pics}]")

    print()
    if failed:
        print(f"结果：{len(names) - failed}/{len(names)} 位博主通过，{failed} 位失败。")
        print("常见原因：cookie 过期（重新登录 x.com 再复制）、代理未开、被 X 限流。")
        return 1
    print("结果：全部通过。cookie 可用，可以启动监控了。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
