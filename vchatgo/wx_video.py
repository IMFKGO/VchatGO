# -*- coding: utf-8 -*-
"""微信视频：从本地 mp4 抽 9 帧拼图，让模型「看得见视频」。

前提（2026-11-15 实测）：微信**只在播放/下载后**才把视频落成明文
`<db_root>/<wxid>/msg/video/<YYYY-MM>/<md5>.mp4`；没播放过的只有 CDN 地址，本地无文件
（`wcdb_resolve_video_hardlink_md5` 返回 `{}`）。所以这里不硬造，拿不到就返回空，
由调用方回退成「视频还没下载」的诚实说明。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "media-cache"


def _resolve_ffmpeg() -> str:
    """2026-11-27 审计 WF-17：固定盘符路径换机器就静默失效。

    顺序：环境变量 FFMPEG_BIN → 本机老位置 → PATH 里的 ffmpeg。
    都找不到返回空串，调用方按「没有 ffmpeg」处理并明确提示一次。
    """
    cand = str(os.environ.get("FFMPEG_BIN") or os.environ.get("WEFLOW_FFMPEG") or "").strip()
    if cand and Path(cand).is_file():
        return cand
    local = Path(__file__).resolve().parents[1] / "ffmpeg" / "ffmpeg.exe"
    if local.is_file():
        return str(local)
    return shutil.which("ffmpeg") or shutil.which("ffmpeg.exe") or ""


FFMPEG = _resolve_ffmpeg()
_WARNED_NO_FFMPEG = False


def find_local_video(md5: str, account_dir: str) -> str:
    """<account>/msg/video/<月>/<md5>.mp4；优先非 _raw 版本。"""
    if not md5 or not account_dir:
        return ""
    base = Path(account_dir) / "msg" / "video"
    if not base.is_dir():
        return ""
    hits = sorted(base.glob(f"*/{md5}.mp4"))
    raw = sorted(base.glob(f"*/{md5}_raw.mp4"))
    for p in hits + raw:
        if p.is_file() and p.stat().st_size > 1024:
            return str(p)
    return ""


def find_thumb(md5: str, account_dir: str) -> str:
    """<account>/msg/video/<月>/<md5>_thumb.jpg（微信收到消息就先落这张封面）。

    2026-11-19：视频本体要「播放/下载」才有明文 mp4，机器人不会去点，
    所以永远只剩缩略图。封面不是视频，但比「还没下载」多一帧画面。
    优先 _thumb.jpg（微信 4.x 常态），退回 <md5>.jpg（部分版本落的大封面）。
    """
    if not md5 or not account_dir:
        return ""
    base = Path(account_dir) / "msg" / "video"
    if not base.is_dir():
        return ""
    for pat in (f"*/{md5}_thumb.jpg", f"*/{md5}.jpg"):
        for p in sorted(base.glob(pat)):
            if p.is_file() and p.stat().st_size > 4096:
                return str(p)
    return ""


def _warn_no_ffmpeg() -> None:
    global _WARNED_NO_FFMPEG
    if _WARNED_NO_FFMPEG:
        return
    _WARNED_NO_FFMPEG = True
    logging.getLogger(__name__).warning(
        "[wx_video] 找不到 ffmpeg（FFMPEG_BIN / D:\\AstrBot\\ffmpeg / PATH 都没有），"
        "视频抽帧不可用")


def prepare(mp4: str, md5: str = "", sec: int = 0) -> str:
    """抽 3x3 拼图（每格 scale=480，与 dsh_bridge 的 QQ 视频口径一致）。失败返回空。"""
    if not FFMPEG:
        _warn_no_ffmpeg()
        return ""
    if not mp4 or not Path(mp4).is_file():
        return ""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = (md5 or Path(mp4).stem).lower()
    out = CACHE_DIR / f"v_{key}-sheet.jpg"
    if out.is_file() and out.stat().st_size > 4096:
        return str(out)

    dur = float(sec or 0)
    if dur <= 0:
        dur = _probe_duration(mp4)
    fps = max(0.001, 9.5 / dur) if dur > 0 else 1.0
    try:
        r = subprocess.run(
            [FFMPEG, "-y", "-i", mp4,
             "-vf", f"fps={fps:.4f},scale=480:-1,tile=3x3",
             "-frames:v", "1", str(out)],
            capture_output=True, timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0 or not out.is_file() or out.stat().st_size < 4096:
        return ""
    return str(out)


def _probe_duration(mp4: str) -> float:
    """用 ffmpeg -i 的输出里读 Duration（没有 ffprobe）。"""
    if not FFMPEG:
        return 0.0
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-i", mp4],
                           capture_output=True, text=True, timeout=20,
                           encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return 0.0
    import re

    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
