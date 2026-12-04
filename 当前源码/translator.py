#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地翻译适配器 —— 给 X -> QQ 推送加上中文译文。

设计要点（都是实测踩出来的）：
  * 送翻译前**必须剥掉 emoji**：这个 Sakura 模型看到 emoji 会从"翻译"跑偏成"续写"，
    甚至陷入「辛苦了。」死循环（实测 10-25 秒的垃圾输出）。
  * **不要加"请翻译以下内容"之类的前缀**，也不要自己塞 system 之外的指令：
    实测加前缀会把「メン限19時」翻成"凌晨七点"。
  * **不要给 @handle / URL 套占位符**：实测 ⟦0⟧ 会被翻成"第0章"。不保护时模型
    反而 100% 原样保留 @ 和链接。
  * 模型 Modelfile 是裸的（TEMPLATE {{ .Prompt }}），所以用 /api/generate + raw，
    自己拼 Sakura 的 ChatML 模板；用 /api/chat 会因为模板不匹配而跑偏。
  * 译文疑似重复/跑偏时换更保守的参数重试，仍失败就放弃（绝不阻塞推送）。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import httpx

log = logging.getLogger("x2qq.translate")

SYS_PROMPT = (
    "你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。"
)

# emoji / 变体选择符 / 装饰符号
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F000-\U0001F2FF"
    "\U00002190-\U000021FF"
    "\U0000FE00-\U0000FE0F"
    "\U00002B00-\U00002BFF"
    "\U0000200D"
    "\U000020E3"
    "]+"
)
# 平假名 / 片假名 —— 出现即认为"这段文本需要翻译"
KANA_RE = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")

DEFAULT_CFG: Dict[str, Any] = {
    "enable": False,
    "provider": "ollama",          # ollama | openai | libretranslate
    "endpoint": "http://127.0.0.1:11434",
    "model": "sakura",
    "min_chars": 5,                # 少于这个字数（去空白后）不翻译
    "max_chars": 800,              # 超长截断，避免 CPU 推理超时
    "timeout_seconds": 30,
    "only_if_foreign": True,       # 只有含假名的文本才翻
    "prefix": "【译】",
    # 显存控制：Ollama 默认会把模型在显存里留 5 分钟，7.6B 模型会占满 8G 显卡。
    # keep_alive 让它在"一轮翻译任务内部"复用，unload_after_round 在轮末强制释放。
    "keep_alive": "60s",
    "unload_after_round": True,
    "num_gpu": None,               # None=按 Ollama 默认；0=完全用 CPU（不占显存）
}


def strip_emoji(text: str) -> str:
    return EMOJI_RE.sub("", text)


def clean_text(text: str) -> str:
    """去掉 emoji、压缩空白 —— 送进模型的必须是"干净"的日文。"""
    no_emoji = strip_emoji(text or "")
    return re.sub(r"[ \t]+", " ", no_emoji).strip()


def visible_length(text: str) -> int:
    return len(re.sub(r"\s", "", text or ""))


def looks_foreign(text: str) -> bool:
    return bool(KANA_RE.search(text or ""))


def _content_len(text: str) -> int:
    """算"有效内容长度"：剔除 URL 和 @mention，避免它们把原文长度撑高导致误判。"""
    stripped = re.sub(r"https?://\S+", "", text or "")
    stripped = re.sub(r"@[A-Za-z0-9_]+", "", stripped)
    return visible_length(stripped)


# 模型偶尔会把 system prompt 整段复读出来（2026-12-02 截图：推文译文变成
# 「你是一个轻小说翻译模型…「旦那撒嘛」必须翻译为…」）。这类输出因为含术语，
# 能骗过 glossary 校验，必须在通用校验阶段拦掉。
META_OUTPUT_MARKERS = (
    "轻小说翻译模型",
    "必须翻译为",
    "不要译成其他说法",
    "联系上下文正确使用人称代词",
    "不擅自添加原文中没有的代词",
)


def looks_like_meta_output(text: str) -> bool:
    """译文是不是在复读 system prompt（而不是真的翻译）。"""
    return any(marker in (text or "") for marker in META_OUTPUT_MARKERS)


