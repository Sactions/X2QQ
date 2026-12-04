#!/usr/bin/env python3
"""
X (Twitter) -> QQ (OneBot v11) 自动监控推送（Windows 本地常驻版 · L1 多租户）

抓取支持两种后端，由 config.json 的 `x_auth_mode` 决定：
  * "cookie"（默认推荐）：用浏览器登录态 cookie（auth_token + ct0）走 x.com
    网页端 GraphQL，不产生 X API 读帖费用；底层调用 gallery-dl。
  * "api"：X API v2 付费接口（旧方案），需要 x_bearer_token，按读帖计费。

主模块职责：
  * 调度抓取（collect_new_tweets）与投递（deliver_pending）
  * gallery-dl 过期自愈、单实例锁与常驻主循环
  * 保留旧 API 后端及对子模块的统一再导出，确保测试与外部脚本完全兼容
依赖：pip install -r requirements.txt（httpx；cookie 模式另需 gallery-dl）
"""

import json
import logging
import os
import random
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

import config_loader
import onebot  # noqa: F401 - 保留模块引用
import state_store
from config_loader import (  # noqa: F401 - 再导出兼容外部脚本与测试
    COOKIE_SOURCE_ERROR,
    MENTION_MAX_PER_MESSAGE,
    _as_positive_int,
    _parse_mentions,
    _spec,
    build_plan,
    clean_username,
    display_name_of,
    normalize_targets,
    resolve_auth_mode,
)
from delivery import (  # noqa: F401 - 再导出兼容外部脚本与测试
    SEND_GAP_SECONDS,
    _history_contains_tweet,
    _send_with_mention_fallback,
    alert_test_only,
    broadcast,
    probe_protocol_side,
    send_to_target,
    send_with_video_policy,
)
from media_handler import (  # noqa: F401 - 再导出兼容外部脚本与测试
    IMAGE_MAX_BYTES,
    IMAGE_MAX_MB_DEFAULT,
    MEDIA_REFERER,
    MEDIA_RETRIES,
    MEDIA_RETRY_BACKOFF,
    MEDIA_UA,
    VIDEO_MAX_MB_DEFAULT,
    VIDEO_RETRIES,
    VIDEO_TIMEOUT,
    _child_env,
    _console_python,
    _download_url_as_base64,
    _ytdlp_pick_variant,
    build_media_map,
    download_image_as_base64,
    download_video_as_base64,
    media_entry,
)
from mentions import (  # noqa: F401 - 再导出兼容外部脚本与测试（共享可变状态引用）
    MEMBER_CHECK_TTL,
    MENTION_COOLDOWN_SECONDS,
    _MEMBER_ALERTED,
    _MEMBER_CACHE,
    _MENTION_COOLDOWN,
    cooldown_mentions,
    filter_group_members,
    group_member_status,
    log_mention_rules,
    mention_blogger_key,
    resolve_mention_pairs,
    strip_at_segments,
)
from message_builder import (  # noqa: F401 - 再导出兼容外部脚本与测试
    QUOTED_IMAGE_LIMIT,
    TEXT_MAX_CHARS,
    _ORIGINAL_POST_LINK,
    _extract_tweet_id,
    build_segments,
    format_bj_time,
    passes_filter,
    tweet_is_reply,
    tweet_is_retweet,
)
from onebot import OneBotActionError, ProtocolSideError  # noqa: F401
from state_store import (  # noqa: F401
    DELIVERY_RETENTION_DAYS,
    bump_attempts,
    delivery_exists,
    enqueue_pending,
    enumerate_subscription_since,
    finish_pending,
    is_tweet_sent,
    load_pending,
    mark_tweet_sent,
    now_iso,
    prune_deliveries,
    prune_orphan_subscriptions,
    record_delivery,
    seed_subscriptions,
)

TRANSLATOR_IMPORT_ERROR: Optional[str] = None
try:
    from translator import Translator
except Exception as _tr_exc:  # translator.py 不存在时自动降级为"不翻译"
    Translator = None  # type: ignore[assignment]
    TRANSLATOR_IMPORT_ERROR = f"{type(_tr_exc).__name__}: {_tr_exc}"

try:
    from x_cookie_source import (  # noqa: F401 - 类型与异常在下面按需使用
        CookieFetcher,
        XCookieError,
        XCookieInvalid,
        XCookieOutdated,
        XCookieRateLimited,
        XNetworkError,
        configured_cookies,
        gallery_dl_version,
        validate_cookie,
    )
except Exception:  # noqa: BLE001 - 缺少依赖时降级为"只能用 API 模式"
    CookieFetcher = None  # type: ignore[assignment]
    XCookieError = XCookieInvalid = XCookieRateLimited = XCookieOutdated = XNetworkError = Exception  # type: ignore[assignment,misc]
    configured_cookies = None  # type: ignore[assignment]
    gallery_dl_version = lambda: None  # type: ignore[assignment]
    validate_cookie = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
LOG_PATH = BASE_DIR / "monitor.log"

# 日志轮转：单文件 5 MB，保留 3 份历史（monitor.log.1 ~ .3）
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# 连接类失败（代理未就绪 / 断网 / 协议端未登录）持续这么久才发一次 QQ 告警
CONNECT_ALERT_AFTER = 90 * 60          # 1.5 小时
# 同一类告警的冷却时间，避免长期故障反复打扰
ALERT_COOLDOWN = 6 * 3600

