#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只把最新推文推送到「测试用账号」（config 里标了 "test_only": true 的接收者）。

用途：验证 cookie / 翻译 / 配图 / 协议端是否正常，但**不打扰其他人**。

特点
----
* 其他私聊和群都收不到，只有测试账号收到
* 不改变博主的正式基线（`users.last_tweet_id` 不动），不影响常驻监控的节奏
* 发出的帖会写进 `deliveries` 台账，常驻监控不会重复推同一条
* 默认带译文和配图，格式与正式推送完全一致

用法（在项目目录下）
------------------
    python test_push.py                     # 每位博主最新 1 条
    python test_push.py --count 3           # 每位博主最新 3 条
    python test_push.py --username openai
    python test_push.py --no-translate      # 不翻译，发得快
    python test_push.py --list              # 只看会发给谁、发哪些博主，不发送

退出码：0 = 全部发送成功；1 = 有失败或配置不对。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

# 同时兼容 GitHub 分层（debug\工具\）与懒人包平铺（直接放在当前源码\）两种布局喵~
def _resolve_dirs() -> tuple[Path, Path]:
    here = Path(__file__).resolve().parent
    if (here / "x_to_qq_monitor.py").exists():
        return here, here / "本地数据" / "测试记录"
    root = here.parents[1] if len(here.parents) >= 2 else here
    return root / "当前源码", root / "本地数据" / "测试记录"


PROJECT_DIR, TEST_LOG_DIR = _resolve_dirs()
sys.path.insert(0, str(PROJECT_DIR))

import httpx  # noqa: E402

import x_to_qq_monitor as m  # noqa: E402

# ---- 测试记录写到 本地数据\测试记录\，不混入 monitor.log ----
TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
TEST_LOG_PATH = TEST_LOG_DIR / f"test_push-{time.strftime('%Y%m%d-%H%M%S')}.log"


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


def test_targets_of(cfg: dict) -> list:
    return [spec for spec in cfg["_targets"] if spec.get("test_only")]


