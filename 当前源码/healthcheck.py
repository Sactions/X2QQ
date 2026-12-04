#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X -> QQ 监控：部署体检（只读自检，不发送任何 QQ 消息）

用法（在本目录执行）：
    python healthcheck.py             # 本地检查（免费，不联网验证 X）
    python healthcheck.py --check-x   # 额外验证 X 凭证：
                                      #   cookie 模式 = 真抓 1 条（免费）
                                      #   API 模式    = 调用一次用户接口（约 $0.010）

退出码：0 = 全部通过（可能带警告）；1 = 存在必须修复的项。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "state.db"
LOG_PATH = BASE_DIR / "monitor.log"
SCRIPT_PATH = BASE_DIR / "x_to_qq_monitor.py"
VBS_PATH = BASE_DIR / "start_hidden.vbs"

OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"
RESULTS: List[Tuple[str, str, str]] = []

PLACEHOLDER_TEXT = (
    "替换为",
    "填入",
    "自定义",
    "your_",
    "xxxxxx",
    "example",
    "token_here",
    "<你的",
)
PLACEHOLDER_QQ = {0, 123456789}


def add(status: str, title: str, detail: str = "") -> None:
    RESULTS.append((status, title, detail))


def looks_placeholder(value: Any) -> bool:
    if not isinstance(value, str):
        return True
    text = value.strip()
    if not text:
        return True
    lowered = text.lower()
    if any(h in text for h in PLACEHOLDER_TEXT):
        return True
    return any(h in lowered for h in PLACEHOLDER_TEXT)


def cookie_placeholder(value: Any) -> bool:
    """cookie 值不像 API Token 那样有固定长度，只判断空值与模板占位符。"""
    text = str(value or "").strip()
    if not text:
        return True
    return any(h in text for h in ("替换为", "填入", "your_", "xxxx", "<"))


# --------------------------------------------------------------------------
# 单项检查
# --------------------------------------------------------------------------
def check_python() -> None:
    v = sys.version_info
    current = f"{v.major}.{v.minor}.{v.micro}"
    if (v.major, v.minor) >= (3, 10):
        add(OK, "Python 版本", f"{current}（要求 3.10+）")
    else:
        add(FAIL, "Python 版本", f"{current} 过低，脚本需要 3.10+（使用了括号上下文管理器）")

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if pythonw.exists():
        add(OK, "pythonw.exe", f"静默自启可用：{pythonw}")
    else:
        add(WARN, "pythonw.exe", "未找到 pythonw.exe，第 4 步静默自启只能退回 python.exe（会弹黑框）")

    if getattr(sys, "frozen", False):
        add(WARN, "运行环境", "当前是打包后的可执行文件环境，路径推导可能不同")


def check_script() -> None:
    if not SCRIPT_PATH.exists():
        add(FAIL, "监控脚本", f"未找到 {SCRIPT_PATH.name}，请确认文件在同一目录")
        return
    try:
        source = SCRIPT_PATH.read_text(encoding="utf-8")
        compile(source, str(SCRIPT_PATH), "exec")
    except UnicodeDecodeError as exc:
        add(FAIL, "监控脚本", f"文件不是 UTF-8 编码（{exc}），请勿用记事本另存为 ANSI")
        return
    except SyntaxError as exc:
        add(FAIL, "监控脚本", f"语法错误：第 {exc.lineno} 行 {exc.msg}")
        return
    add(OK, "监控脚本", f"{SCRIPT_PATH.name} 存在且可编译（{len(source)} 字符）")


def read_registry_proxies() -> Dict[str, str]:
    """读取注册表里仍然存在的 *_PROXY 变量（用来区分"真的没删"和"进程继承了旧值"）。"""
    found: Dict[str, str] = {}
    try:
        import winreg
    except ImportError:
        return found

    locations = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    )
    wanted = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    for root, path in locations:
        try:
            with winreg.OpenKey(root, path) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if name.lower() in wanted and isinstance(value, str) and value.strip():
                        found[name] = value
        except OSError:
            continue
    return found


def check_env_proxies() -> None:
    """系统级的 HTTP(S)_PROXY 若格式畸形，httpx / pip 等工具会直接抛异常。"""
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    valid_prefixes = ("http://", "https://", "socks5://", "socks5h://", "socks4://")
    bad: List[str] = []
    present: List[str] = []
    for key in keys:
        value = os.environ.get(key)
        if not value or not value.strip():
            continue
        present.append(f"{key}={value}")
        text = value.strip()
        if any(ch in text for ch in "[]()<> ") or not text.lower().startswith(valid_prefixes):
            bad.append(f"{key}={value}")
    if bad:
        if read_registry_proxies():
            add(
                FAIL,
                "系统代理环境变量",
                "格式畸形（像是把 Markdown 链接整段粘进去了），会让 httpx/pip 等工具直接报错："
                + "；".join(bad)
                + "。请在「系统属性 → 环境变量」里删除这些变量，或改成纯地址如 http://127.0.0.1:7897",
            )
        else:
            add(
                WARN,
                "系统代理环境变量",
                "注册表里已无 *_PROXY，当前进程只是继承了旧值（注销或重启后彻底消失），无需再处理："
                + "；".join(bad),
            )
    elif present:
        add(OK, "系统代理环境变量", "已设置且格式正常：" + "；".join(present))
    else:
        add(INFO, "系统代理环境变量", "未设置 HTTP_PROXY/HTTPS_PROXY（由 config.json 的 proxy_url 决定走向）")


