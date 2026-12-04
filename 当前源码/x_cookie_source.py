#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X 抓取：Cookie 方案（基于 gallery-dl 的 GraphQL 实现）

设计目标
--------
本模块把「用浏览器 cookie 抓 X」的结果**伪装成 X API v2 的响应结构**，
这样 x_to_qq_monitor.py 里的过滤、翻译、投递、去重逻辑一行都不用改。

为什么不用 X API v2
-------------------
v2 按「读帖」计费（约 $0.005/条），长期监控 5 位博主每月开销可观。
Cookie 方案走 x.com 网页端同一套 GraphQL 接口，登录态由浏览器的
`auth_token` + `ct0` 两个 cookie 提供，不产生 API 费用。

为什么依赖 gallery-dl
--------------------
X 的网页端接口在 2024 年后加了两道门槛：
  1. `x-client-transaction-id` 头（由网页 JS 里的动画数据算出来）
  2. queryId 会随前端发版变化
gallery-dl 长期维护这两块（extractor/twitter.py + x_client_transaction），
直接用它的 CLI 比自己逆向稳定得多。升级 `pip install -U gallery-dl`
即可跟进 X 的变动。

需要的配置（config.json）
------------------------
    "x_auth_mode": "cookie",
    "x_cookies": {"auth_token": "...", "ct0": "..."}

可选：
    "x_cookie_max_tweets": 40      # 每轮每位博主最多取多少条（翻页上限）
    "x_cookie_image_size": "large" # 配图尺寸：orig / large / medium / small
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import sys

import httpx
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import state_store

BASE_DIR = Path(__file__).resolve().parent

log = logging.getLogger("x2qq.xcookie")

# 必须的两个 cookie：auth_token 是登录态，ct0 是 CSRF token
COOKIE_NAMES = ("auth_token", "ct0")
# 只把图片发给 QQ，视频/动图交给文字里的链接
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}
# 视频（gallery-dl 会给出最高码率的 mp4 直链）
VIDEO_EXTS = {"mp4", "m4v", "webm", "mov"}
# 单次调用 gallery-dl 的超时（秒）
GDL_TIMEOUT = 120
GDL_CATCHUP_LIMIT = 1280
# X 单页最多返回多少条（GraphQL 的 count 参数）
GDL_PAGE_SIZE = 50


class XCookieError(RuntimeError):
    """Cookie 抓取失败（网络、依赖、解析等）。"""


class XCookieInvalid(XCookieError):
    """Cookie 失效或权限不足：需要用户重新复制 auth_token / ct0。"""


class XCookieRateLimited(XCookieError):
    """X 返回 429：短时间请求过多，等下一轮即可。"""


class XCookieOutdated(XCookieError):
    """gallery-dl 版本跟不上 X 前端改版（queryId/端点 404）。

    这不是 cookie 的问题，升级 gallery-dl 即可恢复。
    """


# 网络/代理层失败的特征：gallery-dl 会把连接失败包装成 NotFoundError 之类的业务错误，
# 必须先认出来，否则会误判成「gallery-dl 过期」并触发无意义的升级 + 重启。
NET_ERROR_MARKERS = (
    "ProxyError",
    "WinError 10061",
    "WinError 10060",
    "WinError 10054",
    "10061",
    "Connection refused",
    "ConnectionRefused",
    "ConnectionError",
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "timed out",
    "SSLError",
    "SSL:",
    "Failed to establish a new connection",
    "getaddrinfo failed",
    "Name or service not known",
    "RemoteDisconnected",
    "ConnectionResetError",
)


def _looks_network_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker.lower() in low for marker in NET_ERROR_MARKERS)


class XNetworkError(httpx.TransportError):
    """代理/网络层失败（不是 gallery-dl 版本问题）。

    继承 httpx.TransportError，上层会把它当「连接类失败」处理：
    计入连接失败计时、按 1.5 小时阈值告警，**不会**触发 gallery-dl 升级和重启。
    """


def normalize_cookie(value: Any) -> str:
    text = str(value or "").strip()
    # 用户从 DevTools 复制时容易带上引号或多余空白
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text


def configured_cookies(cfg: Dict[str, Any]) -> Dict[str, Any]:
    raw = cfg.get("x_cookies")
    cookies = raw if isinstance(raw, dict) else {}
    return {
        name: os.environ.get(env_name) or cookies.get(name)
        for name, env_name in (("auth_token", "X2QQ_X_AUTH_TOKEN"), ("ct0", "X2QQ_X_CT0"))
    }


