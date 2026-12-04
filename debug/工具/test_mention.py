#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""群内 @ 成员的离线自测（不联网、不发消息）。

覆盖四件事：
  1. 配置解析：非法 QQ / @全体 / 未订阅博主 / 超 3 人 的兜底
  2. 粒度：(成员QQ, 博主 user_id) 成对，私聊不生效，冷却按对隔离
  3. 消息组装：at 段在最前、每个 at 后有空格、去掉 @ 后正文完好
  4. 两种降级：协议端拒绝时立刻去 @ 重发；重试轮次不再 @（避免重复提醒）

用法：python test_mention.py
"""

from __future__ import annotations

import logging
import sys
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

import x_to_qq_monitor as m  # noqa: E402

# ---- 测试记录写到 本地数据\测试记录\，不混入 monitor.log ----
TEST_LOG_DIR.mkdir(parents=True, exist_ok=True)
TEST_LOG_PATH = TEST_LOG_DIR / f"test_mention-{time.strftime('%Y%m%d-%H%M%S')}.log"


class _Tee:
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

BOT_USER_ID = 999
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ OK ] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def make_cfg() -> dict:
    return {
        "napcat_http_url": "http://127.0.0.1:3000",
        "napcat_token": "",
        "download_video": True,
        "translate": {"prefix": "【译】"},
    }


class FakeResponse:
    def __init__(self, code: int = 200, body: dict | None = None) -> None:
        self.status_code = code
        self._body = body if body is not None else {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("POST", "http://127.0.0.1:3000/send_group_msg")
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=req, response=httpx.Response(self.status_code, request=req)
            )

    def json(self) -> dict:
        return self._body


class FakeClient:
    """记录每次发送的 message 段；前 fail_times 次失败。

    style="retcode" 复刻 SnowLuma 的真实行为：HTTP 200 + {"status":"failed","retcode":100}
    style="http"    模拟 HTTP 4xx
    """

    def __init__(
        self,
        fail_times: int = 0,
        style: str = "retcode",
        members: dict | None = None,
        history_has_tid: bool = False,
    ) -> None:
        self.calls: list = []
        self.fail_times = fail_times
        self.style = style
        self.members = members or {}
        self.member_queries: list = []
        # 送达确认查询（get_*_msg_history）返回的历史里是否已含这条推文
        self.history_has_tid = history_has_tid
        self.history_queries = 0

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
        if url.endswith("/get_login_info"):
            return FakeResponse(200, {"status": "ok", "retcode": 0, "data": {"user_id": BOT_USER_ID}})
        if "msg_history" in url:
            self.history_queries += 1
            msgs = []
            if self.history_has_tid:
                msgs = [{
                    "user_id": BOT_USER_ID,
                    "sender": {"user_id": BOT_USER_ID},
                    "raw_message": "原文：https://x.com/alice/status/1",
                    "message": [],
                }]
            return FakeResponse(200, {"status": "ok", "retcode": 0, "data": {"messages": msgs}})
        if url.endswith("/get_group_member_info"):
            gid, uid = json["group_id"], json["user_id"]
            self.member_queries.append((gid, uid))
            join_time = int(self.members.get(int(uid), 0))
            return FakeResponse(
                200,
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"nickname": "某人" if join_time else "", "join_time": join_time},
                },
            )
        self.calls.append(list(json.get("message") or []))
        if len(self.calls) <= self.fail_times:
            if self.style == "http":
                return FakeResponse(400)
            return FakeResponse(
                200, {"status": "failed", "retcode": 100, "data": None, "wording": "failed to resolve UID for UIN 111"}
            )
        return FakeResponse(200)


def seg_types(segments: list) -> list:
    return [s.get("type") for s in segments]


def test_parse() -> None:
    print("\n[1] 配置解析")
    got = m._parse_mentions(
        {"Alice": [123, "456", "all", 0, 123], "carol": [999]}, "group", 1, ["alice", "bob"]
    )
    check("去重 + 剔除 all/非法 + 剔除未订阅博主", got == {"alice": (123, 456)}, str(got))
    check("私聊直接忽略", m._parse_mentions({"alice": [1]}, "private", 1, ["alice"]) == {})
    check("超过 3 人截断", m._parse_mentions({"alice": [1, 2, 3, 4, 5]}, "group", 1, ["alice"])["alice"] == (1, 2, 3))
    check("非对象不炸", m._parse_mentions("oops", "group", 1, ["alice"]) == {})
    got_uid = m._parse_mentions({"9876543210987654321": [1, 2]}, "group", 1, ["alice"])
    check("user_id 键原样保留", got_uid == {"9876543210987654321": (1, 2)}, str(got_uid))


def test_pairs() -> None:
    print("\n[2] 粒度与冷却")
    m._MENTION_COOLDOWN.clear()
    # 规范写法：按博主 user_id 绑定
    spec = m._spec("group", 1, ["alice"], True, True, mentions={"999": (111, 222)})
    user = {"username": "Alice", "user_id": "999"}
    check("按 user_id 命中", m.resolve_mention_pairs(spec, user) == [(111, "999"), (222, "999")])
    # 旧写法（用户名键）仍然兼容
    legacy = m._spec("group", 1, ["alice"], True, True, mentions={"alice": (111,)})
    check("用户名键仍兼容", m.resolve_mention_pairs(legacy, user) == [(111, "999")])
    check(
        "私聊不产生 @",
        m.resolve_mention_pairs(m._spec("private", 1, ["alice"], True, True, mentions={"999": (111,)}), user)
        == [],
    )
    m._MENTION_COOLDOWN[(111, "999")] = time.time() + 60
    check("冷却只影响这一对", m.resolve_mention_pairs(spec, user) == [(222, "999")])
    m._MENTION_COOLDOWN.clear()
    check(
        "缺 user_id 时旧配置仍按用户名匹配",
        m.resolve_mention_pairs(legacy, {"username": "alice", "user_id": None})[0][1] == "alice",
    )
    check(
        "缺 user_id 时 user_id 配置不误命中",
        m.resolve_mention_pairs(spec, {"username": "alice", "user_id": None}) == [],
    )


def test_membership() -> None:
    print("\n[2b] 静默失效：不在群就不 @")
    m._MEMBER_CACHE.clear()
    m._MEMBER_ALERTED.clear()
    cfg = make_cfg()
    spec = m._spec("group", 1, ["alice"], True, True, mentions={"999": (111, 222)})
    pairs = [(111, "999"), (222, "999")]
    client = FakeClient(members={111: 1700000000, 222: 0})
    kept = m.filter_group_members(client, cfg, spec, pairs)
    check("在群的保留", kept == [(111, "999")], str(kept))
    check("不在群的剔除", all(qq != 222 for qq, _ in kept))
    check("查了两次成员信息", len(client.member_queries) == 2, str(client.member_queries))
    # 再查一次应命中缓存，不再请求协议端
    m.filter_group_members(client, cfg, spec, pairs)
    check("TTL 内走缓存", len(client.member_queries) == 2, str(len(client.member_queries)))
    # 查询失败（协议端异常）时按「在群」放行，不能因为查不到就把 @ 丢掉
    m._MEMBER_CACHE.clear()

    class BrokenClient(FakeClient):
        def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002
            if url.endswith("/get_group_member_info"):
                raise RuntimeError("boom")
            return super().post(url, headers=headers, json=json, timeout=timeout)

    kept = m.filter_group_members(BrokenClient(), cfg, spec, pairs)
    check("查询失败不阻断 @", len(kept) == 2, str(kept))
    m._MEMBER_CACHE.clear()
    m._MEMBER_ALERTED.clear()


def test_segments() -> None:
    print("\n[3] 消息组装")
    user = {"username": "alice", "user_id": "999", "display_name": "Alice"}
    tweet = {"id": "1", "text": "hello", "created_at": None, "attachments": {"media_keys": []}}

    one = m.build_segments(user, tweet, {}, None, {}, mention_pairs=[(111, "999")])
    check("单个 @ 只占 2 段", seg_types(one) == ["at", "text"], str(seg_types(one)))
    check("空格并进了正文开头", one[1]["data"]["text"].startswith(" 【X 更新】"))

    segs = m.build_segments(user, tweet, {}, None, {}, mention_pairs=[(111, "999"), (222, "999")])
    check("多个 at 在最前面", seg_types(segs) == ["at", "text", "at", "text"], str(seg_types(segs)))
    check("at 之间用空格隔开", segs[1]["data"]["text"] == " ")
    check("最后一个 at 的空格并进正文", segs[3]["data"]["text"].startswith(" "))
    check("at 的 qq 是字符串", segs[0]["data"]["qq"] == "111")
    plain = m.strip_at_segments(segs)
    check("去 @ 后只剩正文", seg_types(plain) == ["text"], str(seg_types(plain)))
    check("去 @ 后正文完好", plain[0]["data"]["text"].startswith("【X 更新】"))
    check("不传 mention_pairs 时行为不变", seg_types(m.build_segments(user, tweet, {}, None, {})) == ["text"])


def test_fallback() -> None:
    print("\n[4] 降级：协议端拒绝立刻去 @ 重发")
    cfg = make_cfg()
    spec = m._spec("group", 1, ["alice"], True, True, mentions={"alice": (111,)})
    user = {"username": "alice", "user_id": "999", "display_name": "Alice"}
    tweet = {"id": "1", "text": "hello", "created_at": None, "attachments": {"media_keys": []}}

    for style, label in (("retcode", "HTTP 200 + retcode=100"), ("http", "HTTP 400")):
        m._MENTION_COOLDOWN.clear()
        pairs = m.resolve_mention_pairs(spec, user)
        segs = m.build_segments(user, tweet, {}, None, {}, mention_pairs=pairs)
        client = FakeClient(fail_times=1, style=style)
        m.send_with_video_policy(client, cfg, spec, segs, mention_pairs=pairs)
        check(f"{label}：共发了两次", len(client.calls) == 2, str(len(client.calls)))
        check(f"{label}：第一次带 @", "at" in seg_types(client.calls[0]))
        check(f"{label}：第二次不带 @", "at" not in seg_types(client.calls[1]))
        check(f"{label}：这一对已进冷却", (111, "999") in m._MENTION_COOLDOWN)
        check(f"{label}：冷却后本条不再 @", m.resolve_mention_pairs(spec, user) == [])

    # 协议端报错但历史消息里已经有这条 → 判定已送达，不再重发（防正文重复）
    m._MENTION_COOLDOWN.clear()
    pairs2 = m.resolve_mention_pairs(spec, user)
    segs2 = m.build_segments(user, tweet, {}, None, {}, mention_pairs=pairs2)
    client2 = FakeClient(fail_times=1, style="retcode", history_has_tid=True)
    m.send_with_video_policy(
        client2, cfg, spec, segs2, mention_pairs=pairs2, bot_user_id=str(BOT_USER_ID)
    )
    check("报错但历史已送达：不重发", len(client2.calls) == 1, str(len(client2.calls)))
    check("报错但历史已送达：查过历史", client2.history_queries == 1, str(client2.history_queries))

    # 没有 @ 时，业务失败必须抛出来（否则会被记成「已送达」，帖就丢了）
    m._MENTION_COOLDOWN.clear()
    plain = m.build_segments(user, tweet, {}, None, {})
    try:
        m.send_with_video_policy(FakeClient(fail_times=1), cfg, spec, plain, mention_pairs=[])
        check("无 @ 时 retcode 失败要抛异常", False, "没有抛异常")
    except m.OneBotActionError as exc:
        check("无 @ 时 retcode 失败要抛异常", exc.retcode == 100, str(exc))
    m._MENTION_COOLDOWN.clear()


def test_video_isolation() -> None:
    print("\n[6] 视频失败不能拖累正文（避免整条重投刷屏）")
    cfg = make_cfg()
    spec = m._spec("group", 1, ["alice"], True, True, mentions={"alice": (111,)})
    user = {"username": "alice", "user_id": "999", "display_name": "Alice"}
    tweet = {"id": "1", "text": "hello", "created_at": None, "attachments": {"media_keys": []}}
    pairs = m.resolve_mention_pairs(spec, user)
    segs = m.build_segments(user, tweet, {}, None, {}, mention_pairs=pairs)
    segs.append({"type": "video", "data": {"file": "base64://xx"}})

    # 第 1 次（正文+@）成功，第 2 次（视频）失败
    client = FakeClient(fail_times=0)
    orig_post = client.post

    def post(url, headers=None, json=None, timeout=None):  # noqa: A002
        if len(client.calls) == 1:
            client.calls.append(list(json.get("message") or []))
            return FakeResponse(200, {"status": "failed", "retcode": 100, "data": None, "wording": "video too large"})
        return orig_post(url, headers=headers, json=json, timeout=timeout)

    client.post = post  # type: ignore[method-assign]
    try:
        m.send_with_video_policy(client, cfg, spec, segs, mention_pairs=pairs)
        ok = True
    except Exception as exc:  # noqa: BLE001
        ok = False
        print("    异常:", exc)
    check("视频失败不抛异常（不会触发整条重投）", ok)
    check("正文只发了一次", sum(1 for c in client.calls if "video" not in seg_types(c)) == 1)
    check("正文那次带 @", "at" in seg_types(client.calls[0]))
    check("视频失败不进冷却（不是 @ 的问题）", (111, "999") not in m._MENTION_COOLDOWN)


def test_retry_strips_at() -> None:
    print("\n[5] 降级：重试轮次不再 @（避免重复提醒）")
    m._MENTION_COOLDOWN.clear()
    old = m.DB_PATH
    m.DB_PATH = Path(":memory:")
    conn = None
    try:
        conn = m.init_db()
        user = {"username": "alice", "user_id": "999", "display_name": "Alice"}
        payload = {
            "tweet": {"id": "1", "text": "hello", "created_at": None, "attachments": {"media_keys": []}},
            "media": {},
            "translation": None,
        }
        conn.execute(
            "INSERT INTO pending (tweet_id, username, payload, created_at, attempts) VALUES (?,?,?,?,?)",
            ("1", "alice", m.json.dumps(payload, ensure_ascii=False), m.now_iso(), 1),
        )
        conn.commit()
        spec = m._spec("group", 1, ["alice"], True, True, mentions={"alice": (111,)})
        cfg = make_cfg()
        cfg["_targets"] = [spec]
        client = FakeClient()
        m.deliver_pending(
            None, client, conn, cfg, {"alice": [spec]}, {"alice": user}, {}, media_client=None
        )
        check("只发一次", len(client.calls) == 1, str(len(client.calls)))
        check("重试轮次不带 @", "at" not in seg_types(client.calls[0]), str(seg_types(client.calls[0])))
    finally:
        if conn is not None:
            conn.close()
        m.DB_PATH = old


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout
    )
    test_parse()
    test_pairs()
    test_membership()
    test_segments()
    test_fallback()
    test_retry_strips_at()
    test_video_isolation()
    print(f"\n结果：通过 {PASS}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
