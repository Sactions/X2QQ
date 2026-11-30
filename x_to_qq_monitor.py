#!/usr/bin/env python3
"""
X (Twitter) -> QQ (OneBot v11) 自动监控推送（Windows 本地常驻版 · L1 多租户）

抓取支持两种后端，由 config.json 的 `x_auth_mode` 决定：
  * "cookie"（默认推荐）：用浏览器登录态 cookie（auth_token + ct0）走 x.com
    网页端 GraphQL，不产生 X API 读帖费用；底层调用 gallery-dl。
  * "api"：X API v2 付费接口（旧方案），需要 x_bearer_token，按读帖计费。

v2 相对 v1 的变化：
  * 新增 targets：每个 QQ / 群可以订阅不同的博主（一对一、一对多、多对多）
  * 抓取按博主去重：订阅者变多，抓取次数不变
  * 投递按 (帖子, 接收者) 记账：支持部分失败重试，不会重复推送
  * 新订阅者不补历史：从加入时刻起收
  * 轮询频率仍然全局唯一（默认 90 秒）
依赖：pip install -r requirements.txt（httpx；cookie 模式另需 gallery-dl）
"""

import base64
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
from datetime import datetime, timezone, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

try:
    from translator import Translator
except Exception:  # translator.py 不存在时自动降级为"不翻译"
    Translator = None  # type: ignore[assignment]

try:
    from x_cookie_source import (  # noqa: F401 - 类型与异常在下面按需使用
        CookieFetcher,
        XCookieError,
        XCookieInvalid,
        XCookieOutdated,
        XCookieRateLimited,
        gallery_dl_version,
        validate_cookie,
    )
    COOKIE_SOURCE_ERROR: Optional[str] = None
except Exception as _cookie_exc:  # noqa: BLE001 - 缺少依赖时降级为"只能用 API 模式"
    CookieFetcher = None  # type: ignore[assignment]
    XCookieError = XCookieInvalid = XCookieRateLimited = XCookieOutdated = Exception  # type: ignore[assignment,misc]
    gallery_dl_version = lambda: None  # type: ignore[assignment]
    validate_cookie = None  # type: ignore[assignment]
    COOKIE_SOURCE_ERROR = f"{type(_cookie_exc).__name__}: {_cookie_exc}"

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

# X 侧「配置/凭证」类故障的告警：不等 1.5 小时，发现就立刻发，
# 而且只发给测试账号（见 alert_test_only），不打扰群和其他人。
# 按类型各自冷却，避免长期故障天天刷屏。
FIX_ALERT_COOLDOWN = 6 * 3600          # cookie 失效 / gallery-dl 过期
RATE_ALERT_COOLDOWN = 2 * 3600         # X 限流（429）

# 待投递队列：超过这个时间或重试次数就放弃，避免无限堆积
PENDING_MAX_AGE = 24 * 3600
PENDING_MAX_ATTEMPTS = 20
# 投递台账保留天数
DELIVERY_RETENTION_DAYS = 30
# 同一轮里逐个接收者发送的间隔，降低风控概率
SEND_GAP_SECONDS = 0.8
# 单次抓取的条数上限（X 允许 5-100）
DEFAULT_MAX_RESULTS = 100

# 媒体下载：X 的图片 CDN 会偶发 403（WAF / 限流误判），必须重试
MEDIA_RETRIES = 3
MEDIA_RETRY_BACKOFF = (0.6, 1.5, 3.0)
# 视频：默认上限 20 MB（base64 后约 27 MB），超过就改发链接
VIDEO_MAX_MB_DEFAULT = 20
VIDEO_RETRIES = 2
VIDEO_TIMEOUT = 180.0
# 引用原帖最多附带几张图（超了就在信息头标注「本贴含引用内容」）
QUOTED_IMAGE_LIMIT = 3
# 并发抓取位数：gallery-dl 是子进程+网络 IO，4 路足以把 11 位博主从 ~29s 压到 ~7s
COLLECT_CONCURRENCY_DEFAULT = 4
# 轮询间隔的抖动比例（±15%）：避免固定节奏被反爬识别
DEFAULT_POLL_JITTER_RATIO = 0.15
# 用浏览器 UA + Referer 请求 CDN，比默认的 python-httpx/xx 更容易被放行
MEDIA_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MEDIA_REFERER = "https://x.com/"

