#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X -> QQ 推送 配置向导

把所有参数一次性问清楚，写入 config.json，并记录 pythonw.exe 与
SnowLuma 的安装路径（供开机自启脚本使用）。

直接双击 2_配置向导.bat 运行即可，随时回车用默认值。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
CFG = BASE / "config.json"
PYW_FILE = BASE / "pythonw_path.txt"
SNOW_FILE = BASE / "snowluma_path.txt"

TEMPLATE = {
    "x_auth_mode": "cookie",
    "x_cookies": {
        "auth_token": "替换为浏览器里 x.com 的 auth_token",
        "ct0": "替换为浏览器里 x.com 的 ct0",
    },
    "x_bearer_token": "",
    "x_usernames": ["OpenAI"],
    "napcat_http_url": "http://127.0.0.1:3000",
    "napcat_token": "替换为SnowLuma的HTTP_Token",
    "target_qq": 0,
    "target_group_id": None,
    "poll_interval_seconds": 60,
    "proxy_url": "",
    "exclude_retweets": True,
    "exclude_replies": True,
    "notify_on_first_run": False,
}


def setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def line(char: str = "-", width: int = 62) -> None:
    print(char * width)


def ask(label: str, default: str = "", hint: str = "", required: bool = False) -> str:
    """询问一项，回车取默认值。"""
    while True:
        print()
        print(f"  {label}")
        if hint:
            print(f"     {hint}")
        tail = f"  [{default}]" if default else ""
        try:
            raw = input(f"  >{tail} ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  已取消。")
            sys.exit(1)
        if raw:
            return raw
        if default:
            return default
        if not required:
            return ""
        print("    这一项必填，请重新输入。")


