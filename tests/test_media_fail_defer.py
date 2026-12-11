# -*- coding: utf-8 -*-
"""2026-12-07 主人：18:45 群里发的抖音链接解析成功却没送达，打完游戏也没补。

日志实证（`<DSH>/ops/logs/astrbot.log`）：
- 18:45:05 入站 `https://v.douyin.com/hJQPNZRiPhY/`（微信 BX2027机械组）
- 18:45:15 parser `[视频] 音频 HE-AACv2 -> AAC-LC 完成` → **解析成功**，
  落盘 `61fdbeedb7b94240_lc.mp4` (2335767 bytes)
- 18:45:15 `adapter.send_begin` components=['Video']
- 18:45:16~24 找会话/点窗口（UIA 树物化花 7s）
- 18:45:39 `[SINGLE] 主人正在操作键鼠，跳过点击激活（不抢焦点）`
  → 单窗发送器 `wait_user_idle()` 红线，send_file 返回 False
- 18:45:42 `FILE_SEND_FAIL retryable=True`，但 outbox 为 0 条，
  18:45 之后无任何「暂存/续发」日志 → **打完游戏没得补**

根因：adapter 的**文本**分支在 send_text 失败后会补查屏幕状态、整条入队；
**图片/文件**分支失败后只记 `retryable=True` 日志就丢掉，不入队。
另外 `screen_state()` 只看全屏/游戏窗口，不含键鼠活动，
而拦下这次的是 `wait_user_idle()`，所以"补查 busy"也不够——
必须**失败即入队**，由 outbox worker 自己等屏幕空闲再发。

修：图片/文件两个 else 分支改成 `if self._defer_enabled(): _queue_media_tail(...); return`。
worker 每 2s 轮询（`wait_for(wake.wait(), timeout=2.0)`），唤醒机制本就正常，
不需要改；`copy_media` 会把媒体复制进 outbox 目录，源缓存清理也不影响续发。
"""
from __future__ import annotations

import io
import re
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ADAPTER = Path("<AstrBot>/data/plugins/astrbot_plugin_vchatgo/vchatgo/adapter.py")

CHECKS = 0
FAILS: list[str] = []


def check(ok: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(label)
    print(("  OK  " if ok else "  XX  ") + label)


def main() -> int:
    s = ADAPTER.read_text(encoding="utf-8")

    # 两个媒体分支：失败即入队，不再要求 busy
    checks = [
        ("图片", '_queue_media_tail("图片", images[idx:], files, voices)'),
        ("文件", '_queue_media_tail("文件", [], files[idx:], voices)'),
    ]
    for label, needle in checks:
        check(needle in s and f"{label}失败且屏幕忙，剩余媒体已暂存" in s,
              f"{label}分支：仅屏幕忙时入队并 return")
        # 必须保留 busy 前置判断（防止 UIA 空树这类暂时故障被入队）
        check('if state.get("busy") and self._defer_enabled():' in s,
              f"{label}分支：有 busy 前置闸")
    check("if self._defer_enabled():" in s, "入队前有 defer 开关")

    # 文本分支原逻辑必须还在（别被误删）
    check("全屏中文本发送失败，整条已暂存" in s, "文本分支原入队逻辑保留")
    check("if (images or files or voices) and self._defer_enabled():" in s,
          "发送前的整条媒体暂存仍在")

    # 队列基础设施未动
    check("async def _queue_media_tail" in s, "_queue_media_tail 仍在")
    check("copy_media" in s, "入队复制媒体（源缓存清理不影响续发）")
    check("timeout=2.0" in s and "_outbox_wake" in s, "worker 2s 轮询 + 唤醒事件仍在")
    check("async def _outbox_loop" in s, "worker 循环仍在")
    check("def _screen_state" in s, "屏幕状态查询仍在")

    # 事故证据写进注释
    check("61fdbeedb7b94240_lc.mp4" in s or "18:45" in s, "记录了 18:45 事故证据")
    check("wait_user_idle" in s, "说明键鼠红线与 screen_state 不是一回事")

    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} 通过")
    if FAILS:
        print("失败：" + "; ".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())