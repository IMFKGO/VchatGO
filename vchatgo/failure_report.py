# -*- coding: utf-8 -*-
"""失败主动上报：出错时通过 QQ / 系统通知告诉主人，而不是只写日志。

## 为什么需要（2026-12-20 的教训）

B 站解析失败时，日志里只有一行：

    [LLM Tool] 解析链接失败: https://..., error: 412, message='Precondition Failed'

但这行日志**躺在文件里没人看**。鱼在群里说「视频发不了，我这边只看到标题」，
主人以为鱼在偷懒，实际是网络/风控问题。中间隔了半小时才被发现。

同类问题还有：UIA 句柄错乱刷了 647 次日志、SQLite 慢查询把事件循环拖死 21 秒。
共同点是**故障有记录，但没有通知**。

## 设计

1. `report_failure()` 异步发通知，内部走 adapter 的 `_notify_offline` 通道
   （QQ 优先 → Windows Toast 降级），复用已有的送达保证。
2. **去重**：同一类错误在窗口期内只报一次（默认 10 分钟），避免刷屏。
   比如网络断了，每个请求都失败，不能发 100 条消息。
3. **限流**：全局每小时最多 N 条（默认 6 条），防止风暴。
4. 通知内容包含：错误类型、关键参数、可操作的建议。

## 用法

    from vchatgo.failure_report import report_failure

    await report_failure(
        "bilibili_parse",
        "B 站视频解析失败",
        detail=f"{type(e).__name__}: {e}",
        context={"url": url, "target": target_umo},
        hint="如果是 412，通常是代理/风控问题；检查 Clash 是否让 bilibili.com 直连",
    )
"""
from __future__ import annotations

import time
from typing import Any, Optional

from astrbot.api import logger as log

# 去重窗口：同一 key 在这个时间内只报一次
_DEDUP_WINDOW = 600.0
# 全局限流：每小时最多几条
_RATE_LIMIT_PER_HOUR = 6
_RATE_WINDOW = 3600.0

_seen: dict[str, float] = {}
_sent_times: list[float] = []

# 由 adapter 在启动时注入，避免循环导入
_notifier = None


def bind_notifier(fn) -> None:
    """注入发送函数：`async fn(title: str, body: str) -> None`。"""
    global _notifier
    _notifier = fn


def _should_send(key: str) -> tuple[bool, str]:
    now = time.time()

    last = _seen.get(key, 0.0)
    if now - last < _DEDUP_WINDOW:
        return False, f"去重窗口内（{int(_DEDUP_WINDOW - (now - last))}s 后才会再报）"

    # 清理过期的发送记录
    global _sent_times
    _sent_times = [t for t in _sent_times if now - t < _RATE_WINDOW]
    if len(_sent_times) >= _RATE_LIMIT_PER_HOUR:
        return False, f"已达限流上限（每小时 {_RATE_LIMIT_PER_HOUR} 条）"

    return True, ""


async def report_failure(
    key: str,
    title: str,
    detail: str = "",
    context: Optional[dict[str, Any]] = None,
    hint: str = "",
    force: bool = False,
) -> bool:
    """上报一次失败。返回是否真的发出去了。

    Args:
        key: 去重键，同类错误用同一个（如 "bilibili_parse"）
        title: 一句话标题，如 "B 站视频解析失败"
        detail: 具体错误（异常类型 + 消息）
        context: 附加上下文（url / target / pid 等），会格式化进正文
        hint: 给主人的可操作建议
        force: 跳过去重和限流（手动测试用）
    """
    now = time.time()

    if not force:
        ok, why = _should_send(key)
        if not ok:
            log.debug("[failure-report] 跳过 %s：%s", key, why)
            return False

    # 组装正文
    lines = [f"⚠️ {title}", ""]
    if detail:
        lines.append(f"错误：{detail}")
    if context:
        for k, v in context.items():
            sv = str(v)
            if len(sv) > 200:
                sv = sv[:200] + "…"
            lines.append(f"{k}：{sv}")
    if hint:
        lines.append("")
        lines.append(f"建议：{hint}")
    lines.append("")
    lines.append(f"（{time.strftime('%m-%d %H:%M:%S')}，同类问题 10 分钟内不重复提醒）")
    body = "\n".join(lines)

    # 同时写日志，方便事后追溯
    log.warning("[failure-report] %s | %s | %s", key, title, detail[:200])

    if _notifier is None:
        log.warning("[failure-report] 没有绑定通知通道，只写了日志")
        return False

    try:
        await _notifier(title, body)
        _seen[key] = now
        _sent_times.append(now)
        log.info("[failure-report] 已上报：%s", key)
        return True
    except Exception as exc:  # noqa: BLE001
        log.exception("[failure-report] 上报失败：%s", exc)
        return False


def stats() -> dict:
    """当前去重/限流状态（诊断用）。"""
    now = time.time()
    return {
        "dedup_keys": {k: round(now - v) for k, v in _seen.items()},
        "sent_last_hour": len([t for t in _sent_times if now - t < _RATE_WINDOW]),
        "rate_limit": _RATE_LIMIT_PER_HOUR,
        "bound": _notifier is not None,
    }


def reset() -> None:
    """清空状态（测试用）。"""
    _seen.clear()
    _sent_times.clear()