def ask_yes(label: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    print()
    print(f"  {label}  [{d}]")
    try:
        raw = input("  > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n  已取消。")
        sys.exit(1)
    if not raw:
        return default
    return raw in ("y", "yes", "是", "1")


def ask_targets_advanced(default_usernames: list) -> list:
    """逐个接收者填写订阅关系。

    每行格式：接收者 = 博主1, 博主2
      接收者：QQ 号；群写 G + 群号（如 G123456789）
      博主留空 = 订阅当前全部名单
    输入空行结束。
    """
    print("  按行填写订阅关系，输入空行结束。格式：接收者 = 博主1, 博主2")
    print("    接收者写 QQ 号；群写 G + 群号，例如 G123456789")
    print("    等号右边留空 = 订阅全部名单")
    if default_usernames:
        print("    当前名单：" + ", ".join(default_usernames))
    targets = []
    while True:
        try:
            raw = input("  > ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not raw:
            break
        head, sep, tail = raw.partition("=")
        if not sep:
            print("    格式不对，需要「接收者 = 博主列表」")
            continue
        head = head.strip()
        kind = "private"
        if head[:1].upper() == "G":
            kind, head = "group", head[1:].strip()
        if not head.isdigit():
            print(f"    接收者号码无效：{head}")
            continue
        names = []
        for part in tail.replace("，", ",").split(","):
            clean = part.strip().lstrip("@").strip()
            if clean and clean not in names:
                names.append(clean)
        targets.append(
            {
                "type": kind,
                "id": int(head),
                "usernames": names or list(default_usernames),
            }
        )
    return targets


def is_placeholder(value: str) -> bool:
    """判断某个值是否还是模板占位符（不能当成用户已填的值来复用）。"""
    text = (value or "").strip()
    if not text or len(text) < 40:
        return True
    return any(hint in text for hint in ("替换为", "填入", "your_", "xxxx", "<"))


def is_cookie_placeholder(value: str) -> bool:
    """Cookie 值长度不固定，只判空和占位符，免得把有效短 cookie 误杀成未填写喵~"""
    text = (value or "").strip()
    if not text:
        return True
    return any(hint in text for hint in ("替换为", "填入", "your_", "xxxx", "<"))


def load_existing() -> dict:
    if CFG.exists():
        try:
            data = json.loads(CFG.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                merged = dict(TEMPLATE)
                merged.update(data)
                return merged
        except Exception:
            pass
    return dict(TEMPLATE)


def find_pythonw() -> str:
    """当前解释器旁边的 pythonw.exe，找不到就退回 PATH 里的 pythonw。"""
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return str(candidate) if candidate.exists() else "pythonw.exe"


def snowluma_defaults(snow_dir: str) -> tuple[str, str]:
    """从 SnowLuma 的 config/onebot_<QQ>.json 里读出 HTTP 地址与 Token。"""
    try:
        root = Path(snow_dir)
        found = sorted(root.glob("config/onebot_*.json"))
        if not found:
            return "", ""
        data = json.loads(found[0].read_text(encoding="utf-8"))
        servers = (data.get("networks") or {}).get("httpServers") or []
        for item in servers:
            if item.get("port"):
                url = f"http://{item.get('host') or '127.0.0.1'}:{item['port']}"
                return url, str(item.get("accessToken") or "")
    except Exception:
        pass
    return "", ""


def main() -> int:
    setup_console()
    print()
    line("=")
    print("  X -> QQ 推送  配置向导")
    line("=")
    print("  全程按提示输入，方括号里的是默认值，直接回车即可采用。")
    print("  最后会写入 config.json 并自动做一次体检。")

    cfg = load_existing()

    # ---------- 1. pythonw ----------
    print()
    line()
    print("  [1/6] 运行环境")
    line()
    pythonw = find_pythonw()
    if Path(pythonw).exists():
        print(f"  已找到静默运行用的解释器：{pythonw}")
    else:
        print("  [警告] 没找到 pythonw.exe，开机自启可能弹黑框。")
        print("         通常是安装 Python 时没勾选 Add python.exe to PATH。")
    PYW_FILE.write_text(pythonw, encoding="utf-8")
    print(f"  已记录到 {PYW_FILE.name}")

    # ---------- 2. SnowLuma ----------
    print()
    line()
    print("  [2/6] QQ 协议端（SnowLuma）路径")
    line()
    print("  用于：开机自启时自动拉起 SnowLuma；以及自动读取它的 HTTP Token。")
    print("  如果只是手动启动 SnowLuma，这里留空也能用。")
    snow_default = ""
    if SNOW_FILE.exists():
        try:
            snow_default = SNOW_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            snow_default = ""
    snow_dir = ask(
        "SnowLuma 解压目录（含 node.exe 和 index.mjs 的那一层）",
        default=snow_default,
        hint="例如 D:\\SnowLuma\\SnowLuma-v2.0.3-win-x64",
    ).strip().strip('"')
    if snow_dir:
        if (Path(snow_dir) / "index.mjs").exists():
            SNOW_FILE.write_text(snow_dir, encoding="utf-8")
            print(f"  已记录到 {SNOW_FILE.name}")
            auto_url, auto_token = snowluma_defaults(snow_dir)
            if auto_url:
                print(f"  检测到它的 OneBot11 HTTP：{auto_url}")
        else:
            print("  [警告] 该目录下没有 index.mjs，请确认路径是否正确（仍会记录）。")
            SNOW_FILE.write_text(snow_dir, encoding="utf-8")
            auto_url, auto_token = "", ""
    else:
        auto_url, auto_token = "", ""
        SNOW_FILE.unlink(missing_ok=True)
        print("  已跳过（届时请自行启动 SnowLuma）")

    # ---------- 3. X 登录方式 ----------
    print()
    line()
    print("  [3/6] X (Twitter) 登录方式")
    line()
    print("  1) Cookie 方案（推荐 · 免费）：复用浏览器登录态，不产生 X API 费用")
    print("  2) API v2 方案（付费）：需要 Bearer Token，按读帖计费（约 $0.005/条）")
    old_mode = str(cfg.get("x_auth_mode") or "").strip().lower()
    if old_mode not in ("cookie", "api"):
        old_mode = "api" if not is_placeholder(str(cfg.get("x_bearer_token") or "")) else "cookie"
    mode_choice = ask("选择 1 或 2", default="1" if old_mode == "cookie" else "2").strip()

    if mode_choice in ("2", "api", "API", "A", "a"):
        cfg["x_auth_mode"] = "api"
        cfg.pop("x_cookies", None)
        print()
        print("  去 https://developer.x.com/en/portal/dashboard → 你的 App → Keys and tokens")
        print("  复制 Bearer Token。控制台里显示的可能是 URL 编码形式，")
        print("  直接整段粘贴即可，本向导会自动处理 %2F / %3D 这类转义。")
        old_token = str(cfg.get("x_bearer_token") or "")
        if is_placeholder(old_token):
            old_token = ""
        masked = (old_token[:8] + "…" + old_token[-4:]) if old_token else ""
        token = ask("X Bearer Token", default=masked, required=not masked)
        if masked and token == masked:
            token = old_token
        else:
            from urllib.parse import unquote

            if "%" in token:
                decoded = unquote(token)
                print(f"  已自动解码：{len(token)} → {len(decoded)} 字符")
                token = decoded
            cfg["x_bearer_token"] = token.strip()
    else:
        cfg["x_auth_mode"] = "cookie"
        print()
        print("  获取 cookie（约 30 秒）：")
        print("    1. Chrome / Edge 打开 https://x.com 并确认已登录")
        print("    2. 按 F12 → Application（应用）→ Storage → Cookies → https://x.com")
        print("    3. 找到 auth_token，双击 Value 全选复制")
        print("    4. 找到 ct0，同样复制一份")
        print("  这两个值等于你账号的登录态，不要发给别人；换密码/退出登录后需要重新复制。")
        old_cookies = cfg.get("x_cookies") if isinstance(cfg.get("x_cookies"), dict) else {}
        old_auth = str(old_cookies.get("auth_token") or "")
        old_ct0 = str(old_cookies.get("ct0") or "")
        if is_cookie_placeholder(old_auth):
            old_auth = ""
        if is_cookie_placeholder(old_ct0):
            old_ct0 = ""
        masked_auth = (old_auth[:6] + "…" + old_auth[-4:]) if old_auth else ""
        masked_ct0 = (old_ct0[:6] + "…" + old_ct0[-4:]) if old_ct0 else ""
        auth = ask("auth_token", default=masked_auth, required=not masked_auth)
        if masked_auth and auth == masked_auth:
            auth = old_auth
        ct0 = ask("ct0", default=masked_ct0, required=not masked_ct0)
        if masked_ct0 and ct0 == masked_ct0:
            ct0 = old_ct0
        cfg["x_cookies"] = {"auth_token": auth.strip().strip('"'), "ct0": ct0.strip().strip('"')}

    names_raw = ask(
        "要监控的 X 博主（英文 ID，多个用逗号分隔，不含 @）",
        default=", ".join(cfg.get("x_usernames") or []) or "OpenAI",
        required=True,
    )
    names = [n.strip().lstrip("@").strip() for n in names_raw.replace("，", ",").split(",")]
    cfg["x_usernames"] = [n for n in names if n]
    print(f"  监控名单：{', '.join('@' + n for n in cfg['x_usernames'])}")

    # ---------- 4. 推送目标 ----------
    print()
    line()
    print("  [4/6] 推送到哪里")
    line()
    print("  机器人 QQ（小号）负责发送，主力 QQ 负责接收，两者需互为好友。")
    default_targets = []
    if cfg.get("target_qq"):
        default_targets.append(str(cfg["target_qq"]))
    for item in cfg.get("target_qqs") or []:
        if str(item) not in default_targets:
            default_targets.append(str(item))

    tq = ask(
        "接收通知的 QQ 号（可填多个，用逗号分隔；只推群聊可直接回车）",
        default=", ".join(default_targets),
    ).strip()

    numbers = []
    for part in tq.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit() and int(part) > 0:
            if int(part) not in numbers:
                numbers.append(int(part))
        else:
            print(f"  [警告] {part!r} 不是纯数字，已忽略。")

    if numbers:
        cfg["target_qq"] = numbers[0]
        if len(numbers) > 1:
            cfg["target_qqs"] = numbers
        else:
            cfg.pop("target_qqs", None)
        print(f"  私聊接收者：{numbers}")
    else:
        cfg["target_qq"] = None
        cfg.pop("target_qqs", None)
        print("  未设置私聊接收者（仅推群）")

    tg = ask(
        "要额外推送到某个 QQ 群吗？填群号，不用就回车",
        default=str(cfg.get("target_group_id") or "") if cfg.get("target_group_id") else "",
    ).strip()
    cfg["target_group_id"] = int(tg) if tg.isdigit() else None

    # ---------- 4.5 可选：每个接收者订阅不同博主 ----------
    print()
    if ask_yes("要让不同接收者订阅不同博主吗？（N = 所有人订阅同一批博主）", default=False):
        advanced = ask_targets_advanced(list(cfg.get("x_usernames") or []))
        if advanced:
            cfg["targets"] = advanced
            for key in (
                "x_usernames",
                "target_qq",
                "target_qqs",
                "target_group_id",
                "exclude_retweets",
                "exclude_replies",
            ):
                cfg.pop(key, None)
            print(f"  已配置 {len(advanced)} 个接收者的独立订阅：")
            for spec in advanced:
                label = f"QQ {spec['id']}" if spec["type"] == "private" else f"群 {spec['id']}"
                print(f"    {label} -> " + "、".join("@" + n for n in spec["usernames"]))
        else:
            print("  没有输入任何订阅关系，保持「所有人订阅同一批博主」")

    # ---------- 5. 协议端地址 / 代理 ----------
    print()
    line()
    print("  [5/6] 协议端与网络")
    line()
    url_default = auto_url or cfg.get("napcat_http_url") or "http://127.0.0.1:3000"
    cfg["napcat_http_url"] = ask("SnowLuma 的 OneBot11 HTTP 地址", default=url_default).strip()
    # 供 start_boot.vbs 探测协议端是否就绪
    (BASE / "protocol_url.txt").write_text(
        cfg["napcat_http_url"].rstrip("/") + "/", encoding="utf-8"
    )

    token_default = auto_token or ""
    if token_default:
        print(f"  已从 SnowLuma 配置自动读到 Token（{len(token_default)} 字符）")
        cfg["napcat_token"] = token_default
        keep = ask_yes("要使用这个自动读取的 Token 吗？", default=True)
        if not keep:
            cfg["napcat_token"] = ask("SnowLuma 的 HTTP Token（留空表示它没设 Token）", default="").strip()
    else:
        cfg["napcat_token"] = ask(
            "SnowLuma 的 HTTP Token（留空表示它没设 Token）", default=""
        ).strip()

    print()
    print("  访问 x.com / api.x.com 需要代理吗？填代理地址，能直连就回车留空。")
    cfg["proxy_url"] = ask(
        "代理地址",
        default=str(cfg.get("proxy_url") or ""),
        hint="例如 http://127.0.0.1:7890；香港/海外网络可留空",
    ).strip()

    # ---------- 6. 轮询与过滤 ----------
    print()
    line()
    print("  [6/6] 频率与过滤")
    line()
    print("  轮询越频繁，发现新帖越快，但请求次数也越多。")
    print("  60 秒约 30 秒延迟；120 秒约 1 分钟延迟。")
    iv = ask("轮询间隔（秒）", default=str(cfg.get("poll_interval_seconds") or 60)).strip()
    cfg["poll_interval_seconds"] = int(iv) if iv.isdigit() else 60

    print()
    print("  只推原创发帖（不推转推、不推回复）？")
    print("  选 N 的话，转推也会推送。")
    cfg["exclude_retweets"] = ask_yes("排除转推", default=bool(cfg.get("exclude_retweets", True)))
    cfg["exclude_replies"] = ask_yes("排除回复", default=bool(cfg.get("exclude_replies", True)))

    # ---------- 写入 ----------
    cfg.pop("_snow_dir", None)
    cfg["notify_on_first_run"] = False
    if cfg.get("targets"):
        # v2：过滤规则落到 defaults，供未显式指定的接收者继承
        cfg["config_version"] = 2
        cfg["defaults"] = {
            "exclude_retweets": bool(cfg.get("exclude_retweets", True)),
            "exclude_replies": bool(cfg.get("exclude_replies", True)),
        }
        cfg.pop("exclude_retweets", None)
        cfg.pop("exclude_replies", None)
    # 覆盖前先备份旧配置，再用临时文件原子替换，写一半断电也不怕坏掉的喵~
    if CFG.exists():
        try:
            old_raw = CFG.read_text(encoding="utf-8-sig")
        except OSError:
            old_raw = ""
        if old_raw:
            project_bak = BASE.parent / "备份"
            bak_dir = (
                project_bak / time.strftime("%Y%m%d") / "配置备份"
                if project_bak.is_dir()
                else BASE / "_backup"
            )
            bak_dir.mkdir(parents=True, exist_ok=True)
            bak_file = bak_dir / f"config-{time.strftime('%Y%m%d-%H%M%S')}-before-wizard.json"
            bak_file.write_text(old_raw, encoding="utf-8")
    tmp = CFG.with_name(f"{CFG.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, CFG)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    print()
    line("=")
    print("  配置已写入 config.json")
    line("=")
    if cfg.get("targets"):
        print(f"  订阅结构      : {len(cfg['targets'])} 个接收者各自订阅")
        for spec in cfg["targets"]:
            label = f"QQ {spec['id']}" if spec["type"] == "private" else f"群 {spec['id']}"
            print(f"    {label} -> " + "、".join("@" + n for n in spec["usernames"]))
    else:
        print(f"  监控名单      : {', '.join('@' + n for n in cfg.get('x_usernames') or [])}")
        print(f"  推送私聊      : {cfg.get('target_qq') or '（未设置）'}")
        print(f"  推送群聊      : {cfg.get('target_group_id') or '（未设置）'}")
    print(f"  协议端        : {cfg['napcat_http_url']}")
    print(f"  登录方式      : {'Cookie（免费）' if cfg.get('x_auth_mode') == 'cookie' else 'X API v2（付费）'}")
    print(f"  轮询间隔      : {cfg['poll_interval_seconds']} 秒")
    _defaults = cfg.get("defaults") or cfg
    print(f"  过滤转推/回复 : {_defaults.get('exclude_retweets')} / {_defaults.get('exclude_replies')}")
    print(f"  代理          : {cfg.get('proxy_url') or '直连'}")
    print()

    if ask_yes("现在跑一次体检吗？（免费，不产生 X API 费用）", default=True):
        print()
        line()
        import subprocess

        subprocess.call([sys.executable, str(BASE / "healthcheck.py")])
    return 0


if __name__ == "__main__":
    sys.exit(main())
