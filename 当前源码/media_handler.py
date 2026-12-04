#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""媒体下载与索引：图片/视频下载转 base64 及 yt-dlp 视频降档选流。"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

log = logging.getLogger("x2qq")

# 媒体下载：X 的图片 CDN 会偶发 403（WAF / 限流误判），必须重试
MEDIA_RETRIES = 3
MEDIA_RETRY_BACKOFF = (0.6, 1.5, 3.0)
# 视频：默认上限 20 MB（base64 后约 27 MB），超过就改发链接
VIDEO_MAX_MB_DEFAULT = 20
VIDEO_RETRIES = 2
VIDEO_TIMEOUT = 180.0
# 配图上限（原始字节，base64 后约 1.37 倍）。超过上限会让整条消息被协议端拒收
IMAGE_MAX_MB_DEFAULT = 8
IMAGE_MAX_BYTES = IMAGE_MAX_MB_DEFAULT * 1024 * 1024
# 用浏览器 UA + Referer 请求 CDN，比默认客户端更容易被放行
MEDIA_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MEDIA_REFERER = "https://x.com/"


def download_image_as_base64(
    client: httpx.Client, img_url: str, max_bytes: int = IMAGE_MAX_BYTES
) -> Optional[str]:
    """下载配图并转 base64。CDN 偶发 403，失败会退避重试，最终失败返回 None。

    超过 max_bytes 的图直接放弃（返回 None），由调用方降级为「配图见原帖」。
    """
    headers = {"User-Agent": MEDIA_UA, "Referer": MEDIA_REFERER}
    last_error = ""
    for attempt in range(MEDIA_RETRIES):
        try:
            resp = client.get(img_url, headers=headers, timeout=25.0)
            resp.raise_for_status()
            size = len(resp.content)
            if size > max_bytes:
                log.warning(
                    "配图 %.1f MB 超过上限 %.1f MB，改为只发链接：%s",
                    size / 1048576,
                    max_bytes / 1048576,
                    img_url[:70],
                )
                return None
            encoded = base64.b64encode(resp.content).decode("ascii")
            if attempt:
                log.info("配图第 %d 次重试成功：%s", attempt + 1, img_url[:70])
            return f"base64://{encoded}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < MEDIA_RETRIES - 1:
                delay = MEDIA_RETRY_BACKOFF[min(attempt, len(MEDIA_RETRY_BACKOFF) - 1)]
                log.warning(
                    "下载配图失败（第 %d/%d 次），%.1fs 后重试：%s | %s",
                    attempt + 1,
                    MEDIA_RETRIES,
                    delay,
                    str(exc)[:100],
                    img_url[:70],
                )
                time.sleep(delay)
    log.warning(
        "配图下载最终失败（重试 %d 次），将改为只发链接：%s | %s",
        MEDIA_RETRIES,
        img_url[:70],
        last_error[:100],
    )
    return None