def check_httpx() -> Optional[Any]:
    try:
        import httpx  # noqa: WPS433 (运行时导入，缺依赖时才能给出友好提示)
    except ImportError:
        add(FAIL, "依赖 httpx", "未安装。运行 install_deps.bat，或 python -m pip install -r requirements.txt")
        return None

    import inspect

    params = inspect.signature(httpx.Client.__init__).parameters
    version = getattr(httpx, "__version__", "unknown")
    if "proxy" in params:
        add(OK, "依赖 httpx", f"{version}（支持脚本使用的 proxy= 参数）")
    else:
        add(
            FAIL,
            "依赖 httpx",
            f"{version} 过旧：脚本使用 proxy= 参数（httpx 0.26 起由 proxies 改名），请 pip install -U httpx",
        )
    return httpx


def load_config() -> Optional[Dict[str, Any]]:
    if not CONFIG_PATH.exists():
        add(FAIL, "config.json", f"未找到 {CONFIG_PATH}")
        return None
    try:
        with CONFIG_PATH.open("r", encoding="utf-8-sig") as handle:
            cfg = json.load(handle)
    except json.JSONDecodeError as exc:
        add(FAIL, "config.json", f"JSON 语法错误：第 {exc.lineno} 行第 {exc.colno} 列，{exc.msg}")
        return None
    except UnicodeDecodeError:
        add(FAIL, "config.json", "不是 UTF-8 编码，请用 VSCode/记事本另存为 UTF-8")
        return None
    if not isinstance(cfg, dict):
        add(FAIL, "config.json", "顶层必须是 JSON 对象 { ... }")
        return None
    add(OK, "config.json", "存在且 JSON 合法")
    return cfg


