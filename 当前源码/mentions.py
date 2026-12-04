#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群内 @ 成员规则解析、冷却管理与在群状态校验。

粒度以「(成员 QQ, 博主 user_id)」为单位，互不串味。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

import onebot
import state_store

log = logging.getLogger("x2qq")

# 某个 (成员, 博主) 的 @ 被协议端拒绝后，暂停多久不再尝试（秒）
MENTION_COOLDOWN_SECONDS = 3600
# 运行期冷却表：(成员 QQ, 博主 key) -> 解禁时间戳。进程重启即清空，属预期。
_MENTION_COOLDOWN: Dict[Tuple[int, str], float] = {}
# 群成员校验缓存：(群号, QQ) -> (是否在群, 校验时间)。TTL 到期会重新问协议端，
# 这样人重新进群后 @ 会自动恢复。
MEMBER_CHECK_TTL = 600
_MEMBER_CACHE: Dict[Tuple[int, int], Tuple[bool, float]] = {}
# 已就「某人不在群」告过警的 (群号, QQ)，每个进程只提醒一次，避免刷屏
_MEMBER_ALERTED: set = set()


def log_mention_rules(cfg: Dict[str, Any], conn: sqlite3.Connection) -> None:
    """启动时把 @ 规则翻译成人能看懂的样子，顺手把写错的 user_id 暴露出来。"""
    try:
        known = state_store.known_bloggers(conn)
    except Exception:  # noqa: BLE001
        known = {}
    for spec in cfg.get("_targets") or []:
        for blogger, qqs in (spec.get("mentions") or {}).items():
            members = "、".join(str(q) for q in qqs)
            name = known.get(str(blogger))
            if name:
                log.info("  @规则 %s：@%s(%s) 发帖 → @ %s", spec["key"], name, blogger, members)
            elif str(blogger).isdigit():
                log.warning(
                    "  @规则 %s：user_id=%s 没有对应的博主缓存，规则不会生效（是不是写错了？）",
                    spec["key"],
                    blogger,
                )
            else:
                log.info("  @规则 %s：@%s 发帖 → @ %s", spec["key"], blogger, members)


def mention_blogger_key(user: Dict[str, Any]) -> str:
    """博主侧的身份键：优先 user_id（用户名会改，user_id 不会），缺失时退回用户名。"""
    uid = str(user.get("user_id") or "").strip()
    if uid:
        return uid
    return str(user.get("username") or "").strip().lower()


def resolve_mention_pairs(
    spec: Dict[str, Any], user: Dict[str, Any]
) -> List[Tuple[int, str]]:
    """算出这条帖在本次投递里要 @ 谁，返回 [(成员QQ, 博主key), ...]。

    粒度对齐到「成员 + 博主 user_id」：同一个群里的不同博主、不同成员互不影响，
    冷却也只作用于这一对。任何异常都返回空列表——@ 是附加动作，不能拖累正文。
    """
    try:
        if spec.get("type") != "group":
            return []
        rules = spec.get("mentions") or {}
        if not rules:
            return []
        username = str(user.get("username") or "").strip().lower()
        blogger = mention_blogger_key(user)
        if not blogger:
            log.warning("博主 @%s 缺少 user_id，无法建立 @ 规则，本条不 @", username)
            return []
        # 规范写法是按博主 user_id 绑定；username 键只是兼容旧配置
        qqs = rules.get(blogger) or rules.get(username) or ()
        if not qqs:
            return []
        now = time.time()
        pairs: List[Tuple[int, str]] = []
        seen_qq: set = set()
        for qq in qqs:
            if qq in seen_qq:
                continue
            seen_qq.add(qq)
            until = _MENTION_COOLDOWN.get((qq, blogger), 0.0)
            if until > now:
                log.info(
                    "@%s -> %s 处于冷却（还剩 %d 分钟），本条跳过 @",
                    username,
                    qq,
                    int((until - now) / 60) + 1,
                )
                continue
            pairs.append((qq, blogger))
        return pairs
    except Exception as exc:  # noqa: BLE001
        log.warning("解析 @ 规则失败，本条降级为不带 @：%s", exc)
        return []


