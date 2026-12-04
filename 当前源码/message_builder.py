#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推文过滤判定与 OneBot 11 消息段构造。"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from media_handler import (
    VIDEO_MAX_MB_DEFAULT,
    download_image_as_base64,
    download_video_as_base64,
    media_entry,
)

log = logging.getLogger("x2qq")

# 单条消息的正文上限。QQ / 协议端对超长文本会直接拒绝，超了就截断并保留原帖链接，
# 否则整条消息会被打回、进重试队列、20 次后彻底丢掉（长推文场景）。
TEXT_MAX_CHARS = 3000
# 引用原帖最多附带几张图（超了就在信息头标注「本贴含引用内容」）
QUOTED_IMAGE_LIMIT = 3

_ORIGINAL_POST_LINK = re.compile(
    r"^原文[:：]\s*https?://(?:www\.)?(?:x\.com|twitter\.com)/[^\s/?#]+/status/(\d+)(?![\w])",
    re.I | re.M,
)


def format_bj_time(iso_str: Optional[str]) -> str:
    """将 ISO8601 时间字符串转为北京时间字符串。"""
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        bj = dt.astimezone(timezone(timedelta(hours=8)))
        return bj.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return iso_str


def tweet_is_retweet(tweet: Dict[str, Any]) -> bool:
    """判断推文是否为转推。"""
    return any(r.get("type") == "retweeted" for r in (tweet.get("referenced_tweets") or []))


def tweet_is_reply(tweet: Dict[str, Any]) -> bool:
    """判断推文是否为回复。"""
    return any(r.get("type") == "replied_to" for r in (tweet.get("referenced_tweets") or []))


def passes_filter(tweet: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    """按接收者配置过滤转推/回复；include_all_users 名单内的博主全部放行。"""
    author = str(tweet.get("author") or "").lower()
    include_all = {str(u).lower() for u in (spec.get("include_all_users") or [])}
    if author and author in include_all:
        return True
    if spec["exclude_retweets"] and tweet_is_retweet(tweet):
        return False
    if spec["exclude_replies"] and tweet_is_reply(tweet):
        return False
    return True


def _extract_tweet_id(segments: List[Dict[str, Any]]) -> Optional[str]:
    """取出正文末尾附加的原帖 ID，避免把引用或博主自行粘贴的链接当作推送主帖。"""
    for seg in segments or []:
        if not isinstance(seg, dict) or seg.get("type") != "text":
            continue
        text = str((seg.get("data") or {}).get("text") or "")
        ids = _ORIGINAL_POST_LINK.findall(text)
        if ids:
            return ids[-1]
    return None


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
    mention_pairs: Optional[List[Tuple[int, str]]] = None,
) -> List[Dict[str, Any]]:
    """将单条推文组装为 OneBot 11 消息段列表（含 @、正文、引用、译文、图片与视频）。"""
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

    raw_text = str(tweet.get("text") or "").strip()
    if len(raw_text) > TEXT_MAX_CHARS:
        log.warning(
            "推文 %s 正文 %d 字超过单条上限 %d，已截断（完整内容见原帖）",
            tid,
            len(raw_text),
            TEXT_MAX_CHARS,
        )
        raw_text = raw_text[:TEXT_MAX_CHARS].rstrip() + "…"
    body = f"\n{raw_text}\n"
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

    # @ 必须放在消息最前面，QQ 里才会显示在开头。
    # 最后一个 at 后面的空格直接并进正文，少一个纯空白段（协议端日志更干净）；
    # 多个 at 之间仍需一个空格段隔开，否则会挤成「@A@B」。
    segments: List[Dict[str, Any]] = []
    at_qqs: List[int] = []
    for qq, _blogger in (mention_pairs or []):
        if qq not in at_qqs:
            at_qqs.append(qq)
    for idx, qq in enumerate(at_qqs):
        segments.append({"type": "at", "data": {"qq": str(qq)}})
        if idx < len(at_qqs) - 1:
            segments.append({"type": "text", "data": {"text": " "}})
    segments.append(
        {"type": "text", "data": {"text": (" " if at_qqs else "") + header + body}}
    )

    video_on = bool((cfg or {}).get("download_video", True))
    try:
        video_max_mb = int((cfg or {}).get("video_max_mb") or VIDEO_MAX_MB_DEFAULT)
    except (TypeError, ValueError):
        video_max_mb = VIDEO_MAX_MB_DEFAULT
    video_max_bytes = max(1, video_max_mb) * 1024 * 1024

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
            # 协议端走独立网络栈不认 proxy_url，绝不把远程 URL 塞给它；只提示看原帖保住正文
            segments.append({"type": "text", "data": {"text": "（配图见原帖）"}})
            log.warning("配图下载失败，本条不发图、只提示看原帖：%s", media_url[:80])

    # 引用原帖的配图接在主帖图片后面（最多 QUOTED_IMAGE_LIMIT 张）
    segments.extend(quoted_image_segs)
    return segments
