"""持久化博主游标、订阅起点和 QQ 待投递状态。"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable


DELIVERY_RETENTION_DAYS = 30
log = logging.getLogger("x2qq.state")


def init_db(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                display_name TEXT,
                last_tweet_id TEXT
            );
            CREATE TABLE IF NOT EXISTS sent_tweets (
                tweet_id TEXT PRIMARY KEY,
                sent_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                target_key TEXT NOT NULL,
                username TEXT NOT NULL,
                since_tweet_id TEXT,
                created_at TEXT NOT NULL,
                PRIMARY KEY (target_key, username)
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                tweet_id TEXT NOT NULL,
                target_key TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                PRIMARY KEY (tweet_id, target_key)
            );
            CREATE TABLE IF NOT EXISTS pending (
                tweet_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_pending_created ON pending(created_at);
            """
        )
    except Exception:
        conn.close()
        raise
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_user(conn: sqlite3.Connection, username: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT user_id, display_name, last_tweet_id FROM users WHERE username = ?",
        (username.lower(),),
    ).fetchone()
    if row is None:
        return None
    user_id, display_name, last_tweet_id = row
    return {
        "username": username,
        "user_id": user_id,
        "display_name": display_name or username,
        "last_tweet_id": last_tweet_id,
    }


def save_user(conn: sqlite3.Connection, user: dict[str, Any]) -> None:
    """更新博主资料，保留已有抓取游标。"""
    if not user.get("user_id"):
        return
    username = user["username"]
    with conn:
        conn.execute(
            "INSERT INTO users (username, user_id, display_name, last_tweet_id)"
            " VALUES (?, ?, ?, NULL)"
            " ON CONFLICT(username) DO UPDATE SET user_id = excluded.user_id,"
            " display_name = excluded.display_name",
            (username.lower(), str(user["user_id"]), user.get("display_name") or username),
        )


def known_bloggers(conn: sqlite3.Connection) -> dict[str, str]:
    return {str(uid): name for uid, name in conn.execute("SELECT user_id, username FROM users")}


def seed_subscriptions(
    conn: sqlite3.Connection, targets: list[dict[str, Any]],
) -> dict[tuple[str, str], str | None]:
    """补齐订阅记录，起点取博主当前游标。"""
    since = {}
    created = 0
    with conn:
        for spec in targets:
            for name in spec["usernames"]:
                key = (spec["key"], name.lower())
                row = conn.execute(
                    "SELECT since_tweet_id FROM subscriptions WHERE target_key = ? AND username = ?",
                    key,
                ).fetchone()
                if row is None:
                    user = get_user(conn, name)
                    start = user["last_tweet_id"] if user else None
                    conn.execute(
                        "INSERT OR IGNORE INTO subscriptions"
                        " (target_key, username, since_tweet_id, created_at) VALUES (?, ?, ?, ?)",
                        (*key, start, now_iso()),
                    )
                    since[key] = start
                    created += 1
                else:
                    since[key] = row[0]
    if created:
        log.info("新增 %d 条订阅关系（不补历史，从当前进度开始）", created)
    return since


def set_baseline(
    conn: sqlite3.Connection, username: str, baseline: str, tweet_ids: Iterable[str],
) -> None:
    """原子记录首次抓取基线，并为尚未开始的订阅设置起点。"""
    key = username.lower()
    with conn:
        conn.execute("UPDATE users SET last_tweet_id = ? WHERE username = ?", (baseline, key))
        conn.executemany(
            "INSERT OR IGNORE INTO sent_tweets (tweet_id, sent_at) VALUES (?, ?)",
            ((tid, now_iso()) for tid in tweet_ids),
        )
        count = conn.execute(
            "UPDATE subscriptions SET since_tweet_id = ? WHERE username = ? AND since_tweet_id IS NULL",
            (baseline, key),
        ).rowcount
    if count:
        log.info("已为 %d 位订阅者回填 @%s 的起始基线 %s", count, username, baseline)


