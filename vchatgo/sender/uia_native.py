"""Small, pointer-safe Win32 boundary for UIA window selection and activation."""
import contextvars
import ctypes
import json
import logging
import os
from pathlib import Path
import time  # 2026-11-17 深审：wait_not_fullscreen 用 time 但模块从未导入——
             # 首次真被调用（全屏守门）就 NameError 崩掉语音发送；postmsg 侧因
             # hasattr 探测失败静默跳过，把雷掩盖到今天
from ctypes import wintypes

log = logging.getLogger("astrbot.plugin.astrbot_plugin_vchatgo")

try:
    from .screen_guard import (
        DEFAULT_GAME_CLASSES,
        DEFAULT_GAME_PROCESSES,
        classify_screen_state,
    )
except ImportError:  # 离线单文件测试/旧加载方式
    from screen_guard import (  # type: ignore
        DEFAULT_GAME_CLASSES,
        DEFAULT_GAME_PROCESSES,
        classify_screen_state,
    )

# 显式确认发送时临时越过全屏守门（只由 adapter 在 QQ 确认后设置）。
FORCE_FULLSCREEN = contextvars.ContextVar("wechat_force_fullscreen", default=False)

# 主人窗口状态文件：只在主人微信窗口健康在屏内时记录它的尺寸/位置；
# 一旦它被误停到屏外，看门狗按这份记录把它放回来。
OWNER_STATE = Path(__file__).resolve().parents[2] / "state" / "owner-window.json"
BOT_PID_STATE = Path(__file__).resolve().parents[2] / "state" / "bot-pid.json"

# 2026-11-13：整个插件进程必须 DPI 感知。否则 SetWindowPos/GetWindowRect 走的是
# 被系统按 125%/150% 缩放过的虚拟坐标，878 会被写成 1096，窗口每被“停靠”一次就
# 大一截，最后 Qt 内部尺寸和 Win32 尺寸失配，窗口看得见但完全点不动。
try:
    ctypes.WinDLL("user32").SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:  # noqa: BLE001  已设置过或系统不支持都不影响
    pass


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wintypes.UINT),
        ("flags", wintypes.UINT),
        ("showCmd", wintypes.UINT),
        ("ptMinPosition", wintypes.POINT),
        ("ptMaxPosition", wintypes.POINT),
        ("rcNormalPosition", wintypes.RECT),
    ]


