#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 协议端投递、视频拆分策略、历史送达确认与运维告警。"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

import onebot
from config_loader import normalize_targets
from mentions import cooldown_mentions, strip_at_segments
from message_builder import _ORIGINAL_POST_LINK, _extract_tweet_id
from onebot import OneBotActionError

log = logging.getLogger("x2qq")

# 同一轮里逐个接收者发送的间隔，降低风控概率
SEND_GAP_SECONDS = 0.8


def probe_protocol_side(qq_client: httpx.Client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """每轮确认协议端在线且已登录 QQ。"""
    return onebot.probe_login(qq_client, cfg["napcat_http_url"], cfg.get("napcat_token"))


def _history_contains_tweet(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    tweet_id: str,
    count: int = 50,
    *,
    bot_user_id: Optional[str] = None,
) -> bool:
    """查目标最近的消息，确认 tweet_id 是否已经真的发出去了。

    协议端有时「消息已发出但返回 retcode 100 / HTTP 5xx」，发送失败后
    用历史消息做权威判断：只有机器人账号自己发出的、帖子 ID 完全匹配的消息才算命中。
    """
    if not tweet_id or not bot_user_id:
        return False
    base = str(cfg.get("napcat_http_url") or "").rstrip("/")
    if not base:
        return False
    if spec.get("type") == "group":
        action = "get_group_msg_history"
        payload: Dict[str, Any] = {"group_id": int(spec["id"])}
    else:
        action = "get_friend_msg_history"
        payload = {"user_id": int(spec["id"])}
    payload["count"] = max(1, min(int(count), 50))
    try:
        messages = onebot.get_message_history(qq_client, base, cfg.get("napcat_token"), action, payload)
    except Exception as exc:  # noqa: BLE001
        log.debug("查询历史消息失败（跳过送达确认）：%s", exc)
        return False

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        sender = msg.get("sender")
        sender_id = sender.get("user_id") if isinstance(sender, dict) else None
        if str(sender_id if sender_id is not None else msg.get("user_id")) != str(bot_user_id):
            continue
        raw = str(msg.get("raw_message") or "")
        segments = msg.get("message")
        original_id = _extract_tweet_id(segments) if isinstance(segments, list) else None
        if original_id is None:
            ids = _ORIGINAL_POST_LINK.findall(raw)
            original_id = ids[-1] if ids else None
        if original_id == tweet_id:
            return True
    return False


def send_to_target(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    segments: List[Dict[str, Any]],
    timeout: float = 15.0,
) -> Optional[str]:
    """向单个订阅者发送消息段。"""
    return onebot.send_message(
        qq_client, cfg["napcat_http_url"], cfg.get("napcat_token"),
        spec["type"], int(spec["id"]), segments, timeout=timeout,
    )


def _send_with_mention_fallback(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    segments: List[Dict[str, Any]],
    mention_pairs: Optional[List[Tuple[int, str]]],
    *,
    bot_user_id: Optional[str] = None,
) -> Optional[str]:
    """带 @ 发送；若协议端明确拒绝，先核对历史消息，未送达则立刻去掉 @ 重发。"""
    if not mention_pairs:
        return send_to_target(qq_client, cfg, spec, segments)
    try:
        return send_to_target(qq_client, cfg, spec, segments)
    except (httpx.HTTPStatusError, OneBotActionError) as exc:
        if isinstance(exc, OneBotActionError) and exc.retcode in ("non-json", "non-dict", "invalid-envelope"):
            raise  # 结果未知，保留队列，下轮先查历史再决定是否重发
        if isinstance(exc, httpx.HTTPStatusError):
            detail = f"HTTP {exc.response.status_code if exc.response is not None else '?'}"
        else:
            detail = f"retcode={exc.retcode}"
        # 协议端可能「已送达但报错」：用历史消息确认，避免去 @ 重发造成正文重复
        tweet_id = _extract_tweet_id(segments)
        if tweet_id and _history_contains_tweet(qq_client, cfg, spec, tweet_id, bot_user_id=bot_user_id):
            log.warning(
                "%s 发送报错（%s）但历史消息确认已送达，跳过降级重发，避免重复",
                spec["key"],
                detail,
            )
            return None
        log.warning(
            "%s 带 @ 发送被协议端拒绝（%s），立刻降级为不带 @ 重发",
            spec["key"],
            detail,
        )
        message_id = send_to_target(qq_client, cfg, spec, strip_at_segments(segments))
        cooldown_mentions(mention_pairs, spec["key"])
        return message_id


def send_with_video_policy(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    segments: List[Dict[str, Any]],
    mention_pairs: Optional[List[Tuple[int, str]]] = None,
    *,
    bot_user_id: Optional[str] = None,
) -> Optional[str]:
    """按协议端规则发送：video 段必须单独成一条消息（先文本，后视频）。"""
    videos = [seg for seg in segments if seg.get("type") == "video"]
    others = [seg for seg in segments if seg.get("type") != "video"]
    if not videos:
        return _send_with_mention_fallback(qq_client, cfg, spec, segments, mention_pairs, bot_user_id=bot_user_id)
    message_id = None
    if others:
        message_id = _send_with_mention_fallback(qq_client, cfg, spec, others, mention_pairs, bot_user_id=bot_user_id)
        time.sleep(SEND_GAP_SECONDS)
    for video in videos:
        try:
            video_id = send_to_target(qq_client, cfg, spec, [video], timeout=120.0)
            if not others and message_id is None:
                message_id = video_id
        except (httpx.HTTPError, OneBotActionError) as exc:
            if not others:
                raise
            # 视频单独一条，此时正文已送达，不再抛异常重投避免正文重复刷屏
            log.warning(
                "%s 视频发送失败，正文已送达，本条不再重投：%s", spec["key"], exc
            )
        time.sleep(SEND_GAP_SECONDS)
    return message_id


def broadcast(qq_client: httpx.Client, cfg: Dict[str, Any], segments: List[Dict[str, Any]]) -> int:
    """发给所有接收者（仅确实需要全员通知的场景备用）。"""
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
    """把运维告警只发给标记了 `test_only` 的接收者（若无则退化为第一个私聊）。"""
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
