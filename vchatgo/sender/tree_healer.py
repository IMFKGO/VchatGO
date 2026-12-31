# -*- coding: utf-8 -*-
"""微信 UIA 可用性检查和按需恢复。

不同版本和桌面环境的控件树寿命不同。巡检连续恢复两次仍不能保持时，
空闲期只采样，实际操作重新检查并恢复。掉线检测独立运行。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time
from typing import Optional

from astrbot.api import logger as log

# ── 健康判据用的 AutomationId 前缀/精确值 ─────────────────────────────
_SESSION_PREFIX = "session_item_"



def _uia():
    import uiautomation as auto
    return auto


def _vendor_on_path() -> None:
    """把插件 vendor 目录放进 sys.path（wechatauto 在那里）。

    2026-12-15 踩过的坑：本文件在 vchatgo/sender/ 下，到插件根要**三层** dirname
    （sender → vchatgo → 插件根）。少一层会算出 <插件根>/vchatgo/vendor，
    导入永远失败、gate 从来没被唤醒过。
    """
    here = os.path.abspath(__file__)
    plugin_root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    vendor = os.path.join(plugin_root, "vendor")
    if os.path.isdir(vendor) and vendor not in sys.path:
        sys.path.insert(0, vendor)


def tree_stats(hwnd: int, max_depth: int = 30) -> dict:
    """采一次树状态。返回 {nodes, aids, sessions, has_input, healthy, class}。

    2026-12-20：整个 UIA 操作序列必须在进程级锁里做。uiautomation 是 COM，
    多线程并发会让句柄互相污染（事故详见 uia_lock.py 的 docstring）。
    """
    out = {"nodes": 0, "aids": 0, "sessions": 0, "has_input": False,
           "healthy": False, "class": ""}
    if not hwnd:
        return out
    from .uia_lock import uia_guard
    with uia_guard("tree_stats"):
        try:
            auto = _uia()
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return out
            out["class"] = root.ClassName or ""
            nodes = 0
            aids = 0
            sessions = 0
            has_input = False
            for c, _d in auto.WalkControl(root, maxDepth=max_depth):
                nodes += 1
                aid = c.AutomationId or ""
                if not aid:
                    continue
                aids += 1
                if aid.startswith(_SESSION_PREFIX):
                    sessions += 1
                elif aid == "chat_input_field":
                    has_input = True
            out.update(nodes=nodes, aids=aids, sessions=sessions,
                       has_input=has_input,
                       healthy=bool(sessions or has_input))
        except Exception:  # noqa: BLE001 树在塌的瞬间读会抛，当不健康处理
            pass
    return out


def is_tree_healthy(hwnd: int) -> bool:
    return bool(tree_stats(hwnd).get("healthy"))


def screen_reader_flag() -> bool:
    """只读查询系统读屏标志，不修改全局辅助功能设置。"""
    SPI_GETSCREENREADER = 0x0046
    try:
        cur = wt.BOOL()
        ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETSCREENREADER, 0, ctypes.byref(cur), 0)
        return bool(cur.value)
    except Exception as exc:  # noqa: BLE001
        log.debug("[tree-heal] 查询读屏标志失败：%s", exc)
        return False


def wake_once(hwnd: int) -> bool:
    """往 gate 写一次 1。不校验（校验交给 tree_stats）。"""
    if not hwnd:
        return False
    try:
        _vendor_on_path()
        from wechatauto import accessibility
        accessibility.wake([hwnd])
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("[tree-heal] wake 失败：%s", exc)
        return False


def reset_gate(hwnd: int, value: int = 0) -> bool:
    """把 gate 字节写成 value（默认 0），用于**验证自愈**时制造真实塌陷。

    只给自检/诊断用，生产路径不会调。写入的是 wechatauto 已校验过的那条
    RVA（gate_cache 里 verified 的那个），不重新扫 DLL。
    """
    if not hwnd:
        return False
    try:
        _vendor_on_path()
        from wechatauto import accessibility as acc
    except Exception as exc:  # noqa: BLE001
        log.debug("[tree-heal] reset_gate 导入失败：%s", exc)
        return False
    try:
        Gate = acc.AccessibilityGate
        pid = Gate._pid_from_hwnd(hwnd)
        if not pid:
            return False
        mod = Gate._weixin_dll_module(pid)
        if not mod:
            return False
        base, _size, dll_path = mod
        rvas = Gate._qaccessible_candidate_rvas(dll_path)
        if not rvas:
            return False
        access = 0x0400 | 0x0010 | 0x0020 | 0x0008  # QUERY|VM_READ|VM_WRITE|VM_OPERATION
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(access, False, pid)
        if not handle:
            return False
        try:
            ok_any = False
            for rva in rvas[:4]:
                if Gate._write_process_byte(handle, int(base) + int(rva), int(value) & 0xFF):
                    ok_any = True
            return ok_any
        finally:
            k32.CloseHandle(handle)
    except Exception as exc:  # noqa: BLE001
        log.debug("[tree-heal] reset_gate 失败：%s", exc)
        return False


def ensure_tree(hwnd: int, tries: int = 3, verbose: bool = False) -> bool:
    """串行检查并恢复，等待锁期间其他线程已恢复时不再重复唤醒。"""
    from .uia_lock import uia_guard
    with uia_guard("ensure_tree"):
        return _ensure_tree_locked(hwnd, tries, verbose)


def _ensure_tree_locked(hwnd, tries, verbose):
    if not hwnd:
        return False
    st = tree_stats(hwnd)
    if st["healthy"]:
        return True
    if verbose:
        log.info("[tree-heal] 树不健康（节点=%s aid=%s 会话=%s class=%s），开始自愈",
                 st["nodes"], st["aids"], st["sessions"], st["class"])
    # 2026-12-17：不再开 SPI_SETSCREENREADER。实测（把 gate 写回 0 制造真实塌陷，
    # 不带标志直接 wake）第 1 轮就恢复，161 节点/51 aid，0.41 秒。
    # 那个标志是当初基于「gate 限时租约」的错误理论加的，现在证明纯属多余，
    # 却在全局影响系统（PowerShell 的 PSReadLine 会被禁用、其他程序也受影响）。
    for i in range(max(1, tries)):
        wake_once(hwnd)
        # gate 写入到 provider 物化有延迟；两拍采样，够快也不浪费
        for delay in (0.35, 0.45):
            time.sleep(delay)
            st = tree_stats(hwnd)
            if st["healthy"]:
                if verbose:
                    log.info("[tree-heal] 第 %d 轮恢复：节点=%d aid=%d 会话=%d",
                             i + 1, st["nodes"], st["aids"], st["sessions"])
                return True
    if verbose:
        log.warning("[tree-heal] %d 轮仍未恢复（节点=%s class=%s）",
                    tries, st["nodes"], st["class"])
    return False


class TreeHealer:
    """在同一窗口反复丢失控件时退回按需恢复，稳定后恢复正常巡检。"""

    def __init__(self, hwnd_provider, interval: float = 10.0,
                 enabled: bool = True):
        """
        hwnd_provider: 无参可调用对象，返回当前机器人主窗 hwnd（0 表示没窗口）。
        """
        self._hwnd_provider = hwnd_provider
        self.interval = max(1.0, float(interval))
        self.enabled = bool(enabled)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_healthy = True
        self._hwnd = 0
        self._consecutive_heals = 0
        self._healthy_samples = 0
        self._on_demand = False
        self.heal_count = 0
        self.last_heal_at = 0.0
        self.last_error = ""

    # ── 生命周期 ──────────────────────────────────────────────────────
    def start(self) -> None:
        if not self.enabled:
            log.info("[tree-heal] 已禁用（tree_heal_enabled=false）")
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="vchatgo-tree-healer", daemon=True)
        self._thread.start()
        log.info("[tree-heal] 巡检已启动，间隔 %.1fs", self.interval)

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=3.0)
        self._thread = None

    # ── 主循环 ────────────────────────────────────────────────────────
    def _loop(self) -> None:
        # 单独线程里初始化 COM（uiautomation 依赖）
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        except Exception:  # noqa: BLE001
            pass
        # 2026-12-17：不再在这里开 SPI_SETSCREENREADER（理由见 ensure_tree 内注释）。
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.debug("[tree-heal] 巡检异常：%s", exc)
            self._stop.wait(self.interval)

    def _tick(self) -> None:
        hwnd = 0
        try:
            hwnd = int(self._hwnd_provider() or 0)
        except Exception:  # noqa: BLE001
            return
        if hwnd != self._hwnd:
            self._hwnd = hwnd
            self._consecutive_heals = self._healthy_samples = 0
            self._on_demand = False
            self._last_healthy = True
        if not hwnd:
            # 没有机器人窗口：不是树的问题（进程没起/没登录），交给掉线告警
            return
        st = tree_stats(hwnd)
        if st["healthy"]:
            self._healthy_samples += 1
            if self._healthy_samples >= 3:
                self._consecutive_heals = 0
                if self._on_demand:
                    self._on_demand = False
                    log.info("[tree-heal] 连续三次采样正常，恢复常规巡检")
            if not self._last_healthy and not self._on_demand:
                log.info("[tree-heal] 树恢复健康（节点=%d aid=%d 会话=%d）",
                         st["nodes"], st["aids"], st["sessions"])
            self._last_healthy = True
            return
        self._healthy_samples = 0
        if self._consecutive_heals >= 2:
            if not self._on_demand:
                log.info("[tree-heal] 反复丢失控件，空闲时只读，操作时按需恢复")
                self._on_demand = True
            self._last_healthy = False
            return
        if self._last_healthy:
            log.warning("[tree-heal] 检测到树塌陷（节点=%s class=%s），开始自愈",
                        st["nodes"], st["class"])
        ok = ensure_tree(hwnd, tries=2)
        if ok:
            self._consecutive_heals += 1
            self.heal_count += 1
            self.last_heal_at = time.time()
            self._last_healthy = True
            log.info("[tree-heal] 自愈成功（累计 %d 次）", self.heal_count)
        else:
            self._last_healthy = False

    # ── 状态 ──────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "interval": self.interval,
            "alive": bool(self._thread and self._thread.is_alive()),
            "healCount": self.heal_count,
            "onDemand": self._on_demand,
            "lastHealAt": self.last_heal_at,
            "lastError": self.last_error,
        }