def is_incomplete(source: str, translation: str, min_ratio: float = 0.45) -> bool:
    """译文明显短于原文 → 模型提前停止，属于残缺译文。

    日译中正常长度比约 0.75~0.95；实测有一次 130 字原文只吐出 24 字（比例 0.18），
    就是模型自己提前吐了停止符。这类输出必须拦住，不能被当成"翻译成功"。
    """
    src = _content_len(source)
    dst = _content_len(translation)
    if src <= 0:
        return False
    return (dst / src) < min_ratio


# 中文逐位数字（年份的常见写法：「二〇二七」）
_CN_DIGITS = str.maketrans("〇一二三四五六七八九", "0123456789")
YEAR_RE = re.compile(r"(?<!\d)(1[89]\d{2}|20\d{2})(?!\d)")

# 必须原样保留的「数字字面量」：日期 / 时刻 / 年份。
# 2026-12-02 修复：以前只保护年份，模型会把「23:30」改写成「23:00」
# （截图实测：原文 23:30 的 ASMR 预告，译文变成 23:00）。
# 统一用年份那套占位符（⟦A⟧）锁住，模型改不到数字。
# 顺序有意义：日期 > 时分秒 > 时:分 > 日式时分 > 年份，长匹配优先。
LITERAL_RE = re.compile(
    r"(?<!\d)(?:"
    r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?"      # 2026-12-02 / 2026/12/2 / 2026年12月2日
    r"|\d{1,2}:\d{2}(?::\d{2})?"                # 23:30 / 22:12:38
    r"|\d{1,2}時\d{1,2}分"                       # 23時30分
    r"|\d{1,2}時"                                # 23時
    r"|1[89]\d{2}|20\d{2}"                      # 2026
    r")(?!\d)"
)


def _years(text: str) -> set:
    """提取文本里的 4 位年份，顺带把「二〇二七」这种逐位写法转成阿拉伯数字。"""
    flattened = re.sub(
        r"[〇一二三四五六七八九]{4}",
        lambda m: m.group(0).translate(_CN_DIGITS),
        text or "",
    )
    return set(YEAR_RE.findall(flattened))


def year_mismatch(source: str, translation: str) -> bool:
    """译文把年份改错了吗（2027 → 2018 这类）。

    实测 sakura 会把「2027年2月20日(土)」翻成「2018年二月二十日星期六」，
    这种错误既不算"重复"也不算"残缺"，但会直接误导读者，必须重试或放弃。
    """
    src_years = _years(source)
    if not src_years:
        return False
    return not src_years.issubset(_years(translation))


# 年份占位符。2026-11-29 实测 sakura：
#   ⟦A⟧ / #A# / （A）/ __A__ 都能原样保留；
#   [[A]] 会被"规范化"成 [A]（少一层括号），回填必失败。
# 2026-12-02 复测：⟦A⟧ 也会被吃掉（见 PLACEHOLDER_FMT 注释），已统一改用【A】。
# 只有原文含这些指示词时，才把引用内容作为上下文（否则模型容易去翻译引用）
CONTEXT_TRIGGER = re.compile(r"これ|それ|あれ|この|その|あの|こんな|そんな|ここ|そこ|こういう|そういう")

# 占位符格式。2026-12-02 实测 sakura（对同一句日文各跑多轮）：
#   【A】 3/3 保留；※A※ / #A# / <A> 2/3；⟦A⟧ / [[A]] / __A__ / {{A}} / @A@ 会被吃掉
#   （⟦A⟧ 会被模型写成裸字母「A」，回填必失败）
# 所以固定用【】，标记里不放数字（避免模型去改数字）。
PLACEHOLDER_FMT = "【{tag}】"
PLACEHOLDER_TAGS = "ABCDEFGHIJ"
# 模型对「だんなさま」这类称呼常见的自由译法，兜底时统一替换成指定译法
GLOSSARY_WRONG_WORDS = (
    "老公大人", "丈夫大人", "旦那大人", "老公", "丈夫", "夫君", "先生", "亲爱的", "爱人", "旦那", "你的先生",
)