_log_handlers: List[logging.Handler] = [
    RotatingFileHandler(
        LOG_PATH,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
]
# pythonw 下 sys.stdout 为 None，此时只写文件
if sys.stdout is not None:
    _log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("x2qq")


# ---------------------------------------------------------------------------
# 配置：targets / 订阅计划
# ---------------------------------------------------------------------------
def clean_username(name: Any) -> str:
    return str(name or "").strip().lstrip("@").strip()


def _as_positive_int(value: Any) -> Optional[int]:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _spec(
    kind: str,
    ident: int,
    usernames: List[str],
    retweets: bool,
    replies: bool,
    note: str = "",
    test_only: bool = False,
) -> Dict[str, Any]:
    return {
        "key": f"{'qq' if kind == 'private' else 'group'}:{ident}",
        "type": kind,
        "id": ident,
        "usernames": usernames,
        "exclude_retweets": retweets,
        "exclude_replies": replies,
        # note 只用于识别（日志/体检/界面），test_only 标记「测试用账号」，
        # test_push.py 会默认只发给标了 test_only 的接收者
        "note": note,
        "test_only": test_only,
    }


def normalize_targets(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把 config 解析成统一的 target 列表。

    v2 用 cfg["targets"]；旧配置（无 targets）自动升格成「所有接收者订阅所有博主」，
    行为与 v1 完全一致。
    """
    defaults = cfg.get("defaults") or {}
    default_rt = bool(defaults.get("exclude_retweets", cfg.get("exclude_retweets", True)))
    default_rp = bool(defaults.get("exclude_replies", cfg.get("exclude_replies", True)))

    targets: List[Dict[str, Any]] = []

    raw_targets = cfg.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        seen = set()
        for item in raw_targets:
            if not isinstance(item, dict):
                log.warning("忽略非对象的 target 项：%r", item)
                continue
            kind = str(item.get("type") or "private").strip().lower()
            if kind not in ("private", "group"):
                log.warning("忽略未知 target 类型：%r", item.get("type"))
                continue
            ident = _as_positive_int(item.get("id"))
            if ident is None:
                log.warning("忽略 id 非法的 target：%r", item)
                continue
            names: List[str] = []
            seen_lower = set()
            for name in (item.get("usernames") or []):
                clean = clean_username(name)
                if clean and clean.lower() not in seen_lower:
                    seen_lower.add(clean.lower())
                    names.append(clean)
            if not names:
                log.warning("忽略没有博主名单的 target：%s", item.get("id"))
                continue
            spec = _spec(
                kind,
                ident,
                names,
                bool(item.get("exclude_retweets", default_rt)),
                bool(item.get("exclude_replies", default_rp)),
                note=str(item.get("note") or "").strip(),
                test_only=bool(item.get("test_only", False)),
            )
            if spec["key"] in seen:
                log.warning("忽略重复的 target：%s", spec["key"])
                continue
            seen.add(spec["key"])
            targets.append(spec)
        return targets

    # ---- 旧配置升格 ----
    legacy_names: List[str] = []
    seen_lower = set()
    for name in (cfg.get("x_usernames") or []):
        clean = clean_username(name)
        if clean and clean.lower() not in seen_lower:
            seen_lower.add(clean.lower())
            legacy_names.append(clean)

    for value in (cfg.get("target_qqs") or []):
        ident = _as_positive_int(value)
        if ident:
            targets.append(_spec("private", ident, list(legacy_names), default_rt, default_rp))

    single = _as_positive_int(cfg.get("target_qq"))
    if single and not any(t["key"] == f"qq:{single}" for t in targets):
        targets.insert(0, _spec("private", single, list(legacy_names), default_rt, default_rp))

    group = _as_positive_int(cfg.get("target_group_id"))
    if group:
        targets.append(_spec("group", group, list(legacy_names), default_rt, default_rp))

    if targets:
        log.info("检测到 v1 配置，已自动升格为 %d 个订阅者（每人订阅全部博主）", len(targets))
    return targets


def build_plan(targets: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """博主 -> [订阅它的 target...]"""
    plan: Dict[str, List[Dict[str, Any]]] = {}
    for spec in targets:
        for name in spec["usernames"]:
            plan.setdefault(name.lower(), []).append(spec)
    return plan


def display_name_of(targets: List[Dict[str, Any]]) -> str:
    return "、".join(spec["key"] for spec in targets) or "（无）"


def resolve_auth_mode(cfg: Dict[str, Any]) -> str:
    """决定用 cookie 还是 API。未显式配置时：有 cookie 就用 cookie，否则回落 API。"""
    mode = str(cfg.get("x_auth_mode") or "").strip().lower()
    if mode in ("cookie", "api"):
        return mode
    cookies = cfg.get("x_cookies")
    if isinstance(cookies, dict) and str(cookies.get("auth_token") or "").strip():
        return "cookie"
    return "api"


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"未找到配置文件：{CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8-sig") as f:
        cfg = json.load(f)

    mode = resolve_auth_mode(cfg)
    if mode == "cookie":
        if CookieFetcher is None or validate_cookie is None:
            raise ValueError(
                "配置为 cookie 模式，但 x_cookie_source.py 无法加载："
                f"{COOKIE_SOURCE_ERROR or '未知原因'}"
            )
        try:
            cfg["x_cookies"] = validate_cookie(cfg.get("x_cookies"))
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if gallery_dl_version() is None:
            raise ValueError(
                "cookie 模式依赖 gallery-dl，但当前环境没有安装："
                "请在项目目录执行 python -m pip install -r requirements.txt"
            )
    else:
        token = str(cfg.get("x_bearer_token") or "")
        if not token or "替换为" in token:
            raise ValueError(
                "API 模式需要在 config.json 中填写有效的 x_bearer_token"
                "（或把 x_auth_mode 改成 cookie 并用 x_cookies 登录）"
            )

    cfg["_x_auth_mode"] = mode

    targets = normalize_targets(cfg)
    if not targets:
        raise ValueError("config.json 里没有任何有效的推送目标（targets 或 target_qq/target_group_id）")

    names = sorted({name for spec in targets for name in spec["usernames"]})
    if not names:
        raise ValueError("config.json 里没有任何要监控的博主")

    cfg["_targets"] = targets
    cfg["_usernames"] = names
    return cfg


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------
def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA busy_timeout = 5000")
    # 抓取游标：每位博主一条，全局唯一
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            display_name TEXT,
            last_tweet_id TEXT
        )
        """
    )
    # 审计用（v1 遗留，保留写入但不再作为去重依据）
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sent_tweets (
            tweet_id TEXT PRIMARY KEY,
            sent_at TEXT NOT NULL
        )
        """
    )
    # 订阅关系 + 每位订阅者自己的起点（"历史不补"靠它实现）
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS subscriptions (
            target_key TEXT NOT NULL,
            username TEXT NOT NULL,
            since_tweet_id TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (target_key, username)
        )
        """
    )
    # 投递台账：按 (帖子, 接收者) 去重
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS deliveries (
            tweet_id TEXT NOT NULL,
            target_key TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY (tweet_id, target_key)
        )
        """
    )
    # 待投递队列：游标推进后仍可重试
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending (
            tweet_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_created ON pending(created_at)")
    conn.commit()
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def seed_subscriptions(
    conn: sqlite3.Connection, targets: List[Dict[str, Any]]
) -> Dict[Tuple[str, str], Optional[str]]:
    """为每个 (接收者, 博主) 补齐订阅行，返回 since 映射。

    新订阅者的起点 = 该博主当前的抓取游标（即"此刻之前的历史一律不补"）。
    若该博主还没建立基线，先写 NULL，等首轮建基线后回填。
    """
    since: Dict[Tuple[str, str], Optional[str]] = {}
    created = 0
    for spec in targets:
        for name in spec["usernames"]:
            key = name.lower()
            row = conn.execute(
                "SELECT since_tweet_id FROM subscriptions WHERE target_key = ? AND username = ?",
                (spec["key"], key),
            ).fetchone()
            if row is None:
                cursor = conn.execute(
                    "SELECT last_tweet_id FROM users WHERE username = ?", (key,)
                ).fetchone()
                start = cursor[0] if cursor else None
                conn.execute(
                    "INSERT OR IGNORE INTO subscriptions (target_key, username, since_tweet_id, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (spec["key"], key, start, now_iso()),
                )
                since[(spec["key"], key)] = start
                created += 1
            else:
                since[(spec["key"], key)] = row[0]
    if created:
        conn.commit()
        log.info("新增 %d 条订阅关系（不补历史，从当前进度开始）", created)
    return since


def backfill_subscriptions(conn: sqlite3.Connection, username: str, baseline: str) -> None:
    """博主首次建基线后，把还没起点的订阅者起点对齐到该基线。"""
    rows = conn.execute(
        "SELECT target_key FROM subscriptions WHERE username = ? AND since_tweet_id IS NULL",
        (username.lower(),),
    ).fetchall()
    if not rows:
        return
    conn.execute(
        "UPDATE subscriptions SET since_tweet_id = ? WHERE username = ? AND since_tweet_id IS NULL",
        (baseline, username.lower()),
    )
    conn.commit()
    log.info("已为 %d 位订阅者回填 @%s 的起始基线 %s", len(rows), username, baseline)


def prune_orphan_subscriptions(conn: sqlite3.Connection, targets: List[Dict[str, Any]]) -> None:
    """清理已从 config 移除的接收者的订阅行。"""
    valid = {spec["key"] for spec in targets}
    rows = conn.execute("SELECT DISTINCT target_key FROM subscriptions").fetchall()
    orphans = [r[0] for r in rows if r[0] not in valid]
    for key in orphans:
        conn.execute("DELETE FROM subscriptions WHERE target_key = ?", (key,))
    if orphans:
        conn.commit()
        log.info("已清理 %d 个已移除接收者的订阅记录：%s", len(orphans), "、".join(orphans))


def enumerate_subscription_since(conn: sqlite3.Connection) -> Dict[Tuple[str, str], Optional[str]]:
    return {
        (row[0], row[1]): row[2]
        for row in conn.execute("SELECT target_key, username, since_tweet_id FROM subscriptions")
    }


def delivery_exists(conn: sqlite3.Connection, tweet_id: str, target_key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM deliveries WHERE tweet_id = ? AND target_key = ?",
        (tweet_id, target_key),
    ).fetchone()
    return row is not None


def record_delivery(conn: sqlite3.Connection, tweet_id: str, target_key: str, sent_at: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO deliveries (tweet_id, target_key, sent_at) VALUES (?, ?, ?)",
        (tweet_id, target_key, sent_at),
    )
    conn.commit()


def prune_deliveries(conn: sqlite3.Connection, days: int = DELIVERY_RETENTION_DAYS) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    cur = conn.execute("DELETE FROM deliveries WHERE sent_at < ?", (cutoff,))
    if cur.rowcount:
        conn.commit()
        log.info("已清理 %d 条 %d 天前的投递记录", cur.rowcount, days)


def enqueue_pending(
    conn: sqlite3.Connection,
    username: str,
    tweet: Dict[str, Any],
    media: Dict[str, str],
    translation: Optional[str] = None,
) -> None:
    payload = json.dumps(
        {"tweet": tweet, "media": media, "translation": translation},
        ensure_ascii=False,
    )
    conn.execute(
        "INSERT OR IGNORE INTO pending (tweet_id, username, payload, created_at, attempts)"
        " VALUES (?, ?, ?, ?, 0)",
        (tweet["id"], username.lower(), payload, now_iso()),
    )


def load_pending(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT tweet_id, username, payload, created_at, attempts FROM pending ORDER BY created_at ASC"
    ).fetchall()
    out = []
    for tid, username, payload, created_at, attempts in rows:
        try:
            body = json.loads(payload)
        except Exception:
            log.error("待投递数据损坏，丢弃：%s", tid)
            conn.execute("DELETE FROM pending WHERE tweet_id = ?", (tid,))
            conn.commit()
            continue
        out.append(
            {
                "tweet_id": tid,
                "username": username,
                "tweet": body.get("tweet") or {},
                "media": body.get("media") or {},
                "translation": body.get("translation"),
                "created_at": created_at,
                "attempts": attempts,
            }
        )
    return out


def finish_pending(conn: sqlite3.Connection, tweet_id: str) -> None:
    conn.execute("DELETE FROM pending WHERE tweet_id = ?", (tweet_id,))
    conn.commit()


def bump_attempts(conn: sqlite3.Connection, tweet_id: str) -> int:
    conn.execute("UPDATE pending SET attempts = attempts + 1 WHERE tweet_id = ?", (tweet_id,))
    conn.commit()
    row = conn.execute("SELECT attempts FROM pending WHERE tweet_id = ?", (tweet_id,)).fetchone()
    return int(row[0]) if row else 0


def is_tweet_sent(conn: sqlite3.Connection, tweet_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM sent_tweets WHERE tweet_id = ?", (tweet_id,)).fetchone()
    return row is not None


def mark_tweet_sent(conn: sqlite3.Connection, tweet_id: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO sent_tweets (tweet_id, sent_at) VALUES (?, ?)",
        (tweet_id, now_iso()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# X 侧
# ---------------------------------------------------------------------------
def format_bj_time(iso_str: Optional[str]) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        bj = dt.astimezone(timezone(timedelta(hours=8)))
        return bj.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return iso_str


def resolve_user(
    x_client: httpx.Client, conn: sqlite3.Connection, username: str
) -> Dict[str, Any]:
    clean_name = clean_username(username)
    row = conn.execute(
        "SELECT user_id, display_name, last_tweet_id FROM users WHERE username = ?",
        (clean_name.lower(),),
    ).fetchone()
    if row:
        return {
            "username": clean_name,
            "user_id": row[0],
            "display_name": row[1] or clean_name,
            "last_tweet_id": row[2],
        }

    # 仅在首次遇到该用户名时调用一次 /2/users/by/username，缓存 user_id 省 $0.010/次
    url = f"https://api.x.com/2/users/by/username/{clean_name}"
    resp = x_client.get(url)
    resp.raise_for_status()
    data = resp.json().get("data")
    if not data:
        raise RuntimeError(f"X API 未找到用户 @{clean_name}：{resp.text}")

    user_id = data["id"]
    display_name = data.get("name", clean_name)
    conn.execute(
        "INSERT OR REPLACE INTO users (username, user_id, display_name, last_tweet_id) VALUES (?, ?, ?, NULL)",
        (clean_name.lower(), user_id, display_name),
    )
    conn.commit()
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

    resp = x_client.get(url, params=params)
    resp.raise_for_status()
    return resp.json()


def download_image_as_base64(client: httpx.Client, img_url: str) -> Optional[str]:
    """下载配图并转 base64。CDN 偶发 403，失败会退避重试，最终失败返回 None。"""
    headers = {"User-Agent": MEDIA_UA, "Referer": MEDIA_REFERER}
    last_error = ""
    for attempt in range(MEDIA_RETRIES):
        try:
            resp = client.get(img_url, headers=headers, timeout=25.0)
            resp.raise_for_status()
            encoded = base64.b64encode(resp.content).decode("ascii")
            if attempt:
                log.info("配图第 %d 次重试成功：%s", attempt + 1, img_url[:70])
            return f"base64://{encoded}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < MEDIA_RETRIES - 1:
                delay = MEDIA_RETRY_BACKOFF[min(attempt, len(MEDIA_RETRY_BACKOFF) - 1)]
                log.warning(
                    "下载配图失败（第 %d/%d 次），%.1fs 后重试：%s | %s",
                    attempt + 1,
                    MEDIA_RETRIES,
                    delay,
                    str(exc)[:100],
                    img_url[:70],
                )
                time.sleep(delay)
    log.warning("配图下载最终失败（重试 %d 次），将改为 URL 直传：%s | %s",
                MEDIA_RETRIES, img_url[:70], last_error[:100])
    return None


def _console_python() -> str:
    """pythonw 启动时，子进程要用 python.exe 才能拿到 stdout。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        alt = exe.with_name("python.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def _child_env() -> Dict[str, str]:
    """子进程环境：清掉代理变量（代理只由 config 的 proxy_url 决定）。"""
    env = dict(os.environ)
    for key in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
    ):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _download_url_as_base64(
    client: httpx.Client, url: str, max_bytes: int
) -> Optional[str]:
    """下载单个 URL 并转 base64；超上限或多次失败返回 None。"""
    headers = {"User-Agent": MEDIA_UA, "Referer": MEDIA_REFERER}
    last_error = ""
    for attempt in range(VIDEO_RETRIES):
        started = time.time()
        try:
            resp = client.get(url, headers=headers, timeout=VIDEO_TIMEOUT)
            resp.raise_for_status()
            size = len(resp.content)
            if size > max_bytes:
                log.warning(
                    "视频 %.1f MB 超过上限 %.1f MB：%s",
                    size / 1048576,
                    max_bytes / 1048576,
                    url[:70],
                )
                return None
            encoded = base64.b64encode(resp.content).decode("ascii")
            log.info(
                "视频下载完成：%.1f MB（%.1fs），base64 后 %.1f MB",
                size / 1048576,
                time.time() - started,
                len(encoded) / 1048576,
            )
            return f"base64://{encoded}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < VIDEO_RETRIES - 1:
                delay = MEDIA_RETRY_BACKOFF[min(attempt, len(MEDIA_RETRY_BACKOFF) - 1)]
                log.warning(
                    "视频下载失败（第 %d/%d 次），%.1fs 后重试：%s | %s",
                    attempt + 1,
                    VIDEO_RETRIES,
                    delay,
                    str(exc)[:100],
                    url[:70],
                )
                time.sleep(delay)
    log.warning(
        "视频下载最终失败（重试 %d 次）：%s | %s",
        VIDEO_RETRIES,
        url[:70],
        last_error[:100],
    )
    return None