def _console_python() -> str:
    """pythonw 启动时，子进程要用 python.exe 才能拿到 stdout。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        alt = exe.with_name("python.exe")
        if alt.exists():
            return str(alt)
    return str(exe)


def _child_env() -> Dict[str, str]:
    """子进程环境：清掉代理变量（代理只由 config 的 proxy_url 决定）。"""
    env = dict(os.environ)
    for key in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
    ):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _download_url_as_base64(
    client: httpx.Client, url: str, max_bytes: int
) -> Optional[str]:
    """下载单个 URL 并转 base64；超上限或多次失败返回 None。"""
    headers = {"User-Agent": MEDIA_UA, "Referer": MEDIA_REFERER}
    last_error = ""
    for attempt in range(VIDEO_RETRIES):
        started = time.time()
        try:
            resp = client.get(url, headers=headers, timeout=VIDEO_TIMEOUT)
            resp.raise_for_status()
            size = len(resp.content)
            if size > max_bytes:
                log.warning(
                    "视频 %.1f MB 超过上限 %.1f MB：%s",
                    size / 1048576,
                    max_bytes / 1048576,
                    url[:70],
                )
                return None
            encoded = base64.b64encode(resp.content).decode("ascii")
            log.info(
                "视频下载完成：%.1f MB（%.1fs），base64 后 %.1f MB",
                size / 1048576,
                time.time() - started,
                len(encoded) / 1048576,
            )
            return f"base64://{encoded}"
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < VIDEO_RETRIES - 1:
                delay = MEDIA_RETRY_BACKOFF[min(attempt, len(MEDIA_RETRY_BACKOFF) - 1)]
                log.warning(
                    "视频下载失败（第 %d/%d 次），%.1fs 后重试：%s | %s",
                    attempt + 1,
                    VIDEO_RETRIES,
                    delay,
                    str(exc)[:100],
                    url[:70],
                )
                time.sleep(delay)
    log.warning(
        "视频下载最终失败（重试 %d 次）：%s | %s",
        VIDEO_RETRIES,
        url[:70],
        last_error[:100],
    )
    return None


def _ytdlp_pick_variant(
    tweet_url: str, max_bytes: int, proxy: Optional[str]
) -> Optional[str]:
    """用 yt-dlp 列出所有视频档位，挑「装得下的最高画质」直链。

    gallery-dl 只给最高码率那一条，超限就只剩发链接这一条路；
    这里用 yt-dlp 的 -J 拿到完整档位表（http-* 是可直接下载的 mp4），
    在不超过上限的前提下选分辨率最高的。没装 yt-dlp 就返回 None。
    """
    try:
        from importlib.metadata import version  # noqa: PLC0415

        version("yt-dlp")
    except Exception:  # noqa: BLE001
        log.info("未安装 yt-dlp，视频超限时只能发链接")
        return None
    cmd = [_console_python(), "-m", "yt_dlp", "-J", "--no-playlist", tweet_url]
    if proxy:
        cmd += ["--proxy", proxy]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=180,
            env=_child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("yt-dlp 列档位失败：%s", exc)
        return None
    if proc.returncode != 0 or not proc.stdout:
        log.warning(
            "yt-dlp 列档位失败（exit=%s）：%s",
            proc.returncode,
            proc.stderr.decode("utf-8", "replace")[-160:],
        )
        return None
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        log.warning("yt-dlp 输出不是合法 JSON")
        return None
    candidates = []
    for fmt in data.get("formats") or []:
        if fmt.get("protocol") != "https":
            continue
        url = fmt.get("url") or ""
        size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        height = int(fmt.get("height") or 0)
        if not url or not size or height <= 0 or size > max_bytes:
            continue
        candidates.append((height, size, url))
    if not candidates:
        log.warning(
            "yt-dlp 也找不到 ≤%.1f MB 的档位，改为发链接",
            max_bytes / 1048576,
        )
        return None
    candidates.sort(reverse=True)
    height, size, url = candidates[0]
    log.info("yt-dlp 选档：%dpx / %.1f MB", height, size / 1048576)
    return url


def download_video_as_base64(
    client: httpx.Client,
    video_url: str,
    max_bytes: int,
    tweet_url: str = "",
    proxy: Optional[str] = None,
) -> Optional[str]:
    """下载视频并转 base64。

    优先用 gallery-dl 给的最高画质直链；超过上限时，如果装了 yt-dlp，
    就降档到「装得下的最高画质」再试一次；都不行才返回 None（调用方发链接）。
    """
    encoded = _download_url_as_base64(client, video_url, max_bytes)
    if encoded:
        return encoded
    if not tweet_url:
        return None
    picked = _ytdlp_pick_variant(tweet_url, max_bytes, proxy)
    if not picked:
        return None
    log.info("最高画质超限，改用较低档位重试：%s", picked[:80])
    return _download_url_as_base64(client, picked, max_bytes)


def build_media_map(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """媒体索引：key -> {url, type, duration, width, height}。

    `type` 区分 photo / video / animated_gif，上层据此决定发图片还是视频。
    注意 X API v2 对视频只给 `preview_image_url`（封面图），没有视频直链；
    这种缺 url 的情况按图片处理，避免把封面图当视频去下载。
    """
    media_map: Dict[str, Dict[str, Any]] = {}
    for m in payload.get("includes", {}).get("media", []):
        key = m.get("media_key")
        if not key:
            continue
        url = m.get("url")
        kind = str(m.get("type") or "photo").lower()
        if not url:
            url = m.get("preview_image_url")
            kind = "photo"  # 只有封面图 → 当图片发
        if not url:
            continue
        media_map[key] = {
            "url": url,
            "type": kind,
            "duration": m.get("duration"),
            "width": m.get("width"),
            "height": m.get("height"),
        }
    return media_map


def media_entry(entry: Any) -> Dict[str, Any]:
    """兼容两种 media_map 值：改造前是 URL 字符串，改造后是 dict。"""
    if isinstance(entry, str):
        return {"url": entry, "type": "photo"}
    if isinstance(entry, dict):
        return entry
    return {}