def protect_literals(text: str) -> Tuple[str, Dict[str, str]]:
    """把日期 / 时刻 / 年份换成占位符，让模型根本没机会改数字。

    例：「2027年2月20日(土) 23:30から」→「【A】(土) 【B】から」
    模型只能原样保留占位符，翻译完再填回原文。
    """
    mapping: Dict[str, str] = {}
    tags = iter(PLACEHOLDER_TAGS)

    def repl(match) -> str:
        tag = next(tags, None)
        if tag is None:
            return match.group(0)
        mapping[tag] = match.group(0)
        return PLACEHOLDER_FMT.format(tag=tag)

    return LITERAL_RE.sub(repl, text or ""), mapping


def restore_literals(text: str, mapping: Dict[str, str]) -> Tuple[str, bool]:
    """把占位符换回原文。返回 (文本, 是否全部找齐)。"""
    restored = text or ""
    ok = True
    for tag, literal in mapping.items():
        marker = PLACEHOLDER_FMT.format(tag=tag)
        if marker in restored:
            restored = restored.replace(marker, literal)
        else:
            ok = False
    return restored, ok


def glossary_missing(original: str, translation: str, glossary: Dict[str, str]) -> bool:
    """原文里出现了术语，但译文里没有指定译法 → 不合格。"""
    for src, dst in (glossary or {}).items():
        if src and src in (original or "") and dst not in (translation or ""):
            return True
    return False


def apply_glossary_fallback(
    original: str, translation: str, glossary: Dict[str, str]
) -> Tuple[str, list]:
    """兜底：把模型自己译的「老公/丈夫…」换成指定译法。

    只在「原文确实出现了该术语、且译文里还没有指定译法」时动手，
    避免误伤别的句子。返回 (修正后文本, 本次替换的 [(错误词, 指定译法)])。
    """
    out = translation or ""
    replaced = []
    for src, dst in (glossary or {}).items():
        if not src or src not in (original or ""):
            continue
        if dst in out:
            continue
        # 仅当源词属于「旦那」系称呼时才套用称呼错词表，避免误伤人名等其他术语
        if "だんな" in src or "旦那" in src:
            for wrong in GLOSSARY_WRONG_WORDS:
                # 关键：「旦那」是「旦那撒嘛」的子串，不排除的话会把刚替换好的
                # 「旦那撒嘛」再替换一次，变成「旦那撒嘛撒嘛」
                if not wrong or wrong in dst or wrong not in out:
                    continue
                out = out.replace(wrong, dst)
                replaced.append((wrong, dst))
        # 模型有时会输出「老公撒嘛」这种半成品，替换后会变成「旦那撒嘛撒嘛」，去重
        if dst and dst + dst in out:
            out = out.replace(dst + dst, dst)
    return out, replaced


def has_jp_pronouns(text: str) -> bool:
    """原文里有没有明确的人称代词。日语省略主语时中文也不该硬加。"""
    return bool(
        re.search(r"あなた|きみ|君|お前|わたし|私|僕|俺|われわれ|私たち|僕ら|俺ら", text or "")
    )


def strip_cn_pronouns(text: str) -> str:
    """去掉译文里原文没有的人称代词（主要是模型爱补的「您」）。"""
    out = text or ""
    for wrong in ("您的", "您", "你的", "你"):
        if wrong in out:
            out = out.replace(wrong, "")
    return out


def normalize_glossary(text: str, glossary: Dict[str, str]) -> str:
    """把「旦那撒嘛撒嘛」这类重复的指定译法收敛成一个。

    prompt 里写了「だんなさま → 旦那撒嘛」后，模型偶尔会把「だんな」和「さま」
    分别套规则，输出成「旦那撒嘛撒嘛」。
    """
    out = text or ""
    for dst in (glossary or {}).values():
        if not dst:
            continue
        # 完整重复：「旦那撒嘛旦那撒嘛」
        if dst + dst in out:
            out = out.replace(dst + dst, dst)
        # 半重复：模型把后半截又译了一遍 →「旦那撒嘛」+「撒嘛」
        for cut in range(2, len(dst)):
            suffix = dst[-cut:]
            if dst + suffix in out:
                out = out.replace(dst + suffix, dst)
    return out


def is_overlong(original: str, translation: str) -> bool:
    """译文比原文长太多，基本可以判定模型跑了（正常翻译不会超过 4 倍）。"""
    src = _content_len(original)
    dst = _content_len(translation)
    if src <= 0:
        return False
    return dst > src * 4 + 80


