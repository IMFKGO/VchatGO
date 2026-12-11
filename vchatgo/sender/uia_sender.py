"""
uia_sender.py — 纯键盘模拟的微信消息发送器
=================================================================

原理：
  完全通过键盘快捷键操作微信，无鼠标/无 UIA ValuePattern。
  剪贴板 (pyperclip) + SendKeys 完成一切操作。

工作流：
  1. 定位微信窗口并激活到前台
  2. Ctrl+F 搜索联系人 → 短暂等待 → Enter 进入聊天（不探测子控件页面状态）
  3. 剪贴板复制消息 → Ctrl+V 粘贴 → Enter 发送
  4. 图片通过 PowerShell 复制到剪贴板 → Ctrl+V → Enter

依赖:
  pip install uiautomation pyperclip
  发送图片需要 PowerShell (Windows 自带)
"""

from contextlib import contextmanager, ExitStack
import ctypes
import logging
import ntpath
import re
import os
import platform
import random
import subprocess
import sys
import threading
import time

from .uia_native import NativeWindows, find_bot_wechat_hwnd

_ACTIVE = True  # 插件生命周期开关（适配器 terminate 时置 False）

from astrbot.api import logger as log


def _norm_contact(name: str) -> str:
    """去掉群名后的 ``(16)`` 尾巴；会话名比较前先过这一层。"""
    return re.sub(r"\s*\(\d+\)\s*$", "", str(name or "")).strip()


class _ClipboardGuard:
    """快照并原样恢复系统剪贴板的所有 HGLOBAL 类格式。

    键盘发送必须经系统剪贴板粘贴，否则会覆盖主人正在使用的内容。
    GDI 句柄类格式（BITMAP/METAFILE/PALETTE 等）无法用 GlobalLock 深拷贝，
    但其内容实际总以 CF_DIB / CF_UNICODETEXT 等形式同时存在，跳过即可。
    """
    _GDI_FORMATS = {2, 3, 9, 14, 0x0042, 0x00C8, 0x00C9, 0x00CA}
    _GMEM_MOVEABLE = 0x0002

    @classmethod
    def _api(cls):
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.OpenClipboard.argtypes, u32.OpenClipboard.restype = [ctypes.c_void_p], ctypes.c_bool
        u32.CloseClipboard.argtypes, u32.CloseClipboard.restype = [], ctypes.c_bool
        u32.EmptyClipboard.argtypes, u32.EmptyClipboard.restype = [], ctypes.c_bool
        u32.EnumClipboardFormats.argtypes, u32.EnumClipboardFormats.restype = [ctypes.c_uint], ctypes.c_uint
        u32.GetClipboardData.argtypes, u32.GetClipboardData.restype = [ctypes.c_uint], ctypes.c_void_p
        u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        u32.SetClipboardData.restype = ctypes.c_void_p
        k32.GlobalSize.argtypes, k32.GlobalSize.restype = [ctypes.c_void_p], ctypes.c_size_t
        k32.GlobalLock.argtypes, k32.GlobalLock.restype = [ctypes.c_void_p], ctypes.c_void_p
        k32.GlobalUnlock.argtypes, k32.GlobalUnlock.restype = [ctypes.c_void_p], ctypes.c_bool
        k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [ctypes.c_uint, ctypes.c_size_t], ctypes.c_void_p
        k32.GlobalFree.argtypes, k32.GlobalFree.restype = [ctypes.c_void_p], ctypes.c_void_p
        return u32, k32

    @classmethod
    def snapshot(cls):
        """返回 [(format, bytes), ...]；失败返回 None。"""
        try:
            u32, k32 = cls._api()
            if not u32.OpenClipboard(None):
                return None
            try:
                items = []
                fmt = u32.EnumClipboardFormats(0)
                while fmt:
                    if fmt not in cls._GDI_FORMATS:
                        h = u32.GetClipboardData(fmt)
                        size = k32.GlobalSize(h) if h else 0
                        if h and size:
                            ptr = k32.GlobalLock(h)
                            if ptr:
                                try:
                                    items.append((fmt, ctypes.string_at(ptr, size)))
                                finally:
                                    k32.GlobalUnlock(h)
                    fmt = u32.EnumClipboardFormats(fmt)
                return items
            finally:
                u32.CloseClipboard()
        except Exception:
            log.exception("剪贴板快照失败")
            return None

    @classmethod
    def restore(cls, items):
        if not items:
            return False
        try:
            u32, k32 = cls._api()
            if not u32.OpenClipboard(None):
                return False
            try:
                u32.EmptyClipboard()
                for fmt, data in items:
                    h = k32.GlobalAlloc(cls._GMEM_MOVEABLE, len(data))
                    if not h:
                        continue
                    ptr = k32.GlobalLock(h)
                    if not ptr:
                        k32.GlobalFree(h)
                        continue
                    ctypes.memmove(ptr, data, len(data))
                    k32.GlobalUnlock(h)
                    if not u32.SetClipboardData(fmt, h):
                        k32.GlobalFree(h)
                return True
            finally:
                u32.CloseClipboard()
        except Exception:
            log.exception("剪贴板恢复失败")
            return False


class BaseSender:
    """消息发送器基类"""
    def send_text(self, contact: str, text: str) -> bool:
        raise NotImplementedError

    def send_image(self, contact: str, image_path: str) -> bool:
        raise NotImplementedError

    def send_file(self, contact: str, file_path: str) -> bool:
        raise NotImplementedError