def validate_cookie(raw: Any) -> Dict[str, str]:
    """校验并清洗 config 里的 x_cookies。"""
    if not isinstance(raw, dict):
        raise ValueError(
            'cookie 模式需要在 config.json 里配置 "x_cookies": '
            '{"auth_token": "...", "ct0": "..."}'
        )
    out: Dict[str, str] = {}
    for name in COOKIE_NAMES:
        value = normalize_cookie(raw.get(name))
        if not value or "替换" in value or "填入" in value:
            raise ValueError(
                f"x_cookies.{name} 为空或仍是占位符：请从浏览器 x.com 的 cookie 里复制 {name}"
            )
        out[name] = value
    return out


def _python_exe() -> str:
    """pythonw.exe 启动时，子进程必须换成有控制台的 python.exe 才能拿到 stdout。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        console = exe.with_name("python.exe")
        if console.exists():
            return str(console)
    return str(exe)


def _clean_env() -> Dict[str, str]:
    """线程环境里清掉代理变量，代理只由 config 的 proxy_url 决定。"""
    env = dict(os.environ)
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
        "X2QQ_X_AUTH_TOKEN", "X2QQ_X_CT0",
    ):
        env.pop(name, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def gallery_dl_version() -> Optional[str]:
    """返回已安装的 gallery-dl 版本；未安装返回 None。"""
    try:
        from importlib.metadata import version  # noqa: PLC0415 - 延迟导入，未安装时不影响主程序
        return version("gallery-dl")
    except Exception:  # noqa: BLE001
        return None


class CookieFetcher:
    """用 cookie + gallery-dl 抓取某位博主的最新推文。"""

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.cookies = validate_cookie(configured_cookies(cfg))
        self.proxy = str(cfg.get("proxy_url") or "").strip() or None
        # 每轮每位博主最多取多少条：默认 20（正好一页 GraphQL 请求），
        # 太小会漏帖，太大会翻页、成倍增加请求量并触发 429 限流。
        raw_limit = cfg.get("x_cookie_max_tweets")
        if raw_limit is None:
            raw_limit = min(int(cfg.get("max_results_per_poll") or 20), 20)
        try:
            self.max_tweets = max(5, int(raw_limit))
        except (TypeError, ValueError):
            self.max_tweets = 20
        self.image_size = str(cfg.get("x_cookie_image_size") or "large").strip()
        if not gallery_dl_version():
            raise XCookieError(
                "cookie 模式需要 gallery-dl：请在项目目录执行 "
                "python -m pip install -r requirements.txt"
            )

    # -- 与 API 模式对齐的接口 ------------------------------------------------
    def resolve(self, conn: sqlite3.Connection, username: str) -> Dict[str, Any]:
        """查本地缓存。cookie 模式不需要 user_id，第一次抓取时从 author 补全。"""
        clean = str(username or "").strip().lstrip("@").strip()
        return state_store.get_user(conn, clean) or {
            "username": clean,
            "user_id": None,
            "display_name": clean,
            "last_tweet_id": None,
        }

    def save_user(self, conn: sqlite3.Connection, user: Dict[str, Any]) -> None:
        """把从 timeline 里解析出的 author 信息写回 users 表（缓存 user_id/昵称）。"""
        state_store.save_user(conn, user)

    def fetch(
        self,
        user: Dict[str, Any],
        since_id: Optional[str],
        exclude_retweets: bool,
        exclude_replies: bool,
        max_results: int = 40,
        include_all: bool = False,
    ) -> Dict[str, Any]:
        """抓取一位博主的最新推文，返回等价于 X API v2 的 payload。

        include_all=True：同时抓原创和 with_replies 两个时间线并合并，且不过滤
        转推/回复 —— 用于「某博主的任何动态都要推送」的场景。

        since_id / exclude_* 由上层再过滤一次（这里只负责尽量少取，
        gallery-dl 的 UserOriginalsTimeline 本身就不含转推和回复）。
        """
        limit = max(5, min(int(max_results or self.max_tweets), self.max_tweets))
        if not include_all:
            return self._fetch_timeline(user, "tweets", limit, since_id)

        # include_all：原创时间线 + 含回复时间线都要（某博主的「任何动态」都推）
        merged: Optional[Dict[str, Any]] = None
        merged_map: Dict[str, Dict[str, Any]] = {}
        merged_media: Dict[str, Dict[str, Any]] = {}
        owner_user: Optional[Dict[str, Any]] = None
        for suffix in ("tweets", "with_replies"):
            try:
                payload = self._fetch_timeline(user, suffix, limit, since_id, include_all=True)
            except Exception as exc:  # noqa: BLE001
                if suffix == "tweets":
                    raise
                log.warning("@%s 抓 with_replies 失败（只推送原创）：%s", user["username"], str(exc)[:100])
                continue
            if suffix == "tweets" and payload.get("_user"):
                # 原创时间线的作者一定是博主本人；with_replies 首条可能是别人，
                # 不能拿它的 _user 去更新 / 缓存（否则会把博主 id 写成别人的）
                owner_user = payload["_user"]
            for tweet in payload.get("data") or []:
                merged_map[str(tweet["id"])] = tweet
            for media in (payload.get("includes") or {}).get("media") or []:
                merged_media[str(media["media_key"])] = media
            merged = payload
        if merged is None:
            merged = {"data": [], "includes": {"media": []}}
        merged["data"] = sorted(merged_map.values(), key=lambda tw: int(tw["id"]))
        merged["includes"] = {"media": list(merged_media.values())}
        merged["_fetched"] = len(merged["data"])
        merged["_limit_reached"] = len(merged["data"]) >= limit
        if owner_user:
            # 关键：博主信息优先用原创时间线的作者，避免被 with_replies 里的别人覆盖
            merged["_user"] = owner_user
        return merged

    def _fetch_timeline(
        self,
        user: Dict[str, Any],
        suffix: str,
        limit: int,
        since_id: Optional[str],
        include_all: bool = False,
    ) -> Dict[str, Any]:
        # gallery-dl 从时间线头部取帖。限制取满且没有遇到旧游标时，
        # 扩大窗口直到覆盖缺口，避免拿到最新一页就把游标跨过旧的新帖。
        cursor = int(since_id) if since_id else None
        # with_replies 时间线可能夹杂大量对话上下文，补抓上限收紧为 160，避免把超时拉爆喵~
        ceiling = max(limit, 160 if suffix == "with_replies" else GDL_CATCHUP_LIMIT)
        username = user["username"]
        url = self._url_for(user, suffix)
        while True:
            messages = self._run_gallery_dl(username, url, limit, include_all=include_all)
            payload = self._to_payload(user, messages, limit)
            tweets = payload["data"]
            if cursor is None or not payload["_limit_reached"]:
                return payload
            # 本页一条比游标更新的帖都没有，说明根本没有新动态，别白费劲翻倍抓了喵！
            if not any(int(tweet["id"]) > cursor for tweet in tweets):
                return payload
            if any(
                int(tweet["id"]) <= cursor
                for tweet in tweets
                if suffix != "with_replies" or tweet.get("author", "").lower() == username.lower()
            ):
                return payload
            if limit == ceiling:
                raise XCookieError(f"@{username} 补抓达到 {ceiling} 条仍未覆盖缺口，保留原游标")
            limit = min(limit * 2, ceiling)

    def fetch_tweet(self, tweet_id: str) -> Optional[Dict[str, Any]]:
        """按 id 抓单条推文（渲染「引用块」用）。

        timeline 里只有被引用推文的 id，没有正文和作者，所以要用
        `https://x.com/i/status/<id>` 单独取一次（不需要知道作者名）。
        失败返回 None（引用块就不渲染了），不抛异常、不阻塞推送。
        """
        tid = str(tweet_id or "").strip()
        if not tid.isdigit():
            return None
        try:
            messages = self._run_gallery_dl(f"tweet:{tid}", f"https://x.com/i/status/{tid}", 1)
        except Exception as exc:  # noqa: BLE001 - 引用抓不到不该影响主流程
            log.warning("抓引用推文 %s 失败：%s", tid, str(exc)[:140])
            return None
        tdata = None
        images: List[str] = []
        videos: List[str] = []
        for item in messages:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            if item[0] == 2 and isinstance(item[1], dict):
                tdata = item[1]
            elif item[0] == 3 and len(item) >= 3 and isinstance(item[2], dict):
                ext = str(item[2].get("extension") or "").lower()
                if not item[1]:
                    continue
                if ext in IMAGE_EXTS:
                    images.append(str(item[1]))
                elif ext in VIDEO_EXTS:
                    videos.append(str(item[1]))
        if not tdata:
            return None
        author = tdata.get("author") or {}
        return {
            "id": str(tdata.get("tweet_id") or tid),
            "author": str(author.get("name") or ""),
            "author_nick": str(author.get("nick") or author.get("name") or ""),
            "text": str(tdata.get("content") or ""),
            "images": images[:8],
            "videos": videos[:2],
        }

    @staticmethod
    def _url_for(user: Dict[str, Any], suffix: str = "tweets") -> str:
        """有缓存 user_id 时用 `id:` 形式，绕开按用户名解析。

        X 的两个端点配额不一样（2026-11 实测）：
          UserByScreenName  150 次 / 15 分钟
          UserByRestId      500 次 / 15 分钟
        所以只要 state.db 里已有 user_id（首次抓取后就会有），就走后者，
        单位时间能盯的博主数量大约翻三倍。

        suffix: "tweets"（原创时间线）或 "with_replies"（含回复）。
        """
        uid = str(user.get("user_id") or "").strip()
        if uid.isdigit():
            return f"https://x.com/id:{uid}/{suffix}"
        return f"https://x.com/{user['username']}/{suffix}"

    # -- 内部实现 ------------------------------------------------------------
    def _gdl_config(self, include_all: bool = False) -> Dict[str, Any]:
        twitter: Dict[str, Any] = {
            "cookies": self.cookies,
            # 纯文字推文也要（默认只保留带媒体的推文）
            "text-tweets": True,
            # 引用推文要保留（用户口径：原创 + 引用都推）
            "quoted": True,
            "quoted-expand": False,
            # 置顶帖通常是旧帖，跳过
            "pinned": False,
            # include_all=True 时把转推/回复也取回来（用于「某博主全部动态」场景）
            "retweets": bool(include_all),
            "replies": bool(include_all),
            "articles": False,
            "videos": True,      # 视频推文也要，交给上层用 yt-dlp/直链下载
            "previews": False,
            "size": self.image_size,
            "limit": GDL_PAGE_SIZE,
            "unique": True,
        }
        conf: Dict[str, Any] = {"extractor": {"twitter": twitter}}
        if self.proxy:
            conf["extractor"]["proxy"] = self.proxy
        return conf

    def _run_gallery_dl(
        self, username: str, url: str, limit: int, include_all: bool = False
    ) -> List[Any]:
        # Cookie 通过子进程 stdin 传入，不放进命令行或临时文件。
        conf = json.dumps(self._gdl_config(include_all)).encode("ascii")
        loader = (
            "import json, sys; from gallery_dl import config, main; "
            "config.setg('extractor', json.load(sys.stdin)['extractor']); raise SystemExit(main())"
        )
        cmd = [
            _python_exe(), "-c", loader,
            "--config-ignore",
            "-j",                    # 输出 JSON
            "-s",                    # 只提取，不下载
            "--post-range", f"1-{limit}",
            url,
        ]
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                input=conf,
                capture_output=True,
                timeout=GDL_TIMEOUT,
                env=_clean_env(),
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise XCookieError(
                f"gallery-dl 抓取 @{username} 超时（>{GDL_TIMEOUT}s）"
            ) from exc
        except OSError as exc:
            raise XCookieError(f"无法启动 gallery-dl：{exc}") from exc

        out = proc.stdout.decode("utf-8", errors="replace").strip()
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if not out:
            raise XCookieError(
                f"gallery-dl 没有输出（exit={proc.returncode}）：{err[-400:] or '无 stderr'}"
            )
        try:
            messages = json.loads(out)
        except json.JSONDecodeError as exc:
            raise XCookieError(
                f"gallery-dl 输出不是合法 JSON：{exc}；stderr={err[-300:]}"
            ) from exc
        if not isinstance(messages, list):
            raise XCookieError(f"gallery-dl 返回了意外的结构：{type(messages).__name__}")
        self._raise_for_errors(messages, username, err)
        if proc.returncode:
            raise XCookieError(f"gallery-dl 未正常完成（exit={proc.returncode}），保留原游标")
        return messages

    @staticmethod
    def _raise_for_errors(messages: List[Any], username: str, stderr_hint: str = "") -> None:
        hint = ""
        if stderr_hint:
            tail = [line for line in stderr_hint.splitlines() if line.strip()][-3:]
            hint = "；gallery-dl 日志：" + " | ".join(tail)

        # ---- 先认网络/代理错误 ----
        # 代理没起时 gallery-dl 会把连接失败包装成 NotFoundError
        # ("Requested user could not be found")，若不先看 stderr，
        # 就会被误判成「gallery-dl 版本过期」，进而误报告警 + 无意义升级 + 重启。
        net_text = stderr_hint or ""
        for item in messages:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and item[0] == -1 and isinstance(item[1], dict):
                net_text += " " + str(item[1].get("error") or "") + " " + str(item[1].get("message") or "")
        if _looks_network_error(net_text):
            detail = ""
            if stderr_hint:
                lines = [ln for ln in stderr_hint.splitlines() if ln.strip()]
                detail = " | ".join(lines[-2:])
            raise XNetworkError(
                f"@{username}：无法连接 X（代理或网络问题），不是 gallery-dl 版本问题"
                + (f"：{detail[:200]}" if detail else "")
            )

        for item in messages:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            if item[0] != -1 or not isinstance(item[1], dict):
                continue
            error = str(item[1].get("error") or "")
            message = str(item[1].get("message") or "")
            text = f"{error} {message}".strip()
            lowered = text.lower()
            # X 对「cookie 无效 / 未登录」有时回 401/403，有时直接 403 空 body
            # （gallery-dl 侧表现为 AbortExtraction 403 Forbidden）
            if error in ("AuthRequired", "AuthorizationError") or "auth" in lowered:
                raise XCookieInvalid(
                    f"@{username}：cookie 无效或已过期（{text}）。"
                    "请重新登录 x.com 后复制 auth_token / ct0 到 config.json" + hint
                )
            if any(code in text for code in ("401", "403")) and (
                "Forbidden" in text or "Unauthorized" in text or "AbortExtraction" in text
            ):
                raise XCookieInvalid(
                    f"@{username}：X 拒绝了请求（{text}），通常是 cookie 失效/不完整，"
                    "或该账号被限制。请重新登录 x.com 后复制 auth_token / ct0" + hint
                )
            if "429" in text or "TooManyRequests" in error or "RateLimit" in error:
                raise XCookieRateLimited(f"@{username}：X 限流（{text}），等下一轮" + hint)
            if "404" in text or "NotFound" in error:
                raise XCookieOutdated(
                    f"@{username}：X 接口返回 404（{text}）。"
                    "通常是 gallery-dl 版本跟不上 X 前端改版，"
                    "执行 python -m pip install -U gallery-dl 后重试" + hint
                )
            raise XCookieError(f"@{username}：gallery-dl 报错（{text}）" + hint)

    def _to_payload(
        self, user: Dict[str, Any], messages: List[Any], limit: int
    ) -> Dict[str, Any]:
        tweets: Dict[str, Dict[str, Any]] = {}
        media_by_tweet: Dict[str, List[Dict[str, Any]]] = {}
        author: Optional[Dict[str, Any]] = None
        target_lower = str(user.get("username") or "").strip().lower()

        for item in messages:
            if not isinstance(item, (list, tuple)):
                continue
            code = item[0]
            if code == 2 and len(item) >= 2 and isinstance(item[1], dict):
                data = item[1]
                tid = str(data.get("tweet_id") or "").strip()
                if not tid:
                    continue
                tweets[tid] = data
                if author is None and target_lower:
                    # 必须核对用户名与目标博主一致才写入缓存，绝不能把转推/回复对象的 id 错写进库喵！
                    for cand in (data.get("user"), data.get("author")):
                        if isinstance(cand, dict) and cand.get("id"):
                            cand_name = str(cand.get("name") or "").strip().lower()
                            if cand_name == target_lower:
                                author = cand
                                break
            elif code == 3 and len(item) >= 3 and isinstance(item[2], dict):
                meta = item[2]
                tid = str(meta.get("tweet_id") or "").strip()
                if not tid:
                    continue
                ext = str(meta.get("extension") or "").lower()
                url = str(item[1] or "")
                if not url:
                    continue
                if ext in IMAGE_EXTS:
                    kind = "photo"
                elif ext in VIDEO_EXTS:
                    # gallery-dl 的 type 是 video / animated_gif，原样保留给上层
                    kind = str(meta.get("type") or "video").lower()
                else:
                    continue
                media_by_tweet.setdefault(tid, []).append(
                    {
                        "url": url,
                        "ext": ext,
                        "num": int(meta.get("num") or 0),
                        "kind": kind,
                        "duration": meta.get("duration"),
                        "width": meta.get("width"),
                        "height": meta.get("height"),
                    }
                )

        # 按推文 id 升序（与 API 模式一致，避免置顶帖打乱顺序）
        ordered = sorted(tweets.items(), key=lambda kv: int(kv[0]))
        data_out: List[Dict[str, Any]] = []
        media_out: List[Dict[str, str]] = []
        for tid, tdata in ordered:
            refs: List[Dict[str, str]] = []
            if tdata.get("retweet_id"):
                refs.append({"type": "retweeted", "id": str(tdata["retweet_id"])})
            if tdata.get("reply_id"):
                refs.append({"type": "replied_to", "id": str(tdata["reply_id"])})
            if tdata.get("quoted_id"):
                refs.append({"type": "quoted", "id": str(tdata["quoted_id"])})

            keys: List[str] = []
            for idx, media in enumerate(sorted(media_by_tweet.get(tid, []), key=lambda m: m["num"])):
                key = f"{tid}:{idx}"
                keys.append(key)
                media_out.append(
                    {
                        "media_key": key,
                        "url": media["url"],
                        "type": media.get("kind") or "photo",
                        "duration": media.get("duration"),
                        "width": media.get("width"),
                        "height": media.get("height"),
                    }
                )

            tweet_author = str((tdata.get("author") or {}).get("name") or "")
            if tdata.get("retweet_id"):
                # 转推帖的 author 是原博主，这里优先归属给时间线转推者，include_all_users 才能顺利放行喵~
                rt_user = str((tdata.get("user") or {}).get("name") or "")
                if rt_user:
                    tweet_author = rt_user

            data_out.append(
                {
                    "id": tid,
                    "author": tweet_author,
                    "text": str(tdata.get("content") or ""),
                    "created_at": self._iso_date(tdata.get("date")),
                    "referenced_tweets": refs,
                    "attachments": {"media_keys": keys} if keys else {},
                }
            )

        payload: Dict[str, Any] = {
            "data": data_out,
            "includes": {"media": media_out},
            "_fetched": len(data_out),
            "_limit_reached": len(data_out) >= limit,
            "_mode": "cookie",
        }
        if author:
            payload["_user"] = {
                "user_id": str(author.get("id")),
                "display_name": str(author.get("nick") or author.get("name") or user["username"]),
            }
        return payload

    @staticmethod
    def _iso_date(value: Any) -> str:
        """把 gallery-dl 的 date 统一成带时区的 UTC ISO 字符串。

        gallery-dl 的时间一律是 **naive UTC**：
          * `dt.from_ts()` 的实现是 `time.gmtime()`，文档注释写明
            "Convert Unix timestamp to naive UTC datetime"
          * `dt.normalize()` 会把带时区的值先换到 UTC 再去掉 tzinfo
        所以 JSON 里的 "2026-11-27 12:54:05" 就是 UTC 12:54（北京时间 20:54）。
        这里把 naive 值当 UTC 补上时区，绝不能当成"本机时间"——那会整体差 8 小时
        （2026-11-27 实测踩过：推文显示 12:54，实际是 20:54 发的）。
        """
        dt: Optional[datetime] = None
        if isinstance(value, datetime):
            dt = value
        else:
            text = str(value or "").strip()
            if not text or text.startswith("["):
                return ""
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return ""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)  # gallery-dl 的 naive 值都是 UTC
        return dt.astimezone(timezone.utc).isoformat()


def self_test(cfg: Dict[str, Any], username: str) -> Tuple[bool, str]:
    """体检用：抓 1 条最新推文，验证 cookie 是否还能用（失败抛异常）。"""
    fetcher = CookieFetcher(cfg)
    user = {"username": username, "user_id": None, "display_name": username, "last_tweet_id": None}
    payload = fetcher.fetch(user, None, True, True, 5)
    tweets = payload.get("data") or []
    if not tweets:
        return True, f"@{username} 抓取成功，但该账号当前没有可读的原创推文"
    newest = tweets[-1]
    author = (payload.get("_user") or {}).get("display_name") or username
    return True, (
        f"@{username}（{author}）抓取成功：{len(tweets)} 条，"
        f"最新 id={newest['id']} {newest['created_at'] or '时间未知'}"
    )