def is_repetitive(text: str) -> bool:
    """检测"辛苦了。辛苦了。辛苦了…"这类模型跑飞输出。

    注意：判断前必须先把**连续的标点/符号折叠成一个**。
    否则「售完～～～～～～！！谢谢大家！！！！！！好期待啊！！！！！！！」
    这种正常的日式感叹会被 `(.{2,12}?)\\1{3,}` 误判成"模型重复"，
    导致整条译文被丢弃（2026-11-27 实测踩到，见 @kumonoue_yumemi 那条）。
    """
    if not text:
        return True
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if len(lines) >= 4 and len(set(lines)) <= len(lines) / 2:
        return True
    # 连续的标点/符号/emoji 压成一个，只看真正的文字重复
    compact = re.sub(r"([^\w\s])\1+", r"\1", text)
    # 同一短句连续重复
    if re.search(r"(.{2,12}?)\1{3,}", compact):
        return True
    # 长片段循环（模型「跑飞」的典型形态）：
    # 例如「蓝青色的天空下，我与…」连续几十遍，片段远超 12 字，上面那条抓不到
    for seg_len in (10, 15, 20, 30, 50, 80):
        if re.search(r"(.{%d})\1{2,}" % seg_len, compact):
            return True
    return False


class Translator:
    """把日文翻译成中文。失败一律返回 None，调用方按"没有译文"处理。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None):
        merged = dict(DEFAULT_CFG)
        merged.update(cfg or {})
        self.cfg = merged
        self.enabled = bool(merged.get("enable"))
        self.provider = str(merged.get("provider") or "ollama").lower()
        self.endpoint = str(merged.get("endpoint") or DEFAULT_CFG["endpoint"]).rstrip("/")
        self.model = str(merged.get("model") or "sakura")
        self.min_chars = int(merged.get("min_chars") or 5)
        self.max_chars = int(merged.get("max_chars") or 800)
        self.timeout = float(merged.get("timeout_seconds") or 30)
        self.only_if_foreign = bool(merged.get("only_if_foreign", True))
        self.prefix = str(merged.get("prefix") or "【译】")
        self.keep_alive = merged.get("keep_alive", "60s")
        self.unload_after_round = bool(merged.get("unload_after_round", True))
        self.num_gpu = merged.get("num_gpu")
        # 别的项目（例如同声传译）可能也在用同一个 Ollama 模型：
        # 检测到它设了更长的 keep_alive 时，本轮不卸载，避免把它踢掉
        self.respect_other_clients = bool(merged.get("respect_other_clients", True))
        # 术语表：{源词: 指定译法}，翻译前占位、翻译后填回，保证译法固定
        self.glossary = dict(merged.get("glossary") or {})
        # 翻译引用推文时，把被引用内容作为上下文给模型（帮助理解指代）
        self.quote_context = bool(merged.get("quote_context", True))
        # 模型（7B）爱给日语省略句硬补「您」，原文没人称时这里去掉
        self.strip_pronouns = bool(merged.get("strip_pronouns", True))
        # 判定「别的项目正在用模型」的余量：剩余寿命 > 我们 keep_alive + 该余量
        # 时跳过卸载。默认 15 秒：同传 120s 保活时能被正确识别。
        try:
            self.other_client_margin = float(merged.get("other_client_margin", 15))
        except (TypeError, ValueError):
            self.other_client_margin = 15.0
        self._client: Optional[httpx.Client] = None
        self._warned = False
        self._last_warmup = 0.0
        if self.enabled:
            log.info(
                "翻译已启用：provider=%s endpoint=%s model=%s（少于 %d 字跳过，keep_alive=%s，轮末卸载=%s，术语 %d 条）",
                self.provider, self.endpoint, self.model, self.min_chars,
                self.keep_alive, self.unload_after_round, len(self.glossary),
            )

    # ---------- 对外接口 ----------
    def set_enabled(self, enabled: bool) -> None:
        """热开关：只改是否翻译，不重建实例（模型参数仍用启动时读到的）。"""
        enabled = bool(enabled)
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if enabled:
            log.warning("翻译已开启（热切换，下一轮生效）")
        else:
            log.warning("翻译已关闭（热切换，之后只发原文）")

    def maybe_translate(self, text: str, context: str = "") -> Optional[str]:
        if not self.enabled:
            return None
        raw = (text or "").strip()
        if visible_length(raw) < self.min_chars:
            return None
        if self.only_if_foreign and not looks_foreign(raw):
            return None
        # 引用推文：仅当原文含指示词（これ/それ/この…）时才把被引用内容当上下文。
        # 否则模型会把引用内容当成待翻译文本（实测：短原文 + 长引用会翻出引用全文）。
        quote_ctx = ""
        if self.quote_context and context and CONTEXT_TRIGGER.search(raw):
            quote_ctx = str(context).strip()[:600]

        body = clean_text(raw)[: self.max_chars]
        if visible_length(body) < self.min_chars:
            return None

        # 术语不做占位符（实测模型会把 ⟦K⟧ 意译成「老公」），
        # 改成：system prompt 里写死译法 + 译文校验 + 兜底替换。
        # 日期 / 时刻 / 年份用占位符「锁住」：模型改不到数字，回填的一定是原文
        protected, mapping = protect_literals(body)
        if mapping:
            out = self._translate_body(protected, mapping, body, quote_ctx)
            if out is not None:
                return out
            log.info("占位符路径未成功，回退到普通翻译（带数字校验）")
        out = self._translate_body(body, {}, body, quote_ctx)
        if out is None and quote_ctx:
            # 带引用上下文容易把引用内容翻出来，失败就退回「只看原文」
            log.info("带引用上下文的译文不合格，改为不带上下文重试")
            out = self._translate_body(body, {}, body, "")
        return out

    def _translate_body(
        self, text: str, mapping: Dict[str, str], original: str, context: str = ""
    ) -> Optional[str]:
        # 第一次用推荐参数；若输出跑偏/残缺/数字被改，换更保守的参数重试
        attempts = [
            {"temperature": 0.1, "top_p": 0.3, "repeat_penalty": 1.0},
            {"temperature": 0.0, "top_p": 1.0, "repeat_penalty": 1.2},
            {"temperature": 0.2, "top_p": 0.5, "repeat_penalty": 1.0},
        ]
        for index, sampler in enumerate(attempts):
            started = time.time()
            try:
                raw_out = self._request(text, sampler, context)
            except Exception as exc:  # noqa: BLE001
                log.warning("翻译请求失败（第 %d/%d 次）：%s", index + 1, len(attempts), exc)
                if index < len(attempts) - 1:
                    # 最常见的原因是「轮末卸载模型 → 下一轮冷启动」：
                    # 冷启动约 3.5 秒且期间请求会 500，所以要等久一点再重试。
                    time.sleep(5.0)
                    self._bump_timeout()
                    continue
                if not self._warned:
                    self._warned = True
                    log.warning(
                        "翻译服务连续失败，后续只发原文。检查 %s 是否在运行（%s）",
                        self.endpoint,
                        self.provider,
                    )
                return None
            self._warned = False
            elapsed = time.time() - started
            if not raw_out:
                continue

            out = raw_out
            if mapping:
                out, matched = restore_literals(raw_out, mapping)
                if not matched:
                    log.warning(
                        "占位符在译文里丢了，%s：%s",
                        "重试" if index < len(attempts) - 1 else "改用分段翻译",
                        raw_out[:60].replace("\n", " "),
                    )
                    continue
            out = normalize_glossary(out, self.glossary)
            if self.strip_pronouns and not has_jp_pronouns(original):
                out = strip_cn_pronouns(out)

            if looks_like_meta_output(out):
                log.warning(
                    "模型复读了 system prompt（不是译文），%s：%s",
                    "重试" if index < len(attempts) - 1 else "改用分段翻译",
                    out[:60].replace("\n", " "),
                )
                continue
            if is_repetitive(out):
                log.warning(
                    "译文疑似跑偏/重复，%s（%.1fs）：%s",
                    "重试" if index < len(attempts) - 1 else "放弃",
                    elapsed,
                    out[:80].replace("\n", " "),
                )
                continue
            if context and ("参考：" in out or "参考:" in out or "原文：" in out):
                log.warning(
                    "译文混入了引用参考内容，%s：%s",
                    "重试" if index < len(attempts) - 1 else "改用分段翻译",
                    out[:60].replace("\n", " "),
                )
                continue
            if is_overlong(original, out):
                log.warning(
                    "译文长度异常（原文 %d 字 -> 译文 %d 字），%s：%s",
                    _content_len(original),
                    _content_len(out),
                    "重试" if index < len(attempts) - 1 else "改用分段翻译",
                    out[:60].replace("\n", " "),
                )
                continue
            if is_incomplete(original, out):
                log.warning(
                    "译文疑似残缺（原文 %d 字 -> 译文 %d 字，低于 %.0f%%），%s",
                    _content_len(original),
                    _content_len(out),
                    45,
                    "重试" if index < len(attempts) - 1 else "改用分段翻译",
                )
                continue
            if year_mismatch(original, out):
                log.warning(
                    "译文年份被改错（原文 %s -> 译文 %s），%s：%s",
                    sorted(_years(original)),
                    sorted(_years(out)) or "无",
                    "重试" if index < len(attempts) - 1 else "改用分段翻译",
                    out[:60].replace("\n", " "),
                )
                continue
            if glossary_missing(original, out, self.glossary):
                # 先试兜底替换（老公/丈夫 → 指定译法）
                fixed, replaced = apply_glossary_fallback(original, out, self.glossary)
                if replaced and not glossary_missing(original, fixed, self.glossary):
                    log.info("术语兜底替换：%s", "、".join(f"{a}→{b}" for a, b in replaced))
                    out = fixed
                elif index < len(attempts) - 1:
                    log.warning(
                        "译文没用指定术语译法，重试：%s", out[:60].replace("\n", " ")
                    )
                    continue
                else:
                    # 最后一次仍不符合：兜底替换后照发，避免整条没译文
                    out, _ = apply_glossary_fallback(original, out, self.glossary)
                    log.warning("术语校验未通过，已尽力替换后输出：%s", out[:60].replace("\n", " "))
            log.info(
                "翻译完成：%.1fs，%d 字 -> %d 字（比例 %.2f）",
                elapsed,
                _content_len(original),
                _content_len(out),
                _content_len(out) / max(1, _content_len(original)),
            )
            return out

        # 整段翻译都不合格 → 按段落拆开逐段翻（段落短，模型更不容易提前停止）
        segmented = self._translate_paragraphs(text, mapping, "")  # 分段兜底不带引用上下文
        if segmented:
            log.info("分段翻译成功：%d 段，共 %d 字", segmented.count("\n") + 1, _content_len(segmented))
            return segmented
        return None

    def _translate_paragraphs(
        self, body: str, mapping: Dict[str, str], context: str = ""
    ) -> Optional[str]:
        """兜底：逐段翻译再拼接。任何一段失败就整体放弃，避免又发半成品。"""
        parts = [p.strip() for p in re.split(r"\n+", body) if p.strip()]
        if len(parts) <= 1:
            return None
        sampler = {"temperature": 0.0, "top_p": 1.0, "repeat_penalty": 1.2}
        out_parts = []
        for index, part in enumerate(parts):
            if visible_length(part) < self.min_chars:
                out_parts.append(part)          # 太短（颜文字等）原样保留
                continue
            try:
                got = self._request(part, sampler, context)
            except Exception as exc:  # noqa: BLE001
                log.warning("分段翻译第 %d 段失败：%s", index + 1, exc)
                return None
            if mapping:
                got, matched = restore_literals(got, mapping)
                if not matched:
                    log.warning("分段翻译第 %d 段占位符丢失，放弃整条译文", index + 1)
                    return None
            if "参考：" in got or "参考:" in got or "原文：" in got:
                log.warning("分段翻译混入参考内容，放弃整条译文")
                return None
            plain_part, _ = restore_literals(part, mapping)
            got = normalize_glossary(got, self.glossary)
            if got and glossary_missing(plain_part, got, self.glossary):
                got, _ = apply_glossary_fallback(plain_part, got, self.glossary)
            if not got or looks_like_meta_output(got) or is_repetitive(got) or is_incomplete(plain_part, got) or year_mismatch(plain_part, got):
                log.warning("分段翻译第 %d 段仍不理想，放弃整条译文：%s",
                            index + 1, (got or "")[:60].replace("\n", " "))
                return None
            out_parts.append(got)
        return "\n".join(out_parts)

    def _system_prompt(self, context: str = "") -> str:
        """基础 system prompt + 术语规则 + 引用上下文。"""
        prompt = SYS_PROMPT
        if self.glossary:
            rules = "；".join(
                f"「{src}」必须翻译为「{dst}」，不要译成其他说法"
                for src, dst in self.glossary.items()
            )
            prompt += " 特别注意：" + rules + "。"
        if context:
            prompt += (
                " 用户消息里可能出现「参考：」和「原文：」两段。"
                "「参考：」是背景资料，只用来理解指代，**绝对不要翻译或复述它**；"
                "你只需要翻译「原文：」后面的内容。"
                "保留原文语气（「らしい」译为「听说…」或「好像…」），不要臆造原文没有的词。"
            )
        return prompt

    # ---------- 预热 ----------
    def warmup(self, max_wait: float = 40.0) -> bool:
        """把模型拉进显存。

        `unload_after_round=True` 时，每轮结束都会卸载模型；下一轮第一个真实
        请求会撞上 llama-server 的启动窗口（约 3.5 秒，期间直接 500）。
        先用一个 1-token 的短请求把模型拉起来，真实翻译就不会白等。
        """
        if not self.enabled:
            return False
        if time.time() - self._last_warmup < 45:
            return True
        started = time.time()
        attempt = 0
        while time.time() - started < max_wait:
            attempt += 1
            try:
                self._request_short()
                self._last_warmup = time.time()
                log.info("翻译模型预热完成（第 %d 次尝试，%.1fs）", attempt, time.time() - started)
                return True
            except Exception as exc:  # noqa: BLE001
                wait = min(1.5 * attempt, 6.0)
                log.info(
                    "翻译模型预热中（第 %d 次：%s），%.1fs 后重试",
                    attempt,
                    type(exc).__name__,
                    wait,
                )
                time.sleep(wait)
        log.warning("翻译模型预热超时（%.0fs），本轮可能退化为只发原文", max_wait)
        return False

    def _request_short(self) -> None:
        """只生成 1 个 token，纯粹为了把模型加载进显存。"""
        if self.provider != "ollama":
            self._request("はい", {"temperature": 0.0, "top_p": 1.0, "repeat_penalty": 1.0})
            return
        payload = {
            "model": self.model,
            "prompt": "<|im_start|>user\nはい<|im_end|>\n<|im_start|>assistant\n",
            "raw": True,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {"num_predict": 1, "temperature": 0.0},
        }
        resp = self._client_or_new().post(f"{self.endpoint}/api/generate", json=payload)
        resp.raise_for_status()

    # ---------- 内部实现 ----------
    def _bump_timeout(self, factor: float = 2.0, cap: float = 300.0) -> None:
        """把下一次翻译的超时翻倍（冷启动/长文本时默认超时不够用）。"""
        old = self.timeout
        self.timeout = min(self.timeout * factor, cap)
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
        log.info("翻译超时 %.0fs → %.0fs，重试一次", old, self.timeout)

    def _client_or_new(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(trust_env=False, timeout=self.timeout)
        return self._client

    def _request(self, text: str, sampler: Dict[str, float], context: str = "") -> str:
        if self.provider == "libretranslate":
            return self._request_libretranslate(text)
        if self.provider == "openai":
            return self._request_openai(text, sampler, context)
        return self._request_ollama(text, sampler, context)

    def _request_ollama(
        self, text: str, sampler: Dict[str, float], context: str = ""
    ) -> str:
        user_content = text
        if context:
            user_content = f"参考：{context}\n\n原文：{text}"
        prompt = (
            f"<|im_start|>system\n{self._system_prompt(context)}<|im_end|>\n"
            f"<|im_start|>user\n{user_content}<|im_end|>\n"
            f"<|im_start|>assistant\n"
        )
        payload = {
            "model": self.model,
            "prompt": prompt,
            "raw": True,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": sampler["temperature"],
                "top_p": sampler["top_p"],
                "repeat_penalty": sampler["repeat_penalty"],
                "num_predict": max(256, self.max_chars * 2),
                "stop": ["<|im_end|>", "<|im_start|>"],
            },
        }
        if self.num_gpu is not None:
            payload["options"]["num_gpu"] = int(self.num_gpu)
        resp = self._client_or_new().post(f"{self.endpoint}/api/generate", json=payload)
        resp.raise_for_status()
        return (resp.json().get("response") or "").strip()

    def _request_openai(
        self, text: str, sampler: Dict[str, float], context: str = ""
    ) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self._system_prompt(context)},
                {"role": "user", "content": (f"参考：{context}\n\n原文：{text}" if context else text)},
            ],
            "temperature": sampler["temperature"],
            "max_tokens": max(256, self.max_chars * 2),
            "stream": False,
        }
        resp = self._client_or_new().post(f"{self.endpoint}/v1/chat/completions", json=payload)
        resp.raise_for_status()
        data = resp.json()
        return ((data.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()

    def _request_libretranslate(self, text: str) -> str:
        payload = {
            "q": text,
            "source": "ja",
            "target": "zh",
            "format": "text",
        }
        resp = self._client_or_new().post(f"{self.endpoint}/translate", json=payload)
        resp.raise_for_status()
        return (resp.json().get("translatedText") or "").strip()

    def _model_loaded(self) -> bool:
        try:
            resp = self._client_or_new().get(f"{self.endpoint}/api/ps", timeout=8.0)
            resp.raise_for_status()
            names = [str(m.get("name") or "") for m in (resp.json().get("models") or [])]
            return any(self.model.split(":")[0] in n for n in names)
        except Exception:  # noqa: BLE001
            return False

    def _keep_alive_seconds(self) -> float:
        """把 keep_alive 配置（"60s" / "10m" / 数字）解析成秒。"""
        raw = self.keep_alive
        if isinstance(raw, (int, float)):
            return float(raw)
        text = str(raw or "60s").strip().lower()
        try:
            if text.endswith("ms"):
                return float(text[:-2]) / 1000.0
            if text.endswith("s"):
                return float(text[:-1])
            if text.endswith("m"):
                return float(text[:-1]) * 60.0
            if text.endswith("h"):
                return float(text[:-1]) * 3600.0
            return float(text)
        except (TypeError, ValueError):
            return 60.0

    def _other_client_active(self) -> bool:
        """模型是否被别的 Ollama 客户端（例如同声传译项目）占用。

        /api/ps 里模型的 expires_at 是"最后一次请求设置的 keep_alive"。
        我们自己的 keep_alive 只有 60 秒；如果剩余时间明显更长
        （超过 keep_alive + 60 秒），说明刚有别的客户端用过、且设了更长的
        keep_alive —— 这时候卸载会把对方正在用的模型踢掉，应该跳过。
        """
        try:
            resp = self._client_or_new().get(f"{self.endpoint}/api/ps", timeout=8.0)
            resp.raise_for_status()
            models = resp.json().get("models") or []
        except Exception:  # noqa: BLE001
            return False
        now = datetime.now(timezone.utc)
        threshold = self._keep_alive_seconds() + max(0.0, self.other_client_margin)
        for item in models:
            name = str(item.get("name") or "")
            if self.model.split(":")[0] not in name:
                continue
            expires = item.get("expires_at")
            if not expires:
                continue
            try:
                exp = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
            except ValueError:
                continue
            remaining = (exp - now).total_seconds()
            if remaining > threshold:
                log.info(
                    "检测到模型被其他项目占用（expires_at 还剩 %.0f 秒 > 阈值 %.0f 秒），本轮不卸载",
                    remaining,
                    threshold,
                )
                return True
        return False

    def release(self) -> None:
        """让 Ollama 立即卸载模型、释放显存（keep_alive=0 的空请求即触发卸载）。

        先查 /api/ps 确认模型真的在加载中，避免"为了卸载而先加载一次"。
        如果检测到别的项目（如同声传译）正在用这个模型，就跳过卸载。
        """
        if not self.enabled or self.provider != "ollama":
            return
        if not self._model_loaded():
            return
        if self.respect_other_clients and self._other_client_active():
            return
        try:
            resp = self._client_or_new().post(
                f"{self.endpoint}/api/generate",
                json={"model": self.model, "keep_alive": 0},
                timeout=20.0,
            )
            resp.raise_for_status()
            log.info("翻译模型已卸载，显存已释放（%s）", self.model)
        except Exception as exc:  # noqa: BLE001
            log.warning("卸载翻译模型失败（不影响推送）：%s", exc)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
