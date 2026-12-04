#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块化重构后的离线单元测试（不联网、不发消息、不碰真实配置）。

覆盖四个核心模块与主模块兼容性：
  1. config_loader：v2 解析、v1 自动升格、build_plan、mentions 校验
  2. message_builder：passes_filter（含 include_all_users）、_extract_tweet_id、build_segments 正文截断与引用块渲染
  3. translator：strip_emoji、protect_literals/restore_literals 往返、looks_like_meta_output、is_repetitive、is_incomplete、normalize_glossary
  4. command_server：临时目录内并发安全的 save_config 原子写回与备份生成
  5. x_to_qq_monitor：re-export 完整性与可变状态容器引用一致性

用法：python test_structure.py
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import time
from pathlib import Path

# 同时兼容 GitHub 分层（debug\工具\）与浅层目录执行喵~
def _resolve_dirs() -> tuple[Path, Path]:
    here = Path(__file__).resolve().parent
    if (here / "x_to_qq_monitor.py").exists():
        return here, here / "本地数据" / "测试记录"
    root = here.parents[1] if len(here.parents) >= 2 else here
    return root / "当前源码", root / "本地数据" / "测试记录"


PROJECT_DIR, TEST_LOG_DIR = _resolve_dirs()
sys.path.insert(0, str(PROJECT_DIR))

import httpx  # noqa: E402

import command_server as cs  # noqa: E402
import config_loader as cl  # noqa: E402
import message_builder as mb  # noqa: E402
import translator as tr  # noqa: E402
import x_to_qq_monitor as m  # noqa: E402

# ---- 测试记录写到 本地数据\测试记录\，不混入 monitor.log ----
TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
TEST_LOG_PATH = TEST_LOG_DIR / f"test_structure-{time.strftime('%Y%m%d-%H%M%S')}.log"