def _ytdlp_pick_variant(
    tweet_url: str, max_bytes: int, proxy: Optional[str]
) -> Optional[str]:
    """用 yt-dlp 列出所有视频档位，挑「装得下的最高画质」直链。

    gallery-dl 只给最高码率那一条，超限就只剩发链接这一条路；
    这里用 yt-dlp 的 -J 拿到完整档位表（http-* 是可直接下载的 mp4），
    在不超过上限的前提下选分辨率最高的。没装 yt-dlp 就返回 None。
    """
    try:
        from importlib.metadata import version  # noqa: PLC0415

        version("yt-dlp")
    except Exception:  # noqa: BLE001
        log.info("未安装 yt-dlp，视频超限时只能发链接")
        return None
    cmd = [_console_python(), "-m", "yt_dlp", "-J", "--no-playlist", tweet_url]
    if proxy:
        cmd += ["--proxy", proxy]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=180,
            env=_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("yt-dlp 列档位失败：%s", exc)
        return None
    if proc.returncode != 0 or not proc.stdout:
        log.warning(
            "yt-dlp 列档位失败（exit=%s）：%s",
            proc.returncode,
            proc.stderr.decode("utf-8", "replace")[-160:],
        )
        return None
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        log.warning("yt-dlp 输出不是合法 JSON")
        return None
    candidates = []
    for fmt in data.get("formats") or []:
        if fmt.get("protocol") != "https":
            continue
        url = fmt.get("url") or ""
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        height = int(fmt.get("height") or 0)
        if not url or not size or height <= 0 or size > max_bytes:
            continue
        candidates.append((height, size, url))
    if not candidates:
        log.warning(
            "yt-dlp 也找不到 ≤%.1f MB 的档位，改为发链接",
            max_bytes / 1048576,
        )
        return None
    candidates.sort(reverse=True)
    height, size, url = candidates[0]
    log.info("yt-dlp 选档：%dpx / %.1f MB", height, size / 1048576)
    return url