def parse_targets(cfg: Dict[str, Any], report: bool = False) -> List[Dict[str, Any]]:
    """解析订阅结构，语义与 x_to_qq_monitor.py 的 normalize_targets 一致：

    有 targets 就用 targets；没有就把旧字段升格成「所有人订阅全部博主」。
    report=True 时把非法项用 add() 报出来。
    """
    defaults = cfg.get("defaults") or {}
    default_rt = bool(defaults.get("exclude_retweets", cfg.get("exclude_retweets", True)))
    default_rp = bool(defaults.get("exclude_replies", cfg.get("exclude_replies", True)))

    def norm_names(raw: Any) -> List[str]:
        names: List[str] = []
        seen = set()
        for item in (raw or []):
            if not isinstance(item, str):
                continue
            clean = item.strip().lstrip("@").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                names.append(clean)
        return names

    def mk(
        kind: str,
        ident: int,
        names: List[str],
        rt: bool,
        rp: bool,
        note: str = "",
        test_only: bool = False,
        include_all_users: Optional[List[str]] = None,
        mentions: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return {
            "key": f"{'qq' if kind == 'private' else 'group'}:{ident}",
            "type": kind,
            "id": ident,
            "usernames": names,
            "include_all_users": [
                str(u).strip().lower() for u in (include_all_users or []) if str(u).strip()
            ],
            "exclude_retweets": rt,
            "exclude_replies": rp,
            "note": note,
            "test_only": test_only,
            "mentions": dict(mentions or {}),
        }

    result: List[Dict[str, Any]] = []
    raw_targets = cfg.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        seen_keys = set()
        for item in raw_targets:
            if not isinstance(item, dict):
                if report:
                    add(FAIL, "订阅结构", f"targets 里有非对象项：{item!r}")
                continue
            kind = str(item.get("type") or "private").strip().lower()
            if kind not in ("private", "group"):
                if report:
                    add(FAIL, "订阅结构", f"未知的 target 类型：{item.get('type')!r}")
                continue
            try:
                ident = int(str(item.get("id")).strip())
            except (TypeError, ValueError):
                ident = 0
            if ident <= 0:
                if report:
                    add(FAIL, "订阅结构", f"target id 非法：{item.get('id')!r}")
                continue
            names = norm_names(item.get("usernames"))
            if not names:
                if report:
                    add(FAIL, "订阅结构", f"{kind}:{ident} 没有博主名单")
                continue
            spec = mk(
                kind,
                ident,
                names,
                bool(item.get("exclude_retweets", default_rt)),
                bool(item.get("exclude_replies", default_rp)),
                note=str(item.get("note") or "").strip(),
                test_only=bool(item.get("test_only", False)),
                include_all_users=item.get("include_all_users") or [],
                mentions=item.get("mentions") or {},
            )
            if spec["key"] in seen_keys:
                if report:
                    add(FAIL, "订阅结构", f"重复的 target：{spec['key']}")
                continue
            seen_keys.add(spec["key"])
            result.append(spec)
        return result

    # ---- 旧配置升格 ----
    names = norm_names(cfg.get("x_usernames"))
    ids: List[int] = []
    for value in (cfg.get("target_qqs") or []):
        try:
            ident = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if ident > 0 and ident not in ids:
            ids.append(ident)
    try:
        single = int(str(cfg.get("target_qq")).strip())
    except (TypeError, ValueError):
        single = 0
    if single > 0 and single not in ids:
        ids.insert(0, single)

    for ident in ids:
        result.append(mk("private", ident, list(names), default_rt, default_rp))

    try:
        group = int(str(cfg.get("target_group_id")).strip())
    except (TypeError, ValueError):
        group = 0
    if group > 0:
        result.append(mk("group", group, list(names), default_rt, default_rp))

    return result


def check_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "has_token": False,
        "names": [],
        "napcat_url": None,
        "napcat_token": "",
        "target_qq": None,
        "target_group": None,
        "targets": [],
        "proxy": None,
    }

    # v2 订阅结构：越早判定越好，后面的名单校验都依赖它
    v2_targets = (
        cfg.get("targets")
        if isinstance(cfg.get("targets"), list) and cfg.get("targets")
        else None
    )

    # --- X 登录方式与凭证 ---
    cookies = cfg.get("x_cookies")
    try:
        from x_cookie_source import configured_cookies
        cookies = configured_cookies(cfg)
    except ImportError:
        pass  # 缺少抓取依赖时仍继续体检，下面会记录具体错误
    mode = str(cfg.get("x_auth_mode") or "").strip().lower()
    if mode not in ("cookie", "api"):
        mode = (
            "cookie"
            if isinstance(cookies, dict) and str(cookies.get("auth_token") or "").strip()
            else "api"
        )
    out["auth_mode"] = mode
    if mode == "cookie":
        add(OK, "X 登录方式", "cookie（免费，走 x.com 网页端接口）")
        cookies = cookies if isinstance(cookies, dict) else {}
        for name in ("auth_token", "ct0"):
            value = str(cookies.get(name) or "").strip()
            if cookie_placeholder(value):
                add(FAIL, f"x_cookies.{name}", "为空或仍是占位符：浏览器登录 x.com 后从 DevTools 复制")
            elif len(value) < 30:
                add(WARN, f"x_cookies.{name}", f"只有 {len(value)} 字符，可能复制不全；仍会尝试使用")
            else:
                add(OK, f"x_cookies.{name}", f"已填写（{len(value)} 字符）")
        try:
            from x_cookie_source import gallery_dl_version  # noqa: PLC0415

            gdl_ver = gallery_dl_version()
        except Exception as exc:  # noqa: BLE001
            gdl_ver = None
            add(FAIL, "x_cookie_source.py", f"无法加载：{type(exc).__name__}: {exc}")
        if gdl_ver:
            add(OK, "gallery-dl", f"已安装 {gdl_ver}（cookie 抓取后端）")
        else:
            add(
                FAIL,
                "gallery-dl",
                "未安装：cookie 模式需要它，执行 python -m pip install -r requirements.txt",
            )
    else:
        add(INFO, "X 登录方式", "api（X API v2 付费方案）")
        token = cfg.get("x_bearer_token")
        if looks_placeholder(token):
            add(FAIL, "x_bearer_token", "仍为空或占位符：去 X Developer Console 复制 App 的 Bearer Token 填入")
        else:
            token = str(token).strip()
            out["has_token"] = True
            if len(token) < 40 or " " in token:
                add(WARN, "x_bearer_token", f"长度 {len(token)}、含空格={(' ' in token)}，形似不完整 Token；仍会尝试使用")
            else:
                add(OK, "x_bearer_token", f"已填写（{len(token)} 字符）")

    # --- 监控名单 ---
    if v2_targets:
        v2_names: List[str] = []
        for spec in parse_targets(cfg):
            for name in spec["usernames"]:
                if name not in v2_names:
                    v2_names.append(name)
        out["names"] = v2_names
        if v2_names:
            pretty = ", ".join("@" + n for n in v2_names)
            add(OK, "监控名单", f"{len(v2_names)} 位：{pretty}（来自 targets）")
        else:
            add(FAIL, "监控名单", "targets 里没有任何博主用户名")
    else:
        raw_names = cfg.get("x_usernames")
        if not isinstance(raw_names, list) or not raw_names:
            add(FAIL, "x_usernames", "为空或不是数组：至少填一个 X 用户名（不含 @，例如 OpenAI）")
        else:
            names: List[str] = []
            had_at = False
            for item in raw_names:
                if not isinstance(item, str):
                    continue
                if item.strip().startswith("@"):
                    had_at = True
                clean = item.strip().lstrip("@").strip()
                if clean and clean not in names:
                    names.append(clean)
            out["names"] = names
            if not names:
                add(FAIL, "x_usernames", "没有任何有效用户名")
            else:
                add(OK, "x_usernames", f"{len(names)} 位：{', '.join('@' + n for n in names)}")
            if had_at:
                add(INFO, "x_usernames 格式", "带 @ 会被自动去掉（脚本也做了 lstrip('@')）")
            lowered = [n.lower() for n in names]
            dupes = sorted({n for n in lowered if lowered.count(n) > 1})
            if dupes:
                add(WARN, "x_usernames 重复", f"重复用户名：{', '.join(dupes)}")

    # --- NapCat HTTP ---
    url = cfg.get("napcat_http_url")
    if not isinstance(url, str) or not url.strip():
        add(FAIL, "napcat_http_url", "为空，应为 http://127.0.0.1:3000")
    else:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            add(FAIL, "napcat_http_url", f"不是合法 URL：{url!r}")
        else:
            out["napcat_url"] = url.strip().rstrip("/")
            add(OK, "napcat_http_url", out["napcat_url"])

    napcat_token = cfg.get("napcat_token")
    if looks_placeholder(napcat_token):
        out["napcat_token"] = ""
        add(WARN, "napcat_token", "为空/占位符：协议端（SnowLuma / LLBot / NapCat）的 HTTP 服务若设了 Token，这里必须填同一个值")
    else:
        out["napcat_token"] = str(napcat_token).strip()
        add(OK, "napcat_token", f"已填写（{len(out['napcat_token'])} 字符）")

    # --- 推送目标 ---
    def to_int(value: Any) -> Optional[int]:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    # --- 订阅结构：v2 targets 优先 ---
    if v2_targets:
        targets = parse_targets(cfg, report=True)
        out["targets"] = targets
        if targets:
            add(OK, "订阅结构", f"v2 targets：{len(targets)} 个接收者")
            for spec in targets:
                mode = (
                    f"转推={'排除' if spec['exclude_retweets'] else '包含'}、"
                    f"回复={'排除' if spec['exclude_replies'] else '包含'}"
                )
                include_all = spec.get("include_all_users") or []
                if include_all:
                    mode += "；含全部动态（转推/回复也发）：" + "、".join("@" + u for u in include_all)
                tags = []
                if spec.get("note"):
                    tags.append(spec["note"])
                if spec.get("test_only"):
                    tags.append("测试账号：可双击「测试推送.bat」单独发它")
                suffix = f"，{'，'.join(tags)}" if tags else ""
                add(OK, f"target {spec['key']}", f"@{('、@'.join(spec['usernames']))}（{mode}{suffix}）")
        else:
            add(FAIL, "订阅结构", "targets 数组里没有任何有效项")
    else:
        out["targets"] = parse_targets(cfg)
        if out["targets"]:
            add(INFO, "订阅结构", f"v1 配置，已升格为 {len(out['targets'])} 个接收者（各自订阅全部博主）")

    target_qq = None if v2_targets else cfg.get("target_qq")
    target_broken = False
    if target_qq is None:
        add(INFO, "target_qq", "为 null：不发私聊")
    else:
        value = to_int(target_qq)
        if value is None or value <= 0:
            add(FAIL, "target_qq", f"不是合法 QQ 号：{target_qq!r}")
            target_broken = True
        elif value in PLACEHOLDER_QQ or len(str(value)) < 5:
            add(FAIL, "target_qq", f"{value} 是示例/占位号：改成接收通知的主力 QQ 号（改好前一条都不会发）")
            target_broken = True
        else:
            out["target_qq"] = value
            add(OK, "target_qq", str(value))

    target_group = None if v2_targets else cfg.get("target_group_id")
    if target_group is None:
        add(INFO, "target_group_id", "为 null：不推群聊")
    else:
        value = to_int(target_group)
        if value is None or value <= 0:
            add(FAIL, "target_group_id", f"不是合法群号：{target_group!r}（不用群聊请填 null）")
            target_broken = True
        else:
            out["target_group"] = value
            add(OK, "target_group_id", str(value))

    # 额外的私聊接收者（可选，与 target_qq 一起生效）
    extra_targets: List[int] = []
    target_qqs = None if v2_targets else cfg.get("target_qqs")
    if target_qqs is not None:
        if not isinstance(target_qqs, list):
            add(FAIL, "target_qqs", "应为数组，例如 [123456789, 987654321]")
        else:
            bad_items = []
            for item in target_qqs:
                value = to_int(item)
                if value is None or value <= 0 or value in PLACEHOLDER_QQ or len(str(value)) < 5:
                    bad_items.append(repr(item))
                    continue
                if value not in extra_targets:
                    extra_targets.append(value)
            if bad_items:
                add(FAIL, "target_qqs", "含非法/占位号：" + "、".join(bad_items))
            if extra_targets:
                add(OK, "target_qqs", f"{len(extra_targets)} 位：" + "、".join(str(v) for v in extra_targets))
                out["target_qqs"] = extra_targets

    if (
        not v2_targets
        and out["target_qq"] is None
        and not extra_targets
        and out["target_group"] is None
        and not target_broken
    ):
        add(FAIL, "推送目标", "target_qq / target_qqs / target_group_id 全为空，脚本会一条都不推送")

    # --- 轮询与经济性 ---
    interval = cfg.get("poll_interval_seconds", 180)
    try:
        interval_int = int(interval)
    except (TypeError, ValueError):
        interval_int = None
    if interval_int is None or interval_int <= 0:
        add(FAIL, "poll_interval_seconds", f"非法值：{interval!r}，建议 60–300")
    elif interval_int < 30:
        add(WARN, "poll_interval_seconds", f"{interval_int}s 会被脚本抬到 30s 下限")
    elif interval_int < 60:
        add(WARN, "poll_interval_seconds", f"{interval_int}s 偏快：请求次数高；空结果不计费，60–90s 更稳妥")
    else:
        add(OK, "poll_interval_seconds", f"{interval_int}s（平均延迟约 {interval_int // 2} 秒，脚本下限 30s）")

    # --- 代理 ---
    proxy = str(cfg.get("proxy_url") or "").strip()
    if not proxy:
        if mode == "cookie":
            add(WARN, "proxy_url", "空 = 直连 x.com；中国大陆网络需要填本地代理，否则抓不到")
        else:
            add(INFO, "proxy_url", "空 = 直连 api.x.com（仅香港/海外网络可用）")
    else:
        parsed = urlparse(proxy)
        if parsed.scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
            add(FAIL, "proxy_url", f"不是合法代理地址：{proxy!r}")
        else:
            out["proxy"] = proxy
            add(OK, "proxy_url", proxy)
            if parsed.scheme.startswith("socks"):
                add(WARN, "proxy_url 类型", "socks 代理需额外安装：python -m pip install 'httpx[socks]'")

    # --- 过滤开关 ---
    flags = [("exclude_retweets", cfg.get("exclude_retweets", False)),
             ("exclude_replies", cfg.get("exclude_replies", True)),
             ("notify_on_first_run", cfg.get("notify_on_first_run", False))]
    bad = [name for name, value in flags if not isinstance(value, bool)]
    if bad:
        add(WARN, "推送过滤开关", f"这些应为 true/false：{', '.join(bad)}")
    else:
        add(
            OK,
            "推送过滤开关",
            f"转推={cfg.get('exclude_retweets', False)}、回复={cfg.get('exclude_replies', True)}、"
            f"首跑推送={cfg.get('notify_on_first_run', False)}",
        )

    return out


