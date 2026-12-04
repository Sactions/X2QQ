#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置解析与订阅计划构造。

负责读取 `config.json`、校验认证模式（Cookie / API）、将 v1/v2 配置
规整为统一的 target 列表，以及构造「博主 -> 订阅者列表」的抓取计划。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from x_cookie_source import (
        CookieFetcher,
        configured_cookies,
        gallery_dl_version,
        validate_cookie,
    )
    COOKIE_SOURCE_ERROR: Optional[str] = None
except Exception as _cookie_exc:  # noqa: BLE001 - 缺少依赖时降级为仅支持 API 模式
    CookieFetcher = None  # type: ignore[assignment]
    configured_cookies = None  # type: ignore[assignment]
    gallery_dl_version = lambda: None  # type: ignore[assignment]
    validate_cookie = None  # type: ignore[assignment]
    COOKIE_SOURCE_ERROR = f"{type(_cookie_exc).__name__}: {_cookie_exc}"

log = logging.getLogger("x2qq")

# 单条消息最多 @ 几个人（再多就是刷屏，且更容易触发风控）
MENTION_MAX_PER_MESSAGE = 3


def clean_username(name: Any) -> str:
    """去除用户名前导 @ 与首尾空白。"""
    return str(name or "").strip().lstrip("@").strip()