class UiaSender(BaseSender):
    """
    纯键盘模拟的微信消息发送器。

    不依赖 UIA ValuePattern / InvokePattern / 鼠标点击，
    全程使用剪贴板 + SendKeys 键盘快捷键操作。
    """

    WECHAT_TITLES = ["微信", "WeChat"]
    SEARCH_PASTE_DELAY_SECONDS = 1.0
    CHAT_SWITCH_DELAY_SECONDS = 1.0
    WINDOW_RETRY_SECONDS = 3.0

    def __init__(self, search_enabled: bool = True, detailed_logging: bool = False, direct_window: bool = False,
                 bot_wxid: str = "", offscreen_send: bool = True, restore_clipboard: bool = True,
                 keep_offscreen: bool = True, hwnd_hint: int = 0):
        self._lock = threading.Lock()
        # 多微信实例消歧：bot_wxid 对应机器人账号本机数据目录 xwechat_files\{bot_wxid}_*
        self.bot_wxid = str(bot_wxid or "").strip()
        # 显式绑定窗口（2026-11-25）：主人要「用我的账号发」。数据目录归属对主人号
        # 常常读不到（双开时 open_files 被拒），所以允许调用方把「另一个实例」的
        # hwnd 直接交进来，跳过归属推断——但只跳过推断，窗口合法性仍逐项验。
        self.hwnd_hint = int(hwnd_hint or 0)
        self._bot_pid_resolved_at = 0.0
        self._auto = None
        self._ready = False
        self._not_ready_reason = "UIA has not been initialized"
        self._last_not_ready_diagnostics_at = None
        self._native = None
        self._hwnd = 0
        self._window_pid = 0
        self._next_window_retry = 0.0

        # 微信窗口
        self._window = None

        # 最近联系人缓存（相同目标跳过搜索，快速发送）
        self._last_contact = ""

        self.search_enabled = search_enabled
        self.direct_window = direct_window
        self.detailed_logging = bool(detailed_logging)
        # 静默发送：窗口移到屏幕外 + 剪贴板快照恢复
        self.uia_offscreen_send = bool(offscreen_send)
        self.uia_restore_clipboard = bool(restore_clipboard)
        # 常驻屏外：窗口选中后立即停到屏幕外并最小化，发送前后都不出现在主人屏幕上
        self.uia_keep_offscreen = bool(keep_offscreen)

        self._init()

    # ================================================================
    # 初始化
    # ================================================================

    def _init(self):
        """Do not retain UIA COM controls across sender/thread-pool calls."""
        self._log_runtime_context()
        with self._uia_context() as initialized:
            if initialized and not self.direct_window:
                self._ensure_window()

    def set_detailed_logging(self, enabled: bool):
        self.detailed_logging = bool(enabled)

    def _log_detail(self, message, *args):
        if getattr(self, "detailed_logging", False):
            log.info(message, *args)

    def _log_detail_exception(self, message, *args):
        if getattr(self, "detailed_logging", False):
            log.exception(message, *args)

    @contextmanager
    def _uia_context(self):
        with self._lock:
            if self._auto is None and time.monotonic() < self._next_window_retry:
                yield False
                return
            with ExitStack() as stack:
                initialized = False
                try:
                    if self._auto is None:
                        import uiautomation as auto
                        self._auto = auto
                        self._log_detail("UIA module loaded: version=%s module=%s",
                                         getattr(auto, "__version__", "unknown"), auto.__file__)
                    stack.enter_context(self._auto.UIAutomationInitializerInThread())
                    if self._native is None:
                        self._native = NativeWindows()
                    initialized = True
                except Exception as e:
                    self._invalidate_window(f"UIA initialization failed: {type(e).__name__}: {e}")
                    self._next_window_retry = time.monotonic() + self.WINDOW_RETRY_SECONDS
                    if self.detailed_logging:
                        log.exception("UIA initialization failed in current thread")
                    else:
                        log.error("%s", self._not_ready_reason)
                # Each call builds a fresh Control in the COM-initialized calling thread.
                self._window = None
                try:
                    yield initialized
                finally:
                    self._window = None

    def _invalidate_window(self, reason):
        self._ready = False
        self._window = None
        self._hwnd = 0
        self._window_pid = 0
        self._last_contact = ""
        self._not_ready_reason = reason

    @staticmethod
    def _compact(value, limit: int = 160) -> str:
        text = str(value or "").replace("\r", "\\r").replace("\n", "\\n")
        return text if len(text) <= limit else text[:limit - 3] + "..."

    @staticmethod
    def _control_value(control, name, default="?"):
        try:
            value = getattr(control, name, default)
            return value() if callable(value) else value
        except Exception as e:
            return f"<{type(e).__name__}: {e}>"

    def _process_image(self, pid) -> str:
        if not isinstance(pid, int) or pid <= 0:
            return ""
        try:
            return self._native.process_image(pid)
        except Exception:
            self._log_detail_exception("UIA process image query failed: pid=%s", pid)
            return ""

    def _describe_control(self, control) -> str:
        rect = self._control_value(control, "BoundingRectangle", None)
        if rect is None:
            rect_text = "?"
        else:
            try:
                rect_text = f"({rect.left},{rect.top},{rect.right},{rect.bottom})"
            except Exception:
                rect_text = self._compact(rect)
        pid = self._control_value(control, "ProcessId", "?")
        fields = {
            "name": self._compact(self._control_value(control, "Name", "")),
            "class": self._compact(self._control_value(control, "ClassName", "")),
            "type": self._compact(self._control_value(control, "ControlTypeName", "")),
            "automation_id": self._compact(self._control_value(control, "AutomationId", "")),
            "pid": pid,
            "process": self._compact(self._process_image(pid)),
            "hwnd": self._control_value(control, "NativeWindowHandle", "?"),
            "offscreen": self._control_value(control, "IsOffscreen", "?"),
            "rect": rect_text,
        }
        return " ".join(f"{key}={value!r}" for key, value in fields.items())

    def _log_runtime_context(self):
        self._log_detail(
            "UIA runtime: pid=%s thread=%s python=%s executable=%s platform=%s cwd=%s "
            "session=%s user=%s module=%s",
            os.getpid(),
            threading.get_ident(),
            self._compact(sys.version),
            sys.executable,
            platform.platform(),
            os.getcwd(),
            os.environ.get("SESSIONNAME", ""),
            os.environ.get("USERNAME", ""),
            os.path.abspath(__file__),
        )

    def _log_native_window_state(self):
        try:
            hwnd = self._native.foreground()
            self._log_detail("UIA Win32 foreground: %r", self._native.window_info(hwnd))
        except Exception:
            self._log_detail_exception("UIA Win32 window diagnostics failed")

    def _enumerate_top_level_controls(self):
        try:
            root = self._auto.GetRootControl()
            windows = list(root.GetChildren())
        except Exception:
            self._log_detail_exception("UIA top-level window enumeration failed")
            return []

        self._log_detail("UIA top-level enumeration: count=%d root=%s", len(windows), self._describe_control(root))
        for index, window in enumerate(windows):
            name = str(self._control_value(window, "Name", "") or "")
            class_name = str(self._control_value(window, "ClassName", "") or "")
            title_match = any(keyword in name for keyword in self.WECHAT_TITLES)
            excluded_class = class_name in ("Chrome_WidgetWin_1", "CabinetWClass")
            self._log_detail(
                "UIA top-level[%d]: %s title_match=%s excluded_class=%s",
                index,
                self._describe_control(window),
                title_match,
                excluded_class,
            )
        return windows

    @staticmethod
    def _is_wechat_class(class_name):
        return class_name in ("WeChatMainWndForPC", "WeixinMainWndForPC") or bool(
            re.fullmatch(r"Qt\d+QWindowIcon", class_name)
        )

    def _candidate_rejection(self, info):
        if not info:
            return "invalid HWND or unreadable Win32 rectangle"
        if not self._is_wechat_class(info["class"]):
            return "not a supported main-window class"
        image = self._process_image(info["pid"])
        if ntpath.basename(image).casefold() not in ("weixin.exe", "wechat.exe"):
            return "not a verified Weixin.exe/WeChat.exe process"
        if info["owner"]:
            return "owned popup or dialog"
        if not info["visible"] or not info["enabled"]:
            return "hidden or disabled window"
        left, top, right, bottom = info["rect"]
        if not info["iconic"] and (right <= left or bottom <= top):
            return "empty Win32 rectangle"
        return ""

    def _resolve_bot_pid(self) -> int:
        """用 memory_maps 的账号目录证据判定机器人 pid（与 uia_native 统一）。

        2026-12-08 夜间整合：8fix165 给 uia_native 加了
        ``_account_dir_evidence()``（proc.memory_maps 里的
        ``xwechat_files\\{bot_wxid}_*``），实测能可靠认出 pid <bot_pid>。
        但本文件当时仍用旧的 open_files 判据，恒返回 0，导致
        ``_find_window`` 报「count=2 拒绝歧义」——连纯坐标 PostMessage
        发送都被卡在窗口选择上。两边判据必须一致。
        """
        if not self.bot_wxid:
            return 0
        try:
            from .uia_native import _bot_pid_from_open_files
            pid = int(_bot_pid_from_open_files(self.bot_wxid) or 0)
        except Exception:  # noqa: BLE001
            pid = 0
        # 兼容旧字段：日志/降级判定仍读这个标记
        self._bot_pid_evidence_absent = (pid == 0)
        return pid

    def _find_window(self):
        """Titles can be contact names. Require process + class + native window state."""
        self._invalidate_window("no usable WeChat window found")
        self._log_native_window_state()
        # 显式 hwnd：主人号发送。窗口本身仍要过 _candidate_rejection（类名/进程/可见性），
        # 只是不再要求「数据目录能证明是机器人」——那个证明对第二个实例天然拿不到。
        if self.hwnd_hint:
            try:
                control = self._auto.ControlFromHandle(self.hwnd_hint)
                info = self._native.window_info(self.hwnd_hint) if self._native else None
                reason = self._candidate_rejection(info)
                if control and not reason:
                    self._window, self._hwnd, self._window_pid = control, info["hwnd"], info["pid"]
                    self._ready = True
                    self._not_ready_reason = ""
                    self._next_window_retry = 0.0
                    log.info("UIA 按显式 hwnd 绑定：hwnd=%s pid=%s", info["hwnd"], info["pid"])
                    if self.uia_keep_offscreen and self._native is not None:
                        try:
                            self._native.park_offscreen_visible(self._hwnd)
                            self._force_out_of_screens()
                        except Exception:
                            self._log_detail_exception("hwnd_hint 停靠失败")
                    return True
                log.warning("hwnd_hint=%s 校验不过（%s），回退自动选择", self.hwnd_hint, reason or "空")
            except Exception:
                self._log_detail_exception("hwnd_hint 绑定失败，回退自动选择")
        candidates = []
        seen = set()
        for window in self._enumerate_top_level_controls():
            hwnd = self._control_value(window, "NativeWindowHandle", 0)
            if not isinstance(hwnd, int) or not hwnd or hwnd in seen:
                continue
            seen.add(hwnd)
            try:
                info = self._native.window_info(hwnd)
                reason = self._candidate_rejection(info)
                if info and self._control_value(window, "ProcessId", 0) != info["pid"]:
                    reason = "UIA/Win32 PID mismatch (stale control)"
                self._log_detail("UIA candidate: hwnd=%s native=%r accepted=%s reason=%s",
                                 hwnd, info, not reason, reason or "verified process/class/window")
                if not reason:
                    candidates.append((window, info))
            except Exception:
                self._log_detail_exception("UIA candidate validation failed: hwnd=%s", hwnd)
        # 2026-11-24：机器人主窗被停到屏外后，UIA 桌面 GetChildren 有时不再列它，
        # 候选里只剩主人的窗口（22:19 实测 resolved=168720, candidate=177600）。
        # 按数据目录归属把机器人主窗直接补进来，避免发送端被归属校验拒掉。
        if self.bot_wxid:
            try:
                bot_pid = self._resolve_bot_pid()
                if bot_pid:
                    bot_hwnd = find_bot_wechat_hwnd(self.bot_wxid)
                    if bot_hwnd and bot_hwnd not in seen:
                        control = self._auto.ControlFromHandle(bot_hwnd)
                        info = self._native.window_info(bot_hwnd)
                        if control and info and info["pid"] == bot_pid and not self._candidate_rejection(info):
                            candidates.append((control, info))
                            seen.add(bot_hwnd)
                            self._log_detail("UIA bot window injected from native hwnd=%s pid=%s",
                                             bot_hwnd, bot_pid)
            except Exception:
                self._log_detail_exception("UIA bot window injection failed")
        # 2026-11-14：微信 4.x 同时暴露 mmui::MainWindow 和每会话一个的
        # mmui::ChatSingleWindow，两者 Win32 class 都是 Qt51514QWindowIcon，
        # 只按类名筛会把它们全算成候选 → 多实例消歧失败 → 媒体发送被拒。
        # 主窗口才是会话列表那一个，优先只留它；没有主窗口时保持原样。
        # 2026-12-08 22:41 故障：这段「优先只留 mmui::MainWindow」把刚登录的
        # 机器人窗（Qt51514QWindowIcon, pid=170336）剔掉，只剩主人窗
        # （mmui::MainWindow, pid=18456）→ 后续归属校验必然失败，
        # 日志反复「resolved=170336, candidate=18456」→ park 不执行、
        # 发送全断、鱼窗一直压在主屏。
        # 机器人实例刚登录时主窗类名就是 Qt51514QWindowIcon，不能按类名定归属。
        # 改为：bot_pid 已知时**先按 pid 筛**；只有筛不出才用类名优先。
        _bot_pid_early = self._resolve_bot_pid() if self.bot_wxid else 0
        if _bot_pid_early:
            _by_pid = [c for c in candidates if c[1]["pid"] == _bot_pid_early]
            if _by_pid:
                candidates = _by_pid
                log.info("UIA 先按 bot pid=%s 筛出 %d 个候选（不按类名预判）",
                         _bot_pid_early, len(_by_pid))
        if len(candidates) > 1:
            mains = [
                c for c in candidates
                if str(self._control_value(c[0], "ClassName", "") or "") == "mmui::MainWindow"
            ]
            if mains:
                candidates = mains
        # 2026-11-18：双开时 open_files 被 AccessDenied，_resolve_bot_pid 解不出 pid，
        # 候选就卡在 2 个 → 语音/媒体一律被拒（日志只留一句「语音发送结果：False」）。
        # 2026-11-24 撤回「按屏外几何收敛」：主人窗口一旦被误停到屏外，这个启发式
        # 会把主人的窗口当成机器人放行，然后一直停着——循环证据。现在只认数据目录
        # 归属；解不出就拒发，宁可这一条不发，也不碰主人的微信。
        if len(candidates) > 1 and self.bot_wxid:
            bot_pid = self._resolve_bot_pid()
            if bot_pid:
                narrowed = [c for c in candidates if c[1]["pid"] == bot_pid]
                if len(narrowed) == 1:
                    log.info("UIA 多实例消歧：bot_wxid=%s 数据目录归属 pid=%s，候选 %d -> 1",
                             self.bot_wxid, bot_pid, len(candidates))
                    candidates = narrowed
                else:
                    log.warning("UIA 多实例消歧：bot pid=%s 匹配到 %d 个候选，放弃筛选",
                                bot_pid, len(narrowed))
        if len(candidates) != 1:
            if candidates:
                self._not_ready_reason = "multiple usable WeChat windows; refusing ambiguous target"
            log.warning("UIA window selection failed: count=%s reason=%s",
                        len(candidates), self._not_ready_reason)
            return False
        # 2026-11-13：配了 bot_wxid 就必须验证数据目录归属。否则当大肥鱼的窗口
        # 被关到托盘、只剩主人自己的微信可见时，这里会“唯一候选”选中主人的窗口，
        # 把主人的微信挪到屏外/往主人的聊天里打字。宁可拒发。
        if self.bot_wxid:
            bot_pid = self._resolve_bot_pid()
            info0 = candidates[0][1]
            # 2026-12-08：证据整体缺失 + 候选唯一 → 降级放行。
            # 保护闸没全拆：len(candidates)!=1 仍拒（上面的分支），
            # 有句柄证据却不匹配也仍拒（下面的 != 分支）。
            if not bot_pid and getattr(self, "_bot_pid_evidence_absent", False):
                # 2026-12-08 21:50 事故：这条降级放行把**主人微信** park 走了
                # （日志 21:27:42「hwnd=<hwnd> parked permanently」）。
                # 当时机器人微信停在登录页（mmui::LoginWindow），候选列表里
                # 只剩主人的主窗 → 「候选唯一」被误当成「机器人唯一」。
                # 降级放行必须再加一条：候选窗口的进程里**不能**有另一个
                # 微信主窗（即排除「机器人没上线、只剩主人」的情况）。
                import ctypes as _c
                from ctypes import wintypes as _w
                _other_wechat = False
                try:
                    def _probe(h, _):
                        nonlocal _other_wechat
                        buf = _c.create_unicode_buffer(256)
                        _c.windll.user32.GetClassNameW(h, buf, 256)
                        if buf.value in ("mmui::MainWindow", "WeChatMainWndForPC"):
                            pid = _w.DWORD()
                            _c.windll.user32.GetWindowThreadProcessId(h, _c.byref(pid))
                            if pid.value != info0["pid"]:
                                _other_wechat = True
                        return True
                    _WP = _c.WINFUNCTYPE(_w.BOOL, _w.HWND, _w.LPARAM)
                    _c.windll.user32.EnumWindows(_WP(_probe), 0)
                except Exception:  # noqa: BLE001
                    _other_wechat = True   # 探测失败按最保守处理
                if _other_wechat:
                    self._not_ready_reason = (
                        f"bot_wxid={self.bot_wxid} 归属证据缺失且存在另一个微信主窗，"
                        f"拒绝降级放行（候选 pid={info0['pid']} 可能是主人窗口）"
                    )
                    log.error("UIA window selection refused: %s", self._not_ready_reason)
                    return False
                log.warning("UIA 归属证据缺失（微信 4.x 不暴露 xwechat_files 句柄），"
                            "候选唯一且系统无其它微信主窗 pid=%s，降级放行",
                            info0["pid"])
                bot_pid = info0["pid"]
            if not bot_pid:
                self._not_ready_reason = (
                    f"bot_wxid={self.bot_wxid} 归属校验失败（resolved=?），"
                    f"候选 pid={info0['pid']} 无法证明是机器人窗口，拒绝操作"
                )
                log.error("UIA window selection refused: %s", self._not_ready_reason)
                return False
            if info0["pid"] != bot_pid:
                self._not_ready_reason = (
                    f"bot_wxid={self.bot_wxid} 归属校验失败（resolved={bot_pid}, "
                    f"candidate={info0['pid']}），拒绝操作非机器人窗口"
                )
                log.error("UIA window selection refused: %s", self._not_ready_reason)
                return False
        self._window, info = candidates[0]
        self._hwnd, self._window_pid = info["hwnd"], info["pid"]
        self._ready = True
        self._not_ready_reason = ""
        self._next_window_retry = 0.0
        self._log_detail("UIA WeChat window matched by process/class: %s native=%r",
                         self._describe_control(self._window), info)
        if self.uia_keep_offscreen and self._native is not None:
            try:
                if self._native.park_offscreen_visible(self._hwnd):
                    self._force_out_of_screens()
                    self._log_detail("UIA keep-offscreen: hwnd=%s parked permanently", self._hwnd)
            except Exception:
                self._log_detail_exception("keep-offscreen parking failed")
        return True

    def _log_not_ready_diagnostics(self, context: str):
        log.error(
            "UIA Sender not ready: context=%s reason=%s auto_loaded=%s window_cached=%s",
            context,
            self._not_ready_reason,
            self._auto is not None,
            self._window is not None,
        )
        now = time.monotonic()
        if (
            self._last_not_ready_diagnostics_at is not None
            and now - self._last_not_ready_diagnostics_at < 15.0
        ):
            return
        self._last_not_ready_diagnostics_at = now
        self._log_runtime_context()
        self._log_native_window_state()
        if self._auto is not None:
            self._enumerate_top_level_controls()

    def _find_direct_window(self, contact: str) -> bool:
        """Resolve each send afresh. HWNDs are transient, never persistent chat IDs."""
        self._invalidate_window("no unique open chat window")
        target = str(contact or "").strip()
        if not target:
            log.error("UIA 独立窗口发送：目标会话名称为空，已拒绝发送")
            return False
        candidates = []
        seen = set()
        try:
            for window in self._enumerate_top_level_controls():
                hwnd = window.NativeWindowHandle
                if not hwnd or hwnd in seen:
                    continue
                seen.add(hwnd)
                info = self._native.window_info(hwnd)
                if self._candidate_rejection(info):
                    continue
                if window.ProcessId != info["pid"]:
                    continue
                if info.get("title", "") == target and window.Name == target:
                    candidates.append((window, info))
            if len(candidates) != 1:
                log.error("UIA 独立窗口发送：会话 %r 匹配到 %d 个窗口；请手动打开白名单会话的独立窗口并避免重名，不会回退搜索",
                          target, len(candidates))
                return False
            self._window, info = candidates[0]
            self._hwnd, self._window_pid = info["hwnd"], info["pid"]
            self._ready = True
            self._not_ready_reason = ""
            self._last_contact = target
            self._next_window_retry = 0.0
            self._log_detail("UIA direct window selected: contact=%r hwnd=%s pid=%s",
                             target, self._hwnd, self._window_pid)
            return True
        except Exception:
            log.exception("UIA 独立窗口枚举失败，已拒绝发送")
            self._invalidate_window("direct window enumeration failed")
            return False

    def _guard_direct_target(self, contact: str) -> bool:
        """Recheck immediately before clipboard/paste/Enter; never steal focus back."""
        if not self.direct_window:
            return True
        try:
            info = self._native.window_info(self._hwnd)
            target = str(contact or "").strip()
            if (self._candidate_rejection(info) or info["iconic"]
                    or info["pid"] != self._window_pid
                    or self._native.foreground() != self._hwnd
                    or info.get("title", "") != target
                    or self._window.Name != target
                    or self._window.ProcessId != self._window_pid
                    or self._window.NativeWindowHandle != self._hwnd):
                raise RuntimeError("target title, process or foreground changed")
            return True
        except Exception:
            log.warning("UIA 独立窗口目标状态已变化，取消发送: %r", contact, exc_info=self.detailed_logging)
            return False

    def _send_target_key(self, contact: str, key: str) -> bool:
        if not self._guard_direct_target(contact):
            return False
        self._auto.SendKeys(key)
        return True

    def _force_out_of_screens(self) -> None:
        # 2026-12-08 21:45 事故：这套 park 兜底**没有 pid 校验**，
        # self._hwnd 被认错成主人微信时就把主人的窗口推到副屏
        # （实测主人窗被搬到 (-1587,89)）。先过硬闸再动手。
        try:
            import win32process as _wp
            from .uia_native import _account_dir_evidence
            _pid = _wp.GetWindowThreadProcessId(self._hwnd)[1]
            _ev = _account_dir_evidence(str(self.bot_wxid or ""))
            if not _ev.get(_pid, 0):
                log.warning("拒绝 park：hwnd=%s pid=%s 没有机器人账号证据（可能认错实例）",
                            self._hwnd, _pid)
                return
        except Exception:  # noqa: BLE001
            return
        """park 之后按实测 rect 再推一次，防 DPI 换算把窗口留在副屏。

        2026-12-08 20:12：生产进程每次发送结束都会 park，但旧坐标
        让窗口 8 秒内又回到副屏（主人看到「鱼窗又在我屏幕上」）。
        这里不猜比例，只看 GetWindowRect 实测值。
        """
        try:
            import ctypes as _c
            from ctypes import wintypes as _w
            u = self._native.user32
            xv = u.GetSystemMetrics(76)
            for _ in range(6):
                r = _w.RECT()
                if not u.GetWindowRect(self._hwnd, _c.byref(r)):
                    break
                if r.right <= xv - 24:
                    break
                d = r.right - (xv - 24)
                u.SetWindowPos(self._hwnd, 0, r.left - d, r.top, 0, 0,
                               0x0001 | 0x0010 | 0x0004)
                time.sleep(0.12)
        except Exception:  # noqa: BLE001
            pass

    def _ensure_window(self, contact: str = "") -> bool:
        if self.direct_window:
            if self._auto is None or self._native is None:
                return False
            return self._find_direct_window(contact)
        if self._auto is None or self._native is None:
            return False
        if self._hwnd:
            try:
                info = self._native.window_info(self._hwnd)
                if not self._candidate_rejection(info) and info["pid"] == self._window_pid:
                    if self._window is None:
                        self._window = self._auto.ControlFromHandle(self._hwnd)
                    if (self._window is not None
                            and self._window.NativeWindowHandle == self._hwnd
                            and self._window.ProcessId == self._window_pid):
                        self._ready = True
                        return True
            except Exception:
                self._log_detail_exception("UIA cached window validation failed")
            self._invalidate_window("cached WeChat window is no longer usable")
        now = time.monotonic()
        if now < self._next_window_retry:
            return False
        found = self._find_window()
        if not found:
            self._next_window_retry = time.monotonic() + self.WINDOW_RETRY_SECONDS
            self._log_not_ready_diagnostics("ensure_window")
        return found

    @contextmanager
    def _quiet_send(self):
        """静默发送：进入时窗口停到屏幕外 + 记住主人当前焦点窗口；退出时恢复焦点。

        uia_keep_offscreen=True 时窗口常驻屏幕外（发送前后都不出现在主人屏幕上），
        否则按原 placement 还原。焦点始终归还给发送前的前台窗口，
        不可见的微信窗口绝不截留主人的键盘。
        """
        clip = _ClipboardGuard.snapshot() if self.uia_restore_clipboard else None
        user_fg = 0
        parked = False
        saved = None
        if self._hwnd and self._native is not None:
            try:
                fg = self._native.foreground()
                user_fg = 0 if fg == self._hwnd else fg
            except Exception:
                user_fg = 0
            if self.uia_offscreen_send:
                try:
                    saved, off = self._native.offscreen_placement(self._hwnd)
                    if saved is not None and off is not None:
                        self._native.set_placement(self._hwnd, off)
                        parked = True
                        self._log_detail("UIA quiet-send: hwnd=%s parked off-screen", self._hwnd)
                    else:
                        saved = None
                except Exception:
                    self._log_detail_exception("offscreen parking failed")
                    saved = None
        try:
            yield
        finally:
            try:
                if parked and self._hwnd and self._native is not None:
                    time.sleep(0.2)  # 给微信留出消化最后一次按键的时间
                    if self.uia_keep_offscreen:
                        # 不最小化：最小化的 Qt 窗收不到 PostMessage 注入
                        self._native.park_offscreen_visible(self._hwnd)
                        self._force_out_of_screens()
                    elif saved is not None:
                        self._native.set_placement(self._hwnd, saved)
            except Exception:
                self._log_detail_exception("placement restore failed")
            # 把焦点还给主人发送前所在的窗口——不让不可见的微信窗口截留键盘
            try:
                if user_fg and self._native is not None and self._native.foreground() != user_fg:
                    info = self._native.window_info(user_fg)
                    if info and info["visible"] and not info["iconic"]:
                        self._native.activate(user_fg)
                        self._log_detail("UIA quiet-send: focus returned to hwnd=%s", user_fg)
            except Exception:
                self._log_detail_exception("focus restore failed")
            if clip is not None and not _ClipboardGuard.restore(clip):
                log.warning("剪贴板恢复失败：当前剪贴板内容为发送时的临时内容")

    def _activate(self) -> bool:
        """Only activate the selected HWND; never find another window by class."""
        try:
            info = self._native.window_info(self._hwnd)
            if self._candidate_rejection(info) or info["pid"] != self._window_pid:
                self._invalidate_window("selected window changed before activation")
                return False
            self._native.activate(self._hwnd)
            time.sleep(0.3)
            info = self._native.window_info(self._hwnd)
            usable = (not self._candidate_rejection(info) and not info["iconic"]
                      and info["pid"] == self._window_pid)
            foreground = self._native.foreground()
            self._log_detail("UIA activation: selected_hwnd=%s foreground_hwnd=%s usable=%s native=%r",
                             self._hwnd, foreground, usable, info)
            return usable and foreground == self._hwnd
        except Exception:
            self._log_detail_exception("UIA selected-window activation failed")
            return False

    # ================================================================
    # 联系人切换
    # ================================================================

    def _switch_contact(self, contact: str) -> bool:
        """
        切换到指定联系人/群聊的聊天窗口。

        纯键盘：Ctrl+F → 粘贴联系人名 → Enter
        2026-11-27：以前按完 Enter 就直接 return True，实际可能还停在旧会话；
        语音会因此录进上一个聊天，或者右 Alt 根本没落到输入框。现在切完必须
        回读 ``current_chat_name_label``，名字不符就明确失败，让上层降级。
        2026-11-28：微信 4.x 的 UIA 树只剩 ``MMUIRenderSubWindowHW`` 一个 Pane，
        标题控件读不到，``active`` 恒为空。空标题不等于切失败：搜索框是精确
        群名 + Enter，旧链路在空树时一直靠这条路径工作。此时放行并记警告；
        能读到标题时才做严格同名校验。
        """
        if not self._ensure_window():
            return False
        if not self._activate():
            return False

        auto = self._auto

        # Ctrl+F 打开搜索
        auto.SendKeys('{Ctrl}f')
        time.sleep(0.5)

        # Ctrl+A 全选 → 清空已有内容
        auto.SendKeys('{Ctrl}a')
        time.sleep(0.15)

        # 只执行键盘切换；不再读取子控件、搜索弹层或网页控件判断页面。
        import pyperclip
        pyperclip.copy(contact)
        time.sleep(0.1)
        auto.SendKeys('{Ctrl}v')
        time.sleep(self.SEARCH_PASTE_DELAY_SECONDS)

        auto.SendKeys('{Enter}')
        time.sleep(self.CHAT_SWITCH_DELAY_SECONDS)

        active = self._active_chat_name()
        if not active:
            # 2026-11-28：这里曾经在空标题时 return True，结果搜索没切过去时
            # 继续往当前会话粘贴——视频实际落进「文件传输助手」。
            # 读不到标题就无法证明目标会话已切换，必须失败关闭。
            log.warning(
                "[UIA✗] 会话标题不可读，无法确认已切到 %r；中止发送（不粘贴）",
                contact,
            )
            return False
        if not self._same_contact(active, contact):
            log.warning("[UIA✗] 联系人切换未生效：目标=%r 当前=%r", contact, active)
            return False
        log.info("已执行联系人切换: %s", contact)
        return True

    def _chat_controls(self):
        """返回 (会话标题, 输入框, 消息列表) 的 UIA 控件；找不到的为 None。"""
        auto = self._auto
        root = auto.ControlFromHandle(self._hwnd)
        title = inp = msgs = None
        if root is None:
            return None, None, None
        for c, _depth in auto.WalkControl(root, maxDepth=40):
            try:
                aid = c.AutomationId or ""
                if aid.endswith("current_chat_name_label"):
                    title = c
                elif aid == "chat_input_field":
                    inp = c
                elif aid == "chat_message_list":
                    msgs = c
            except Exception:  # noqa: BLE001
                continue
        return title, inp, msgs

    def _active_chat_name(self) -> str:
        try:
            title, _inp, _msgs = self._chat_controls()
            return _norm_contact(title.Name if title is not None else "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _same_contact(a: str, b: str) -> bool:
        """严格同名，或去掉尾部 emoji/标点后同名。"""
        na, nb = _norm_contact(a), _norm_contact(b)
        if na == nb:
            return True
        ba = re.sub(r"[\s\W_]+$", "", na, flags=re.UNICODE)
        bb = re.sub(r"[\s\W_]+$", "", nb, flags=re.UNICODE)
        return bool(ba) and ba == bb

    def _voice_overlay_active(self) -> bool:
        """右 Alt 按下后，焦点会落到「松开 发送」录音控件上。"""
        try:
            f = self._auto.GetFocusedControl()
            name = str(f.Name or "")
            cls = str(f.ClassName or "")
            return ("松开" in name and "发送" in name) or cls == "mmui::XMouseEventView"
        except Exception:  # noqa: BLE001
            return False

    def _message_state(self) -> tuple[int, str, str] | None:
        """消息列表的 (数量, 最后一条类名, 最后一条名字)，用于确认语音真的落袋。"""
        try:
            _title, _inp, msgs = self._chat_controls()
            if msgs is None:
                return None
            children = list(msgs.GetChildren())
            if not children:
                return 0, "", ""
            last = children[-1]
            return len(children), str(last.ClassName or ""), str(last.Name or "")
        except Exception:  # noqa: BLE001
            return None

    # ================================================================
    # 发送文字 (纯键盘)
    # ================================================================

    def send_text(self, contact: str, text: str, can_send=None) -> bool:
        """
        发送文本消息。

        纯键盘方案：剪贴板 → Ctrl+V → Enter
        """
        with self._uia_context() as initialized:
            if not initialized or (can_send is not None and not can_send()):
                return False

            if not self._ensure_window(contact):
                log.error(f"[UIA✗] {contact}: 微信窗口不可用")
                return False

            # 安全检查：过滤 PIL 引用
            if "<PIL." in text or "PIL." in text:
                log.warning(f"跳过 PIL 引用消息: {text[:60]}")
                return False

            try:
                with self._quiet_send():
                    if not self._activate():
                        return False
                    if not self._guard_direct_target(contact):
                        return False

                    # 切换到联系人；失败时禁止继续向当前聊天窗口发送。
                    if not self.direct_window and self.search_enabled and contact and contact != self._last_contact:
                        if not self._switch_contact(contact):
                            log.error(f"[UIA✗] {contact}: 切换联系人失败")
                            return False
                        self._last_contact = contact

                    import pyperclip

                    # 模拟真人随机延时（2026-11-25 收窄：原来 0.3~1.0s 纯粹是
                    # 「装人」，对粘贴可靠性没帮助，白搭进首字延迟里）
                    time.sleep(random.uniform(0.15, 0.45))

                    # 复制消息到剪贴板
                    if can_send is not None and not can_send():
                        return False
                    pyperclip.copy(text)
                    time.sleep(random.uniform(0.1, 0.3))

                    # Ctrl+V 粘贴
                    if can_send is not None and not can_send():
                        return False
                    if not self._send_target_key(contact, '{Ctrl}v'):
                        return False

                    # 根据消息长度动态等待粘贴完成（长文本多等一会）。
                    # 随机项 2026-11-25 从 0.3~0.8 收到 0.2~0.45：长度项保留，
                    # 它才是真正防「还没粘完就回车」的那一段。
                    paste_wait = min(len(text) * 0.02, 2.0) + random.uniform(0.2, 0.45)
                    time.sleep(paste_wait)

                    # Enter 发送
                    if can_send is not None and not can_send():
                        return False
                    if not self._send_target_key(contact, '{Enter}'):
                        return False

                    log.info(f"[UIA✓] {contact}: {text[:50]}...")
                    return True

            except Exception as e:
                log.error(f"[UIA✗] {contact}: {e}")
                return False

    # ================================================================
    # 发送图片 (剪贴板 + 纯键盘)
    # ================================================================

    def send_image(self, contact: str, image_path: str) -> bool:
        """
        发送图片。

        方案：PowerShell 复制图片到剪贴板 → Ctrl+V → Enter
        """
        with self._uia_context() as initialized:
            if not initialized:
                return False
            if not os.path.isfile(image_path):
                log.error(f"图片不存在: {image_path}")
                return False

            try:
                if not self._ensure_window(contact):
                    return False
                with self._quiet_send():
                    if not self._activate():
                        return False
                    if not self._guard_direct_target(contact):
                        return False

                    if not self.direct_window and self.search_enabled and contact and contact != self._last_contact:
                        if not self._switch_contact(contact):
                            log.error(f"[UIA✗] 图片 → {contact}: 切换联系人失败")
                            return False
                        self._last_contact = contact

                    time.sleep(random.uniform(0.15, 0.3))

                    # ctypes 直写剪贴板（原 PowerShell 子进程已省掉）
                    self._copy_image_to_clipboard(image_path)
                    time.sleep(0.1)

                    # Ctrl+V 粘贴
                    if not self._send_target_key(contact, '{Ctrl}v'):
                        return False
                    time.sleep(random.uniform(0.8, 1.5))  # 等待微信加载图片预览

                    # Enter 发送
                    if not self._send_target_key(contact, '{Enter}'):
                        return False

                    log.info(f"[UIA✓] 图片 → {contact}: {os.path.basename(image_path)}")
                    return True

            except Exception as e:
                log.error(f"[UIA✗] 图片 → {contact}: {e}")
                return False

    def _copy_image_to_clipboard(self, path: str):
        """复制图片到剪贴板：ctypes 直写 CF_DIB。

        原来每次起一个 PowerShell 子进程（Add-Type + System.Drawing），
        冷启动 0.3-0.6s，是图片发送耗时的大头；这里改成进程内直接写剪贴板。
        PIL 不可用或转换失败时才回退 PowerShell。
        """
        abs_path = os.path.abspath(path)
        try:
            import io

            from PIL import Image as PILImage

            with PILImage.open(abs_path) as im:
                bmp = io.BytesIO()
                im.convert("RGB").save(bmp, format="BMP")
            dib = bmp.getvalue()[14:]  # 去掉 BITMAPFILEHEADER，CF_DIB 只认 BITMAPINFOHEADER 起
        except Exception as e:  # noqa: BLE001
            log.warning("CF_DIB 转换失败，回退 PowerShell: %s", e)
            return self._copy_image_to_clipboard_powershell(abs_path)

        u32, k32 = _ClipboardGuard._api()
        size = len(dib)
        hmem = k32.GlobalAlloc(0x0002, size)  # GMEM_MOVEABLE
        if not hmem:
            raise RuntimeError("GlobalAlloc 复制图片失败")
        ptr = k32.GlobalLock(hmem)
        try:
            ctypes.memmove(ptr, dib, size)
        finally:
            k32.GlobalUnlock(hmem)

        ok = False
        for _ in range(6):
            if u32.OpenClipboard(None):
                try:
                    u32.EmptyClipboard()
                    if u32.SetClipboardData(8, hmem):  # CF_DIB
                        ok = True
                        hmem = None  # 所有权已交给系统，不能 GlobalFree
                finally:
                    u32.CloseClipboard()
                break
            time.sleep(0.1)
        if hmem:
            k32.GlobalFree(hmem)
        if not ok:
            raise RuntimeError("SetClipboardData(CF_DIB) 失败（剪贴板被占用）")
        self._log_detail("CF_DIB copied: %s (%d bytes)", os.path.basename(abs_path), size)

    def _copy_image_to_clipboard_powershell(self, abs_path: str):
        """CF_DIB 失败时的兜底路径（原实现，起 PowerShell 子进程）。"""
        try:
            subprocess.run([
                "powershell", "-WindowStyle", "Hidden", "-Command",
                f"Add-Type -AssemblyName System.Windows.Forms;"
                f"$img = [System.Drawing.Image]::FromFile('{abs_path}');"
                f"[System.Windows.Forms.Clipboard]::SetImage($img);"
                f"$img.Dispose()"
            ], check=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            log.debug("PowerShell 已复制图片到剪贴板")
        except Exception as e:
            log.error("复制图片到剪贴板失败: %s", e)
            raise

    def send_voice(self, contact: str, mp3_path: str, channel=None, borrow=None,
                   device_key: str = "", can_send=None):
        """适配器统一语音入口（2026-11-26 审计 WF-01）。

        适配器只调 send_voice，legacy 后端原来只有 send_voice_file，切过来
        必抛 AttributeError、语音静默降级。这里委托过去，借设备次序与 single 一致。
        """
        from .voice_common import send_voice_via
        return send_voice_via(self, contact, mp3_path, channel, borrow,
                              device_key, can_send, tag="LEGACY")

    def send_voice_file(self, contact: str, file_path: str, output_device_id: str,
                        can_send=None, prepare_audio=None, start_audio=None,
                        wait_audio=None, cancel_audio=None) -> bool | str:
        """Hold WeChat's right Alt while the app plays an MP3 into its chosen virtual input."""
        with self._uia_context() as initialized:
            if not initialized or os.name != "nt":
                return False
            abs_path = os.path.abspath(file_path)
            if not os.path.isfile(abs_path) or not abs_path.lower().endswith(".mp3"):
                log.error("语音气泡只接受存在的 MP3 文件: %s", abs_path)
                return False
            if os.path.getsize(abs_path) <= 0 or os.path.getsize(abs_path) > 1024 * 1024 * 1024:
                log.error("MP3 文件为空或超过 1 GB 限制: %s", os.path.basename(abs_path))
                return False
            if not str(output_device_id or "").strip():
                log.error("未配置虚拟声卡播放设备，拒绝发送语音气泡")
                return False
            if not all(callable(callback) for callback in (prepare_audio, start_audio, wait_audio)):
                log.error("应用语音播放通道尚未就绪")
                return False

            key_down = False
            request_id = ""
            try:
                if can_send is not None and not can_send():
                    log.warning("[UIA✗] 语音跳过：can_send=false（会话权限已收回）")
                    return False
                if not self._ensure_window(contact) or not self._activate():
                    log.warning("[UIA✗] 语音跳过：微信窗口不可用或激活失败 contact=%r", contact)
                    return False
                if not self._guard_direct_target(contact):
                    log.warning("[UIA✗] 语音跳过：direct target 守卫拒绝 contact=%r", contact)
                    return False
                if not self.direct_window and self.search_enabled and contact:
                    # 2026-11-27：不能只信 _last_contact 缓存。微信主窗可能被
                    # SingleWindowSender 切去发图/发定时任务，缓存却还停在旧目标；
                    # 这里每次语音前都回读真实会话名，错了就重新切并复核。
                    if not self._same_contact(self._active_chat_name(), contact):
                        if not self._switch_contact(contact):
                            return False
                    self._last_contact = contact

                request_id, prepare_error, prepare_code = prepare_audio(abs_path, output_device_id)
                if not request_id:
                    if prepare_code == "voice_too_long":
                        log.info("MP3 超过微信语音时长上限，将改为普通文件发送: %s", os.path.basename(abs_path))
                        return "voice_too_long"
                    log.error("MP3 语音预检查失败: %s", prepare_error or "未知错误")
                    return False
                # 2026-11-18：prepare 会调 Soundpad -rc（必要时还会拉起进程），
                # 焦点会被抢走，随后 _guard_voice_target 因「微信不在前台」直接否决，
                # 语音就发不出去。播之前把微信重新顶回前台再继续。
                # 2026-12-03：Soundpad 首次经 Steam 拉起时，Steam/Soundpad 窗口
                # 会在 activate 成功约 1 秒后再把前台顶走，单次 _activate 仍会
                # 被 _guard_voice_target 拒掉。这里按住微信前台 1 秒并重试，
                # 把首启抢焦点那一波顶过去，再按右 Alt。
                if can_send is not None and not can_send():
                    log.warning("[UIA✗] 语音跳过：can_send=false（会话权限已收回）")
                    if callable(cancel_audio):
                        cancel_audio(request_id)
                    request_id = ""
                    return False
                if not self._hold_voice_foreground(contact):
                    log.warning("[UIA✗] 语音跳过：录音前前台守卫重试仍失败 contact=%r", contact)
                    if callable(cancel_audio):
                        cancel_audio(request_id)
                    request_id = ""
                    return False
                if not self._same_contact(self._active_chat_name(), contact):
                    log.warning("[UIA✗] 录音前会话又变了：目标=%r 当前=%r", contact,
                                self._active_chat_name())
                    if callable(cancel_audio):
                        cancel_audio(request_id)
                    request_id = ""
                    return False

                before_state = self._message_state()

                # VK_RMENU with the extended-key flag produces the exact right-Alt transition.
                self._native.key_event(0xA5, key_up=False)
                key_down = True
                time.sleep(0.25)
                if not self._voice_overlay_active():
                    self._native.key_event(0xA5, key_up=True)
                    key_down = False
                    raise RuntimeError("右 Alt 未进入录音（焦点不在聊天输入框或录音键被占用）")
                if not start_audio(request_id):
                    raise RuntimeError("应用没有启动语音播放")

                def can_continue():
                    return (_ACTIVE
                            and (can_send is None or can_send())
                            and self._guard_voice_target(contact))

                succeeded, error = wait_audio(request_id, 75.0, can_continue)
                if not succeeded:
                    raise RuntimeError(error or "虚拟声卡播放失败")
                if not can_continue():
                    raise RuntimeError("会话权限或微信前台状态已变化")
                if not self._voice_overlay_active():
                    raise RuntimeError("录音在播放途中被取消（未到松开发送）")
                time.sleep(0.12)

                # 先松键让微信真正落袋，再回读消息列表；旧代码在松键前就 return
                # True，松键失败或录音被取消都会在看板留下一条幽灵 [语音]。
                self._native.key_event(0xA5, key_up=True)
                key_down = False
                after_state = None
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    after_state = self._message_state()
                    if (before_state is not None and after_state is not None
                            and after_state != before_state
                            and "ChatVoiceItem" in after_state[1]):
                        break
                if (before_state is None or after_state is None
                        or after_state == before_state
                        or "ChatVoiceItem" not in after_state[1]):
                    raise RuntimeError(
                        f"语音气泡未落袋 before={before_state} after={after_state}")
                log.info("[UIA✓] 语音气泡 → %s: %s", contact, os.path.basename(abs_path))
                return True
            except Exception as error:
                log.error("[UIA✗] 语音气泡 → %s: %s", contact, error)
                # 录音已经开着的失败路径：先按退格取消，别让 finally 的松键把
                # 一段半截环境音当成语音发出去。
                if key_down and self._voice_overlay_active():
                    try:
                        self._native.key_event(0x08, key_up=False)
                        time.sleep(0.08)
                        self._native.key_event(0x08, key_up=True)
                    except Exception:  # noqa: BLE001
                        log.exception("取消微信语音录制失败")
                if request_id and callable(cancel_audio):
                    try:
                        cancel_audio(request_id)
                    except Exception:
                        log.exception("取消 MP3 播放失败")
                return False
            finally:
                if key_down:
                    try:
                        self._native.key_event(0xA5, key_up=True)
                    except Exception:
                        log.exception("释放微信右 Alt 语音录制键失败")

    def _guard_voice_target(self, contact: str) -> bool:
        try:
            info = self._native.window_info(self._hwnd)
            if not info:
                self._log_detail("声音守卫失败：window_info 为空 hwnd=%s", self._hwnd)
                return False
            reject = self._candidate_rejection(info)
            if reject:
                self._log_detail("声音守卫失败：candidate_rejection=%s", reject)
                return False
            if info["iconic"]:
                self._log_detail("声音守卫失败：窗口最小化")
                return False
            if info["pid"] != self._window_pid:
                self._log_detail("声音守卫失败：pid 变了 %s -> %s",
                                 self._window_pid, info["pid"])
                return False
            fg = self._native.foreground()
            if fg != self._hwnd:
                self._log_detail("声音守卫失败：微信不在前台 fg=%s hwnd=%s", fg, self._hwnd)
                return False
            ok = self._guard_direct_target(contact)
            if not ok:
                self._log_detail("声音守卫失败：会话目标不符 contact=%r", contact)
            return ok
        except Exception:
            self._log_detail_exception("声音守卫异常")
            return False

    def _hold_voice_foreground(self, contact: str, attempts: int = 4) -> bool:
        """录音键按下前把微信按在前台，顶过 Soundpad 首启的抢焦点窗口。

        2026-12-03 实测：Soundpad 未运行时经 Steam 拉起，`_activate()` 当下
        返回前台=微信，约 1 秒后 Steam/Soundpad 窗口又把前台顶走，随后
        `_guard_voice_target` 判「微信不在前台」，语音被降级成文字。单次
        activate 不够，这里每次成功后再按住 1 秒确认没有被顶掉，最多重试
        attempts 次；任何一次稳定通过才允许按右 Alt。
        """
        for attempt in range(attempts):
            if not self._activate():
                if attempt < attempts - 1:
                    time.sleep(0.5)
                continue
            deadline = time.monotonic() + 1.0
            stable = True
            while time.monotonic() < deadline:
                time.sleep(0.1)
                if self._native.foreground() != self._hwnd:
                    stable = False
                    break
            if stable and self._guard_voice_target(contact):
                return True
            if attempt < attempts - 1:
                time.sleep(0.5)
        return False

    # ================================================================
    # Send files through the Windows file-drop clipboard format
    # ================================================================

    def send_file(self, contact: str, file_path: str) -> bool:
        """Paste and send one local file through the active WeChat window."""
        with self._uia_context() as initialized:
            if not initialized:
                return False

            abs_path = os.path.abspath(file_path)
            if not os.path.isfile(abs_path):
                log.error(f"File does not exist: {abs_path}")
                return False

            try:
                if not self._ensure_window(contact):
                    return False
                with self._quiet_send():
                    if not self._activate():
                        return False
                    if not self._guard_direct_target(contact):
                        return False

                    if not self.direct_window and self.search_enabled and contact and contact != self._last_contact:
                        if not self._switch_contact(contact):
                            log.error(f"[UIA failed] file -> {contact}: contact switch failed")
                            return False
                        self._last_contact = contact

                    time.sleep(random.uniform(0.15, 0.3))
                    self._copy_file_to_clipboard(abs_path)
                    time.sleep(0.25)

                    if not self._send_target_key(contact, '{Ctrl}v'):
                        return False
                    file_size_mb = os.path.getsize(abs_path) / (1024 * 1024)
                    time.sleep(min(1.0 + file_size_mb * 0.05, 5.0))

                    if not self._send_target_key(contact, '{Enter}'):
                        return False
                    log.info(f"[UIA ok] file -> {contact}: {os.path.basename(abs_path)}")
                    return True

            except Exception as e:
                log.error(f"[UIA failed] file -> {contact}: {e}")
                return False

    def _copy_file_to_clipboard(self, path: str):
        """复制文件到剪贴板：ctypes 直写 CF_HDROP（进程内，不起 PowerShell）。"""
        abs_path = os.path.abspath(path)
        try:
            wide = abs_path.encode("utf-16-le")
            total = 20 + len(wide) + 2  # DROPFILES(20) + 宽字符路径 + 双 null
            u32, k32 = _ClipboardGuard._api()
            hmem = k32.GlobalAlloc(0x0042, total)  # GMEM_MOVEABLE | GMEM_ZEROINIT
            if not hmem:
                raise RuntimeError("GlobalAlloc 复制文件失败")
            ptr = k32.GlobalLock(hmem)
            try:
                # pFiles=20, pt=(0,0), fNC=0, fWide=TRUE
                header = (ctypes.c_uint32 * 5)(20, 0, 0, 0, 1)
                ctypes.memmove(ptr, header, 20)
                ctypes.memmove(ptr + 20, wide, len(wide))
            finally:
                k32.GlobalUnlock(hmem)

            ok = False
            for _ in range(6):
                if u32.OpenClipboard(None):
                    try:
                        u32.EmptyClipboard()
                        if u32.SetClipboardData(15, hmem):  # CF_HDROP
                            ok = True
                            hmem = None
                    finally:
                        u32.CloseClipboard()
                    break
                time.sleep(0.1)
            if hmem:
                k32.GlobalFree(hmem)
            if not ok:
                raise RuntimeError("SetClipboardData(CF_HDROP) 失败（剪贴板被占用）")
            self._log_detail("CF_HDROP copied: %s", os.path.basename(abs_path))
        except Exception as e:  # noqa: BLE001
            log.warning("CF_HDROP 失败，回退 PowerShell: %s", e)
            return self._copy_file_to_clipboard_powershell(abs_path)

    def _copy_file_to_clipboard_powershell(self, abs_path: str):
        """CF_HDROP 失败时的兜底路径（原实现，起 PowerShell 子进程）。"""
        env = os.environ.copy()
        env["WEFLOW_FILE_TO_SEND"] = abs_path
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$path = [Environment]::GetEnvironmentVariable('WEFLOW_FILE_TO_SEND');"
            "$files = New-Object System.Collections.Specialized.StringCollection;"
            "[void]$files.Add($path);"
            "[System.Windows.Forms.Clipboard]::SetFileDropList($files)"
        )
        try:
            subprocess.run([
                "powershell", "-NoProfile", "-STA", "-WindowStyle", "Hidden",
                "-Command", script,
            ], check=True, timeout=10, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            log.debug("PowerShell copied file to clipboard")
        except Exception as e:
            log.error(f"Failed to copy file to clipboard: {e}")
            raise