def tcp_probe(host: str, port: int, timeout: float = 4.0) -> Tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "可达"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def check_proxy(proxy: Optional[str]) -> None:
    if not proxy:
        return
    parsed = urlparse(proxy)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 1080)
    ok, detail = tcp_probe(host, port)
    if ok:
        add(OK, "本地代理端口", f"{host}:{port} 可连接")
    else:
        add(FAIL, "本地代理端口", f"连不上 {host}:{port}（{detail}）：确认代理软件已运行，或把 proxy_url 改成实际端口")


def check_api_reachable(proxy: Optional[str], mode: str = "api") -> None:
    host = "x.com" if mode == "cookie" else "api.x.com"
    title = f"{host} 直连"
    ok, detail = tcp_probe(host, 443)
    if ok:
        add(OK, title, "443 端口可达（走代理时由代理转发，不影响）")
    elif proxy:
        add(INFO, title, f"直连不可达（{detail}），已配置代理，属预期")
    else:
        add(WARN, title, f"直连不可达（{detail}）：需在 config.json 填 proxy_url，或用能直连的网络")


# --------------------------------------------------------------------------
# NapCat / OneBot v11
# --------------------------------------------------------------------------
def napcat_call(
    client: Any,
    base: str,
    token: str,
    endpoint: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    # 局部导入，让没有安装 httpx 的机器也能获得依赖和本地配置的诊断结果。
    from onebot import check_action

    return check_action(client, base, token, endpoint, payload)


def _check_mention_members(client: Any, base: str, token: str, spec: Dict[str, Any]) -> None:
    """静默失效巡检：config 里要 @ 的人还在不在群里。

    协议端对「非成员」不报错，只回 nickname="" / join_time=0 的假对象，
    所以判据必须是 join_time，而不是「接口没报错」。
    """
    for blogger, qqs in (spec.get("mentions") or {}).items():
        for qq in qqs or []:
            try:
                member_id = int(str(qq).strip())
            except (TypeError, ValueError):
                add(FAIL, f"{spec['key']} @{qq}", "不是合法 QQ 号，这条 @ 规则不会生效")
                continue
            label = f"{spec['key']} @{member_id}"
            data, error = napcat_call(
                client,
                base,
                token,
                "/get_group_member_info",
                {"group_id": int(spec["id"]), "user_id": member_id},
            )
            if error:
                add(WARN, label, f"查不到群成员信息，无法确认是否在群：{error}")
                continue
            info = data or {}
            if info.get("join_time"):
                who = info.get("card") or info.get("nickname") or "?"
                add(OK, label, f"在群内（{who}），博主 user_id={blogger}")
            else:
                add(
                    FAIL,
                    label,
                    f"不在该群：@ 会静默失效（博主 user_id={blogger}），"
                    "请从 mentions 删掉或让对方进群",
                )


def check_napcat(
    httpx_mod: Optional[Any],
    napcat_url: Optional[str],
    token: str,
    targets: Optional[List[Dict[str, Any]]] = None,
) -> None:
    if not napcat_url:
        add(FAIL, "协议端", "config.json 里的 napcat_http_url 无效，跳过协议端检查")
        return
    if httpx_mod is None:
        add(FAIL, "协议端", "缺少 httpx，无法检查协议端")
        return

    parsed = urlparse(napcat_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    reachable, detail = tcp_probe(host, port)
    if not reachable:
        add(
            FAIL,
            "协议端 HTTP 服务",
            f"{host}:{port} 无法连接（{detail}）。先启动协议端并开启 OneBot11 HTTP："
            f"SnowLuma 启动 launcher.bat（WebUI 5099）；LLBot 启动 LuckyLillia.exe（WebUI 3080）；"
            f"NapCat 在 WebUI 6099 新建 HTTP 服务器。监听 Host=127.0.0.1 Port={port}",
        )
        return
    add(OK, "协议端 HTTP 服务", f"{host}:{port} 端口可达")

    with httpx_mod.Client(timeout=8.0, trust_env=False) as client:
        info, error = napcat_call(client, napcat_url, token, "/get_login_info")
        if error:
            add(FAIL, "协议端登录状态", f"/get_login_info 失败：{error}")
            return
        info = info or {}
        bot_qq = info.get("user_id")
        nickname = info.get("nickname") or ""
        add(OK, "协议端登录状态", f"机器人账号已登录：{bot_qq} {nickname}".strip())

        version, error = napcat_call(client, napcat_url, token, "/get_version_info")
        if error:
            add(INFO, "协议端版本", f"读取失败：{error}")
        else:
            version = version or {}
            add(OK, "协议端版本", f"{version.get('app_name', '未知协议端')} {version.get('app_version', '?')}"
                f"（协议 {version.get('protocol_version', '?')}）")

        # 逐个接收者校验：私聊看好友关系，群看是否已加入
        targets = list(targets or [])
        if not targets:
            add(WARN, "订阅校验", "没有解析到任何接收者，无法校验投递目标")
        else:
            need_friends = any(spec["type"] == "private" for spec in targets)
            need_groups = any(spec["type"] == "group" for spec in targets)

            friend_ids = set()
            if need_friends:
                friends, error = napcat_call(client, napcat_url, token, "/get_friend_list")
                if error:
                    add(WARN, "好友列表", f"/get_friend_list 失败，无法确认好友关系：{error}")
                else:
                    for item in friends or []:
                        try:
                            friend_ids.add(int(item.get("user_id")))
                        except (TypeError, ValueError):
                            continue

            group_ids = set()
            if need_groups:
                groups, error = napcat_call(client, napcat_url, token, "/get_group_list")
                if error:
                    add(WARN, "群列表", f"/get_group_list 失败，无法确认群关系：{error}")
                else:
                    for item in groups or []:
                        try:
                            group_ids.add(int(item.get("group_id")))
                        except (TypeError, ValueError):
                            continue

            for spec in targets:
                if spec["type"] == "private":
                    if bot_qq is not None and int(bot_qq) == int(spec["id"]):
                        add(FAIL, f"{spec['key']} 校验", "该号就是机器人自己，自己发自己会被忽略")
                    elif not friend_ids:
                        add(INFO, f"{spec['key']} 校验", "未取到好友列表，跳过")
                    elif int(spec["id"]) in friend_ids:
                        add(OK, f"{spec['key']} 校验", f"在机器人好友列表内（共 {len(friend_ids)} 位）")
                    else:
                        add(
                            FAIL,
                            f"{spec['key']} 校验",
                            f"不在机器人好友列表（共 {len(friend_ids)} 位）：先用小号加该 QQ 为好友",
                        )
                else:
                    if not group_ids:
                        add(INFO, f"{spec['key']} 校验", "未取到群列表，跳过")
                    elif int(spec["id"]) in group_ids:
                        add(OK, f"{spec['key']} 校验", "机器人已在该群内")
                        _check_mention_members(client, napcat_url, token, spec)
                    else:
                        add(
                            FAIL,
                            f"{spec['key']} 校验",
                            f"机器人不在该群（共 {len(group_ids)} 个）：先把小号拉进群",
                        )


def _age_hours(value: str) -> float:
    try:
        return max(0.0, (datetime.now().timestamp() - datetime.fromisoformat(value).timestamp()) / 3600)
    except Exception:
        return 0.0


def check_db_consistency(targets: Optional[List[Dict[str, Any]]] = None) -> None:
    """v2 订阅一致性：孤儿订阅、待投递积压、投递台账规模。"""
    if not DB_PATH.exists():
        return
    targets = list(targets or [])
    try:
        conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    except Exception as exc:  # noqa: BLE001
        add(WARN, "订阅一致性", f"state.db 打不开：{exc}")
        return

    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "subscriptions" not in tables:
            add(INFO, "订阅一致性", "还没有 subscriptions 表（v1 数据库，首次运行 v2 后自动建立）")
            return

        subs = list(conn.execute("SELECT target_key, username, since_tweet_id FROM subscriptions"))
        pending = list(conn.execute("SELECT tweet_id, created_at FROM pending"))
        deliveries = conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]

        valid_keys = {spec["key"] for spec in targets}
        valid_pairs = {(spec["key"], name.lower()) for spec in targets for name in spec["usernames"]}

        orphan_keys = sorted({key for key, _, _ in subs if valid_keys and key not in valid_keys})
        orphan_pairs = sorted(
            {(key, name) for key, name, _ in subs if valid_pairs and (key, name) not in valid_pairs}
        )
        missing_pairs = sorted(valid_pairs - {(key, name) for key, name, _ in subs}) if valid_pairs else []

        if orphan_keys:
            add(WARN, "孤儿订阅", "接收者已不在 config 里（下轮自动清理）：" + "、".join(orphan_keys))
        if orphan_pairs:
            shown = "、".join(f"{key}/@{name}" for key, name in orphan_pairs[:5])
            add(WARN, "孤儿订阅", f"{len(orphan_pairs)} 条博主级残余：{shown}")
        if missing_pairs:
            add(INFO, "待补订阅", f"{len(missing_pairs)} 条（下轮会自动建立，起点为当前游标）")
        if not orphan_keys and not orphan_pairs:
            add(OK, "订阅一致性", f"{len(subs)} 条订阅与 config 一致")

        if pending:
            oldest = max(_age_hours(row[1]) for row in pending)
            level = FAIL if oldest > 24 else (WARN if oldest > 1 else INFO)
            add(level, "待投递积压", f"{len(pending)} 条，最老 {oldest:.1f} 小时（超 24 小时或 20 次失败会自动放弃）")
        else:
            add(OK, "待投递积压", "队列为空")

        add(INFO, "投递台账", f"{deliveries} 条记录（保留 30 天）")
    finally:
        conn.close()


def check_translate(httpx_mod: Optional[Any], cfg: Dict[str, Any]) -> None:
    """翻译服务可达性 + 模型是否存在。"""
    conf = cfg.get("translate") or {}
    if not conf.get("enable"):
        add(INFO, "翻译", "未启用（只推送原文）")
        return
    if httpx_mod is None:
        add(WARN, "翻译", "缺少 httpx，无法检查翻译服务")
        return

    provider = str(conf.get("provider") or "ollama").lower()
    endpoint = str(conf.get("endpoint") or "").rstrip("/")
    model = str(conf.get("model") or "")
    if not endpoint:
        add(FAIL, "翻译", "endpoint 为空")
        return

    try:
        if provider == "ollama":
            resp = httpx_mod.get(endpoint + "/api/tags", timeout=6.0, trust_env=False)
            resp.raise_for_status()
            names = [str(m.get("name") or "") for m in (resp.json().get("models") or [])]
            hit = any(model and model.split(":")[0] in n for n in names)
            if hit:
                add(OK, "翻译服务", f"Ollama 可达，模型 {model} 已安装（共 {len(names)} 个）")
            else:
                add(
                    FAIL,
                    "翻译服务",
                    f"Ollama 可达，但模型 {model} 不存在。现有：{', '.join(names) or '（空）'}。"
                    f"执行 ollama pull {model}",
                )
        elif provider == "openai":
            resp = httpx_mod.get(endpoint + "/v1/models", timeout=6.0, trust_env=False)
            resp.raise_for_status()
            names = [str(m.get("id") or "") for m in (resp.json().get("data") or [])]
            hit = any(model and model in n for n in names)
            add(OK if hit else WARN, "翻译服务",
                f"OpenAI 兼容端点可达，模型 {model} {'存在' if hit else '未在列表中'}")
        else:
            resp = httpx_mod.post(
                endpoint + "/translate",
                json={"q": "テスト", "source": "ja", "target": "zh"},
                timeout=15.0,
                trust_env=False,
            )
            resp.raise_for_status()
            got = (resp.json().get("translatedText") or "").strip()
            add(OK if got else WARN, "翻译服务", f"LibreTranslate 可用，测试译文：{got[:20]!r}")
    except Exception as exc:  # noqa: BLE001
        add(FAIL, "翻译服务", f"{endpoint} 不可达：{type(exc).__name__}: {exc}（翻译会自动降级为只发原文）")


def check_state() -> None:
    if not DB_PATH.exists():
        add(INFO, "state.db", "尚未生成：首次运行脚本后出现，用于记录每位博主的 since_id 基线")
        return
    try:
        conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        sent = conn.execute("SELECT COUNT(*) FROM sent_tweets").fetchone()[0]
        conn.close()
        size_kb = DB_PATH.stat().st_size / 1024
        add(OK, "state.db", f"{users} 位博主基线 / {sent} 条已推送记录（{size_kb:.1f} KB）")
    except Exception as exc:  # noqa: BLE001
        add(WARN, "state.db", f"存在但读取失败：{exc}（可改名后让脚本重建）")


def check_log() -> None:
    if not LOG_PATH.exists():
        add(INFO, "monitor.log", "尚未生成：脚本启动后自动写入")
        return
    try:
        stat = LOG_PATH.stat()
        # 2026-12-02 修复：原来是 readlines() 把整个（最大 5MB）日志读进内存，
        # 这里只 seek 到尾部 16KB，取最后 3 行。
        with LOG_PATH.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, stat.st_size - 16384))
            tail = handle.readlines()[-3:]
        stamp = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        last = tail[-1].strip() if tail else ""
        add(OK, "monitor.log", f"最后写入 {stamp}，末行：{last[:120]}")
    except Exception as exc:  # noqa: BLE001
        add(WARN, "monitor.log", f"读取失败：{exc}")