def _as_positive_int(value: Any) -> Optional[int]:
    """将输入解析为正整数，非法或非正数返回 None。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _parse_mentions(
    raw: Any, kind: str, ident: int, names: List[str]
) -> Dict[str, Tuple[int, ...]]:
    """解析 target 里的 `mentions`：{"博主user_id或用户名": [成员QQ, ...]}。

    这里只做「结构合法 + 博主确实被本群订阅」的校验，不做群成员身份校验
    （那需要在发送时问协议端，属于静默失效治理，不在此处做）。
    任何不合法的项都只告警并跳过，绝不让配置问题影响正常推送。
    """
    if raw in (None, {}, []):
        return {}
    if not isinstance(raw, dict):
        log.warning("target %s:%s 的 mentions 必须是对象，已忽略", kind, ident)
        return {}
    if kind != "group":
        log.warning("target %s:%s 是私聊，协议端不支持 at 段，mentions 已忽略", kind, ident)
        return {}

    subscribed = {n.lower() for n in names}
    parsed: Dict[str, Tuple[int, ...]] = {}
    for blogger, members in raw.items():
        raw_key = str(blogger).strip()
        if raw_key.isdigit():
            # 推荐写法：博主的 X user_id（纯数字）。用户名会改，user_id 不会。
            key = raw_key
        else:
            name = clean_username(raw_key).lower()
            if not name:
                continue
            if name not in subscribed:
                log.warning(
                    "target %s:%s 的 mentions 里 @%s 未被该接收者订阅，已忽略",
                    kind,
                    ident,
                    name,
                )
                continue
            log.warning(
                "target %s:%s 的 mentions 用用户名 @%s 绑定；博主改名后规则会失效，"
                "建议换成 user_id（可在 state.db 的 users 表查）",
                kind,
                ident,
                name,
            )
            key = name
        if not isinstance(members, (list, tuple)):
            log.warning("target %s:%s 的 mentions[%s] 必须是数组，已忽略", kind, ident, raw_key)
            continue

        qqs: List[int] = []
        for item in members:
            text = str(item).strip()
            # "@全体成员" 需要管理员权限且极易被踢，显式拒绝，避免手滑
            if text.lower() == "all":
                log.error(
                    "target %s:%s 的 mentions[%s] 不允许 @全体成员，已忽略", kind, ident, raw_key
                )
                continue
            qq = _as_positive_int(text)
            if qq is None:
                log.warning(
                    "target %s:%s 的 mentions[%s] 含非法 QQ：%r，已忽略",
                    kind,
                    ident,
                    raw_key,
                    item,
                )
                continue
            if qq not in qqs:
                qqs.append(qq)

        if len(qqs) > MENTION_MAX_PER_MESSAGE:
            log.warning(
                "target %s:%s 的 mentions[%s] 配了 %d 人，超过单条上限 %d，只保留前 %d 个",
                kind,
                ident,
                raw_key,
                len(qqs),
                MENTION_MAX_PER_MESSAGE,
                MENTION_MAX_PER_MESSAGE,
            )
            qqs = qqs[:MENTION_MAX_PER_MESSAGE]
        if qqs:
            parsed[key] = tuple(qqs)

    if parsed:
        total = sum(len(v) for v in parsed.values())
        log.info(
            "target %s:%s 已启用 @：%d 位博主 / %d 条规则",
            kind,
            ident,
            len(parsed),
            total,
        )
    return parsed


def _spec(
    kind: str,
    ident: int,
    usernames: List[str],
    retweets: bool,
    replies: bool,
    note: str = "",
    test_only: bool = False,
    include_all_users: Optional[List[str]] = None,
    mentions: Optional[Dict[str, Tuple[int, ...]]] = None,
) -> Dict[str, Any]:
    """构造标准化的接收者订阅规格字典。"""
    return {
        "key": f"{'qq' if kind == 'private' else 'group'}:{ident}",
        "type": kind,
        "id": ident,
        "usernames": usernames,
        # 这些博主「任何动态（原创+转推+回复）」都发给本接收者
        "include_all_users": [
            str(u).strip().lower() for u in (include_all_users or []) if str(u).strip()
        ],
        "exclude_retweets": retweets,
        "exclude_replies": replies,
        # 博主 user_id 或用户名(小写) -> 该群要 @ 的成员 QQ 元组。
        # 只在群接收者上生效；私聊里协议端会直接拒绝 at 段，所以直接忽略。
        "mentions": dict(mentions or {}),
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
                include_all_users=item.get("include_all_users") or [],
                mentions=_parse_mentions(item.get("mentions"), kind, ident, names),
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
    """根据 target 列表构建「博主用户名(小写) -> 订阅者列表」映射。"""
    plan: Dict[str, List[Dict[str, Any]]] = {}
    for spec in targets:
        for name in spec["usernames"]:
            plan.setdefault(name.lower(), []).append(spec)
    return plan


def display_name_of(targets: List[Dict[str, Any]]) -> str:
    """将 target 列表格式化为可读的日志摘要字符串。"""
    return "、".join(spec["key"] for spec in targets) or "（无）"


def resolve_auth_mode(cfg: Dict[str, Any]) -> str:
    """决定用 cookie 还是 API。未显式配置时：有 cookie 就用 cookie，否则回落 API。"""
    mode = str(cfg.get("x_auth_mode") or "").strip().lower()
    if mode in ("cookie", "api"):
        return mode
    cookies = configured_cookies(cfg) if configured_cookies else cfg.get("x_cookies")
    if isinstance(cookies, dict) and str(cookies.get("auth_token") or "").strip():
        return "cookie"
    return "api"


def load_config(config_path: Path) -> Dict[str, Any]:
    """读取并校验配置文件，返回注入 `_targets` / `_usernames` / `_x_auth_mode` 的配置字典。"""
    if not config_path.exists():
        raise FileNotFoundError(f"未找到配置文件：{config_path}")
    with config_path.open("r", encoding="utf-8-sig") as f:
        cfg = json.load(f)

    mode = resolve_auth_mode(cfg)
    if mode == "cookie":
        if CookieFetcher is None or validate_cookie is None or configured_cookies is None:
            raise ValueError(
                "配置为 cookie 模式，但 x_cookie_source.py 无法加载："
                f"{COOKIE_SOURCE_ERROR or '未知原因'}"
            )
        try:
            cfg["x_cookies"] = validate_cookie(configured_cookies(cfg))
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
