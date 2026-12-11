# -*- coding: utf-8 -*-
"""临时媒体回收（2026-11-26 审计 WF-08）。

为什么需要这个模块：
语音转码、STT 降级 wav、base64/URL 落地、TTS 合成、silk 解码，这些产物
写完就没人管了——代码路径上没有任何 unlink，也没有清理任务。wx_dat /
wx_video 的 data/media-cache 有 3 天 TTL，上面这一串没有对应机制。
长期跑下去 TEMP 与附件目录只增不减。

分两档 TTL，因为两类文件的寿命语义不同：
* TEMP 里的（voice_fb_ / wx_voice_ / vchatgo_ / tts_）是纯中间产物，
  写完当轮就用掉，24 小时足够安全——留长时间只是为了排查时还能捞回来。
* 附件目录里的（入站语音解码 wav、weflow 收图）会被消息历史引用，看板回看
  老消息还要读它，所以给 30 天，不做激进删除。

刻意不做的两件事：
1. 不删 attachments_dir/wechat_images 下的图——那是主人可能回看的聊天图；
   这里只靠 30 天 TTL 兜底，不按「消息已过期」精确回收。
2. 不给 TTL 加配置项。设置页只认登记过的键（见审计 WF-10），凭空加键会被
   静默丢弃，反而制造新的「以为改了其实没改」。要调就改这里的常量。
"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from astrbot.api import logger as log

# TEMP 里用完即弃的产物前缀
TEMP_PREFIXES = ("voice_fb_", "wx_voice_", "vchatgo_", "tts_")
TEMP_TTL_SEC = 24 * 3600

# 附件目录里的入站产物（消息历史可能引用，留久）
ATTACH_TTL_SEC = 30 * 24 * 3600
ATTACH_TEMP_SUBDIR = "wx_voice"  # source_wcdb 在 TEMP 下另开的语音子目录


def _age_sec(path: Path, now: float) -> float:
    try:
        return now - path.stat().st_mtime
    except OSError:
        return 0.0


def _rm(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except OSError:
        return False


def sweep_temp(now: float | None = None, ttl: float = TEMP_TTL_SEC) -> tuple[int, int]:
    """回收 TEMP 下过期中间产物。返回 (删除数, 释放字节数)。"""
    now = now or time.time()
    root = Path(tempfile.gettempdir())
    removed = freed = 0
    targets: list[Path] = []
    try:
        for name in os.listdir(root):
            if not name.startswith(TEMP_PREFIXES):
                continue
            p = root / name
            if p.is_file():
                targets.append(p)
    except OSError as e:
        log.warning("[media] 列举 TEMP 失败：%s", e)
        return 0, 0
    sub = root / ATTACH_TEMP_SUBDIR
    if sub.is_dir():
        try:
            targets.extend(x for x in sub.iterdir() if x.is_file())
        except OSError as e:
            log.warning("[media] 列举 %s 失败：%s", sub, e)
    for p in targets:
        if _age_sec(p, now) < ttl:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        if _rm(p):
            removed += 1
            freed += size
    return removed, freed


def sweep_attachments(attachments_dir: str, now: float | None = None,
                      ttl: float = ATTACH_TTL_SEC) -> tuple[int, int]:
    """回收附件目录里过期的入站产物。返回 (删除数, 释放字节数)。"""
    base = str(attachments_dir or "").strip()
    if not base:
        return 0, 0
    root = Path(base)
    if not root.is_dir():
        return 0, 0
    now = now or time.time()
    removed = freed = 0
    targets: list[Path] = []
    try:
        for sub in (root, root / "wechat_images"):
            if not sub.is_dir():
                continue
            for p in sub.iterdir():
                # 只碰本插件自己产的两类文件名，别的别动
                if p.is_file() and (p.name.startswith("voice_")
                                    or p.name.startswith("wechat_")):
                    targets.append(p)
    except OSError as e:
        log.warning("[media] 列举附件目录失败：%s", e)
        return 0, 0
    for p in targets:
        if _age_sec(p, now) < ttl:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        if _rm(p):
            removed += 1
            freed += size
    return removed, freed


def sweep(attachments_dir: str = "", now: float | None = None) -> tuple[int, int]:
    """两档一起扫。返回 (总删除数, 总释放字节数)。"""
    a, af = sweep_temp(now)
    b, bf = sweep_attachments(attachments_dir, now)
    total, total_b = a + b, af + bf
    if total:
        log.info("[media] 回收过期媒体 %d 个，释放 %.1f MB（TEMP %d / 附件 %d）",
                 total, total_b / 1024 / 1024, a, b)
    return total, total_b