def prune_orphan_subscriptions(conn: sqlite3.Connection, targets: list[dict[str, Any]]) -> None:
    valid = {spec["key"] for spec in targets}
    rows = conn.execute("SELECT DISTINCT target_key FROM subscriptions").fetchall()
    orphans = [row[0] for row in rows if row[0] not in valid]
    if orphans:
        with conn:
            conn.executemany("DELETE FROM subscriptions WHERE target_key = ?", ((key,) for key in orphans))
        log.info("已清理 %d 个已移除接收者的订阅记录：%s", len(orphans), "、".join(orphans))


def enumerate_subscription_since(conn: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    return {
        (target_key, username): since
        for target_key, username, since in conn.execute(
            "SELECT target_key, username, since_tweet_id FROM subscriptions"
        )
    }


def delivery_exists(conn: sqlite3.Connection, tweet_id: str, target_key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM deliveries WHERE tweet_id = ? AND target_key = ?",
        (tweet_id, target_key),
    ).fetchone() is not None


def record_delivery(conn: sqlite3.Connection, tweet_id: str, target_key: str, sent_at: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO deliveries (tweet_id, target_key, sent_at) VALUES (?, ?, ?)",
            (tweet_id, target_key, sent_at),
        )


def prune_deliveries(conn: sqlite3.Connection, days: int = DELIVERY_RETENTION_DAYS) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with conn:
        count = conn.execute("DELETE FROM deliveries WHERE sent_at < ?", (cutoff,)).rowcount
    if count:
        log.info("已清理 %d 条 %d 天前的投递记录", count, days)


def enqueue_pending(
    conn: sqlite3.Connection,
    username: str,
    tweet: dict[str, Any],
    media: dict[str, Any],
    translation: str | None = None,
) -> None:
    """写入待投递表，由调用方提交事务。"""
    payload = json.dumps({"tweet": tweet, "media": media, "translation": translation}, ensure_ascii=False)
    conn.execute(
        "INSERT OR IGNORE INTO pending (tweet_id, username, payload, created_at, attempts)"
        " VALUES (?, ?, ?, ?, 0)",
        (tweet["id"], username.lower(), payload, now_iso()),
    )


def commit_collected_posts(
    conn: sqlite3.Connection,
    username: str,
    newest_id: str,
    entries: Iterable[tuple[dict[str, Any], dict[str, Any], str | None]],
) -> None:
    """将已组装的帖子与最新抓取游标一起提交。"""
    with conn:
        for tweet, media, translation in entries:
            enqueue_pending(conn, username, tweet, media, translation)
        conn.execute("UPDATE users SET last_tweet_id = ? WHERE username = ?", (newest_id, username.lower()))


def load_pending(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT tweet_id, username, payload, created_at, attempts FROM pending ORDER BY created_at ASC"
    ).fetchall()
    out = []
    for tid, username, payload, created_at, attempts in rows:
        try:
            body = json.loads(payload)
        except (TypeError, ValueError):
            log.error("待投递数据损坏，丢弃：%s", tid)
            finish_pending(conn, tid)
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
    with conn:
        conn.execute("DELETE FROM pending WHERE tweet_id = ?", (tweet_id,))


def bump_attempts(conn: sqlite3.Connection, tweet_id: str) -> int:
    with conn:
        conn.execute("UPDATE pending SET attempts = attempts + 1 WHERE tweet_id = ?", (tweet_id,))
        row = conn.execute("SELECT attempts FROM pending WHERE tweet_id = ?", (tweet_id,)).fetchone()
    return int(row[0]) if row else 0


def is_tweet_sent(conn: sqlite3.Connection, tweet_id: str) -> bool:
    return conn.execute("SELECT 1 FROM sent_tweets WHERE tweet_id = ?", (tweet_id,)).fetchone() is not None


def mark_tweet_sent(conn: sqlite3.Connection, tweet_id: str) -> None:
    with conn:
        conn.execute("INSERT OR IGNORE INTO sent_tweets (tweet_id, sent_at) VALUES (?, ?)", (tweet_id, now_iso()))