def download_video_as_base64(
    client: httpx.Client,
    video_url: str,
    max_bytes: int,
    tweet_url: str = "",
    proxy: Optional[str] = None,
) -> Optional[str]:
    """下载视频并转 base64。

    优先用 gallery-dl 给的**最高画质**直链；超过上限时，如果装了 yt-dlp，
    就降档到「装得下的最高画质」再试一次；都不行才返回 None（调用方发链接）。
    """
    encoded = _download_url_as_base64(client, video_url, max_bytes)
    if encoded:
        return encoded
    if not tweet_url:
        return None
    picked = _ytdlp_pick_variant(tweet_url, max_bytes, proxy)
    if not picked:
        return None
    log.info("最高画质超限，改用较低档位重试：%s", picked[:80])
    return _download_url_as_base64(client, picked, max_bytes)


def build_media_map(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """媒体索引：key -> {url, type, duration, width, height}。

    `type` 区分 photo / video / animated_gif，上层据此决定发图片还是视频。
    注意 X API v2 对视频只给 `preview_image_url`（封面图），没有视频直链；
    这种缺 url 的情况按图片处理，避免把封面图当视频去下载。
    """
    media_map: Dict[str, Dict[str, Any]] = {}
    for m in payload.get("includes", {}).get("media", []):
        key = m.get("media_key")
        if not key:
            continue
        url = m.get("url")
        kind = str(m.get("type") or "photo").lower()
        if not url:
            url = m.get("preview_image_url")
            kind = "photo"  # 只有封面图 → 当图片发
        if not url:
            continue
        media_map[key] = {
            "url": url,
            "type": kind,
            "duration": m.get("duration"),
            "width": m.get("width"),
            "height": m.get("height"),
        }
    return media_map


def media_entry(entry: Any) -> Dict[str, Any]:
    """兼容两种 media_map 值：改造前是 URL 字符串，改造后是 dict。"""
    if isinstance(entry, str):
        return {"url": entry, "type": "photo"}
    if isinstance(entry, dict):
        return entry
    return {}


# ---------------------------------------------------------------------------
# QQ 侧
# ---------------------------------------------------------------------------
class ProtocolSideError(httpx.TransportError):
    """协议端（SnowLuma / LLBot / NapCat）不可用：进程没起、未登录、Token 不匹配等。

    继承自 httpx.TransportError，因此会走主循环里「连接类失败」的分支，
    与代理未就绪 / 断网共用同一套告警阈值（默认 1.5 小时）。
    """


def qq_headers(cfg: Dict[str, Any]) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    token = cfg.get("napcat_token")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def probe_protocol_side(qq_client: httpx.Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """每轮顺手确认协议端在线且已登录 QQ（本地调用，不产生任何 API 费用）。"""
    base_url = cfg["napcat_http_url"].rstrip("/")
    resp = qq_client.post(
        f"{base_url}/get_login_info",
        headers=qq_headers(cfg),
        json={},
        timeout=10.0,
    )
    if resp.status_code != 200:
        raise ProtocolSideError(
            f"协议端 /get_login_info 返回 HTTP {resp.status_code}（Token 不匹配或服务未就绪）"
        )
    data = (resp.json() or {}).get("data") or {}
    if not data.get("user_id"):
        raise ProtocolSideError("协议端未登录任何 QQ 账号（请在协议端 WebUI 扫码登录）")
    return data


def send_to_target(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    segments: List[Dict[str, Any]],
    timeout: float = 15.0,
) -> None:
    """只发给一个接收者。失败抛异常，不影响其他接收者。"""
    base_url = cfg["napcat_http_url"].rstrip("/")
    if spec["type"] == "group":
        resp = qq_client.post(
            f"{base_url}/send_group_msg",
            headers=qq_headers(cfg),
            json={"group_id": int(spec["id"]), "message": segments},
            timeout=timeout,
        )
    else:
        resp = qq_client.post(
            f"{base_url}/send_private_msg",
            headers=qq_headers(cfg),
            json={"user_id": int(spec["id"]), "message": segments},
            timeout=timeout,
        )
    resp.raise_for_status()


def send_with_video_policy(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    segments: List[Dict[str, Any]],
) -> None:
    """按协议端规则发送：video 段必须单独成一条消息。

    SnowLuma 会直接拒绝「文本 + 视频」混排的消息：
        message element "video" must be the only segment in a message
    所以这里拆成「先文本、后视频」，视频给更长的超时（QQ 上传视频比图文慢）。
    """
    videos = [seg for seg in segments if seg.get("type") == "video"]
    others = [seg for seg in segments if seg.get("type") != "video"]
    if not videos:
        send_to_target(qq_client, cfg, spec, segments)
        return
    if others:
        send_to_target(qq_client, cfg, spec, others)
        time.sleep(SEND_GAP_SECONDS)
    for video in videos:
        send_to_target(qq_client, cfg, spec, [video], timeout=120.0)
        time.sleep(SEND_GAP_SECONDS)


def broadcast(qq_client: httpx.Client, cfg: Dict[str, Any], segments: List[Dict[str, Any]]) -> int:
    """发给所有接收者（仅"确实需要全员都知道"的场景才用）。

    常规运维告警一律走 alert_test_only，只发测试账号（bot 主主力号），
    避免测试消息和故障告警打扰群和其他人。这个函数保留作备用。
    """
    targets = cfg.get("_targets") or normalize_targets(cfg)
    sent = 0
    for spec in targets:
        try:
            send_to_target(qq_client, cfg, spec, segments)
            sent += 1
        except Exception as exc:
            log.error("告警发送到 %s 失败: %s", spec["key"], exc)
    return sent


def alert_test_only(qq_client: httpx.Client, cfg: Dict[str, Any], text: str) -> bool:
    """把所有运维告警只发给「测试账号」，不打扰群和其他接收者。

    告警是给运维自己看的（cookie 失效 / gallery-dl 过期 / 限流 /
    代理与网络异常 / 协议端掉线），所以默认只发 config 里标了 `test_only`
    的接收者；万一没标，退化为第一个私聊对象，绝不群发。
    """
    targets = [spec for spec in (cfg.get("_targets") or []) if spec.get("test_only")]
    if not targets:
        targets = [spec for spec in (cfg.get("_targets") or []) if spec["type"] == "private"][:1]
    if not targets:
        log.warning("没有可用的测试账号，告警只写日志：%s", text.splitlines()[0][:80])
        return False
    segments = [{"type": "text", "data": {"text": text}}]
    sent = 0
    for spec in targets:
        try:
            send_to_target(qq_client, cfg, spec, segments)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            log.error("测试账号告警发送失败（%s）：%s", spec["key"], exc)
    if sent:
        log.warning(
            "告警已发送到 %s：%s",
            "、".join(spec["key"] for spec in targets),
            text.splitlines()[0],
        )
    return sent > 0


# ---------------------------------------------------------------------------
# gallery-dl 过期自愈：升级 + 重启一次
# ---------------------------------------------------------------------------
GALLERY_DL_FLAG = BASE_DIR / "gallery_dl_upgrade.flag"


def _gallery_upgrade_recently(cooldown: float = 6 * 3600) -> bool:
    """最近 6 小时内是否已经尝试过自动升级（避免死循环重启）。"""
    try:
        return time.time() - float(GALLERY_DL_FLAG.read_text(encoding="utf-8").strip()) < cooldown
    except Exception:  # noqa: BLE001
        return False


def _mark_gallery_upgrade() -> None:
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
# 投递判定与内容构造
# ---------------------------------------------------------------------------
def tweet_is_retweet(tweet: Dict[str, Any]) -> bool:
    return any(r.get("type") == "retweeted" for r in (tweet.get("referenced_tweets") or []))


def tweet_is_reply(tweet: Dict[str, Any]) -> bool:
    return any(r.get("type") == "replied_to" for r in (tweet.get("referenced_tweets") or []))


def passes_filter(tweet: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    if spec["exclude_retweets"] and tweet_is_retweet(tweet):
        return False
    if spec["exclude_replies"] and tweet_is_reply(tweet):
        return False
    return True


def build_segments(
    user: Dict[str, Any],
    tweet: Dict[str, Any],
    media_map: Dict[str, Any],
    x_client: httpx.Client,
    image_cache: Dict[str, str],
    media_client: Optional[httpx.Client] = None,
    translation: Optional[str] = None,
    translate_prefix: str = "【译】",
    cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    tid = tweet["id"]
    ts = format_bj_time(tweet.get("created_at"))
    link = f"https://x.com/{user['username']}/status/{tid}"
    downloader = media_client or x_client

    # ---- 引用内容：文字块 + 最多 3 张原帖配图 ----
    quoted = tweet.get("quoted") or {}
    q_text = str(quoted.get("text") or "").strip()
    q_author = str(quoted.get("author_nick") or quoted.get("author") or "原帖")
    q_images = [u for u in (quoted.get("images") or []) if u]
    q_videos = [u for u in (quoted.get("videos") or []) if u]

    quoted_image_segs: List[Dict[str, Any]] = []
    quoted_overflow = False
    quoted_failed = False
    for img_url in q_images[:QUOTED_IMAGE_LIMIT]:
        cached = image_cache.get(img_url)
        if cached is None:
            cached = download_image_as_base64(downloader, img_url) or ""
            image_cache[img_url] = cached
        if cached:
            quoted_image_segs.append({"type": "image", "data": {"file": cached}})
        else:
            quoted_failed = True
    if len(q_images) > QUOTED_IMAGE_LIMIT:
        quoted_overflow = True

    header = f"【X 更新】{user['display_name']} (@{user['username']})"
    if quoted_overflow or quoted_failed:
        # 引用图没展示全（超 3 张或下载失败）→ 在信息头提醒去看原帖
        header += "（本贴含引用内容，见原帖）"
    header += "\n"
    if ts:
        header += f"时间：{ts}\n"

    body = f"\n{tweet.get('text', '').strip()}\n"
    if q_text:
        q_flat = " ".join(q_text.split())
        if len(q_flat) > 200:
            q_flat = q_flat[:200].rstrip() + "…"
        body += f"\n> 引用 @{q_author}：{q_flat}\n"
    elif q_images:
        tail = "，完整内容见原帖" if (quoted_overflow or quoted_failed) else ""
        body += f"\n> 引用 @{q_author}：（图片帖，另附 {len(quoted_image_segs)} 张原帖配图{tail}）\n"
    elif q_videos:
        body += f"\n> 引用 @{q_author}：（视频帖，详见原帖）\n"

    if translation:
        body += f"\n{translate_prefix}{translation.strip()}\n"
    body += f"\n原文：{link}"
    segments: List[Dict[str, Any]] = [{"type": "text", "data": {"text": header + body}}]

    video_on = bool((cfg or {}).get("download_video", True))
    try:
        video_max_mb = int((cfg or {}).get("video_max_mb") or VIDEO_MAX_MB_DEFAULT)
    except (TypeError, ValueError):
        video_max_mb = VIDEO_MAX_MB_DEFAULT
    video_max_bytes = max(1, video_max_mb) * 1024 * 1024

    downloader = media_client or x_client
    for media_key in (tweet.get("attachments", {}).get("media_keys") or [])[:4]:
        info = media_entry(media_map.get(media_key))
        media_url = str(info.get("url") or "")
        if not media_url:
            continue
        kind = str(info.get("type") or "photo").lower()

        # ---- 视频：下载后 base64 直发，失败/超限就退回链接 ----
        if kind in ("video", "animated_gif"):
            if not video_on:
                log.info("已关闭视频推送，跳过视频：%s", media_url[:70])
                continue
            cached = image_cache.get(media_url)
            if cached is None:
                cached = download_video_as_base64(
                    downloader,
                    media_url,
                    video_max_bytes,
                    tweet_url=link,
                    proxy=str((cfg or {}).get("proxy_url") or "").strip() or None,
                ) or ""
                image_cache[media_url] = cached
            if cached:
                segments.append({"type": "video", "data": {"file": cached}})
            else:
                segments.append({"type": "text", "data": {"text": "（视频见原帖）"}})
            continue

        # ---- 图片 ----
        if media_url not in image_cache:
            encoded = download_image_as_base64(downloader, media_url)
            # 用空串记住"这轮下载失败过"，避免同一条帖对多个接收者反复重试
            image_cache[media_url] = encoded or ""
        encoded = image_cache[media_url]
        if encoded:
            segments.append({"type": "image", "data": {"file": encoded}})
        else:
            # 兜底：把远程 URL 交给协议端，让它用自己的网络栈去下载
            segments.append({"type": "image", "data": {"file": media_url}})
            log.info("配图改为 URL 直传，交由协议端下载：%s", media_url[:80])

    # 引用原帖的配图接在主帖图片后面（最多 QUOTED_IMAGE_LIMIT 张）
    segments.extend(quoted_image_segs)
    return segments


# ---------------------------------------------------------------------------
# 轮询
# ---------------------------------------------------------------------------
class ApiFetcher:
    """X API v2 后端（付费旧方案，保留用于回滚：把 x_auth_mode 改成 "api"）。"""

    mode = "api"

    def __init__(self, client: httpx.Client, cfg: Dict[str, Any]) -> None:
        self.client = client
        self.cfg = cfg

    def resolve(self, conn: sqlite3.Connection, username: str) -> Dict[str, Any]:
        return resolve_user(self.client, conn, username)

    def save_user(self, conn: sqlite3.Connection, user: Dict[str, Any]) -> None:
        return None  # resolve_user 已经写过数据库

    def fetch(
        self,
        user: Dict[str, Any],
        since_id: Optional[str],
        exclude_retweets: bool,
        exclude_replies: bool,
        max_results: int = DEFAULT_MAX_RESULTS,
    ) -> Dict[str, Any]:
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
    # 引用推文缓存：同一条被引用帖可能被多位博主引用，一轮只抓一次
    quoted_cache: Dict[str, Dict[str, Any]] = {}

    # 1) 先在本地解析 user（sqlite 单连接，不能并发）
    resolved: List[Tuple[str, Dict[str, Any], bool, bool]] = []
    for username, specs in plan.items():
        user = fetcher.resolve(conn, username)
        users[username] = user
        # 只有当所有订阅者都不需要转推/回复时，才让服务端过滤（省流量也省钱）
        exclude_retweets = all(spec["exclude_retweets"] for spec in specs)
        exclude_replies = all(spec["exclude_replies"] for spec in specs)
        resolved.append((username, user, exclude_retweets, exclude_replies))

    # 2) 并发抓取：gallery-dl 是子进程 + 网络 IO，串行时 11 位博主约 29 秒，
    #    4 路并发压到约 7 秒；请求数不变（每位博主仍是 2 个请求）。
    def _fetch_one(
        item: Tuple[str, Dict[str, Any], bool, bool]
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[BaseException]]:
        username, user, exclude_retweets, exclude_replies = item
        try:
            payload = fetcher.fetch(
                user,
                user["last_tweet_id"],
                exclude_retweets,
                exclude_replies,
                max_results,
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

    # 3) 任一博主失败则抛出（保持原来「整轮中止」的语义）
    for _name, _payload, _exc in fetched:
        if _exc is not None:
            raise _exc

    # 4) 串行处理：翻译、引用抓取、入队都涉及 sqlite，不能并发
    for username, payload, _exc in fetched:
        user = users[username]
        # cookie 模式：user_id / 昵称是随 timeline 一起解析出来的，回填缓存
        if payload.get("_user"):
            user.update(payload["_user"])
            fetcher.save_user(conn, user)
        tweets = payload.get("data") or []
        if not tweets:
            log.info("@%s 暂无新动态", user["username"])
            continue

        # 按 Snowflake ID 升序，避免置顶帖导致漏判或乱序
        tweets.sort(key=lambda t: int(t["id"]))
        max_id = str(max(int(t["id"]) for t in tweets))

        # 首次初始化：只记录基准，不刷屏历史
        if user["last_tweet_id"] is None and not notify_on_first:
            conn.execute(
                "UPDATE users SET last_tweet_id = ? WHERE username = ?",
                (max_id, user["username"].lower()),
            )
            for t in tweets:
                mark_tweet_sent(conn, t["id"])
            conn.commit()
            backfill_subscriptions(conn, user["username"], max_id)
            log.info(
                "首次初始化 @%s，已记录基准 tweet_id=%s（后续新帖将自动推送）",
                user["username"],
                max_id,
            )
            continue

        media_map = build_media_map(payload)
        # 有新帖要翻译时，先把翻译模型拉进显存。
        # 轮末卸载模型后，下一个真实翻译请求会撞 llama-server 启动窗口（直接 500）。
        fresh = [
            t for t in tweets
            if (not user["last_tweet_id"] or int(t["id"]) > int(user["last_tweet_id"]))
            and not is_tweet_sent(conn, t["id"])
        ]
        if translator is not None and fresh and hasattr(translator, "warmup"):
            translator.warmup()
        queued = 0
        for t in tweets:
            if user["last_tweet_id"] and int(t["id"]) <= int(user["last_tweet_id"]):
                continue
            if is_tweet_sent(conn, t["id"]):
                # v1 时代已经推送过的帖（v1 是全体接收者都收到过），不再重复入队
                continue
            # 引用块：timeline 只给被引用推文的 id，这里补抓一次正文和作者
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
                    translation = translator.maybe_translate(t.get("text", ""))
                except Exception as exc:  # noqa: BLE001
                    log.warning("翻译出错（忽略，按原文推送）：%s", exc)
            enqueue_pending(conn, user["username"], t, media_map, translation=translation)
            queued += 1

        conn.execute(
            "UPDATE users SET last_tweet_id = ? WHERE username = ?",
            (max_id, user["username"].lower()),
        )
        conn.commit()
        if queued:
            log.info("@%s 抓到 %d 条新帖，已入待投递队列", user["username"], queued)
        if payload.get("_limit_reached") or len(tweets) >= max_results:
            # 只有真的漏掉新帖时才值得提醒；平时每轮都提示会刷屏
            if queued:
                log.warning(
                    "@%s 单轮返回达到上限 %d 条，可能还有更多新帖未取到（下轮会继续）",
                    user["username"],
                    max_results,
                )
            else:
                log.debug("@%s 拉取条数达到上限 %d，但本轮没有新帖", user["username"], max_results)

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
) -> None:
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
        user = users.get(username.lower()) or {
            "username": username,
            "display_name": username,
        }

        undelivered = 0
        for spec in specs:
            since = since_map.get((spec["key"], username.lower()))
            if since and int(tid) <= int(since):
                continue  # 该订阅者加入之前的历史帖，不补
            if not passes_filter(tweet, spec):
                continue
            if delivery_exists(conn, tid, spec["key"]):
                continue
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
                )
                send_with_video_policy(qq_client, cfg, spec, segments)
                record_delivery(conn, tid, spec["key"], now_iso())
                mark_tweet_sent(conn, tid)
                delivered_total += 1
                log.info("已推送 @%s 的 1 条新动态 -> %s", user["username"], spec["key"])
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
) -> None:
    targets = cfg["_targets"]
    plan = build_plan(targets)

    # 先确认协议端在线且已登录：QQ 端掉线也要计入「连接失败」计时
    probe_protocol_side(qq_client, cfg)

    since_map = seed_subscriptions(conn, targets)
    prune_orphan_subscriptions(conn, targets)
    prune_deliveries(conn)

    try:
        users = collect_new_tweets(
            x_client, conn, cfg, plan, translator=translator, fetcher=fetcher
        )
        since_map.update(enumerate_subscription_since(conn))
        deliver_pending(x_client, qq_client, conn, cfg, plan, users, since_map,
                        media_client=media_client)
    finally:
        # 一轮的翻译任务做完就释放模型，避免 7.6B 模型常驻显存把机器拖卡
        if translator is not None and getattr(translator, "unload_after_round", False):
            translator.release()


def main() -> None:
    try:
        cfg = load_config()
    except (ValueError, FileNotFoundError) as exc:
        # 空配置 / 没填目标时给一句人能看懂的提示（pythonw 下没有控制台）
        log.error("启动失败：%s", exc)
        log.error(
            "请先复制 config.example.json 为 config.json 并填好 cookie、协议端和推送目标，"
            "或双击 2_配置向导.bat 生成一份"
        )
        sys.exit(1)
    conn = init_db()

    translator = None
    if Translator is not None:
        try:
            translator = Translator(cfg.get("translate"))
        except Exception as exc:  # noqa: BLE001
            log.warning("翻译模块初始化失败，将只发原文：%s", exc)
    elif (cfg.get("translate") or {}).get("enable"):
        log.warning("config 启用了翻译，但同目录缺少 translator.py，已忽略翻译")

    proxy = cfg.get("proxy_url") or None
    mode = cfg.get("_x_auth_mode") or resolve_auth_mode(cfg)
    # cookie 模式不需要 Authorization 头（登录态在 cookie 里）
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
        log.info(
            "  订阅 %s%s：@%s（转推=%s，回复=%s）",
            spec["key"],
            f"（{spec['note']}）" if spec.get("note") else "",
            "、@".join(spec["usernames"]),
            "排除" if spec["exclude_retweets"] else "包含",
            "排除" if spec["exclude_replies"] else "包含",
        )

    consecutive_errors = 0
    status_errors = 0
    connect_fail_since: Optional[float] = None
    last_alert_ts: Optional[float] = None
    last_connect_alert_ts: Optional[float] = None
    # X 限流时把下一轮整体推迟（指数退避，最多 15 分钟），成功后复位
    rate_limit_hits = 0
    extra_wait = 0.0
    # X 侧配置类故障的告警冷却（只发测试账号，见 alert_test_only）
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
    # media_client 单独一条：图片 CDN 不需要 API Token，改用浏览器 UA/Referer 降低被拦概率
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
            try:
                poll_once(x_client, qq_client, conn, cfg, media_client=media_client,
                          translator=translator, fetcher=fetcher)
                consecutive_errors = 0
                status_errors = 0
                connect_fail_since = None
                rate_limit_hits = 0
                extra_wait = 0.0
                # 故障恢复后清空冷却，下次出问题能立刻再通知
                last_fix_alert_ts = None
                last_outdated_alert_ts = None
                last_rate_alert_ts = None
            except XCookieInvalid as exc:
                # cookie 失效不会自愈，必须人工重新复制 cookie → 立刻只通知测试号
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
                # gallery-dl 跟不上 X 前端改版：升级依赖即可恢复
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
                # 自动升级 + 重启：先排除代理/网络问题，且只有版本真的变化才重启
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
                            # 版本没变 → 多半是 X 临时抽风/账号限制导致的误判，
                            # 撤掉冷却标记，别挡住真正过期时的自愈
                            _clear_gallery_upgrade_flag()
            except XCookieRateLimited as exc:
                consecutive_errors += 1
                rate_limit_hits += 1
                # 指数退避：90 → 180 → 360 …，上限 15 分钟；成功一轮后自动复位
                extra_wait = min(float(interval) * (2 ** min(rate_limit_hits, 4)), 900.0)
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
                # 连接类失败：代理没起、断网、DNS、超时、协议端未登录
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

            # 浮动间隔：默认 ±15%（60 秒 → 51~69 秒）。
            # 固定节奏更容易被反爬识别，也容易和别的实例撞在一起；抖动一下更自然。
            try:
                jitter_ratio = float(cfg.get("poll_jitter_ratio", DEFAULT_POLL_JITTER_RATIO))
            except (TypeError, ValueError):
                jitter_ratio = DEFAULT_POLL_JITTER_RATIO
            jitter_ratio = max(0.0, min(0.5, jitter_ratio))
            sleep_for = interval * (1.0 + random.uniform(-jitter_ratio, jitter_ratio))
            log.debug("本轮间隔 %.1f 秒（基准 %d 秒，抖动 ±%.0f%%）", sleep_for, interval, jitter_ratio * 100)
            time.sleep(max(20.0, sleep_for, extra_wait))


if __name__ == "__main__":
    main()
