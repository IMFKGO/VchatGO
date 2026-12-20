# -*- coding: utf-8 -*-
"""uiautomation 的进程级互斥锁。

## 为什么需要（2026-12-20 事故）

`uiautomation` 底层是 COM（UIAutomationClient），**不是线程安全的**。
同一进程里多个线程并发调 `ControlFromHandle` / `WalkControl` 会让 COM
代理对象的状态互相污染，返回的控件句柄可能属于别的窗口，甚至已经销毁。

事故现场（v0.2.3 引入 tree_healer 后）：
  * tree_healer 每 10 秒在独立线程里 `ControlFromHandle + WalkControl`
  * 发送器在 ThreadPoolExecutor 线程里做同样的事
  * 结果 `_all_wechat_hwnds()` 返回 14:42 的旧句柄（IsWindow=False, pid=0）
  * `main_hwnd()` 认不出机器人实例 → RuntimeError
  * 降级到纯坐标路径 → **点错会话**（发到「三角洲魔王区」而不是「主人」）
  * 降级成功返回 True，错误被掩盖，647 次重复日志没人发现

外部单线程脚本复现时一切正常（`[11287474, 26415020]`），这就是线程并发的铁证。

## 用法

所有跨线程的 UIA 调用都套这个锁：

    from .uia_lock import uia_lock
    with uia_lock():
        root = auto.ControlFromHandle(hwnd)
        ...

锁是可重入的（RLock）：同一线程里嵌套调用不会死锁。
粒度是**整个 UIA 操作序列**，不是单次 API——因为 COM 状态在多次调用间
需要保持一致（先取 root，再遍历它的子树）。
"""
from __future__ import annotations

import threading

# 进程级单例。用 RLock 是因为发送流程里会嵌套（_target → main_hwnd → _all_wechat_hwnds）
_LOCK = threading.RLock()

# 统计：谁在等锁、等了多久（诊断用，出问题时能看出是不是锁竞争）
_stats = {"acquired": 0, "max_wait_ms": 0.0}
_stats_lock = threading.Lock()


def uia_lock() -> threading.RLock:
    """返回 UIA 互斥锁。用法：`with uia_lock(): ...`"""
    return _LOCK


class uia_guard:
    """带等待时间统计的上下文管理器。

    比直接用 `with uia_lock()` 多一点诊断信息：等待超过 1 秒会打日志，
    帮助发现「谁把 UIA 占住了」。
    """

    __slots__ = ("_tag", "_t0")

    def __init__(self, tag: str = ""):
        self._tag = tag
        self._t0 = 0.0

    def __enter__(self):
        import time
        self._t0 = time.time()
        _LOCK.acquire()
        waited_ms = (time.time() - self._t0) * 1000.0
        with _stats_lock:
            _stats["acquired"] += 1
            if waited_ms > _stats["max_wait_ms"]:
                _stats["max_wait_ms"] = waited_ms
        if waited_ms > 1000.0:
            try:
                from astrbot.api import logger as log
                log.warning("[uia-lock] 等待 %.0fms 才拿到锁（%s）——有线程长时间占用 UIA",
                            waited_ms, self._tag or "?")
            except Exception:  # noqa: BLE001
                pass
        return _LOCK

    def __exit__(self, *exc):
        _LOCK.release()
        return False


def stats() -> dict:
    """当前锁统计（诊断用）。"""
    with _stats_lock:
        return dict(_stats)