def names_for(targets: list, override: str) -> list:
    names: list = []
    if override:
        clean = override.strip().lstrip("@").strip()
        return [clean] if clean else []
    for spec in targets:
        for name in spec["usernames"]:
            if name not in names:
                names.append(name)
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description="只把最新推文发给测试账号（不打扰其他人）")
    parser.add_argument("--count", type=int, default=1, help="每位博主发几条最新推文（默认 1）")
    parser.add_argument("--username", default="", help="只测某一位博主（不含 @）")
    parser.add_argument("--no-translate", action="store_true", help="不翻译，只发原文")
    parser.add_argument("--list", action="store_true", help="只显示会发给谁、发哪些博主，不发送")
    parser.add_argument("--dry-run", action="store_true", help="构建消息但只打印，不真的发送")
    parser.add_argument(
        "--group",
        type=int,
        default=0,
        help="发到指定群号（测试 @ 必须用它；不给则仍只发 test_only 账号）",
    )
    parser.add_argument(
        "--mention",
        type=int,
        action="append",
        default=[],
        help="测试 @ 某个群成员 QQ（可重复，最多 3 个）。必须同时给 --group",
    )
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    try:
        cfg = m.load_config()
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 读取 config.json 失败：{type(exc).__name__}: {exc}")
        return 1

    if args.mention and not args.group:
        print("[FAIL] @ 只能在群里生效（协议端拒绝私聊 at 段），请同时指定 --group <群号>")
        return 1
    if len(args.mention) > m.MENTION_MAX_PER_MESSAGE:
        print(f"[FAIL] 一次最多 @ {m.MENTION_MAX_PER_MESSAGE} 个人")
        return 1

    targets = test_targets_of(cfg)
    if args.group:
        matched = [s for s in cfg["_targets"] if s["type"] == "group" and s["id"] == args.group]
        if matched:
            targets = matched
        else:
            if not args.username:
                print(f"[FAIL] 群 {args.group} 不在 config 里，请用 --username 指定要测的博主")
                return 1
            targets = [
                m._spec(
                    "group",
                    args.group,
                    [args.username.strip().lstrip("@")],
                    True,
                    True,
                    note="临时测试群（未写入 config）",
                )
            ]
    elif not targets:
        print("[FAIL] config.json 里没有任何标了 \"test_only\": true 的接收者。")
        print("       请在对应 target 里加一行：\"test_only\": true")
        return 1

    names = names_for(targets, args.username)
    if not names:
        print("[FAIL] 没有可测试的博主")
        return 1

    label = "、".join(spec["key"] + (f"（{spec['note']}）" if spec.get("note") else "") for spec in targets)
    print("=" * 66)
    print(" 测试推送")
    print(f" 只发给：{label}")
    print(f" 博主  ：{', '.join('@' + n for n in names)}")
    print(f" 条数  ：每博主最新 {max(1, args.count)} 条")
    print(f" 翻译  ：{'关闭' if args.no_translate else '开启（与正式推送一致）'}")
    print(f" 群内@ ：{'、'.join(str(q) for q in args.mention) if args.mention else '不 @'}")
    print("=" * 66)
    if args.list:
        print("（--list 模式，不发送）")
        return 0

    conn = m.init_db()
    translator = None
    if not args.no_translate and (cfg.get("translate") or {}).get("enable"):
        try:
            from translator import Translator

            translator = Translator(cfg["translate"])
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 翻译初始化失败，按原文发送：{exc}")

    count = max(1, int(args.count))
    proxy = cfg.get("proxy_url") or None
    mode = cfg.get("_x_auth_mode") or m.resolve_auth_mode(cfg)
    x_headers = {}
    if mode == "api":
        x_headers = {"Authorization": f"Bearer {cfg['x_bearer_token']}"}

    failed = 0
    sent = 0
    try:
        with (
            httpx.Client(headers=x_headers, proxy=proxy, timeout=20.0, trust_env=False) as x_client,
            httpx.Client(timeout=15.0, trust_env=False) as qq_client,
            httpx.Client(
                headers={"User-Agent": m.MEDIA_UA, "Referer": m.MEDIA_REFERER},
                proxy=proxy,
                timeout=30.0,
                trust_env=False,
            ) as media_client,
        ):
            bot_user_id = None
            if args.mention and not args.dry_run:
                try:
                    bot_user_id = str(m.probe_protocol_side(qq_client, cfg)["user_id"])
                except (httpx.HTTPError, ValueError) as exc:
                    print(f"[FAIL] 无法确认发信账号：{type(exc).__name__}")
                    return 1
            fetcher = m.build_fetcher(cfg, x_client)
            for name in names:
                user = fetcher.resolve(conn, name)
                try:
                    payload = fetcher.fetch(user, None, True, True, max(count * 3, 5))
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    print(f"[FAIL] @{name} 抓取失败：{type(exc).__name__}: {exc}")
                    continue
                if payload.get("_user"):
                    user.update(payload["_user"])
                    fetcher.save_user(conn, user)
                tweets = payload.get("data") or []
                if not tweets:
                    print(f"[WARN] @{name} 没有可发的原创推文")
                    continue
                media_map = m.build_media_map(payload)
                chosen = tweets[-count:]
                for tweet in chosen:
                    # 补抓引用原帖（与正式推送保持一致，否则测试看不到引用块）
                    qref = next(
                        (r for r in (tweet.get("referenced_tweets") or []) if r.get("type") == "quoted"),
                        None,
                    )
                    if qref and hasattr(fetcher, "fetch_tweet"):
                        try:
                            info = fetcher.fetch_tweet(qref.get("id"))
                        except Exception:  # noqa: BLE001
                            info = None
                        if info:
                            tweet["quoted"] = info
                    translation = None
                    if translator is not None:
                        try:
                            translation = translator.maybe_translate(tweet.get("text", ""))
                        except Exception as exc:  # noqa: BLE001
                            print(f"[WARN] @{name} 翻译失败，按原文发：{exc}")
                    # 测试用的 @ 直接构造 (成员QQ, 博主key) 对，绕开 config 规则，
                    # 专门验证「协议端到底认不认 @」这条链路。
                    mention_pairs = []
                    if args.mention:
                        blogger = m.mention_blogger_key(user)
                        mention_pairs = [(qq, blogger) for qq in args.mention]
                    for spec in targets:
                        try:
                            segments = m.build_segments(
                                user,
                                tweet,
                                media_map,
                                x_client,
                                {},
                                media_client=media_client,
                                translation=translation,
                                translate_prefix=((cfg.get("translate") or {}).get("prefix") or "【译】"),
                                cfg=cfg,
                                mention_pairs=mention_pairs,
                            )
                            if args.dry_run:
                                print(f"\n--- [DRY-RUN] @{name} {tweet['id']} -> {spec['key']} ---")
                                for seg in segments:
                                    if seg["type"] == "text":
                                        print(seg["data"]["text"])
                                    elif seg["type"] == "at":
                                        print(f"[AT] {seg['data']['qq']}")
                                    elif seg["type"] == "video":
                                        print(f"[视频] base64 {len(seg['data']['file']) / 1048576:.1f} MB")
                                    elif seg["type"] == "image":
                                        f = seg["data"]["file"]
                                        if f.startswith("base64://"):
                                            print(f"[图片] base64 {len(f) / 1048576:.1f} MB")
                                        else:
                                            print(f"[图片] 直传 URL {f[:70]}")
                                sent += 1
                                continue
                            m.send_with_video_policy(
                                qq_client, cfg, spec, segments,
                                mention_pairs=mention_pairs, bot_user_id=bot_user_id,
                            )
                            m.record_delivery(conn, tweet["id"], spec["key"], m.now_iso())
                            sent += 1
                            print(f"[ OK ] @{name} {tweet['id']} -> {spec['key']}")
                            time.sleep(m.SEND_GAP_SECONDS)
                        except Exception as exc:  # noqa: BLE001
                            failed += 1
                            print(f"[FAIL] @{name} {tweet['id']} -> {spec['key']}：{type(exc).__name__}: {exc}")
    finally:
        if translator is not None and getattr(translator, "unload_after_round", False):
            try:
                translator.release()
            except Exception:  # noqa: BLE001
                pass
        if translator is not None and hasattr(translator, "close"):
            try:
                translator.close()
            except Exception:  # noqa: BLE001
                pass
        conn.close()

    print()
    print(f"结果：成功 {sent} 条，失败 {failed} 条。")
    return 0 if failed == 0 and sent > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