class NativeWindows:
    def __init__(self):
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "IsWindow": ([wintypes.HWND], wintypes.BOOL),
            "IsWindowVisible": ([wintypes.HWND], wintypes.BOOL),
            "IsWindowEnabled": ([wintypes.HWND], wintypes.BOOL),
            "IsIconic": ([wintypes.HWND], wintypes.BOOL),
            "GetWindow": ([wintypes.HWND, wintypes.UINT], wintypes.HWND),
            "GetWindowRect": ([wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            "GetWindowThreadProcessId": ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            "GetClassNameW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "GetWindowTextW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "GetForegroundWindow": ([], wintypes.HWND),
            "FindWindowW": ([wintypes.LPCWSTR, wintypes.LPCWSTR], wintypes.HWND),
            "ShowWindow": ([wintypes.HWND, ctypes.c_int], wintypes.BOOL),
            "SetWindowPos": ([wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
            "SetForegroundWindow": ([wintypes.HWND], wintypes.BOOL),
            "BringWindowToTop": ([wintypes.HWND], wintypes.BOOL),
            "AttachThreadInput": ([wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
            "keybd_event": ([wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t], None),
            "GetSystemMetrics": ([ctypes.c_int], ctypes.c_int),
            "GetWindowPlacement": ([wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)], wintypes.BOOL),
            "SetWindowPlacement": ([wintypes.HWND, ctypes.POINTER(WINDOWPLACEMENT)], wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.user32, name)
            fn.argtypes, fn.restype = args, result
        for name, args, result in (
            ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ("QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                          ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
            ("GetCurrentThreadId", [], wintypes.DWORD),
        ):
            fn = getattr(self.kernel32, name)
            fn.argtypes, fn.restype = args, result

    def process_image(self, pid):
        handle = self.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return buffer.value
            return ""
        finally:
            self.kernel32.CloseHandle(handle)

    def window_info(self, hwnd):
        if not hwnd or not self.user32.IsWindow(hwnd):
            return None
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        name = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, name, len(name))
        title = ctypes.create_unicode_buffer(4096)
        self.user32.GetWindowTextW(hwnd, title, len(title))
        return {
            "title": title.value,
            "hwnd": int(hwnd), "pid": pid.value, "class": name.value,
            "owner": self.user32.GetWindow(hwnd, 4) or 0,  # GW_OWNER
            "visible": bool(self.user32.IsWindowVisible(hwnd)),
            "enabled": bool(self.user32.IsWindowEnabled(hwnd)),
            "iconic": bool(self.user32.IsIconic(hwnd)),
            "rect": (rect.left, rect.top, rect.right, rect.bottom),
        }

    def foreground(self):
        return self.user32.GetForegroundWindow() or 0

    def get_placement(self, hwnd):
        """Return WINDOWPLACEMENT (normal rect + showCmd) or None on failure."""
        pl = WINDOWPLACEMENT()
        pl.length = ctypes.sizeof(WINDOWPLACEMENT)
        if not self.user32.IsWindow(hwnd) or not self.user32.GetWindowPlacement(hwnd, ctypes.byref(pl)):
            return None
        return pl

    def set_placement(self, hwnd, placement):
        """Apply a WINDOWPLACEMENT atomically (position + show state, no repaint flash)."""
        placement.length = ctypes.sizeof(WINDOWPLACEMENT)
        return bool(self.user32.SetWindowPlacement(hwnd, ctypes.byref(placement)))

    def park_offscreen_minimized(self, hwnd, margin=200):
        """常驻停到屏幕外并最小化：任务栏/Alt-Tab 预览仍可用，恢复后也在屏幕外。"""
        pl = self.get_placement(hwnd)
        if not pl:
            return False
        x_virtual = self.user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        r = pl.rcNormalPosition
        width = r.right - r.left
        # 2026-12-08：虚拟桌面之外 DWM 不渲染、Qt 收不到 PostMessage。
        # 统一停在虚拟屏内最左（主屏之外），与 park_offscreen_visible 一致。
        # 2026-12-15 复发：下面三处又被写成 x_virtual - width - 24，实测把窗口
        # 停到 -2144（虚拟屏 left=-1080 之外 1064px），UIA 树只剩一个
        # MMUIRenderSubWindow 空壳、session_item_/chat_input_field 读不到，
        # 所有发送永久失败。按 8fix169 的结论改回 x_virtual + 8（屏内最左，
        # 仍被 DWM 渲染，且不占主屏/副屏可见区）。
        left = int((x_virtual + 8) / _dpi_scale())
        pl.rcNormalPosition = wintypes.RECT(left, r.top, left + width, r.bottom)
        pl.showCmd = 2  # SW_SHOWMINIMIZED
        return self.set_placement(hwnd, pl)

    def park_offscreen_visible(self, hwnd, margin=200):
        """停到屏幕外但保持普通窗口（不最小化）。

        为什么要这条：2026-11-13 实测 ``SW_SHOWMINIMIZED`` 之后，Qt 主窗
        收不到 PostMessage 的 WM_CHAR/WM_LBUTTONDOWN，postmsg 的
        “无焦点注入”全部静默丢弃（日志仍报 ok）。发送前必须让窗口处于
        普通状态，激活后才吃键。
        """
        # 2026-12-02：看门狗每 15 秒也会调用这里；CS2 全屏时 SetWindowPlacement
        # 仍可能把窗口提成前台。全屏/游戏前台时一律不动，等屏幕空闲再停。
        try:
            if _screen_busy() and not FORCE_FULLSCREEN.get():
                log.info("[UIA] 全屏/游戏前台，跳过窗口停靠 hwnd=%s", hwnd)
                return False
        except Exception:  # noqa: BLE001
            pass
        pl = self.get_placement(hwnd)
        if not pl:
            return False
        x_virtual = self.user32.GetSystemMetrics(76)
        r = pl.rcNormalPosition
        width = r.right - r.left
        height = r.bottom - r.top
        # 2026-11-13：不要再改尺寸。这个进程是 DPI 不感知的，SetWindowPos 的
        # 878 会被系统按 125% 放大成 1096 再读回来，每停靠一次就长大一截，
        # 最后 Qt 内部尺寸和 Win32 尺寸对不上，整个窗口“点不动”。
        # 只搬位置、尺寸一律沿用窗口自己的。
        # 2026-12-08 18:15 主人「调到屏幕外面，副屏和主屏一个都别占，
        # 放主屏影响我看视频了」：上一版停到 x_virtual+8（副屏最右边缘，
        # 还露 8px），而且窗口一旦被搬回来就压在 2048x1152 主屏上。
        # 现在停在**副屏左边界之外**（x_virtual - width - 16），
        # 两个屏都不占；普通态不最小化，Qt 仍渲染、PostMessage 仍可用。
        #
        # 2026-12-08 主人「别告诉我又是 UIA 树的问题」/「想想老一辈的智慧」：
        # 11-14 这行把窗口停到虚拟屏幕**之外**（left=x_virtual-width-margin，
        # 本机 -2145），以为「不最小化 Qt 就能收 PostMessage」。实测错了：
        # DWM 对虚拟桌面之外的窗口停止渲染，Qt 收不到投递给它的消息，
        # 但 PostMessage 本身仍返回成功 → 上层记 self=True、日志报 ✓，
        # 微信消息库零写入（10:08 实测）。这就是「鱼明明回了却看不到」。
        # 改回 8fix41 验证过的做法：停在虚拟屏内最左（主屏之外、仍被渲染）。
        # 左副屏上是否看得见由调用方的 alpha 层化处理，不再靠停出虚拟桌面。
        # 2026-12-15 复发修复：见文件顶部 8fix169 注释，改回 x_virtual + 8。
        left = int((x_virtual + 8) / _dpi_scale())
        y_virtual = self.user32.GetSystemMetrics(77)
        cy = self.user32.GetSystemMetrics(79)
        top = round(r.top)
        if cy > 0 and top + height > y_virtual + cy:
            top = y_virtual + cy - height
        r2 = wintypes.RECT(left, top, left + width, top + height)
        pl.rcNormalPosition = r2
        pl.showCmd = 1  # SW_SHOWNORMAL
        # 2026-12-02：SWP_NOACTIVATE 只管 SetWindowPos；后面的 ShowWindow(5)
        # 是 SW_SHOW，语义包含“激活”。CS2 全屏时就是这一下把前台抢走。
        # 改成 SW_SHOWNOACTIVATE(4)，并在前后兜底恢复前台。
        saved_fg = 0
        try:
            saved_fg = int(self.user32.GetForegroundWindow() or 0)
        except Exception:  # noqa: BLE001
            saved_fg = 0
        # SWP_NOSIZE：只用位置，尺寸交给窗口自己
        try:
            self.user32.SetWindowPos(hwnd, 0, left, top, 0, 0,
                                     0x0001 | 0x0010 | 0x0004)  # NOSIZE|NOACTIVATE|NOZORDER
            self.user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        except Exception:
            pass
        ok = self.set_placement(hwnd, pl)
        # Qt 主窗在最大化/还原态下 SetWindowPlacement 不一定搬得动，
        # 补一刀 SetWindowPos（不激活、不改 Z 序、不改尺寸）。
        try:
            self.user32.SetWindowPos(hwnd, 0, left, top, 0, 0,
                                     0x0001 | 0x0010 | 0x0004)
        except Exception:
            pass
        # 2026-12-04：125% DPI 下窗口真实渲染宽度（含阴影边）比 rcNormalPosition
        # 宽约 1/4，按 left=x_virtual-width-margin 停完，右边仍会压进左副屏
        # 20~360px，主人就“又看见”鱼窗口了。停完实测一次，压进去就往左补搬。
        # 2026-12-08 19:58 主人「两个屏一个都别占」：DPI 感知因进程而异
        # （独立进程 _dpi_scale=1.0，AstrBot 进程可能 0.8），猜坐标永远对不齐。
        # 改成**按实测 GetWindowRect 迭代**：只要右边界还越过副屏左边界，
        # 就按实际差值再往左推，最多 6 轮。
        #
        # 2026-12-15 复发修复：原目标是右边界 ≤ x_virtual - 24（虚拟屏外 24px），
        # 与上面那句「不能停出虚拟桌面太远，DWM 会停止渲染」直接矛盾——实测
        # 把窗口推到 -2145（虚拟屏 left=-1080），UIA 树只剩 MMUIRenderSubWindow
        # 空壳，session_item_/chat_input_field 全读不到，发送永久失败。
        # 现在目标改为「右边界贴住虚拟屏左边缘」（x_virtual），即整窗落在
        # 虚拟屏内最左、不占任何一块屏的可见区，但仍被 DWM 渲染。
        for _ in range(6):
            try:
                cur = wintypes.RECT()
                if not self.user32.GetWindowRect(hwnd, ctypes.byref(cur)):
                    break
                if cur.right <= x_virtual:
                    break
                delta = cur.right - x_virtual
                self.user32.SetWindowPos(hwnd, 0, cur.left - delta, cur.top, 0, 0,
                                         0x0001 | 0x0010 | 0x0004)
                time.sleep(0.12)
            except Exception:  # noqa: BLE001
                break
        # SetWindowPlacement 在部分 Qt 版本仍会抢一次前台；恢复用户原窗口。
        try:
            if saved_fg and int(self.user32.GetForegroundWindow() or 0) != saved_fg:
                self.user32.SetForegroundWindow(saved_fg)
        except Exception:  # noqa: BLE001
            pass
        return ok

    def offscreen_placement(self, hwnd, margin=200):
        """Return (saved, offscreen) WINDOWPLACEMENT pair; None when unavailable."""
        saved = self.get_placement(hwnd)
        if not saved:
            return None, None
        off = WINDOWPLACEMENT.from_buffer_copy(saved)
        x_virtual = self.user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN (leftmost monitor edge)
        r = saved.rcNormalPosition
        width, top = r.right - r.left, r.top
        # 2026-12-08：虚拟桌面之外 DWM 不渲染、Qt 收不到 PostMessage。
        # 统一停在虚拟屏内最左（主屏之外），与 park_offscreen_visible 一致。
        # 2026-12-15 复发修复：见文件顶部 8fix169 注释，改回 x_virtual + 8。
        left = int((x_virtual + 8) / _dpi_scale())
        off.rcNormalPosition = wintypes.RECT(left, top, left + width, r.bottom)
        off.showCmd = 1  # SW_SHOWNORMAL: restore normal state entirely off-screen
        return saved, off

    def key_event(self, virtual_key, key_up=False):
        """Inject a right-Alt key transition without turning it into a tap."""
        flags = 0x0001 | (0x0002 if key_up else 0)  # EXTENDEDKEY | optional KEYUP
        self.user32.keybd_event(virtual_key, 0, flags, 0)

    def activate(self, hwnd):
        info = self.window_info(hwnd)
        if not info:
            return False
        if info["iconic"]:
            self.user32.ShowWindow(hwnd, 9)  # SW_RESTORE; never show arbitrary hidden windows.
        current_tid = self.kernel32.GetCurrentThreadId()
        foreground = self.foreground()
        foreground_tid = self.user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        attached = False
        try:
            if foreground_tid and foreground_tid != current_tid:
                attached = bool(self.user32.AttachThreadInput(current_tid, foreground_tid, True))
            self.user32.BringWindowToTop(hwnd)
            self.user32.SetForegroundWindow(hwnd)
            if self.foreground() != hwnd:
                # 2026-12-05：主人号窗口在别的程序前台时，SetForegroundWindow /
                # SwitchToThisWindow 都会被 Windows 前台锁静默拒绝（06:55/06:59
                # 实测 usable=True 但 foreground 始终不变）。Alt 键解锁是前台锁下
                # 仍允许 SetForegroundWindow 生效的标准做法。
                VK_MENU = 0x12
                try:
                    self.user32.keybd_event(VK_MENU, 0, 0, 0)
                    self.user32.SetForegroundWindow(hwnd)
                    self.user32.keybd_event(VK_MENU, 0, 2, 0)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.25)
            return self.foreground() == hwnd
        finally:
            if attached:
                self.user32.AttachThreadInput(current_tid, foreground_tid, False)


# ── 无打扰辅助（2026-11-13 项目约定「回复不影响打游戏」）────────────────────

# SHQueryUserNotificationState：Windows 官方「用户此刻忙不忙」信号。
# QUNS_RUNNING_D3D_FULL_SCREEN=3 / QUNS_PRESENTATION_MODE=4 直接算全屏；
# QUNS_BUSY=2 只是线索，必须再确认前台窗口真的铺满显示器（见下）。
_QUNS_BUSY, _QUNS_D3D, _QUNS_PRESENTATION = 2, 3, 4


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


_SCREEN_NATIVE = None


def _dpi_scale() -> float:
    """本进程 DPI 不感知，SetWindowPos 坐标会被系统按缩放比换算。

    2026-12-08 18:20 主人「鱼的这个微信窗口还在我的屏幕内」实测：
    设 left=-2200 实际落 -1760（比例 0.8 = 2048/2560），于是「停到屏外」
    永远差一截，窗口一直压在副屏上。停靠坐标必须除以这个比例。
    """
    try:
        phys = ctypes.windll.user32.GetSystemMetrics(0)
        s = phys / 2560.0 if phys else 1.0
        return s if 0.5 < s < 1.5 else 1.0
    except Exception:  # noqa: BLE001
        return 1.0


def _screen_native() -> NativeWindows:
    global _SCREEN_NATIVE
    if _SCREEN_NATIVE is None:
        _SCREEN_NATIVE = NativeWindows()
    return _SCREEN_NATIVE


def _foreground_window_info() -> dict:
    """当前前台窗口 + 进程路径；拿不到就返回空 dict（不抛）。"""
    try:
        native = _screen_native()
        hwnd = native.foreground()
        if not hwnd:
            return {}
        info = native.window_info(hwnd) or {}
        if not info:
            return {}
        info["process"] = native.process_image(info.get("pid") or 0) or ""
        return info
    except Exception:  # noqa: BLE001
        return {}


def _monitor_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """前台窗口所在显示器矩形；CS2 在主屏/副屏都能覆盖。"""
    try:
        user32 = ctypes.windll.user32
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        monitor = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # NEAREST
        if not monitor:
            return None
        mi = _MonitorInfo()
        mi.cbSize = ctypes.sizeof(_MonitorInfo)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
            return None
        r = mi.rcMonitor
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:  # noqa: BLE001
        return None


def _quns_state() -> int:
    try:
        shell32 = ctypes.windll.shell32
        state = ctypes.c_int(0)
        if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return int(state.value)
    except Exception:  # noqa: BLE001
        pass
    return 0


def _game_process_running(processes) -> bool:
    """配置里的游戏进程是否仍在跑；psutil 不可用时不加这条判据。"""
    names = {
        str(x or "").strip().replace("/", "\\").rsplit("\\", 1)[-1].casefold()
        for x in (processes or ())
        if str(x or "").strip()
    }
    if not names:
        return False
    try:
        import psutil
    except ImportError:
        return False
    try:
        for proc in psutil.process_iter(["name"]):
            name = str(proc.info.get("name") or "").casefold()
            if name in names:
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def screen_state(game_classes=None, game_processes=None) -> dict:
    """全屏/游戏前台状态；返回 ``{busy, reason, quns, foreground}``。

    规则见 ``screen_guard.classify_screen_state``。2026-12-02 事故后不再只信
    QUNS=3/4：CS2 的 SDL_app 无边框全屏只报 QUNS=2，必须用「类名 + 覆盖整块
    显示器」补判；同时用前台进程名兜底窗口化游戏。
    """
    quns = _quns_state()
    fg = _foreground_window_info()
    hwnd = int(fg.get("hwnd") or 0)
    return classify_screen_state(
        quns=quns,
        foreground=fg,
        monitor_rect=_monitor_rect(hwnd) if hwnd else None,
        game_classes=game_classes if game_classes is not None else DEFAULT_GAME_CLASSES,
        game_processes=game_processes if game_processes is not None else DEFAULT_GAME_PROCESSES,
        # QUNS=2 时前台可能是 Steam 覆盖层；只要游戏进程还在，就按忙处理。
        game_process_running=(quns == 2 and _game_process_running(
            game_processes if game_processes is not None else DEFAULT_GAME_PROCESSES)),
    )


def describe_screen_state(state: dict | None = None) -> str:
    state = state or screen_state()
    fg = state.get("foreground") or {}
    return (
        f"busy={state.get('busy')} reason={state.get('reason')} quns={state.get('quns')} "
        f"fg={fg.get('title') or '-'!r}/{fg.get('class') or '-'}/"
        f"{os.path.basename(str(fg.get('process') or '')) or '-'} rect={fg.get('rect')}"
    )


def _screen_busy(game_classes=None, game_processes=None) -> bool:
    """兼容旧调用：只返回 busy。新代码优先用 ``screen_state`` 看原因。"""
    return bool(screen_state(game_classes, game_processes).get("busy"))


def is_screen_busy(game_classes=None, game_processes=None) -> bool:
    return bool(screen_state(game_classes, game_processes).get("busy"))


def wait_not_fullscreen(max_wait_sec: float = 600.0, poll_sec: float = 2.0,
                        game_classes=None, game_processes=None) -> bool:
    """全屏游戏/演示进行中就暂存等待，屏幕空闲（或超时）返回。

    2026-12-02：显式 QQ 确认的发送会把 ``FORCE_FULLSCREEN`` 置 True，
    这时直接放行（主人已经同意短暂借前台）。其余路径遇到 CS2 全屏会
    返回 False，由 adapter 的持久化队列接住，不再等 10 分钟后丢消息。
    """
    if FORCE_FULLSCREEN.get():
        return True
    deadline = time.time() + max(0.0, max_wait_sec)
    while _screen_busy(game_classes, game_processes):
        if time.time() >= deadline:
            return False
        time.sleep(poll_sec)
    return True


def _idle_seconds() -> float:
    """距上一次键盘/鼠标输入过了多少秒（只读）。"""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 999.0
    tick = ctypes.windll.kernel32.GetTickCount()
    return max(0.0, (tick - info.dwTime) / 1000.0)


def wait_user_idle(idle_sec: float = 1.2, max_wait_sec: float = 4.0,
                   poll_sec: float = 0.25) -> bool:
    """主人正在敲键盘/点鼠标时先等一会儿，避免撤回/拍一拍/表情突然抢前台。

    返回 True=已经安静了 idle_sec；False=等满 max_wait_sec 还在操作，调用方放弃本次。
    只读检测，不注入输入。

    2026-12-12：`FORCE_FULLSCREEN` 已由主人在 QQ 里显式批准时，跳过这道闸。
    原先 force 只解除全屏限制，`wait_user_idle` 仍会拦住 —— 于是「现在发」
    被接受、状态改回 pending、每轮静默 continue，主人只看到「已确认」却没消息。
    """
    if FORCE_FULLSCREEN.get():
        return True
    deadline = time.time() + max(0.0, max_wait_sec)
    while _idle_seconds() < idle_sec:
        if time.time() >= deadline:
            return False
        time.sleep(poll_sec)
    return True



_ACCT_EVIDENCE_CACHE: dict[str, tuple[float, dict[int, int]]] = {}
_ACCT_EVIDENCE_TTL = 60.0  # 秒。账号归属不会频繁变，60 秒足够


def _account_dir_evidence(bot_wxid: str, use_cache: bool = True) -> dict[int, int]:
    """按 xwechat_files\\{bot_wxid}_* 统计每个 Weixin.exe 的归属证据数。

    2026-12-08 主人「你好像搞错窗口了，老是把我的微信窗口调到最前台」：
    微信 4.x 用内存映射的 WCDB，proc.open_files() 拿到的账号目录是 0 条
    （实测 10 个进程全 AccessDenied / 0 命中），旧判据恒失效，于是退化到
    bot-pid.json 缓存；pid 一变就会认错窗口，把主人号搬去 120,70 置顶、
    再还原前台。实测唯一可靠的是 proc.memory_maps()：
      pid 18456 → wxid_4e58szd9csbp22_e217（主人，入站 sender）
      pid 20324 → wxid_38iqkyacw54u22_5c18（机器人，= my_wxid）
    bot_wxid 是去掉 _5c18 后缀的前缀，前缀匹配即可。

    ## 2026-12-20 性能事故（鱼反应极慢）

    这个函数原来对**每个**微信进程都调一次 `proc.open_files()` 兜底。
    实测本机 10 个微信进程：

        pid=46516  memory_maps=319  14ms   open_files=174  1108ms
        pid=48072  memory_maps=332  17ms   open_files=175  1029ms
        其余 8 个  memory_maps=44~81 3~5ms  open_files=0~8   225~494ms

    合计 **3821 ms/次**。而它在发送、撤回、停靠等路径上被反复调用，
    主线程直接被占死 → 事件循环 lag 21 秒、CPU 96%、鱼发一条要等好几秒。

    修法：
      1. `open_files()` 是「老版本微信兼容」兜底，现代微信 4.x 一律走
         memory_maps。只有当**所有**进程的 memory_maps 都零命中（真的没证据）
         时，才退到 open_files，且只对「内存映射里完全看不到 xwechat_files 的
         进程」试——避免对明确无关的子进程做昂贵的句柄枚举。
      2. 加 60 秒 TTL 缓存。账号归属不会频繁变化，发送流程里多次调用直接复用。
    """
    evidence: dict[int, int] = {}
    key = str(bot_wxid or "").strip()
    if not key:
        return evidence

    now = time.time()
    if use_cache:
        hit = _ACCT_EVIDENCE_CACHE.get(key)
        if hit and now - hit[0] < _ACCT_EVIDENCE_TTL:
            return dict(hit[1])

    needle = f"xwechat_files{os.sep}{key}".casefold()
    alt = f"xwechat_files/{key}".casefold()
    try:
        import psutil
    except ImportError:
        return evidence

    procs = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            if (proc.info.get("name") or "").casefold() in ("weixin.exe", "wechat.exe"):
                procs.append((int(proc.info["pid"] or 0), proc))
    except Exception:  # noqa: BLE001
        return {}

    # 第一轮：只走 memory_maps（快，14~17ms/进程）
    no_mmap: list[tuple[int, object]] = []
    for pid, proc in procs:
        n = 0
        saw_any_map = False
        try:
            for m in proc.memory_maps():
                saw_any_map = True
                path = str(m.path or "").casefold()
                if needle in path or alt in path:
                    n += 1
        except Exception:  # noqa: BLE001
            pass
        if n:
            evidence[pid] = n
        elif not saw_any_map:
            # 连内存映射都读不到（权限/已退出），才值得试 open_files
            no_mmap.append((pid, proc))

    # 第二轮：只有第一轮完全没拿到任何证据时，才对读不到内存映射的进程兜底
    if not evidence:
        for pid, proc in no_mmap:
            try:
                n = 0
                for f in proc.open_files():
                    path = str(f.path or "").casefold()
                    if needle in path or alt in path:
                        n += 1
                if n:
                    evidence[pid] = n
            except Exception:  # noqa: BLE001
                pass

    if use_cache:
        _ACCT_EVIDENCE_CACHE[key] = (now, dict(evidence))
    return evidence


def invalidate_account_cache() -> None:
    """清账号证据缓存（微信重启/换实例后调用）。"""
    _ACCT_EVIDENCE_CACHE.clear()


def _bot_pid_from_open_files(bot_wxid: str) -> int:
    """哪个 Weixin.exe 属于机器人账号（memory_maps 优先 + open_files 兼容）。

    拿不到证据就返回 0，调用方必须放弃停靠/预热，不能猜。
    命中唯一进程时刷新 bot-pid.json 缓存（缓存只作兜底，不再当主判据）。
    """
    evidence = _account_dir_evidence(bot_wxid)
    if not evidence:
        return 0
    best = max(evidence.values())
    winners = sorted(pid for pid, n in evidence.items() if n == best)
    # 多个进程证据一样强 = 认不准，宁可不动窗口
    if len(winners) != 1:
        log.warning("[UIA] 归属证据不唯一 %s，拒绝操作任何窗口", evidence)
        return 0
    pid = winners[0]
    try:
        BOT_PID_STATE.parent.mkdir(parents=True, exist_ok=True)
        BOT_PID_STATE.write_text(json.dumps({"bot_wxid": bot_wxid, "pid": pid}), "utf-8")
    except OSError:
        pass
    return pid

def find_bot_wechat_hwnd(bot_wxid: str):
    """纯 Win32 找机器人微信主窗（类名 + 可见 + 多开按数据目录归属消歧）。

    2026-11-24 修复：原来 len(cands)<=1 就直接返回那个窗口——机器人没登录/关到
    托盘时，唯一候选就是主人的微信，看门狗于是每 15 秒把主人的窗口停到屏外。
    现在必须文件级归属匹配；解不出就返回 0（宁可不停靠，也绝不动主人的窗口）。
    """
    if not str(bot_wxid or "").strip():
        # 没有 bot_wxid 就区分不了主人/机器人的微信，一律不动。
        return 0

    classes = {"Qt51514QWindowIcon", "WeChatMainWndForPC"}
    cands = []

    def _cb(hwnd, lparam):
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        if buf.value in classes:
            tbuf = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetWindowTextW(hwnd, tbuf, 256)
            # 2026-11-13：主人把大肥鱼的微信"关到托盘"后 IsWindowVisible=0，
            # 旧逻辑直接跳过 -> 看门狗和发送端都找不到窗口，注入全打空。
            # 标题为 微信/WeChat 的主窗即便隐藏也纳入候选，由 park 负责重新显示。
            if ctypes.windll.user32.IsWindowVisible(hwnd) or tbuf.value in ("微信", "WeChat"):
                pid = wintypes.DWORD()
                ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                cands.append((hwnd, pid.value))
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not cands:
        return 0
    pid = _bot_pid_from_open_files(bot_wxid)
    if not pid:
        # 再用上次已验证的 pid 兜一次（open_files 偶发读不到时）
        try:
            cached = json.loads(BOT_PID_STATE.read_text("utf-8"))
            if str(cached.get("bot_wxid")) == str(bot_wxid) and int(cached.get("pid") or 0):
                pid = int(cached["pid"])
        except (OSError, ValueError, json.JSONDecodeError):
            pid = 0
    if not pid:
        return 0
    for hwnd, hpid in cands:
        if hpid == pid:
            return hwnd
    return 0


def ensure_bot_wechat(bot_wxid: str, exe: str = "", wait_sec: float = 25.0) -> int:
    """机器人微信没在跑时，由 AstrBot 进程自己拉起它，返回新窗口 hwnd（失败 0）。

    为什么必须由 AstrBot 启动（2026-12-15 踩坑后固化）：
      agent 会话派生的一切进程随会话结束被回收（记忆 2026-11-12「会话回收铁律」）。
      从对话里用 `&` / Start-Process 起的微信，命令一结束就被带走，
      表现为「微信莫名消失」——实测今天三次（30816/44704/65900）全部如此。
      AstrBot 由守护脚本以 pythonw 常驻，它 Popen 出来的子进程不受对话会话影响。

    用 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP：微信不继承 AstrBot 的控制台，
    AstrBot 重启/退出时也不会连带把它杀掉（DETACHED 后无 Job 绑定）。

    注意：微信登录态存在自己的配置里，这里只负责「进程起来」；
    如果它停在登录窗，需要人工点一下「进入微信」（无法代扫）。
    """
    hwnd = find_bot_wechat_hwnd(bot_wxid or "")
    if hwnd:
        return hwnd

    exe_path = str(exe or "").strip()
    if not exe_path:
        # 从已在跑的微信进程里取 exe 路径；一个都没有就用默认安装位置
        try:
            import psutil
            for p in psutil.process_iter(["name", "exe"]):
                if (p.info.get("name") or "").lower() == "weixin.exe" and p.info.get("exe"):
                    exe_path = p.info["exe"]
                    break
        except Exception:  # noqa: BLE001
            pass
    if not exe_path:
        for cand in (r"C:\Tencent Chat History\Weixin\Weixin.exe",
                     r"C:\Program Files\Tencent\Weixin\Weixin.exe",
                     r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe"):
            if os.path.isfile(cand):
                exe_path = cand
                break
    if not exe_path or not os.path.isfile(exe_path):
        log.warning("[UIA] 找不到微信可执行文件，无法拉起机器人实例")
        return 0

    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_BREAKAWAY_FROM_JOB = 0x01000000
    try:
        import subprocess
        # 2026-12-15 实测教训：AstrBot 被守护脚本放在 Job Object 里，
        # 不带 BREAKAWAY 启动的子进程会留在同一个 Job，**AstrBot 重启时被
        # 连带终止**（23:17 起的 pid 9008 就是这样在 23:25 AstrBot 重启时
        # 死掉的，看起来像「微信莫名消失」）。
        # 所以 BREAKAWAY 失败时**不要回退**——起了也会被带走，只会制造
        # 「进程在但一会儿就没了」的假象。直接报错，让上层如实提示主人手动启动。
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        proc = subprocess.Popen(
            [exe_path], cwd=os.path.dirname(exe_path),
            creationflags=flags,
            close_fds=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("[UIA] 已拉起机器人微信 pid=%s（DETACHED+BREAKAWAY，不随 AstrBot 退出）", proc.pid)
    except OSError as exc:
        # BREAKAWAY 被 Job 策略拒绝（ERROR_ACCESS_DENIED）：不再硬起
        log.warning("[UIA] 拉起微信失败（无法脱离 AstrBot 的 Job，起了也会随 AstrBot 重启被杀）：%s", exc)
        log.warning("[UIA] 请手动启动机器人微信（双击 Weixin.exe → 点『进入微信』），"
                    "父进程为 explorer.exe 才不会被会话回收")
        return 0
    except Exception as exc:  # noqa: BLE001
        log.warning("[UIA] 拉起微信失败：%s", exc)
        return 0

    deadline = time.time() + max(3.0, wait_sec)
    while time.time() < deadline:
        time.sleep(1.0)
        hwnd = find_bot_wechat_hwnd(bot_wxid or "")
        if hwnd:
            log.info("[UIA] 机器人微信窗口已就绪 hwnd=%s", hwnd)
            return hwnd
    log.warning("[UIA] 微信已启动但 %.0fs 内没等到机器人账号窗口（可能停在登录窗，需人工点进入）",
                wait_sec)
    return 0


def screen_reader_flag() -> bool:
    """只读查询系统「屏幕阅读器」标志，**不修改**。

    2026-12-17 更正：这里原来有 `ensure_screen_reader_flag(enable=True)`，
    会主动打开这个全局标志，理由是「gate 是限时租约，开标志能把租约从
    12~16 秒拉到 34 秒」。**那个租约理论已被证伪**——重测（纯读采样 90 秒
    不 wake）树稳定在 167 节点一次没塌；把 gate 写回 0 制造真实塌陷后，
    不开标志直接 wake 也是第 1 轮就恢复（0.41 秒）。

    这个标志是全局的，开着会让 PowerShell 禁用 PSReadLine、其他程序也去建
    无障碍树。所以只保留查询能力（诊断用），绝不主动改它。
    """
    SPI_GETSCREENREADER = 0x0046
    try:
        cur = wintypes.BOOL()
        ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETSCREENREADER, 0, ctypes.byref(cur), 0)
        return bool(cur.value)
    except Exception as exc:  # noqa: BLE001
        log.debug("[UIA] 查询读屏标志失败：%s", exc)
        return False


def wake_uia_gate(hwnd: int, tries: int = 3) -> bool:
    """唤醒 Qt accessibility gate，并**按真实控件**校验（不信 wechatauto 的假判据）。

    wechatauto 的 `_mmui_present` 只看根 ClassName 是否以 ``mmui::`` 开头，
    空树也会报「已物化」。这里要求看到真实会话行/输入框才算成功。

    2026-12-15 实测：4.2.1.11 上 wake 后能读到 79 个节点、16 个 AutomationId
    （含 session_list / session_item_*），但 8~10 秒后掉回 2 个节点。
    调用方（发送流程）需要在使用前现唤，不能只靠启动时唤一次。
    """
    if not hwnd:
        return False
    try:
        import sys as _sys
        # 2026-12-15 修：本文件在 vchatgo/sender/ 下，到插件根要**三层** dirname
        # （sender → vchatgo → 插件根）。原来只写了两层，算出来是
        # <插件根>/vchatgo/vendor（不存在），于是 AstrBot 进程里 wake 全部
        # 报 "No module named 'wechatauto'"，gate 从来没被唤醒过。
        plugin_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        vendor = os.path.join(plugin_root, "vendor")
        if os.path.isdir(vendor) and vendor not in _sys.path:
            _sys.path.insert(0, vendor)
        from wechatauto import accessibility
    except Exception as exc:  # noqa: BLE001
        log.warning("[UIA] 导入 wechatauto 失败（vendor=%s）：%s",
                    locals().get("vendor", "?"), exc)
        return False

    for _ in range(max(1, tries)):
        try:
            accessibility.wake([hwnd])
        except Exception as exc:  # noqa: BLE001
            log.debug("[UIA] gate wake 异常：%s", exc)
        # 写字节到 provider 生效有延迟，给两拍
        for _delay in (0.5, 0.6):
            time.sleep(_delay)
            try:
                import uiautomation as auto
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    continue
                for c, _d in auto.WalkControl(root, maxDepth=40):
                    aid = c.AutomationId or ""
                    if aid.startswith("session_item_") or aid in ("chat_input_field", "session_list"):
                        return True
            except Exception:  # noqa: BLE001
                continue
    return False


def find_other_wechat_hwnd(bot_wxid: str) -> int:
    """除机器人账号之外，另一个微信实例的主窗（就是主人自己那个号）。

    2026-11-25 主人要「用我的账号定时发消息」：机器人号的发送器有一条硬规矩
    ——认不出数据目录归属就绝不动手（怕往主人的聊天里打字）。要在主人号上发，
    就必须能明确指到「另一个实例」，而不是靠猜。这里的判据：
      · 类名是微信主窗、标题是「微信 / WeChat」（聊天独立窗的标题是联系人名，排除）
      · 排除机器人那个 hwnd 与它的 pid
      · 排除完只剩 1 个才返回，多一个都当认不准，返回 0
    """
    classes = {"Qt51514QWindowIcon", "WeChatMainWndForPC"}
    bot_hwnd = find_bot_wechat_hwnd(bot_wxid) if str(bot_wxid or "").strip() else 0
    bot_pid = _bot_pid_from_open_files(bot_wxid) if bot_hwnd else 0
    if bot_hwnd and not bot_pid:
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(bot_hwnd, ctypes.byref(pid))
        bot_pid = pid.value
    cands = []

    def _cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        if buf.value not in classes:
            return True
        tbuf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, tbuf, 256)
        if tbuf.value not in ("微信", "WeChat"):
            return True
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        cands.append((int(hwnd), int(pid.value)))
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
    others = [(h, p) for h, p in cands if h != bot_hwnd and (not bot_pid or p != bot_pid)]
    if len(others) != 1:
        return 0
    return others[0][0]


def enforce_bot_window_offscreen(bot_wxid: str, margin: int = 200) -> bool:
    """屏外看门狗一步：机器人微信窗口在屏内就停回屏外（普通态，不最小化）。

    True=执行了停靠（或确认无需停靠）；False=窗口找不到/失败。只动 placement，
    不抢焦点。

    2026-11-13 修复：原来这里最小化。实测最小化后的 Qt 主窗收不到
    PostMessage 的鼠标/字符消息，postmsg 发送全部静默丢弃（日志仍报 ok）。
    """
    hwnd = find_bot_wechat_hwnd(bot_wxid or "")
    if not hwnd:
        return False
    native = NativeWindows()
    pl = native.get_placement(hwnd)
    if not pl:
        return False
    x_virtual = native.user32.GetSystemMetrics(76)
    r = pl.rcNormalPosition
    # 2026-12-04：原来只比左边界（r.left），DPI 缩放让真实宽度比 rcNormalPosition
    # 宽 1/4，左边界看着“在屏外”其实右边界已经压进左副屏。改判右边界。
    if r.right > x_virtual - 8 or pl.showCmd != 1:
        return bool(native.park_offscreen_visible(hwnd, margin=margin))
    return True


# ───────────────────── 主人窗口兜底（2026-11-24）─────────────────────
# 事故链：机器人实例没登录/关到托盘时，旧 find_bot_wechat_hwnd 把唯一可见的
# 主人微信当机器人停到屏外；下一次启动时微信沿用这份屏外 geometry，主人自己
# 的窗口就“又”跑到屏幕外。停靠逻辑已经改成必须文件级归属；这里再补一层：
# 非机器人账号的主窗一旦被压到屏外，就按健康时记录的矩形放回来。

def _virtual_screen():
    u = ctypes.windll.user32
    return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
            u.GetSystemMetrics(78), u.GetSystemMetrics(79))


def _visible_fraction(rect, virtual):
    vx, vy, vw, vh = virtual
    l, t, r, b = rect
    w, h = max(0, r - l), max(0, b - t)
    if w <= 0 or h <= 0:
        return 0.0
    ix = max(0, min(r, vx + vw) - max(l, vx))
    iy = max(0, min(b, vy + vh) - max(t, vy))
    return (ix * iy) / float(w * h)


def _owner_rect_health(rect, virtual):
    """主人窗口健康的标准：至少一半落在虚拟屏幕里，且不是最小化。"""
    return _visible_fraction(rect, virtual) >= 0.5


def _read_owner_rect():
    try:
        data = json.loads(OWNER_STATE.read_text("utf-8"))
        rect = [int(v) for v in data.get("rect") or []]
        if len(rect) == 4 and rect[2] > rect[0] and rect[3] > rect[1]:
            return rect
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def _write_owner_rect(rect):
    try:
        OWNER_STATE.parent.mkdir(parents=True, exist_ok=True)
        OWNER_STATE.write_text(json.dumps({"rect": [int(v) for v in rect]}), "utf-8")
    except OSError:
        pass


def _owner_default_rect(normal_rect, virtual):
    """保存的矩形不可用时：按窗口自身尺寸，放到主屏工作区中间（不猜超大尺寸）。"""
    vx, vy, vw, vh = virtual
    # 主屏（0,0 起）优先；没有就退回虚拟屏
    primary_w = ctypes.windll.user32.GetSystemMetrics(0) or vw
    primary_h = ctypes.windll.user32.GetSystemMetrics(1) or vh
    w = normal_rect[2] - normal_rect[0]
    h = normal_rect[3] - normal_rect[1]
    w = max(720, min(w if w > 200 else 1000, primary_w - 40))
    h = max(520, min(h if h > 200 else 760, primary_h - 60))
    x = max(20, (primary_w - w) // 2)
    y = max(40, (primary_h - h) // 2 - 30)
    return [x, y, x + w, y + h]


def restore_owner_window(bot_wxid: str) -> bool:
    """非机器人微信主窗被压到屏外时放回屏内；健康时顺手记录矩形。

    只在能文件级确认机器人 pid 时才动手（否则无法区分是谁的窗口）。
    True=做过一次恢复。
    """
    # 2026-12-02：这条看门狗路径同样会 SetWindowPlacement + ShowWindow(5)，
    # CS2 全屏时会把游戏切出去。全屏期间只记录健康矩形，不摆窗口。
    try:
        if _screen_busy() and not FORCE_FULLSCREEN.get():
            log.info("[UIA] 全屏/游戏前台，跳过主人窗口恢复")
            return False
    except Exception:  # noqa: BLE001
        pass
    bot_pid = _bot_pid_from_open_files(bot_wxid or "")
    if not bot_pid:
        try:
            cached = json.loads(BOT_PID_STATE.read_text("utf-8"))
            if str(cached.get("bot_wxid")) == str(bot_wxid) and int(cached.get("pid") or 0):
                bot_pid = int(cached["pid"])
        except (OSError, ValueError, json.JSONDecodeError):
            bot_pid = 0
    if not bot_pid:
        return False

    native = NativeWindows()
    virtual = _virtual_screen()
    if virtual[2] <= 0 or virtual[3] <= 0:
        return False

    classes = {"Qt51514QWindowIcon", "WeChatMainWndForPC"}
    windows = []

    def _cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        if buf.value not in classes:
            return True
        tbuf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, tbuf, 256)
        if not (ctypes.windll.user32.IsWindowVisible(hwnd) or tbuf.value in ("微信", "WeChat")):
            return True
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        info = native.window_info(hwnd)
        if info:
            windows.append(info)
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)

    restored = False
    for info in windows:
        if info["pid"] == bot_pid:
            continue
        # 2026-12-12 主人「我把微信最小化后只要一来消息就会把微信切到前台」：
        # 最小化的窗口 GetWindowRect 返回 (-25600,-25600,-25441,-25573)，
        # _visible_fraction=0 < 0.2，于是被判成「跑到屏外了」→ ShowWindow 弹回前台。
        # 而下面那支「健康就跳过」带 not iconic 条件，最小化时反而进不去。
        # 最小化是用户主动选择的状态，不是异常，必须直接跳过。
        if info["iconic"]:
            continue
        rect = list(info["rect"])
        frac = _visible_fraction(rect, virtual)
        if _owner_rect_health(rect, virtual):
            _write_owner_rect(rect)
            continue
        if frac >= 0.2:
            # 只是压到边缘一点（用户自己拖的），不抢着摆回去
            continue
        target = _read_owner_rect()
        if not target or _visible_fraction(target, virtual) < 0.5:
            pl = native.get_placement(info["hwnd"])
            normal = list(pl.rcNormalPosition) if pl else rect
            target = _owner_default_rect(normal, virtual)
        left, top, right, bottom = target
        pl = native.get_placement(info["hwnd"])
        if not pl:
            continue
        pl.rcNormalPosition = wintypes.RECT(left, top, right, bottom)
        pl.showCmd = 1  # SW_SHOWNORMAL
        native.set_placement(info["hwnd"], pl)
        native.user32.SetWindowPos(info["hwnd"], 0, left, top, right - left, bottom - top,
                                   0x0004 | 0x0010)  # NOZORDER | NOACTIVATE
        native.user32.ShowWindow(info["hwnd"], 4)  # SW_SHOWNOACTIVATE：只显示不激活
        restored = True
    return restored