# X 侧「配置/凭证」类故障的告警：不等 1.5 小时，发现就立刻发，且只发给测试账号
FIX_ALERT_COOLDOWN = 6 * 3600          # cookie 失效 / gallery-dl 过期
RATE_ALERT_COOLDOWN = 2 * 3600         # X 限流（429）

# 待投递队列：超过这个时间或重试次数就放弃，避免无限堆积
PENDING_MAX_AGE = 24 * 3600
PENDING_MAX_ATTEMPTS = 20
# 单次抓取的条数上限（X 允许 5-100）
DEFAULT_MAX_RESULTS = 100

# 并发抓取位数：gallery-dl 是子进程+网络 IO，4 路足以明显压缩轮询耗时
COLLECT_CONCURRENCY_DEFAULT = 4
# 轮询间隔的抖动比例（±15%）：避免固定节奏被反爬识别
DEFAULT_POLL_JITTER_RATIO = 0.15

# gallery-dl 过期自愈冷却标记与单实例锁文件
GALLERY_DL_FLAG = BASE_DIR / "gallery_dl_upgrade.flag"
INSTANCE_LOCK_PATH = BASE_DIR / "monitor.lock"

log = logging.getLogger("x2qq")


def setup_log() -> None:
    """初始化监控进程日志（轮转文件 + 可选标准输出）。"""
    handlers: List[logging.Handler] = [
        RotatingFileHandler(
            LOG_PATH,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [PID %(process)d] %(message)s",
        handlers=handlers,
    )


def load_config() -> Dict[str, Any]:
    """读取当前运行目录下的 config.json（保持无参签名兼容测试脚本）。"""
    return config_loader.load_config(CONFIG_PATH)


def init_db() -> sqlite3.Connection:
    """初始化并返回 SQLite 连接（使用模块级 DB_PATH 以便测试注入 :memory:）。"""
    return state_store.init_db(DB_PATH)


# ---------------------------------------------------------------------------
# gallery-dl 过期自愈：升级 + 重启一次
# ---------------------------------------------------------------------------
def _gallery_upgrade_recently(cooldown: float = 6 * 3600) -> bool:
    """最近 6 小时内是否已经尝试过自动升级（避免死循环重启）。"""
    try:
        return time.time() - float(GALLERY_DL_FLAG.read_text(encoding="utf-8").strip()) < cooldown
    except Exception:  # noqa: BLE001
        return False


def _mark_gallery_upgrade() -> None:
    """写入最近一次尝试升级的时间戳。"""
    try:
        GALLERY_DL_FLAG.write_text(str(time.time()), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _clear_gallery_upgrade_flag() -> None:
    """误判时撤掉冷却标记，避免真正过期时自愈被挡住。"""
    try:
        GALLERY_DL_FLAG.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def _proxy_reachable(cfg: Dict[str, Any]) -> bool:
    """代理端口能不能连上。连不上就说明是网络问题，不可能是 gallery-dl 过期。"""
    proxy = str(cfg.get("proxy_url") or "").strip()
    if not proxy:
        return True
    parsed = urlparse(proxy)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 1080
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except Exception:  # noqa: BLE001
        return False


def try_upgrade_gallery_dl(cfg: Dict[str, Any]) -> str:
    """X 前端改版导致 404 时，自动升级 gallery-dl（只升级依赖，不动代码）。

    返回：
      "upgraded"  真的升到了新版本 → 调用方重启进程
      "unchanged" 版本没变（说明不是版本问题，多半是误判）→ 不重启，并撤销冷却标记
      "failed"    升级失败 → 不重启
    """
    if gallery_dl_version() is None:
        return "failed"
    before = gallery_dl_version()
    cmd = [_console_python(), "-m", "pip", "install", "-U", "gallery-dl"]
    proxy = str(cfg.get("proxy_url") or "").strip()
    if proxy:
        cmd += ["--proxy", proxy]
    log.warning("检测到 gallery-dl 版本过期（%s），尝试自动升级…", before)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=300,
            env=_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        log.error("自动升级 gallery-dl 失败：%s", exc)
        return "failed"
    stderr_tail = [
        line for line in proc.stderr.decode("utf-8", "replace").splitlines() if line.strip()
    ][-2:]
    if proc.returncode != 0:
        log.error("自动升级 gallery-dl 失败（exit=%s）：%s", proc.returncode, " | ".join(stderr_tail))
        return "failed"
    after = gallery_dl_version()
    if after != before:
        log.warning("gallery-dl 已升级：%s → %s（%s）", before, after, " | ".join(stderr_tail) or "ok")
        return "upgraded"
    log.warning(
        "gallery-dl 版本没有变化（仍是 %s），说明不是版本问题，不重启进程", after
    )
    return "unchanged"


def restart_self() -> None:
    """原地重启进程（os.execv），让新版 gallery-dl 生效。"""
    log.warning("即将重启进程以加载新版 gallery-dl…")
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:  # noqa: BLE001
            pass
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception as exc:  # noqa: BLE001
        log.error("自动重启失败（%s），请手动重启监控", exc)


# ---------------------------------------------------------------------------
# X API v2 旧后端（回滚备用）
# ---------------------------------------------------------------------------
def resolve_user(
    x_client: httpx.Client, conn: sqlite3.Connection, username: str
) -> Dict[str, Any]:
    """通过 X API v2 解析并缓存博主的 user_id。"""
    clean_name = clean_username(username)
    cached = state_store.get_user(conn, clean_name)
    if cached:
        return cached

    # 仅在首次遇到该用户名时调用一次 /2/users/by/username，缓存 user_id 省 $0.010/次
    url = f"https://api.x.com/2/users/by/username/{clean_name}"
    resp = x_client.get(url)
    resp.raise_for_status()
    data = resp.json().get("data")
    if not data:
        raise RuntimeError(f"X API 未找到用户 @{clean_name}：{resp.text}")

    user_id = data["id"]
    display_name = data.get("name", clean_name)
    state_store.save_user(conn, {"username": clean_name, "user_id": user_id, "display_name": display_name})
    log.info("已解析并缓存用户 @%s -> user_id=%s (%s)", clean_name, user_id, display_name)
    return {
        "username": clean_name,
        "user_id": user_id,
        "display_name": display_name,
        "last_tweet_id": None,
    }


def fetch_new_tweets(
    x_client: httpx.Client,
    user_id: str,
    since_id: Optional[str],
    exclude_retweets: bool,
    exclude_replies: bool,
    max_results: int = DEFAULT_MAX_RESULTS,
) -> Dict[str, Any]:
    """通过 X API v2 分页拉取博主新推文。"""
    url = f"https://api.x.com/2/users/{user_id}/tweets"
    limit = 5 if since_id is None else max(5, min(100, int(max_results)))
    params: Dict[str, Any] = {
        "max_results": limit,
        "tweet.fields": "created_at,attachments,referenced_tweets",
        "expansions": "attachments.media_keys",
        "media.fields": "url,preview_image_url,type",
    }
    excludes = []
    if exclude_retweets:
        excludes.append("retweets")
    if exclude_replies:
        excludes.append("replies")
    if excludes:
        params["exclude"] = ",".join(excludes)
    if since_id:
        params["since_id"] = since_id

    def fetch_page() -> Dict[str, Any]:
        resp = x_client.get(url, params=params)
        resp.raise_for_status()
        page = resp.json()
        if not isinstance(page, dict) or (page.get("errors") and not page.get("data")):
            raise RuntimeError("X API 返回了不完整的帖子页，抓取游标未更新")
        return page

    page = fetch_page()
    token = (page.get("meta") or {}).get("next_token")
    if not since_id or not token:
        return page

    tweets = {str(tweet["id"]): tweet for tweet in page.get("data") or []}
    media = {
        item["media_key"]: item for item in (page.get("includes") or {}).get("media") or []
        if item.get("media_key")
    }
    visited = set()
    while token:
        if token in visited:
            raise RuntimeError("X API 返回了重复的分页令牌，抓取游标未更新")
        visited.add(token)
        params["pagination_token"] = token
        page = fetch_page()
        tweets.update((str(tweet["id"]), tweet) for tweet in page.get("data") or [])
        media.update(
            (item["media_key"], item) for item in (page.get("includes") or {}).get("media") or []
            if item.get("media_key")
        )
        token = (page.get("meta") or {}).get("next_token")
    return {"data": list(tweets.values()), "includes": {"media": list(media.values())}}


class ApiFetcher:
    """X API v2 后端（付费旧方案，保留用于回滚：把 x_auth_mode 改成 "api"）。"""

    mode = "api"

    def __init__(self, client: httpx.Client, cfg: Dict[str, Any]) -> None:
        self.client = client
        self.cfg = cfg

    def resolve(self, conn: sqlite3.Connection, username: str) -> Dict[str, Any]:
        """解析博主信息。"""
        return resolve_user(self.client, conn, username)

    def save_user(self, conn: sqlite3.Connection, user: Dict[str, Any]) -> None:
        """API 模式在 resolve 时已落库，此处无需额外操作。"""
        return None

    def fetch(
        self,
        user: Dict[str, Any],
        since_id: Optional[str],
        exclude_retweets: bool,
        exclude_replies: bool,
        max_results: int = DEFAULT_MAX_RESULTS,
        include_all: bool = False,
    ) -> Dict[str, Any]:
        """抓取指定博主的新推文。"""
        return fetch_new_tweets(
            self.client,
            user["user_id"],
            since_id,
            exclude_retweets=exclude_retweets,
            exclude_replies=exclude_replies,
            max_results=max_results,
        )


def build_fetcher(cfg: Dict[str, Any], x_client: httpx.Client) -> Any:
    """按 config 的 x_auth_mode 造出抓取后端。"""
    mode = cfg.get("_x_auth_mode") or resolve_auth_mode(cfg)
    if mode == "cookie":
        if CookieFetcher is None:
            raise ValueError(
                "配置为 cookie 模式，但 x_cookie_source.py 无法加载："
                f"{COOKIE_SOURCE_ERROR or '未知原因'}"
            )
        return CookieFetcher(cfg)
    return ApiFetcher(x_client, cfg)


# ---------------------------------------------------------------------------
# 核心抓取、投递与主循环
# ---------------------------------------------------------------------------
def collect_new_tweets(
    x_client: httpx.Client,
    conn: sqlite3.Connection,
    cfg: Dict[str, Any],
    plan: Dict[str, List[Dict[str, Any]]],
    translator: Optional[Any] = None,
    fetcher: Optional[Any] = None,
) -> Dict[str, Dict[str, Any]]:
    """按博主各抓一次（与订阅者数量无关），新帖入待投递队列，并推进游标。"""
    if fetcher is None:
        fetcher = build_fetcher(cfg, x_client)
    notify_on_first = bool(cfg.get("notify_on_first_run", False))
    max_results = int(cfg.get("max_results_per_poll", DEFAULT_MAX_RESULTS) or DEFAULT_MAX_RESULTS)
    users: Dict[str, Dict[str, Any]] = {}
    new_total = 0
    started_at = time.monotonic()
    # 引用推文缓存：同一条被引用帖可能被多位博主引用，一轮只抓一次
    quoted_cache: Dict[str, Dict[str, Any]] = {}

    # 标记「要抓全部动态（含转推/回复）」的博主
    include_all_users = {
        str(u).lower()
        for specs in plan.values()
        for spec in specs
        for u in (spec.get("include_all_users") or [])
    }

    # 1) 先在本地解析 user（sqlite 单连接，不能并发）
    resolved: List[Tuple[str, Dict[str, Any], bool, bool]] = []
    for username, specs in plan.items():
        user = fetcher.resolve(conn, username)
        users[username] = user
        # 只有当所有订阅者都不需要转推/回复时，才让服务端过滤（省流量也省钱）
        exclude_retweets = all(spec["exclude_retweets"] for spec in specs)
        exclude_replies = all(spec["exclude_replies"] for spec in specs)
        resolved.append((username, user, exclude_retweets, exclude_replies))

    # 2) 并发抓取：gallery-dl 是子进程 + 网络 IO，并发可显著降低总耗时
    def _fetch_one(
        item: Tuple[str, Dict[str, Any], bool, bool]
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[BaseException]]:
        username, user, exclude_retweets, exclude_replies = item
        want_all = username.lower() in include_all_users
        if want_all:
            exclude_retweets = False
            exclude_replies = False
        try:
            kwargs = {"include_all": True} if want_all else {}
            payload = fetcher.fetch(
                user,
                user["last_tweet_id"],
                exclude_retweets,
                exclude_replies,
                max_results,
                **kwargs,
            )
            return username, payload, None
        except Exception as exc:  # noqa: BLE001
            return username, None, exc

    try:
        concurrency = max(1, int(cfg.get("collect_concurrency") or COLLECT_CONCURRENCY_DEFAULT))
    except (TypeError, ValueError):
        concurrency = COLLECT_CONCURRENCY_DEFAULT
    if concurrency > 1 and len(resolved) > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            fetched = list(pool.map(_fetch_one, resolved))
    else:
        fetched = [_fetch_one(item) for item in resolved]

    # 3) 失败处理：全局性错误（cookie 失效/限流/网络）才中止整轮；
    #    单个博主自己的问题只跳过，不连累其他博主。
    fatal_exc = None
    failed = 0
    for _name, _payload, _exc in fetched:
        if _exc is None:
            continue
        failed += 1
        log.warning(
            "抓取失败 @%s（已跳过，不影响其他博主）：%s: %s",
            _name,
            type(_exc).__name__,
            str(_exc)[:300],
        )
        if fatal_exc is None and isinstance(
            _exc, (XCookieInvalid, XCookieRateLimited, XNetworkError, httpx.TransportError)
        ):
            fatal_exc = _exc
    if failed and failed >= len(fetched):
        raise fatal_exc or fetched[0][2]
    if failed:
        log.warning(
            "本轮 %d/%d 位博主抓取失败，已跳过失败者，其余正常处理",
            failed,
            len(fetched),
        )

    # 4) 串行处理：翻译、引用抓取、入队都涉及 sqlite，不能并发
    for username, payload, _exc in fetched:
        if payload is None:
            continue
        user = users[username]
        if payload.get("_user"):
            user.update(payload["_user"])
            fetcher.save_user(conn, user)
        tweets = payload.get("data") or []
        if username.lower() in include_all_users:
            before = len(tweets)
            tweets = [
                tw for tw in tweets
                if str(tw.get("author") or "").lower() in ("", username.lower())
            ]
            if before != len(tweets):
                log.debug("@%s 过滤掉 %d 条别人的推文（回复上下文）", username, before - len(tweets))
        if not tweets:
            log.info("@%s 暂无新动态", user["username"])
            continue

        # 按 Snowflake ID 升序，避免置顶帖导致漏判或乱序
        tweets.sort(key=lambda t: int(t["id"]))
        max_id = str(max(int(t["id"]) for t in tweets))
        if user["last_tweet_id"] and int(max_id) <= int(user["last_tweet_id"]):
            continue

        # 首次初始化：只记录基准，不刷屏历史
        if user["last_tweet_id"] is None and not notify_on_first:
            state_store.set_baseline(conn, user["username"], max_id, (t["id"] for t in tweets))
            log.info(
                "首次初始化 @%s，已记录基准 tweet_id=%s（后续新帖将自动推送）",
                user["username"],
                max_id,
            )
            continue

        media_map = build_media_map(payload)
        fresh = [
            t for t in tweets
            if (not user["last_tweet_id"] or int(t["id"]) > int(user["last_tweet_id"]))
            and not is_tweet_sent(conn, t["id"])
        ]
        if translator is not None and fresh and hasattr(translator, "warmup"):
            translator.warmup()
        entries = []
        for t in tweets:
            if user["last_tweet_id"] and int(t["id"]) <= int(user["last_tweet_id"]):
                continue
            if is_tweet_sent(conn, t["id"]):
                continue
            quoted_ref = next(
                (r for r in (t.get("referenced_tweets") or []) if r.get("type") == "quoted"),
                None,
            )
            qid = str((quoted_ref or {}).get("id") or "")
            if qid and hasattr(fetcher, "fetch_tweet"):
                if qid not in quoted_cache:
                    quoted_cache[qid] = fetcher.fetch_tweet(qid) or {}
                if quoted_cache[qid]:
                    t["quoted"] = quoted_cache[qid]
            # 翻译放在入队阶段：同一条帖对多个接收者只翻一次，且译文随 payload 落库
            translation = None
            if translator is not None:
                try:
                    quote_ctx = str(((t.get("quoted") or {}).get("text")) or "")
                    translation = translator.maybe_translate(t.get("text", ""), context=quote_ctx)
                except Exception as exc:  # noqa: BLE001
                    log.warning("翻译出错（忽略，按原文推送）：%s", exc)
            entries.append((t, media_map, translation))

        state_store.commit_collected_posts(conn, user["username"], max_id, entries)
        if entries:
            new_total += len(entries)
            log.info("@%s 抓到 %d 条新帖，已入待投递队列", user["username"], len(entries))

    log.info(
        "本轮抓取完成：%d 位博主，%d 条新帖，耗时 %.1fs",
        len(users), new_total, time.monotonic() - started_at,
    )
    if fatal_exc is not None:
        raise fatal_exc
    return users


def deliver_pending(
    x_client: httpx.Client,
    qq_client: httpx.Client,
    conn: sqlite3.Connection,
    cfg: Dict[str, Any],
    plan: Dict[str, List[Dict[str, Any]]],
    users: Dict[str, Dict[str, Any]],
    since_map: Dict[Tuple[str, str], Optional[str]],
    media_client: Optional[httpx.Client] = None,
    *,
    bot_user_id: Optional[str] = None,
) -> None:
    """将待投递队列中的帖子逐一分发给各订阅者，失败项留待后续重试。"""
    rows = load_pending(conn)
    if not rows:
        return

    image_cache: Dict[str, str] = {}
    delivered_total = 0
    failed_total = 0

    for row in rows:
        tid = row["tweet_id"]
        username = row["username"]
        tweet = row["tweet"]
        media_map = row["media"]
        specs = plan.get(username.lower()) or []
        user = users.get(username.lower())
        if user is None:
            user = state_store.get_user(conn, username) or {
                "username": username, "user_id": None, "display_name": username,
            }

        undelivered = 0
        attempts = int(row.get("attempts") or 0)
        for spec in specs:
            since = since_map.get((spec["key"], username.lower()))
            if since and int(tid) <= int(since):
                continue
            if not passes_filter(tweet, spec):
                continue
            if delivery_exists(conn, tid, spec["key"]):
                continue
            # 重试轮次：协议端可能「报错但已送达」，先查历史消息确认，避免重发造成重复
            if attempts >= 1 and _history_contains_tweet(qq_client, cfg, spec, tid, bot_user_id=bot_user_id):
                log.warning(
                    "重试前确认消息已送达（历史消息命中），不再重发：%s -> %s",
                    tid,
                    spec["key"],
                )
                record_delivery(conn, tid, spec["key"], now_iso())
                mark_tweet_sent(conn, tid)
                delivered_total += 1
                continue
            # 重复提醒治理：第一次投递失败后，后续重试一律不再 @
            mention_pairs: List[Tuple[int, str]] = []
            if attempts >= 1:
                if spec.get("mentions") and attempts == 1:
                    log.info(
                        "重试第 %d 次：本条不再 @，避免重复提醒（%s）", attempts, spec["key"]
                    )
            else:
                mention_pairs = filter_group_members(
                    qq_client, cfg, spec, resolve_mention_pairs(spec, user)
                )
            try:
                segments = build_segments(
                    user,
                    tweet,
                    media_map,
                    x_client,
                    image_cache,
                    media_client=media_client,
                    translation=row.get("translation"),
                    translate_prefix=((cfg.get("translate") or {}).get("prefix") or "【译】"),
                    cfg=cfg,
                    mention_pairs=mention_pairs,
                )
                message_id = send_with_video_policy(
                    qq_client, cfg, spec, segments, mention_pairs=mention_pairs, bot_user_id=bot_user_id
                )
                record_delivery(conn, tid, spec["key"], now_iso())
                mark_tweet_sent(conn, tid)
                delivered_total += 1
                at_note = (
                    "（@ " + "、".join(str(qq) for qq, _ in mention_pairs) + "）"
                    if mention_pairs
                    else ""
                )
                log.info(
                    "已推送 @%s 的 1 条新动态 -> %s%s（tweet_id=%s, message_id=%s）",
                    user["username"],
                    spec["key"],
                    at_note,
                    tid,
                    message_id if message_id is not None else "未知",
                )
                time.sleep(SEND_GAP_SECONDS)
            except Exception as exc:
                undelivered += 1
                failed_total += 1
                log.warning("投递失败 %s -> %s：%s", tid, spec["key"], exc)

        if undelivered == 0:
            finish_pending(conn, tid)
            continue

        attempts = bump_attempts(conn, tid)
        age = time.time() - _iso_to_ts(row["created_at"])
        if age > PENDING_MAX_AGE or attempts > PENDING_MAX_ATTEMPTS:
            finish_pending(conn, tid)
            log.error(
                "放弃投递 %s（失败 %d 次，已滞留 %.1f 小时），请检查对应接收者是否仍是好友/在群",
                tid,
                attempts,
                age / 3600,
            )

    if delivered_total or failed_total:
        log.info("本轮投递：成功 %d 次，失败 %d 次", delivered_total, failed_total)


def _iso_to_ts(value: str) -> float:
    """将 ISO 时间串转为时间戳，解析失败返回当前时间。"""
    try:
        return datetime.fromisoformat(value).timestamp()
    except Exception:
        return time.time()


def poll_once(
    x_client: httpx.Client,
    qq_client: httpx.Client,
    conn: sqlite3.Connection,
    cfg: Dict[str, Any],
    media_client: Optional[httpx.Client] = None,
    translator: Optional[Any] = None,
    fetcher: Optional[Any] = None,
    *,
    fetch_posts: bool = True,
) -> None:
    """执行单轮监控：同步订阅、抓取新帖、探活协议端并投递待发队列。"""
    targets = cfg["_targets"]
    plan = build_plan(targets)

    try:
        since_map = seed_subscriptions(conn, targets)
        prune_orphan_subscriptions(conn, targets)
        prune_deliveries(conn)
        users: Dict[str, Dict[str, Any]] = {}
        fetch_error = None
        if fetch_posts:
            try:
                users = collect_new_tweets(
                    x_client, conn, cfg, plan, translator=translator, fetcher=fetcher
                )
            except Exception as exc:
                conn.rollback()
                fetch_error = exc

        try:
            login = probe_protocol_side(qq_client, cfg)
            since_map.update(enumerate_subscription_since(conn))
            deliver_pending(x_client, qq_client, conn, cfg, plan, users, since_map,
                            media_client=media_client, bot_user_id=str(login["user_id"]))
        except Exception as exc:
            if fetch_error is None:
                raise
            log.warning("本轮 QQ 投递阶段也出错：%s: %s", type(exc).__name__, exc)
        if fetch_error is not None:
            raise fetch_error
    finally:
        # 一轮的翻译任务做完就释放模型，避免大模型常驻显存拖慢整机
        if translator is not None and getattr(translator, "unload_after_round", False):
            translator.release()


def acquire_instance_lock():
    """单实例锁：防止两个监控进程同时投递造成重复推送。"""
    try:
        fh = open(INSTANCE_LOCK_PATH, "a+", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("无法创建单实例锁文件（跳过检查）：%s", exc)
        return True
    try:
        import msvcrt  # noqa: PLC0415
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except OSError:
        try:
            fh.close()
        except Exception:  # noqa: BLE001
            pass
        return None
    except Exception as exc:  # noqa: BLE001
        log.warning("单实例锁异常（%s），本次不做去重保护，继续启动", exc)
        return fh


def _run() -> None:
    """初始化运行环境并进入主轮询循环。"""
    _instance_lock = acquire_instance_lock()
    if _instance_lock is None:
        log.error(
            "检测到已有监控实例在运行（%s 被占用），本进程退出，避免重复推送。"
            "如果确认没有实例在跑，删掉该文件再试。",
            INSTANCE_LOCK_PATH.name,
        )
        sys.exit(2)
    try:
        cfg = load_config()
    except (ValueError, FileNotFoundError) as exc:
        log.error("启动失败：%s", exc)
        log.error(
            "请先复制 config.example.json 为 config.json 并填好 cookie、协议端和推送目标，"
            "或双击 2_配置向导.bat 生成一份"
        )
        sys.exit(1)
    conn = init_db()
    translator = None
    try:
        if Translator is not None:
            try:
                translator = Translator(cfg.get("translate"))
            except Exception as exc:  # noqa: BLE001
                log.warning("翻译模块初始化失败，将只发原文：%s", exc)
        elif (cfg.get("translate") or {}).get("enable"):
            log.warning(
                "config 启用了翻译，但 translator 模块加载失败，已忽略翻译：%s",
                TRANSLATOR_IMPORT_ERROR or "translator.py 不存在",
            )

        proxy = cfg.get("proxy_url") or None
        mode = cfg.get("_x_auth_mode") or resolve_auth_mode(cfg)
        x_headers: Dict[str, str] = {}
        if mode == "api":
            x_headers = {"Authorization": f"Bearer {cfg['x_bearer_token']}"}
        interval = max(30, int(cfg.get("poll_interval_seconds", 180)))
        if mode == "cookie":
            source_desc = f"cookie（gallery-dl {gallery_dl_version() or '未知版本'}）"
        else:
            source_desc = "X API v2（付费）"

        log.info(
            "X -> QQ 监控启动成功：%d 位博主，%d 个订阅者（%s），轮询间隔 %ds，代理=%s",
            len(cfg["_usernames"]),
            len(cfg["_targets"]),
            display_name_of(cfg["_targets"]),
            interval,
            proxy or "直连",
        )
        log.info("X 抓取方式：%s", source_desc)
        for spec in cfg["_targets"]:
            include_all = spec.get("include_all_users") or []
            log.info(
                "  订阅 %s%s：@%s（转推=%s，回复=%s%s）",
                spec["key"],
                f"（{spec['note']}）" if spec.get("note") else "",
                "、@".join(spec["usernames"]),
                "排除" if spec["exclude_retweets"] else "包含",
                "排除" if spec["exclude_replies"] else "包含",
                "；含全部动态：" + "、@".join(include_all) if include_all else "",
            )
        log_mention_rules(cfg, conn)

        consecutive_errors = 0
        status_errors = 0
        connect_fail_since: Optional[float] = None
        last_alert_ts: Optional[float] = None
        last_connect_alert_ts: Optional[float] = None
        rate_limit_hits = 0
        next_fetch_at = 0.0
        last_fix_alert_ts: Optional[float] = None
        last_outdated_alert_ts: Optional[float] = None
        last_rate_alert_ts: Optional[float] = None

        log.info(
            "日志轮转 %dMB x %d 份；连接失败告警阈值 %d 分钟，冷却 %d 小时",
            LOG_MAX_BYTES // (1024 * 1024),
            LOG_BACKUP_COUNT,
            CONNECT_ALERT_AFTER // 60,
            ALERT_COOLDOWN // 3600,
        )
        if translator is not None and getattr(translator, "enabled", False):
            log.info(
                "翻译：%s @ %s（模型 %s，少于 %d 字跳过，格式=原文+译文）",
                translator.provider,
                translator.endpoint,
                translator.model,
                translator.min_chars,
            )
        else:
            log.info("翻译：未启用（只推送原文）")

        # trust_env=False：代理只由 config.json 的 proxy_url 决定
        with (
            httpx.Client(headers=x_headers, proxy=proxy, timeout=20.0, trust_env=False) as x_client,
            httpx.Client(timeout=15.0, trust_env=False) as qq_client,
            httpx.Client(
                headers={"User-Agent": MEDIA_UA, "Referer": MEDIA_REFERER},
                proxy=proxy,
                timeout=30.0,
                trust_env=False,
            ) as media_client,
        ):
            fetcher = build_fetcher(cfg, x_client)
            while True:
                # 每轮重读一次翻译开关：改 config.json 的 translate.enable 不用重启
                try:
                    _disk_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                    _want = bool((_disk_cfg.get("translate") or {}).get("enable"))
                    if translator is not None and translator.enabled != _want:
                        translator.set_enabled(_want)
                    if isinstance(cfg.get("translate"), dict):
                        cfg["translate"]["enable"] = _want
                except Exception as exc:  # noqa: BLE001
                    log.debug("重读翻译开关失败（忽略本轮）：%s", exc)
                fetch_due = time.monotonic() >= next_fetch_at
                try:
                    poll_once(x_client, qq_client, conn, cfg, media_client=media_client,
                              translator=translator, fetcher=fetcher, fetch_posts=fetch_due)
                    connect_fail_since = None
                    if fetch_due:
                        consecutive_errors = 0
                        status_errors = 0
                        rate_limit_hits = 0
                        next_fetch_at = 0.0
                    # 故障恢复后清空冷却，下次出问题能立刻再通知
                    last_fix_alert_ts = None
                    last_outdated_alert_ts = None
                    last_rate_alert_ts = None
                    last_alert_ts = None
                    last_connect_alert_ts = None
                except XCookieInvalid as exc:
                    consecutive_errors += 1
                    log.error("X cookie 已失效（第 %d 次）：%s", consecutive_errors, exc)
                    now = time.time()
                    if last_fix_alert_ts is None or now - last_fix_alert_ts > FIX_ALERT_COOLDOWN:
                        ok = alert_test_only(
                            qq_client,
                            cfg,
                            "【X 监控告警】X 登录态 cookie 已失效，抓取全部停止。\n"
                            f"原因：{str(exc)[:200]}\n"
                            "处理：浏览器登录 x.com → F12 → Application → Cookies → https://x.com，"
                            "复制 auth_token 与 ct0 填进 config.json 的 x_cookies，再重启监控。",
                        )
                        if ok:
                            last_fix_alert_ts = now
                except XCookieOutdated as exc:
                    consecutive_errors += 1
                    log.error("gallery-dl 版本过期（第 %d 次）：%s", consecutive_errors, exc)
                    now = time.time()
                    if last_outdated_alert_ts is None or now - last_outdated_alert_ts > FIX_ALERT_COOLDOWN:
                        ok = alert_test_only(
                            qq_client,
                            cfg,
                            "【X 监控告警】gallery-dl 版本跟不上 X 前端改版，抓取全部停止。\n"
                            f"原因：{str(exc)[:200]}\n"
                            "处理：程序会先确认代理/网络正常，再自动升级 gallery-dl 并重启；"
                            "若仍未恢复，手动执行 python -m pip install -U gallery-dl 再重启监控。",
                        )
                        if ok:
                            last_outdated_alert_ts = now
                    if not _gallery_upgrade_recently():
                        if not _proxy_reachable(cfg):
                            log.warning(
                                "代理 %s 不可达，判定不是 gallery-dl 版本问题，跳过自动升级/重启",
                                cfg.get("proxy_url") or "（未配置）",
                            )
                        else:
                            _mark_gallery_upgrade()
                            result = try_upgrade_gallery_dl(cfg)
                            if result == "upgraded":
                                restart_self()
                            elif result == "unchanged":
                                _clear_gallery_upgrade_flag()
                except XCookieRateLimited as exc:
                    consecutive_errors += 1
                    rate_limit_hits += 1
                    extra_wait = min(float(interval) * (2 ** min(rate_limit_hits, 4)), 900.0)
                    next_fetch_at = time.monotonic() + extra_wait
                    log.warning(
                        "X 限流（第 %d 次，连续 %d 轮），下一轮推迟到约 %d 秒后再抓：%s",
                        consecutive_errors,
                        rate_limit_hits,
                        int(extra_wait),
                        exc,
                    )
                    now = time.time()
                    if last_rate_alert_ts is None or now - last_rate_alert_ts > RATE_ALERT_COOLDOWN:
                        ok = alert_test_only(
                            qq_client,
                            cfg,
                            "【X 监控告警】X 返回限流（429），本轮没抓到，已自动退避重试。\n"
                            f"原因：{str(exc)[:200]}\n"
                            "处理：一般无需操作；若持续出现，把 config.json 的 poll_interval_seconds 调到 120–180。",
                        )
                        if ok:
                            last_rate_alert_ts = now
                except XCookieError as exc:
                    consecutive_errors += 1
                    log.error("cookie 抓取失败（第 %d 次）：%s", consecutive_errors, exc)
                except httpx.HTTPStatusError as exc:
                    consecutive_errors += 1
                    status_errors += 1
                    code = exc.response.status_code
                    log.error("X/QQ 接口返回 HTTP %d: %s", code, exc.response.text[:300])
                    if status_errors >= 3 and (
                        last_alert_ts is None or time.time() - last_alert_ts > ALERT_COOLDOWN
                    ):
                        advice = (
                            "请检查 X 登录态 cookie 是否失效、本地代理是否正常"
                            if mode == "cookie"
                            else "请检查 X API 余额、Token 或本地代理"
                        )
                        ok = alert_test_only(
                            qq_client,
                            cfg,
                            f"【X 监控告警】连续 {status_errors} 次抓取失败（HTTP {code}），{advice}。",
                        )
                        if ok:
                            last_alert_ts = time.time()
                except httpx.TransportError as exc:
                    consecutive_errors += 1
                    now = time.time()
                    if connect_fail_since is None:
                        connect_fail_since = now
                    down_seconds = now - connect_fail_since
                    log.error(
                        "连接失败（连续 %d 次，已持续 %.0f 分钟）：%s: %s",
                        consecutive_errors,
                        down_seconds / 60,
                        type(exc).__name__,
                        exc,
                    )
                    if down_seconds >= CONNECT_ALERT_AFTER and (
                        last_connect_alert_ts is None
                        or now - last_connect_alert_ts > ALERT_COOLDOWN
                    ):
                        if isinstance(exc, ProtocolSideError):
                            reason = "QQ 协议端不可用（未运行或尚未登录 QQ）"
                            advice = "请在协议端 WebUI 里确认已登录"
                        else:
                            reason = "无法连接 X"
                            advice = "请检查本地代理或网络"
                        ok = alert_test_only(
                            qq_client,
                            cfg,
                            "【X 监控告警】"
                            f"已持续 {down_seconds / 3600:.1f} 小时异常，无法正常推送。\n"
                            f"原因：{reason}（{type(exc).__name__}）\n"
                            f"建议：{advice}。",
                        )
                        if ok:
                            last_connect_alert_ts = now
                except Exception as exc:
                    consecutive_errors += 1
                    log.exception("轮询异常（第 %d 次）: %s", consecutive_errors, exc)

                try:
                    jitter_ratio = float(cfg.get("poll_jitter_ratio", DEFAULT_POLL_JITTER_RATIO))
                except (TypeError, ValueError):
                    jitter_ratio = DEFAULT_POLL_JITTER_RATIO
                jitter_ratio = max(0.0, min(0.5, jitter_ratio))
                sleep_for = interval * (1.0 + random.uniform(-jitter_ratio, jitter_ratio))
                log.debug("本轮间隔 %.1f 秒（基准 %d 秒，抖动 ±%.0f%%）", sleep_for, interval, jitter_ratio * 100)
                time.sleep(max(20.0, sleep_for))
    finally:
        # 退出前顺手把翻译客户端和 SQLite 连接关干净喵~
        if translator is not None and hasattr(translator, "close"):
            try:
                translator.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    """最外层兜底：pythonw 没有控制台，漏网的异常必须写进 monitor.log。"""
    try:
        setup_log()
        _run()
    except KeyboardInterrupt:
        log.info("监控已停止")
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        log.exception("监控主流程异常退出：%s: %s", type(exc).__name__, exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