def strip_at_segments(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """去掉 at 段和它留下的占位空格，得到「不带 @」的版本。"""
    kept = [seg for seg in segments if seg.get("type") != "at"]
    while kept and kept[0].get("type") == "text":
        data = dict(kept[0].get("data") or {})
        text = str(data.get("text") or "")
        if text.strip():
            # 空格可能是一个独立段，也可能并进了正文开头，两种都要清掉
            if text != text.lstrip():
                data["text"] = text.lstrip()
                kept[0] = {**kept[0], "data": data}
            break
        kept.pop(0)
    return kept or segments


def cooldown_mentions(pairs: List[Tuple[int, str]], target_key: str) -> None:
    """协议端明确拒绝带 @ 的消息后，把这几对暂停一段时间，后续直接不带 @ 发。"""
    until = time.time() + MENTION_COOLDOWN_SECONDS
    for pair in pairs:
        _MENTION_COOLDOWN[pair] = until
    log.warning(
        "%s 的 @ 已被暂停 %d 分钟（成员 %s），期间只发正文",
        target_key,
        MENTION_COOLDOWN_SECONDS // 60,
        "、".join(str(qq) for qq, _ in pairs),
    )


def group_member_status(
    qq_client: httpx.Client, cfg: Dict[str, Any], group_id: int, qq: int
) -> Optional[bool]:
    """查某个 QQ 是否还在群里。True/False；查询本身失败返回 None（不阻断 @）。

    注意：协议端对「非成员」不会报错，而是返回一个 nickname="" / join_time=0
    的假对象，所以判据必须是 join_time，不能看接口有没有异常。
    """
    key = (int(group_id), int(qq))
    now = time.time()
    cached = _MEMBER_CACHE.get(key)
    if cached and now - cached[1] < MEMBER_CHECK_TTL:
        return cached[0]
    try:
        data = onebot.get_group_member_info(
            qq_client, cfg["napcat_http_url"], cfg.get("napcat_token"), int(group_id), int(qq)
        )
        ok = bool(data.get("join_time"))
    except Exception as exc:  # noqa: BLE001 - 查不到就按「在群」放行，不影响正文
        log.warning("校验群成员失败（%s / %s），本条按「在群」处理：%s", group_id, qq, exc)
        return None
    _MEMBER_CACHE[key] = (ok, now)
    return ok


def filter_group_members(
    qq_client: httpx.Client,
    cfg: Dict[str, Any],
    spec: Dict[str, Any],
    pairs: List[Tuple[int, str]],
) -> List[Tuple[int, str]]:
    """静默失效治理：@ 之前先确认这个人还在群里。

    不在群就跳过这个 @（正文照发），并给运维号告警一次。否则消息看着发成功了，
    对方其实收不到任何提醒，配置烂在系统里没人知道。
    """
    if not pairs or spec.get("type") != "group":
        return pairs
    # 延迟导入避免与 delivery 顶层循环依赖
    from delivery import alert_test_only  # noqa: PLC0415

    kept: List[Tuple[int, str]] = []
    for qq, blogger in pairs:
        status = group_member_status(qq_client, cfg, spec["id"], qq)
        if status is False:
            log.warning(
                "%s 要 @ 的 %s 已不在群里，本次跳过 @（正文照发）", spec["key"], qq
            )
            alert_key = (int(spec["id"]), int(qq))
            if alert_key not in _MEMBER_ALERTED:
                _MEMBER_ALERTED.add(alert_key)
                alert_test_only(
                    qq_client,
                    cfg,
                    f"【@ 失效】{spec['key']} 里配置要 @ 的 {qq} 已不在群，"
                    f"该 @ 已自动跳过（正文照发）。请更新 config.json 的 mentions。",
                )
            continue
        kept.append((qq, blogger))
    return kept
