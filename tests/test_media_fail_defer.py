# -*- coding: utf-8 -*-
"""检查键鼠忙和全屏时的媒体暂存分支。行为测试见 run_compat.py。"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ADAPTER = Path(__file__).resolve().parents[1] / "vchatgo" / "adapter.py"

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

    # 两个媒体分支在发送器返回失败后分别补查忙状态。
    checks = [
        ("图片", '_queue_media_tail("图片", images[idx:], files, voices)'),
        ("文件", '_queue_media_tail("文件", [], files[idx:], voices)'),
    ]
    for label, needle in checks:
        busy = "kb_busy" if label == "图片" else "_keyboard_busy()"
        gate = f'if (state.get("busy") or {busy}) and self._defer_enabled():'
        check(gate in s, f"{label}分支：失败后检查屏幕与键鼠")
        pattern = re.escape(gate) + r"\s+await " + re.escape(needle) + r".{0,240}?\breturn\b"
        check(bool(re.search(pattern, s, re.S)), f"{label}分支：忙时暂存并返回")
    check("if self._defer_enabled():" in s, "入队前有 defer 开关")

    # 文本分支原逻辑必须还在（别被误删）
    check("全屏中文本发送失败，整条已暂存" in s, "文本分支原入队逻辑保留")
    check("if (images or files or voices) and self._defer_enabled():" in s,
          "发送前的整条媒体暂存仍在")

    # 队列基础设施未动
    check("async def _queue_media_tail" in s, "_queue_media_tail 仍在")
    check("copy_media" in s, "入队复制媒体（源缓存清理不影响续发）")
    check("asyncio.wait_for(self._outbox_wake.wait(), timeout=" in s, "worker 限时等待唤醒事件")
    check("async def _outbox_loop" in s, "worker 循环仍在")
    check("def _screen_state" in s, "屏幕状态查询仍在")

    check("MEDIA_COPY_FAILED" in s, "复制失败有明确错误码")
    check("MEDIA_MISSING" in s, "交付前检查媒体缺失")
    print(f"\n{CHECKS - len(FAILS)}/{CHECKS} 通过")
    if FAILS:
        print("失败：" + "; ".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())