class _Tee:
    """将标准输出同时镜像到测试日志文件。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, data):
        for stream in self.streams:
            try:
                stream.write(data)
            except Exception:
                pass

    def flush(self):
        for stream in self.streams:
            try:
                stream.flush()
            except Exception:
                pass

    def reconfigure(self, **kwargs):
        for stream in self.streams:
            try:
                stream.reconfigure(**kwargs)
            except Exception:
                pass


_test_file = TEST_LOG_PATH.open("w", encoding="utf-8")
sys.stdout = _Tee(sys.stdout, _test_file)
sys.stderr = _Tee(sys.stderr, _test_file)

for _handler in list(logging.root.handlers):
    logging.root.removeHandler(_handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    """记录单个断言的通过或失败状态。"""
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ OK ] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def test_config_loader() -> None:
    """验证 v2 解析、v1 升格、订阅计划与 mentions 解析。"""
    print("\n== 1. config_loader 解析与订阅计划 ==")
    v2_cfg = {
        "defaults": {"exclude_retweets": True, "exclude_replies": True},
        "targets": [
            {
                "type": "private",
                "id": "10001",
                "usernames": ["@Alice", "alice", "Bob"],
                "test_only": True,
            },
            {
                "type": "group",
                "id": 20002,
                "usernames": ["Bob", "Carol"],
                "include_all_users": ["Carol"],
                "mentions": {"999888": ["30001", "all", "bad"], "bob": [30002]},
            },
        ],
    }
    targets = cl.normalize_targets(v2_cfg)
    check("v2 解析出 2 个接收者", len(targets) == 2)
    check("私聊用户名去重且保留首条大小写", targets[0]["usernames"] == ["Alice", "Bob"])
    check("群 mentions 保留 user_id 并剔除 all/非法 QQ", targets[1]["mentions"] == {"999888": (30001,), "bob": (30002,)})

    plan = cl.build_plan(targets)
    check("build_plan 按小写博主聚合", len(plan.get("bob", [])) == 2 and len(plan.get("alice", [])) == 1)

    v1_cfg = {
        "x_usernames": ["@UserA", "UserB"],
        "target_qq": 11111,
        "target_qqs": [22222],
        "target_group_id": 33333,
    }
    v1_targets = cl.normalize_targets(v1_cfg)
    check("v1 自动升格为 3 个订阅者", [t["key"] for t in v1_targets] == ["qq:11111", "qq:22222", "group:33333"])


def test_message_builder() -> None:
    """验证推文过滤、正文截断、引用块渲染与原帖 ID 提取。"""
    print("\n== 2. message_builder 过滤与消息构造 ==")
    spec = cl._spec("group", 888, ["alice", "ergou"], retweets=True, replies=True, include_all_users=["Ergou"])
    rt_tweet = {"id": "100", "author": "alice", "referenced_tweets": [{"type": "retweeted", "id": "99"}]}
    rp_all_tweet = {"id": "101", "author": "Ergou", "referenced_tweets": [{"type": "replied_to", "id": "98"}]}
    check("普通博主转推被过滤", not mb.passes_filter(rt_tweet, spec))
    check("include_all_users 博主回复放行", mb.passes_filter(rp_all_tweet, spec))

    long_text = "あ" * (mb.TEXT_MAX_CHARS + 50)
    tweet = {
        "id": "555666777",
        "text": long_text,
        "created_at": "2026-12-03T12:00:00Z",
        "quoted": {"author": "quoted_u", "author_nick": "引用作者", "text": "引用内容\n第二行"},
    }
    user = {"username": "alice", "display_name": "Alice"}
    with httpx.Client() as dummy_client:
        segs = mb.build_segments(
            user,
            tweet,
            {},
            dummy_client,
            {},
            translation="中文译文",
            mention_pairs=[(12345, "alice")],
        )
    check("消息首段为 at", segs[0] == {"type": "at", "data": {"qq": "12345"}})
    text_body = segs[1]["data"]["text"]
    check("超长正文被截断并附省略号", ("あ" * mb.TEXT_MAX_CHARS + "…") in text_body)
    check("引用块与译文正确渲染", "> 引用 @引用作者：引用内容 第二行" in text_body and "【译】中文译文" in text_body)
    check("_extract_tweet_id 能从正文末尾提取原帖 ID", mb._extract_tweet_id(segs) == "555666777")


def test_translator() -> None:
    """验证翻译器清洗、占位符往返与防跑偏检测。"""
    print("\n== 3. translator 离线文本与保护逻辑 ==")
    check("strip_emoji 清除装饰符号并保留日文", tr.strip_emoji("配信開始✨🎉！") == "配信開始！")

    src = "2027年2月20日 23:30から配信予定"
    protected, mapping = tr.protect_literals(src)
    check("protect_literals 替换日期和时刻为【A】【B】", "【A】" in protected and "【B】" in protected)
    restored, ok = tr.restore_literals(protected, mapping)
    check("restore_literals 往返完全一致", ok and restored == src)

    check("looks_like_meta_output 识别复读 system prompt", tr.looks_like_meta_output("你是一个轻小说翻译模型…必须翻译为…"))
    check("looks_like_meta_output 放行正常译文", not tr.looks_like_meta_output("今晚 23:30 开始直播！"))
    check("is_repetitive 识别短句循环", tr.is_repetitive("辛苦了。辛苦了。辛苦了。辛苦了。"))
    check("is_repetitive 不误杀连续感叹号", not tr.is_repetitive("谢谢大家！！！！！！好期待啊！！！！！！！"))
    check("is_incomplete 识别截断译文", tr.is_incomplete("a" * 100, "b" * 10))
    check("normalize_glossary 收敛重复称呼", tr.normalize_glossary("旦那撒嘛撒嘛早安", {"だんなさま": "旦那撒嘛"}) == "旦那撒嘛早安")
    fixed_other, rep_other = tr.apply_glossary_fallback("こりす配信", "先生直播", {"こりす": "こりす"})
    check("apply_glossary_fallback 不误伤非称呼术语", fixed_other == "先生直播" and not rep_other)


def test_command_server_save_config() -> None:
    """在临时目录内验证 save_config 的原子写回、并发安全与备份目录。"""
    print("\n== 4. command_server.save_config 隔离测试 ==")
    old_base, old_cfg = cs.BASE_DIR, cs.CONFIG_PATH
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src_dir = root / "当前源码"
            bak_root = root / "备份"
            src_dir.mkdir(parents=True)
            bak_root.mkdir(parents=True)
            cfg_file = src_dir / "config.json"
            cfg_file.write_text(json.dumps({"translate": {"enable": False}}, indent=2), encoding="utf-8")

            cs.BASE_DIR = src_dir
            cs.CONFIG_PATH = cfg_file

            errors = []

            def _worker(flag: bool) -> None:
                try:
                    cs.save_config({"translate": {"enable": flag}})
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i % 2 == 0,)) for i in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

            check("多线程并发 save_config 无异常", not errors, str(errors))
            parsed = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
            check("写回后 config.json 为合法 JSON", isinstance(parsed.get("translate", {}).get("enable"), bool))
            leftover_tmp = list(src_dir.glob("*.tmp"))
            check("临时 .tmp 文件无残留", not leftover_tmp, str(leftover_tmp))
            backups = list((bak_root / time.strftime("%Y%m%d") / "配置备份").glob("config-*-before-command.json"))
            check("按项目规范目录生成了配置备份", len(backups) >= 1)
    finally:
        cs.BASE_DIR = old_base
        cs.CONFIG_PATH = old_cfg


def test_monitor_reexports() -> None:
    """验证 x_to_qq_monitor 对拆分模块的再导出与可变状态引用一致性。"""
    print("\n== 5. x_to_qq_monitor 再导出与状态一致性 ==")
    import mentions

    check("_MENTION_COOLDOWN 为同一对象", m._MENTION_COOLDOWN is mentions._MENTION_COOLDOWN)
    check("_MEMBER_CACHE 为同一对象", m._MEMBER_CACHE is mentions._MEMBER_CACHE)
    check("_MEMBER_ALERTED 为同一对象", m._MEMBER_ALERTED is mentions._MEMBER_ALERTED)
    expected_syms = (
        "load_config", "normalize_targets", "build_plan", "_spec", "_parse_mentions",
        "build_media_map", "download_image_as_base64", "download_video_as_base64",
        "build_segments", "passes_filter", "_extract_tweet_id",
        "filter_group_members", "resolve_mention_pairs", "strip_at_segments",
        "send_with_video_policy", "probe_protocol_side", "alert_test_only",
    )
    missing = [s for s in expected_syms if not hasattr(m, s)]
    check("关键再导出符号齐全", not missing, str(missing))


def test_cookie_source_and_fixes() -> None:
    """验证 x_cookie_source 防缓存污染、转推归属及浅层目录兼容喵~"""
    print("\n== 6. x_cookie_source 防污染与平铺兼容 ==")
    import x_cookie_source as xcs
    import setup_wizard as sw

    dummy = object.__new__(xcs.CookieFetcher)
    target_user = {"username": "OwnerUser"}

    # 1) 只有陌生人推文时，绝不能把陌生人 id 写进 _user（否则会污染 state.db 喵！）
    stranger_msgs = [
        [2, {
            "tweet_id": "1001",
            "content": "别人的回复上下文",
            "date": "2026-12-04 12:00:00",
            "author": {"id": 999999, "name": "OtherPerson", "nick": "陌生人"},
            "user": {"id": 999999, "name": "OtherPerson", "nick": "陌生人"},
        }]
    ]
    p_stranger = dummy._to_payload(target_user, stranger_msgs, 20)
    check("非目标博主推文不会污染 _user", "_user" not in p_stranger, str(p_stranger.get("_user")))

    # 2) 转推帖：author 是原作者，user 是转推者本人，应正确识别 _user 且推文 author 归属转推者喵~
    rt_msgs = [
        [2, {
            "tweet_id": "1002",
            "retweet_id": 8888,
            "content": "转推正文",
            "date": "2026-12-04 12:05:00",
            "author": {"id": 777777, "name": "OrigAuthor", "nick": "原作者"},
            "user": {"id": 123456, "name": "OwnerUser", "nick": "本人昵称"},
        }]
    ]
    p_rt = dummy._to_payload(target_user, rt_msgs, 20)
    check("转推时准确提取目标博主 _user", (p_rt.get("_user") or {}).get("user_id") == "123456")
    check("转推帖 author 归属时间线转推者", p_rt["data"][0]["author"] == "OwnerUser")

    # 3) setup_wizard.is_cookie_placeholder 不误杀有效短 cookie，能识别占位符
    check("is_cookie_placeholder 不误杀有效短值", not sw.is_cookie_placeholder("short_valid_token"))
    check("is_cookie_placeholder 识别占位符", sw.is_cookie_placeholder("替换为真实值"))

    # 4) 浅层平铺目录（如解压到根目录一级子文件夹）调用 _resolve_dirs 不越界
    tp_path = Path(__file__).resolve().parent / "test_push.py"
    txt = tp_path.read_text(encoding="utf-8-sig")
    check("test_push.py 包含自适应 _resolve_dirs", "def _resolve_dirs" in txt)
    check("command_server 默认内部端口已对齐 3011", "cmd.get(\"port\") or 3011" in (PROJECT_DIR / "command_server.py").read_text(encoding="utf-8-sig"))


def main() -> int:
    """运行全部离线结构单测。"""
    test_config_loader()
    test_message_builder()
    test_translator()
    test_command_server_save_config()
    test_monitor_reexports()
    test_cookie_source_and_fixes()
    print(f"\n汇总：PASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