def check_recent_errors() -> None:
    """最近日志里有没有成片抓取失败。

    2026-12-02 新增：以前体检只看端口/配置，2026-12-02 00:13 已经出现
    「4/12 位博主抓取失败」，体检却仍然报 0 FAIL。这里补一条基于日志的判断。
    """
    if not LOG_PATH.exists():
        return
    try:
        stat = LOG_PATH.stat()
        with LOG_PATH.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(max(0, stat.st_size - 65536))
            lines = handle.readlines()[-200:]
    except Exception:  # noqa: BLE001
        return
    fails = [ln for ln in lines if "抓取失败 @" in ln or "位博主抓取失败" in ln]
    if not fails:
        add(OK, "最近抓取", "最近 200 行日志里没有抓取失败记录")
        return
    add(
        WARN,
        "最近抓取",
        f"最近 200 行里有 {len(fails)} 条抓取失败，末条：{fails[-1].strip()[-160:]}",
    )


def check_protocol_message_format() -> None:
    """确认协议端 OneBot11 的 messageFormat 是 array。

    脚本发的是消息段数组（[{"type":"text",...}]）；协议端若配成 string，
    整条消息会被当成 CQ 码字符串处理，图片/@ 全部失效。README 列为关键前提，
    以前体检没有检查这一项。
    """
    path_file = BASE_DIR / "snowluma_path.txt"
    if not path_file.exists():
        return
    try:
        root = Path(path_file.read_text(encoding="utf-8-sig").strip())
    except Exception:  # noqa: BLE001
        return
    config_dir = root / "config"
    if not config_dir.is_dir():
        return
    configs = sorted(config_dir.glob("onebot_*.json"))
    if not configs:
        return
    bad: List[str] = []
    checked = 0
    for conf in configs:
        try:
            data = json.loads(conf.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        for server in ((data.get("networks") or {}).get("httpServers") or []):
            checked += 1
            fmt = str(server.get("messageFormat") or "array").lower()
            if fmt != "array":
                bad.append(f"{conf.name} 的 {server.get('name') or 'http'}={fmt}")
    if bad:
        add(
            FAIL,
            "协议端消息格式",
            "messageFormat 必须是 array，否则消息段会被当字符串：" + "、".join(bad),
        )
    elif checked:
        add(OK, "协议端消息格式", f"{checked} 个 HTTP 服务都是 messageFormat=array")


def check_autostart() -> None:
    if not VBS_PATH.exists():
        add(WARN, "start_hidden.vbs", "缺失：第 4 步静默自启需要它")
    else:
        try:
            text = VBS_PATH.read_text(encoding="ascii", errors="replace")
        except Exception:  # noqa: BLE001
            text = VBS_PATH.read_text(encoding="utf-8", errors="replace")
        if "x_to_qq_monitor.py" in text:
            add(OK, "start_hidden.vbs", "指向 x_to_qq_monitor.py，可建快捷方式放进启动文件夹")
        else:
            add(WARN, "start_hidden.vbs", "内容里没有 x_to_qq_monitor.py，检查是否被改动")

    appdata = os.environ.get("APPDATA")
    if not appdata:
        return
    startup = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if not startup.is_dir():
        add(INFO, "开机自启", f"未找到启动文件夹：{startup}")
        return
    try:
        names = [p.name for p in startup.iterdir() if p.suffix.lower() == ".lnk"]
    except OSError as exc:
        add(INFO, "开机自启", f"无法读取启动文件夹：{exc}")
        return
    matched = [
        name
        for name in names
        if any(key in name.lower() for key in ("start_hidden", "x2qq", "x_to_qq", "napcat", "snowluma", "llbot"))
    ]
    if matched:
        add(OK, "开机自启", f"启动文件夹已有：{', '.join(matched)}")
    else:
        add(INFO, "开机自启", f"启动文件夹还没有本方案的快捷方式（{startup}）；完成第 4 步后再跑一次自检")


def check_x_cookie_online(cfg: Dict[str, Any], username: str) -> None:
    """cookie 模式在线验证：真抓一次最新推文（免费，等价于监控的第一轮）。"""
    try:
        from x_cookie_source import self_test  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        add(FAIL, "X Cookie 在线验证", f"无法加载 x_cookie_source.py：{type(exc).__name__}: {exc}")
        return
    try:
        ok, detail = self_test(cfg, username)
    except Exception as exc:  # noqa: BLE001
        add(FAIL, "X Cookie 在线验证", f"{type(exc).__name__}: {exc}")
        return
    if ok:
        add(OK, "X Cookie 在线验证", detail)
    else:
        add(WARN, "X Cookie 在线验证", detail)


def check_x_online(httpx_mod: Optional[Any], cfg: Dict[str, Any], parsed: Dict[str, Any]) -> None:
    if httpx_mod is None:
        return
    username = next(iter(parsed["names"]), "")
    if not username:
        add(WARN, "X 在线验证", "监控名单为空，已跳过")
        return
    if parsed["auth_mode"] == "cookie":
        check_x_cookie_online(cfg, username)
        return
    token = cfg.get("x_bearer_token")
    if looks_placeholder(token):
        return

    url = f"https://api.x.com/2/users/by/username/{username}"
    headers = {"Authorization": f"Bearer {str(token).strip()}"}
    try:
        with httpx_mod.Client(headers=headers, proxy=parsed["proxy"], timeout=25.0, trust_env=False) as client:
            response = client.get(url)
    except Exception as exc:  # noqa: BLE001
        add(FAIL, "X API 连通性", f"请求失败：{type(exc).__name__}: {exc}（国内网络请检查 proxy_url）")
        return

    code = response.status_code
    if code == 200:
        data = (response.json() or {}).get("data") or {}
        add(OK, "X API 凭证", f"验证通过：@{username} -> user_id={data.get('id')}（本次约 $0.010 用户读取费）")
    elif code == 401:
        add(FAIL, "X API 凭证", "401 Unauthorized：Bearer Token 无效、已重置，或复制不全")
    elif code == 403:
        add(FAIL, "X API 凭证", f"403 Forbidden：套餐/权限不足或余额不足 — {response.text[:160]}")
    elif code == 429:
        add(WARN, "X API 凭证", "429 Too Many Requests：触发限流，稍后重试")
    else:
        add(FAIL, "X API 凭证", f"HTTP {code}：{response.text[:160]}")


# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="X -> QQ 监控部署体检（只读，不发送消息）")
    parser.add_argument(
        "--check-x",
        action="store_true",
        help="额外在线验证 X 凭证（cookie 模式免费；API 模式约 $0.010）",
    )
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass

    print("=" * 72)
    print(f" X -> QQ 监控 部署体检  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f" 目录：{BASE_DIR}")
    print("=" * 72)

    check_python()
    check_script()
    check_env_proxies()
    httpx_mod = check_httpx()
    cfg = load_config()
    if cfg is not None:
        parsed = check_config(cfg)
        check_proxy(parsed["proxy"])
        check_api_reachable(parsed["proxy"], parsed.get("auth_mode") or "api")
        if httpx_mod is not None:
            check_napcat(
                httpx_mod,
                parsed["napcat_url"],
                parsed["napcat_token"],
                parsed.get("targets"),
            )
        check_state()
        check_db_consistency(parsed.get("targets"))
        check_translate(httpx_mod, cfg)
        check_log()
        check_recent_errors()
        check_protocol_message_format()
        check_autostart()
        if args.check_x:
            check_x_online(httpx_mod, cfg, parsed)
        elif (parsed.get("auth_mode") or "api") == "cookie":
            print("\n[提示] 加 --check-x 可真抓一条验证 cookie（免费），本次已跳过")
        elif parsed["has_token"]:
            print("\n[提示] 加 --check-x 可在线验证 Bearer Token（约 $0.010/次），本次已跳过")

    counts = {OK: 0, WARN: 0, FAIL: 0, INFO: 0}
    print()
    for status, title, detail in RESULTS:
        counts[status] = counts.get(status, 0) + 1
        line = f"[{status:<4}] {title}"
        if detail:
            line = f"{line}：{detail}"
        print(line)

    print()
    print("-" * 72)
    print(f" 汇总：OK {counts[OK]} / WARN {counts[WARN]} / FAIL {counts[FAIL]} / INFO {counts[INFO]}")

    todos = [f"{title}：{detail}" for status, title, detail in RESULTS if status == FAIL]
    if todos:
        print("\n 必须先处理（FAIL）：")
        for index, item in enumerate(todos, 1):
            print(f"  {index}. {item}")
        print("\n 修完再跑一次 healthcheck.py")
    else:
        print("\n 结论：没有阻塞项。")
        if counts[WARN]:
            print(" 警告项不阻塞运行，但建议按上面提示确认。")
        print(" 下一步：python x_to_qq_monitor.py（或双击 run_console.bat）试跑。")
    print("-" * 72)
    return 0 if counts[FAIL] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
