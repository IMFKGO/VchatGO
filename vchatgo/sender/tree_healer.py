# -*- coding: utf-8 -*-
"""UIA 树自愈（tree self-healing）。

和「启动微信进程」是两件事：
  * 进程自愈 = 微信进程没了要拉起来（受会话回收限制，做不到，见 uia_native.ensure_bot_wechat）
  * **树自愈 = 微信进程在，但 Qt accessibility gate 掉了、控件树塌成空壳，需要重新唤醒**

本模块只做后者。

## 实测事实（2026-12-15/16，微信 4.2.1.11）

**正常运行时树是稳定的，不会自己塌。**
  * 纯读采样 90 秒（不 wake 一次）：全程 167 节点 / 50 AutomationId / 5 会话行，
    一次没塌。
  * 历史证据：pid 3716 从 12-14 17:27 一直活到 12-15 19:41，日志里始终是
    `mmui::MainWindow`，稳定了一天多。

**树塌只发生在特定情形**（这才是自愈要处理的目标）：
  * 微信进程刚启动，gate 初始为 0 → 需要一次 wake 才物化
  * 外部反复 SetWindowPos / 最小化 / 远程桌面接管，把 Qt 布局搅坏
  * 进程处于异常状态（临死、登录切换）

**踩过的坑（必须记住）**：我曾把「wake 后 12~16 秒塌回 2 节点」当成普遍规律，
写进注释和记忆——那是错的。那组数据是在**我反复 wake + 反复搬窗口**的异常
环境里测出来的，本身就被我的操作干扰了。主人当场指出「这个结论很吓人，
显然是错的，因为树断掉并不是常见情况」，重测后证实他是对的。

## 自愈策略

1. **后台巡检**（默认 10 秒）：只在**发现不健康**时才 wake，健康时纯读不打扰。
   间隔不需要很短——因为树本来就不会自己塌，巡检是兜底而非续租。
2. **发送前兜底**（`ensure_tree()`）：任何要读控件的地方先调它，
   不健康就现唤，不依赖巡检是否刚好覆盖。

## 判据（不用假判据）

wechatauto 的 `_mmui_present` 只看根 ClassName 是否以 `mmui::` 开头，
**空树也报「已物化」**（代码里 2026-11-28 注释已记录这个坑）。
本模块的判据是**真实控件**：出现 `session_item_*` / `session_list` /
`chat_input_field` 任一，才算树健康。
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
_HEALTHY_AIDS = {"session_list", "chat_input_field", "chat_message_list"}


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
                elif aid in _HEALTHY_AIDS:
                    if aid == "chat_input_field":
                        has_input = True
            out.update(nodes=nodes, aids=aids, sessions=sessions,
                       has_input=has_input,
                       healthy=bool(sessions or has_input or aids >= 3))
        except Exception:  # noqa: BLE001 树在塌的瞬间读会抛，当不健康处理
            pass
    return out


def is_tree_healthy(hwnd: int) -> bool:
    return bool(tree_stats(hwnd).get("healthy"))


def screen_reader_flag() -> bool:
    """只读查询系统「屏幕阅读器」标志，**不修改**。

    2026-12-17：原 `ensure_screen_reader_flag(enable=True)` 会去开这个全局标志，
    用来「延长 gate 租约」。那个租约理论已被证伪（见模块 docstring），
    实测不开标志也能正常唤醒（第 1 轮恢复，0.41 秒）。

    这个标志是全局的：开着会让 PowerShell 禁用 PSReadLine、其他程序也去建
    无障碍树。所以现在只保留查询能力（诊断用），绝不主动改它。
    """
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
    """确保树健康；塌了就 wake 重试。返回最终是否健康。

    这是**发送前必须调**的兜底：不依赖后台巡检是否刚好覆盖到这一刻。
    每轮：开读屏标志 → wake → 等 provider 生效 → 按真实控件重新采样。

    注：开读屏标志不是为了「续租」（租约那套结论 2026-12-16 已被证伪，
    树正常时不会自己塌），而是因为**进程冷启动时 gate 初始为 0**，
    某些版本还要系统辅助功能标志才会物化 provider。代价很小，留着更稳。
    """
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
    """后台巡检：树塌就自动 wake。

    线程模型：单线程 + Event 停止信号，与 AstrBot 的 asyncio 解耦（这里用同步
    time.sleep，因为 uiautomation 是 COM 单线程套间，跨线程调用本来就麻烦，
    单独线程持有自己的 COM 环境最稳）。

    巡检间隔默认 10 秒：树正常运行时不会自己塌（实测 90 秒纯读不塌），
    巡检只是兜底，不需要高频。健康时纯读不 wake，不打扰微信。
    """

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
        if not hwnd:
            # 没有机器人窗口：不是树的问题（进程没起/没登录），交给掉线告警
            return
        st = tree_stats(hwnd)
        if st["healthy"]:
            if not self._last_healthy:
                log.info("[tree-heal] 树恢复健康（节点=%d aid=%d 会话=%d）",
                         st["nodes"], st["aids"], st["sessions"])
            self._last_healthy = True
            return
        # 树塌了 → 自愈
        if self._last_healthy:
            log.warning("[tree-heal] 检测到树塌陷（节点=%s class=%s），开始自愈",
                        st["nodes"], st["class"])
        ok = ensure_tree(hwnd, tries=2)
        if ok:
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
            "lastHealAt": self.last_heal_at,
            "lastError": self.last_error,
        }
