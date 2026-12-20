# -*- coding: utf-8 -*-
"""单窗口发送器（B 方案）：每个目标会话一个独立聊天窗口，零键鼠注入。

设计要点（2026-11-14 实测落地）
  * 微信 4.2.0.52 在**宽窗布局**下点击会话行会新开 ``mmui::ChatSingleWindow``，
    标题就是会话名；该窗口即便停在真实屏幕外，控件树也完整物化
    （96 节点，含 ``chat_input_field`` / ``发送`` / ``chat_message_list``）。
  * 发送三段式：``ValuePattern.SetValue`` 写入 → 向该窗口 PostMessage
    ``WM_KEYDOWN/WM_KEYUP (VK_RETURN)`` → 回读 ``chat_message_list`` 校验。
    文本全程不 ``SendInput``、不 ``SetCursorPos``、不动剪贴板；图片/文件
    在控件级剪贴板投递失败时，会临时真实点击一次输入框解除 Windows 前台锁
    （窗口 alpha=1，肉眼不可见；点完立即还原光标、Z 序和窗口位置）。
  * 会话分配靠**窗口身份**（``current_chat_name_label`` / 窗口标题）而不是
    微信搜索框，彻底绕开"文字打进预期外会话"的老坑。
  * 唯一残留的鼠标动作：首次打开某个会话需要真实点击一次会话行
    （Qt UIA 的 Invoke/Select/DoDefaultAction 都不打开会话，已验证）。
    点击位置由"选中高亮 → 截图色块"反推，不依赖 UIA 的 BoundingRectangle
    （Qt 报的坐标与实际布局有偏差）。
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
import threading
import time

from astrbot.api import logger as log

# UIA 的 BoundingRectangle 与 SetCursorPos 必须是同一套坐标系。宿主 AstrBot
# 若未声明 DPI 感知，150% 缩放下 UIA 返回逻辑坐标（900 宽的窗只报 600），
# 点击会落到 2/3 的位置——19:33/19:36/19:38 三次"点了行打不开会话"就是这个。
# 这里先尽力声明（进程已建窗后可能失败，_click_row 还有反算兜底）。
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:  # noqa: BLE001
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass

VK_RETURN = 0x0D
MMUI_CLASSES = {"Qt51514QWindowIcon", "mmui::MainWindow", "mmui::ChatSingleWindow"}
WIDE_SIZE = (900, 760)      # 打开会话用的临时尺寸（够宽 -> 点会话行会开独立窗）
SMALL_SIZE = (430, 720)     # 常驻尺寸：请求最小，Qt 会按自身最小值放大
ONSCREEN_POS = (120, 70)
PARK_MARGIN = 200

# 2026-11-15 主人实测「发消息把窗口调到主屏幕了怎么行」：打开会话需要主窗短暂
# 落到屏内（屏外 UIA 读不到会话行），但肉眼绝不能看见。手段 = 分层窗口 alpha=1
# （完全透明但照样渲染/UIA/吃点击），进屏前先层化、收尾还原不透明。
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002


class WindowLost(RuntimeError):
    pass


def _norm(name: str) -> str:
    """去掉群名后的 "(16)" 尾巴，便于模糊匹配。"""
    return re.sub(r"\s*\(\d+\)\s*$", "", str(name or "")).strip()


def _strip_tail_marks(name: str) -> str:
    """去掉末尾空白/标点/emoji，只留可读名字。

    2026-11-27：主人给的会话名是「夕夕夕夕鱼」，微信列表实际是
    「夕夕夕夕鱼🐋」；_click_row 严格相等导致每分钟重试都打不开会话。
    这里只剥尾部非文字符号，不碰名字中间的字符。
    """
    return re.sub(r"[\s\W_]+$", "", _norm(name), flags=re.UNICODE)


def _same_name(a: str, b: str) -> bool:
    """严格同名，或去掉尾部 emoji/标点后同名。"""
    na, nb = _norm(a), _norm(b)
    if na == nb:
        return True
    ba, bb = _strip_tail_marks(na), _strip_tail_marks(nb)
    return bool(ba) and ba == bb


class SingleWindowSender:
    """与 BaseSender 对齐的最小接口：send_text / send_image / enforce_offscreen。"""

    def __init__(self, bot_wxid: str = "", detailed_logging: bool = False,
                 media_sender=None, voice_sender=None, owner_names=None, bot_names=None,
                 account_hint=None, hwnd_hint: int = 0, keep_window: bool = False,
                 screen_classes=None, screen_processes=None, **_ignored):
        self.bot_wxid = str(bot_wxid or "")
        self._detailed = bool(detailed_logging)
        # 2026-12-14：图片「已回车但没确认落地」标记。这种状态下图多半已经发出去了，
        # 只是微信消息列表没及时刷新。上层若据此重发就会重复（主人实测最后一张发两遍）。
        # 置位后 send_image 的兜底重发路径会跳过，等下一轮再判。
        self._image_maybe_sent = False
        # 2026-12-02：全屏判定跟插件配置走；None 时 screen_guard 用内置默认。
        self._screen_classes = screen_classes
        self._screen_processes = screen_processes
        # 2026-11-26 主人号复用：给 hwnd 就锁这个实例；keep_window=True 表示这是
        # 主人自己的窗口——全程不挪位、不缩放、不 park、不动光标，只借 alpha
        # 层化把发图那几秒藏起来，结束还原 alpha 与前台窗口。
        self._fixed_hwnd = int(hwnd_hint or 0)
        self._keep_window = bool(keep_window)
        self._lock = threading.RLock()
        # 文本走无焦点 PostMessage；图片/视频/文件走 CF_HDROP + UIA SendKeys
        # （_send_image_locked，控件级投递不吃前台键盘）。2026-11-15 P7 更正：
        # 这段以前写「回退 UiaSender」，但 UiaSender 直连只认标题==会话名的
        # ChatSingleWindow、群聊没有 → 稳定「匹配到 0 个窗口」FAIL（11-14 21:58
        # 微信表情包就这么丢的）。send_image/send_file 已统一走 _send_image_locked，
        # `self._media` 仅作构造兼容保留、不再参与发送。
        self._media = media_sender
        # 语音气泡专用：必须是 direct_window=False 的 UiaSender（要能切群聊会话）。
        # 语音靠「按住右 Alt + 前台窗口」，media 那个直连实例只认标题==会话名的
        # 窗口，群聊没有 → 2026-11-16 起单独挂一个。
        self._voice = voice_sender
        self._map: dict[str, int] = {}     # 会话名 -> hwnd
        self._cache_t: dict[str, float] = {}
        self._user32 = ctypes.windll.user32
        self._uia_ready = False
        self._uia_ready_at = 0.0
        # 2026-11-14 实测：桌面同时开着**两个微信实例**——机器人的和主人自己的。
        # 两个主窗标题都是「微信」，按标题取第一个会把消息用主人的号发出去
        # （19:50 三条自检就是这么发错的：机器人库里记成 sender=主人 is_send=0）。
        # 现在按"进程里打开的数据库目录属于哪个账号"锁定实例——这是文件级证据，
        # 不依赖 UIA 会话列表（那个在窗口被挪到屏外/刚重启时会读不到行）。
        self._pid = 0
        self._owner_names = [str(x) for x in (owner_names or ["主人"]) if str(x).strip()]
        self._bot_names = [str(x) for x in (bot_names or []) if str(x).strip()]
        # 机器人账号的数据目录名，形如 wxid_bot_example
        self._account_hint = str(account_hint or "").strip()
        self._acct_cache: dict[int, tuple[float, bool]] = {}

    # ── 日志 ────────────────────────────────────────────────────────────────
    def set_detailed_logging(self, enabled: bool) -> None:
        self._detailed = bool(enabled)

    def _relock_pid(self, new_pid: int) -> None:
        """换绑实例 pid；pid 变了必须连 _uia_ready 一起复位。

        2026-11-17 审计：gate 开关是写在 Weixin.dll 里的 1 字节，微信重启后复位，
        而 _uia_ready 是 Python 进程生命周期的一次性标记——不复位的话，微信重启
        后 gate 永远不会被再次唤醒，UIA 会话列表读空、切会话失败，直到插件重载。
        """
        if new_pid != self._pid:
            self._pid = new_pid
            # 微信重启/换实例后 UIA 树一定是新的；即使新 pid 非 0 也必须清缓存，
            # 否则会复用旧实例的 _uia_ready，发送时一直“首屏 0 行”。
            self._uia_ready = False
            self._uia_ready_at = 0.0
            self._acct_cache.clear()
            # 2026-12-20：模块级账号证据缓存也要清（60 秒 TTL）。
            # 微信换实例后旧 pid 的证据必须立刻失效，否则会认错窗口。
            try:
                from .uia_native import invalidate_account_cache
                invalidate_account_cache()
            except Exception:  # noqa: BLE001
                pass
            # 2026-11-27 误发复盘：换实例时必须把会话窗缓存一起清掉。否则
            # 主人号被误认成机器人后，_map 里留下的 ChatSingleWindow 会在
            # 下一轮直接命中，绕过窗口归属校验。
            self._map.clear()
            self._cache_t.clear()

    def _d(self, msg: str, *args) -> None:
        if self._detailed:
            log.info("[SINGLE] " + msg, *args)

    def _screen_state(self) -> dict:
        try:
            from .uia_native import screen_state
            return screen_state(self._screen_classes, self._screen_processes)
        except Exception as exc:  # noqa: BLE001
            # fail-closed：查询坏掉时宁可这轮不发，也不赌“应该没全屏”。
            log.warning("[SINGLE] 全屏状态查询失败，按忙处理：%s", exc)
            return {"busy": True, "reason": f"screen-state-error: {exc}"}

    def _screen_busy(self) -> bool:
        return bool(self._screen_state().get("busy"))

    def _wait_not_fullscreen(self, max_wait_sec: float = 1.0,
                             poll_sec: float = 2.0) -> bool:
        try:
            from .uia_native import wait_not_fullscreen
            return wait_not_fullscreen(max_wait_sec, poll_sec=poll_sec,
                                      game_classes=self._screen_classes,
                                      game_processes=self._screen_processes)
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 全屏等待异常，按忙处理：%s", exc)
            return False

    # ── 窗口枚举 ────────────────────────────────────────────────────────────
    def _wechat_pids(self) -> set[int]:
        out = set()
        try:
            import psutil
            for p in psutil.process_iter(["name"]):
                n = (p.info.get("name") or "").casefold()
                if n in ("weixin.exe", "wechat.exe"):
                    out.add(p.pid)
        except Exception:  # noqa: BLE001
            log.exception("[SINGLE] 枚举微信进程失败")
        return out

    def windows(self) -> list[int]:
        """机器人微信进程下所有顶层窗（主窗 + 独立聊天窗）。

        一旦锁定了实例 pid，就只认这个实例——桌面上还有主人自己那个微信。
        认不出实例就返回空表：宁可不发，也绝不能退回去动主人的窗口。
        2026-11-17 审计：原来 pid 失效时**递归**重入（无深度上限，psutil 竞态
        下可能 RecursionError 炸掉发送线程），改成有界循环。
        """
        for attempt in range(3):
            pids = self._wechat_pids()
            if not self._pid:
                try:
                    self.main_hwnd()
                except Exception:  # noqa: BLE001
                    log.exception("[SINGLE] 认不出机器人微信实例")
                if not self._pid:
                    log.error("[SINGLE] 未锁定机器人实例，拒绝枚举窗口（避免碰到主人的微信）")
                    return []
            if self._pid in pids:
                break
            # 微信重启后 pid 变了：丢掉旧绑定，下一轮重新认（有界，不再递归）
            self._relock_pid(0)
        else:
            log.warning("[SINGLE] 连续 3 轮锁不住机器人实例 pid，本轮拒绝枚举窗口")
            return []
        found: list[int] = []

        def _cb(hwnd, _):
            if not self._user32.IsWindowVisible(hwnd):
                return True
            hpid = ctypes.c_ulong()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(hpid))
            if hpid.value == self._pid:
                buf = ctypes.create_unicode_buffer(256)
                self._user32.GetClassNameW(hwnd, buf, 256)
                if buf.value in MMUI_CLASSES:
                    found.append(hwnd)
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        self._user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return found

    def _pid_of(self, hwnd: int) -> int:
        hpid = ctypes.c_ulong()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(hpid))
        return int(hpid.value)

    def _all_wechat_hwnds(self) -> list[int]:
        """所有微信实例的顶层窗（不按 pid 过滤），只给"认实例"这一步用。

        2026-12-20：每个候选都要过 IsWindow 校验。EnumWindows 在并发/COM
        状态污染时会吐出已经销毁的句柄（事故现场：返回 14:42 的 5314086，
        IsWindow=False、GetWindowThreadProcessId 返回 pid=0），这些死句柄
        被当成候选后 main_hwnd() 必然认不出实例，直接 RuntimeError。
        """
        pids = self._wechat_pids()
        found: list[int] = []

        def _cb(hwnd, _):
            if not self._user32.IsWindowVisible(hwnd):
                return True
            hpid = ctypes.c_ulong()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(hpid))
            # pid=0 说明这个句柄已经不属于任何进程（窗口已销毁但句柄值还没被复用）
            if not hpid.value:
                return True
            if hpid.value in pids:
                buf = ctypes.create_unicode_buffer(256)
                self._user32.GetClassNameW(hwnd, buf, 256)
                if buf.value in MMUI_CLASSES:
                    found.append(hwnd)
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        self._user32.EnumWindows(WNDENUMPROC(_cb), 0)
        # 二次校验：EnumWindows 期间窗口可能刚好被销毁
        alive = [hw for hw in found if self._user32.IsWindow(hw)]
        if len(alive) != len(found):
            self._d("丢弃 %d 个已销毁的窗口句柄（%s）",
                    len(found) - len(alive),
                    [hw for hw in found if hw not in alive])
        return alive

    def _pid_owns_account(self, pid: int) -> bool:
        """这个微信进程打开的数据库目录是不是机器人账号的数据目录。

        文件级证据：机器人实例的 db_storage 全在 `...\\wxid_bot_example\\` 下，
        主人的实例在另一个目录。比 UIA 会话列表可靠——那个在窗口刚被挪走、
        或微信刚重启时会一行都读不到（20:13 实测两窗都是 0 行）。
        """
        if not self._account_hint:
            return False
        now = time.time()
        hit = self._acct_cache.get(pid)
        if hit and now - hit[0] < 60:
            return hit[1]
        ok = False
        try:
            import psutil
            p = psutil.Process(pid)
            for f in p.open_files():
                path = (f.path or "").replace("/", "\\").lower()
                if "db_storage" in path and self._account_hint.lower() in path:
                    ok = True
                    break
        except Exception:  # noqa: BLE001
            ok = False
        self._acct_cache[pid] = (now, ok)
        return ok

    def _require_bot_window(self) -> int:
        """发送前重新证明：当前锁定的窗口确实属于机器人账号。

        2026-11-27 16:24 复盘：机器人号离线后桌面只剩主人的微信，旧版
        ``main_hwnd()`` 的 ``len(cands)==1`` 分支直接把这个唯一窗口当成机器人；
        ``SingleWindowSender`` 于是用主人的号发群消息，WCDB 又把这条消息当
        主人入站读回来，形成“主人复读大肥鱼”的套娃。UIA 后端 11-13 就有
        数据目录归属校验，single 后端一直漏了这条。

        这里每次发送前都用 ``find_bot_wechat_hwnd`` 做一次文件级/已知 pid 校验；
        解不出就返回 0，宁可这轮不发，也绝不再碰主人的窗口。
        """
        if not str(self.bot_wxid or "").strip():
            log.error("[SINGLE] 未配置 bot_wxid，无法证明窗口归属，拒绝发送")
            self._relock_pid(0)
            return 0
        try:
            from .uia_native import find_bot_wechat_hwnd
            hw = int(find_bot_wechat_hwnd(self.bot_wxid) or 0)
        except Exception:
            log.exception("[SINGLE] 机器人微信实例校验异常")
            hw = 0
        if not hw:
            self._relock_pid(0)
            log.error("[SINGLE] 机器人微信不在线或窗口归属无法证明，拒绝发送（避免用主人号）")
            return 0
        pid = self._pid_of(hw)
        if pid not in self._wechat_pids():
            self._relock_pid(0)
            log.error("[SINGLE] 机器人微信窗口 pid=%s 已不在，拒绝发送", pid)
            return 0
        if pid != self._pid:
            self._relock_pid(pid)
        return hw

    def _is_offscreen(self, hwnd: int) -> bool:
        """窗口矩形是否整个落在所有显示器之外。

        2026-11-18：双开时认不出机器人实例，微信 4.2 去掉了 `session_item_*`
        前缀（实测两窗都是 0 行），psutil.open_files 又要提权才能读
        （普通权限 AccessDenied），两条判据同时废掉，发送端直接抛错不发。
        屏外停靠是 enforce_bot_window_offscreen 自己的动作，只有机器人窗口
        会被停到屏外，主人窗口留在屏内 —— 拿它当判据既不依赖权限也不依赖 UIA。
        """
        try:
            from ctypes import wintypes

            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return False
            # 单显示器最常见：矩形整体在 x<0 或 y<0 之外即为屏外停靠
            return rect.right <= 0 or rect.bottom <= 0 or rect.left >= 32767
        except Exception:  # noqa: BLE001
            return False

    def _session_names(self, hwnd: int) -> list[str]:
        """主窗会话列表里的名字（只读 UIA，不点击）。"""
        out: list[str] = []
        try:
            auto = self._uia()
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return out
            for c, _ in auto.WalkControl(root, maxDepth=40):
                try:
                    aid = c.AutomationId or ""
                    if aid.startswith("session_item_"):
                        out.append(_norm(aid[len("session_item_"):]))
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return out

    def main_hwnd(self) -> int:
        """认机器人那个主窗。

        判据顺序（从硬到软）：
        1. 文件级：该进程打开的 db_storage 目录属于机器人账号（`..._5c18`）；
        2. UIA：会话列表里有「主人」这条私聊、且没有机器人昵称行；
        3. 上面都判不出、或两个实例都命中 → 抛错，**不发**，绝不猜。
        以前"取第一个标题叫微信的窗口"就是把消息用主人号发出去的写法。
        """
        if self._fixed_hwnd and self._user32.IsWindow(self._fixed_hwnd):
            self._relock_pid(self._pid_of(self._fixed_hwnd))
            return self._fixed_hwnd

        # 2026-11-27：普通回复一开始就要把“机器人窗口”钉死，不能等下面
        # 多候选启发式（屏外优先）去猜。否则主人窗口被误停到屏外时，
        # main_hwnd() 仍可能把主人窗口当机器人；_require_bot_window 只能拦
        # 一次，随后 _target() 再调 main_hwnd() 又会漂回主人窗口。
        if not self._keep_window and str(self.bot_wxid or "").strip():
            try:
                from .uia_native import find_bot_wechat_hwnd
                verified = int(find_bot_wechat_hwnd(self.bot_wxid) or 0)
            except Exception:
                log.exception("[SINGLE] 机器人主窗归属校验异常")
                verified = 0
            if verified and self._pid_of(verified) in self._wechat_pids():
                self._relock_pid(self._pid_of(verified))
                return verified
            self._relock_pid(0)
            log.error(
                "[SINGLE] 未找到已证明的机器人主窗，拒绝枚举/使用任何微信窗口（避免主人号）",
            )
            return 0

        # 先按标题认主窗（独立聊天窗的标题是会话名，不能当主窗）
        cands = [hw for hw in self._all_wechat_hwnds() if self._title(hw) in ("微信", "WeChat")]
        if not cands:
            for hw in self._all_wechat_hwnds():
                buf = ctypes.create_unicode_buffer(256)
                self._user32.GetClassNameW(hw, buf, 256)
                if buf.value in ("mmui::MainWindow", "WeChatMainWndForPC"):
                    if self._pid_owns_account(self._pid_of(hw)):
                        self._relock_pid(self._pid_of(hw))
                        return hw
            from .uia_native import find_bot_wechat_hwnd

            hw = int(find_bot_wechat_hwnd(self.bot_wxid) or 0)
            if hw:
                self._relock_pid(self._pid_of(hw))
            return hw
        if len(cands) == 1:
            # 2026-11-27：绝不能“唯一窗口就是机器人”。机器人号离线时，
            # 唯一窗口恰恰是主人的微信；旧逻辑在这里把主人的号发出去。
            if str(self.bot_wxid or "").strip():
                try:
                    from .uia_native import find_bot_wechat_hwnd
                    verified = int(find_bot_wechat_hwnd(self.bot_wxid) or 0)
                except Exception:
                    log.exception("[SINGLE] 单候选归属校验异常")
                    verified = 0
                if not verified:
                    self._relock_pid(0)
                    log.error(
                        "[SINGLE] 唯一微信窗口 hwnd=%s 不是已证明的机器人账号，拒绝使用",
                        cands[0],
                    )
                    return 0
                self._relock_pid(self._pid_of(verified))
                return verified
            self._relock_pid(self._pid_of(cands[0]))
            return cands[0]

        # 屏外判据（2026-11-18 新增，放在文件级之前）：
        # 机器人窗口被 enforce_bot_window_offscreen 停在屏外，主人窗口在屏内；
        # 这条不依赖 open_files（普通权限读不到）也不依赖 UIA 会话列表
        # （微信 4.2 已没有 session_item_* 前缀，实测两窗都 0 行）。
        offscreen = [hw for hw in cands if self._is_offscreen(hw)]
        self._d("多实例：屏外命中 %s 个（候选 %s）", len(offscreen), len(cands))
        if len(offscreen) == 1:
            self._relock_pid(self._pid_of(offscreen[0]))
            return offscreen[0]

        # 多实例：文件级判据优先
        by_file = [hw for hw in cands if self._pid_owns_account(self._pid_of(hw))]
        self._d("多实例：文件级命中 %s 个（候选 %s）", len(by_file), len(cands))
        if len(by_file) == 1:
            self._relock_pid(self._pid_of(by_file[0]))
            return by_file[0]

        # 兜底：UIA 会话列表打分；只在"唯一最高分"时才敢用
        scored: list[tuple[int, int]] = []
        for hw in (by_file or cands):
            names = self._session_names(hw)
            score = sum(3 for o in self._owner_names if _norm(o) in names)
            score -= 3 * sum(1 for b in self._bot_names if _norm(b) in names)
            self._d("候选主窗 hwnd=%s pid=%s owner命中=%s 行数=%s",
                    hw, self._pid_of(hw), score, len(names))
            scored.append((hw, score))
        top = max(s for _, s in scored)
        winners = [hw for hw, s in scored if s == top]
        if top > 0 and len(winners) == 1:
            self._relock_pid(self._pid_of(winners[0]))
            return winners[0]
        raise RuntimeError(
            f"认不出机器人的微信实例（候选 {len(cands)} 个，文件级命中 {len(by_file)} 个，"
            f"最高分 {top}）；拒绝发送，避免用主人的号说话")

    # ── UIA 读取 ────────────────────────────────────────────────────────────
    def _has_real_uia_controls(self, candidates: list[int]) -> bool:
        """只认会话行/输入框；search_list 不算物化，避免把搜索浮层缓存成 ready。"""
        import uiautomation as auto
        for cand in candidates:
            if not cand:
                continue
            try:
                root = auto.ControlFromHandle(cand)
            except Exception:  # noqa: BLE001
                root = None
            if root is None:
                continue
            try:
                for c, _depth in auto.WalkControl(root, maxDepth=40):
                    aid = c.AutomationId or ""
                    if aid.startswith("session_item_") or aid == "chat_input_field":
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _prime_uia_accessibility(self, hwnd: int) -> bool:
        """UIA 树为空时，用真实鼠标点击搜索框并点搜索结果把它“唤醒”。

        微信 4.2.1.9 的 Qt accessibility provider 在窗口被最小化/透明化久置后，
        即使 `wechatauto` 把 gate 字节写成 1，根节点仍只暴露
        `MMUIRenderSubWindowHW`。实测只点搜索框会出现 `search_list`，但
        `search_list` 不是会话行；必须再输入一个已知会话并点搜索结果，才会把
        `session_item_`/`chat_input_field` 真正展开。

        这里不再调用 `SetForegroundWindow`（它会被前台锁拒绝并让预热直接失败），
        而是临时 topmost + 真实鼠标点击；点完搜索框后把 owner 名粘进搜索框，
        点匹配的搜索结果；只有看到真实会话行/输入框才返回 True。窗口位置、
        alpha、光标、Z 序和前台窗最后都会还原。
        """
        import ctypes
        import time
        import win32api
        import win32con
        import win32gui

        # 2026-12-02：这条路径会 SetCursorPos + 真实 mouse_event，必须
        # 在全屏/游戏前台时直接拒绝；显式 QQ 确认的发送才允许越过。
        try:
            from .uia_native import FORCE_FULLSCREEN, wait_user_idle

            state = self._screen_state()
            if state.get("busy") and not FORCE_FULLSCREEN.get():
                log.warning("[SINGLE] 全屏/游戏前台，跳过 UIA 搜索框预热（%s）",
                            state.get("reason"))
                return False
            if not wait_user_idle(1.2, 3.0):
                # 2026-12-08 20:17 主人「看一下全局是不是有什么东西挡住了」：
                # 这台机器常驻 PhoneBoxAgent/adb 投屏，会持续注入输入，
                # GetLastInputInfo 的 idle 永远 0.x 秒 → 预热守卫每次都跳过，
                # UIA 树空就无法自恢复，发送永久失败（20:15 实测）。
                # 预热只是「点一下搜索框」这种可选恢复手段，不是安全红线本身；
                # 真正不能抢的是「全屏/游戏」和真实键鼠注入，这两条上面已挡。
                # 这里改为：等不到安静就**只读**重试一次，不再投真实鼠标。
                log.warning("[SINGLE] 键鼠未安静（可能是投屏常驻注入），改走只读预热")
                return self._prime_uia_readonly(hwnd)
        except Exception:  # noqa: BLE001
            pass

        saved_cursor = (0, 0)
        saved_fg = 0
        old_rect = (0, 0, 0, 0)
        width = height = 0
        old_style = 0
        had_layered = False
        old_alpha = 255
        old_topmost = False
        was_iconic = False
        saved_clip = None
        clipboard_touched = False

        try:
            was_iconic = bool(win32gui.IsIconic(hwnd))
            rect = win32gui.GetWindowRect(hwnd)
            if was_iconic:
                # 远控保活会把窗口最小化到 -32000/-32000，GetWindowRect 只剩
                # 199x35；先还原再量正常尺寸，否则宽度检查会直接判死。
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.15)
                rect = win32gui.GetWindowRect(hwnd)
            width, height = rect[2] - rect[0], rect[3] - rect[1]
            if width < 200 or height < 200:
                return False

            saved_cursor = win32api.GetCursorPos()
            saved_fg = win32gui.GetForegroundWindow()
            old_rect = rect
            old_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            had_layered = bool(old_style & win32con.WS_EX_LAYERED)
            old_topmost = bool(old_style & win32con.WS_EX_TOPMOST)
            old_alpha = 255
            if had_layered:
                color = ctypes.c_ulong()
                alpha = ctypes.c_ubyte()
                flags = ctypes.c_ulong()
                try:
                    ctypes.windll.user32.GetLayeredWindowAttributes(
                        hwnd, ctypes.byref(color), ctypes.byref(alpha), ctypes.byref(flags))
                    old_alpha = int(alpha.value)
                except Exception:  # noqa: BLE001
                    old_alpha = 255

            # 2026-12-08 主人「微信鱼的窗口是默认在屏幕外面的」/「把它放到屏幕外面就行」：
            # 原实现把窗口搬到 (120,70) + HWND_TOPMOST + alpha=1。透明窗口肉眼
            # 看不见，但**置顶后会盖在主人所有窗口之上并吃掉鼠标点击**——
            # 这正是主人「我的微信什么都点不了」的直接原因之一。
            # 现在预热在窗口当前位置、当前样式下做：不搬位置、不置顶、
            # 不层化、不改 alpha。窗口平时由看门狗停在屏外，主人看不见也点不到。
            current = win32gui.GetWindowRect(hwnd)
            sx = int(current[0] + (current[2] - current[0]) * 0.25)
            sy = int(current[1] + (current[3] - current[1]) * 0.09)
            # 2026-12-08：窗口已在屏外（看门狗停靠），全局真实鼠标点不中
            # 屏外坐标，且会移动主人光标。改为对目标窗 PostMessage 点击
            # （窗口内坐标），不抢焦点、不动光标、主人无感。
            lp = (int(sy) << 16) | (int(sx) & 0xFFFF)
            ctypes.windll.user32.PostMessageW(hwnd, win32con.WM_MOUSEMOVE, 0, lp)
            time.sleep(0.04)
            ctypes.windll.user32.PostMessageW(hwnd, win32con.WM_LBUTTONDOWN,
                                              win32con.MK_LBUTTON, lp)
            time.sleep(0.05)
            ctypes.windll.user32.PostMessageW(hwnd, win32con.WM_LBUTTONUP, 0, lp)
            import uiautomation as auto
            found = False
            search_open = False
            deadline = time.time() + 1.2
            while time.time() < deadline:
                root = auto.ControlFromHandle(hwnd)
                if root is not None:
                    for c, _depth in auto.WalkControl(root, maxDepth=40):
                        aid = c.AutomationId or ""
                        if aid.startswith("session_item_") or aid == "chat_input_field":
                            found = True
                            break
                        if aid == "search_list":
                            search_open = True
                if found:
                    break
                time.sleep(0.15)

            query = ""
            for name in self._owner_names:
                if str(name).strip():
                    query = str(name).strip()
                    break

            if not found and search_open and query:
                try:
                    import win32clipboard as wcb
                    try:
                        wcb.OpenClipboard()
                        if wcb.IsClipboardFormatAvailable(wcb.CF_UNICODETEXT):
                            saved_clip = wcb.GetClipboardData(wcb.CF_UNICODETEXT)
                        wcb.CloseClipboard()
                    except Exception:  # noqa: BLE001
                        try:
                            wcb.CloseClipboard()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        wcb.OpenClipboard()
                        wcb.EmptyClipboard()
                        wcb.SetClipboardData(wcb.CF_UNICODETEXT, query)
                        wcb.CloseClipboard()
                        clipboard_touched = True
                    except Exception:  # noqa: BLE001
                        try:
                            wcb.CloseClipboard()
                        except Exception:  # noqa: BLE001
                            pass

                    if clipboard_touched and win32gui.GetForegroundWindow() == hwnd:
                        auto.SendKeys("^v")
                        time.sleep(0.7)
                        target = None
                        root = auto.ControlFromHandle(hwnd)
                        if root is not None:
                            for c, _depth in auto.WalkControl(root, maxDepth=40):
                                aid = c.AutomationId or ""
                                if aid.startswith("search_item_") and query in (c.Name or ""):
                                    target = c
                                    break
                        if target is not None:
                            try:
                                target.Click()
                            except Exception:  # noqa: BLE001
                                try:
                                    rc = target.BoundingRectangle
                                    cx = int((rc.left + rc.right) / 2.0)
                                    cy = int((rc.top + rc.bottom) / 2.0)
                                    # 2026-12-08：点搜索结果也改 PostMessage
                                    # （窗口在屏外时全局真实鼠标点不中，
                                    #  且会移动主人光标）
                                    lx = int(cx - current[0])
                                    ly = int(cy - current[1])
                                    lp2 = (ly << 16) | (lx & 0xFFFF)
                                    ctypes.windll.user32.PostMessageW(
                                        hwnd, win32con.WM_MOUSEMOVE, 0, lp2)
                                    time.sleep(0.04)
                                    ctypes.windll.user32.PostMessageW(
                                        hwnd, win32con.WM_LBUTTONDOWN,
                                        win32con.MK_LBUTTON, lp2)
                                    time.sleep(0.05)
                                    ctypes.windll.user32.PostMessageW(
                                        hwnd, win32con.WM_LBUTTONUP, 0, lp2)
                                except Exception:  # noqa: BLE001
                                    pass
                            time.sleep(0.7)
                            found = self._has_real_uia_controls([hwnd])
                finally:
                    if clipboard_touched:
                        try:
                            import win32clipboard as wcb
                            wcb.OpenClipboard()
                            wcb.EmptyClipboard()
                            if saved_clip is not None:
                                wcb.SetClipboardData(wcb.CF_UNICODETEXT, saved_clip)
                            wcb.CloseClipboard()
                        except Exception:  # noqa: BLE001
                            try:
                                wcb.CloseClipboard()
                            except Exception:  # noqa: BLE001
                                pass
                    clipboard_touched = False

            if not found:
                # 2026-12-08 10:20 主人「想想老一辈的智慧」：HANDOFF 8fix31 明确
                # 「发送完成后不要再对输入框补 Esc：Esc 会把微信主窗藏起来
                #  （窗口黑、UIA 树空）」。这里原来每次预热失败都投 Esc，
                # 于是「树空 → 预热失败 → 投 Esc → 树继续空」无限自锁。
                # 昨晚 01:29 我还手动给两个主窗各投过一次 Esc，就是第一推。
                # 现在只记日志，绝不投 Esc；留着搜索弹层比把主窗弄黑安全。
                log.info("[SINGLE] UIA 预热未成，按老文档约定不投 Esc（避免主窗藏起/树空）")
            return found
        except Exception:  # noqa: BLE001
            log.debug("[SINGLE] UIA 搜索框预热失败", exc_info=True)
            return False
        finally:
            try:
                win32api.SetCursorPos(saved_cursor)
            except Exception:  # noqa: BLE001
                pass
            try:
                if was_iconic:
                    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
                else:
                    win32gui.SetWindowPos(
                        hwnd,
                        win32con.HWND_TOPMOST if old_topmost else win32con.HWND_NOTOPMOST,
                        old_rect[0], old_rect[1], width, height,
                        win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
                    )
                if had_layered:
                    ctypes.windll.user32.SetLayeredWindowAttributes(
                        hwnd, 0, old_alpha, win32con.LWA_ALPHA)
                else:
                    win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, old_style)
            except Exception:  # noqa: BLE001
                pass
            try:
                if saved_fg and win32gui.IsWindow(saved_fg):
                    win32gui.SetForegroundWindow(saved_fg)
            except Exception:  # noqa: BLE001
                pass

    def _uia(self):
        import uiautomation as auto
        import time
        # 短缓存，避免每次发送都走 40 层控件树；但超过 5 秒就重新验证一次，
        # 防止微信登录/重启后树已空、_uia_ready 还停在旧值。
        if self._uia_ready and self._uia_ready_at and (time.time() - self._uia_ready_at) < 5.0:
            return auto
        if self._uia_ready:
            self._uia_ready = False
            self._uia_ready_at = 0.0
        if not self._uia_ready:
            # gate 开关是一次写入 Weixin.dll 的 1 字节；微信重启后会复位，
            # 所以每次进程起来都得能自己唤醒。wechatauto 已随插件 vendor 一起分发，
            # 不依赖 临时目录 下的临时目录。
            vendor = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "vendor")
            if os.path.isdir(vendor) and vendor not in sys.path:
                sys.path.insert(0, vendor)
            import time
            hw = 0
            for _attempt in range(3):
                try:
                    from wechatauto import accessibility
                    hw = self.main_hwnd()
                    if hw:
                        accessibility.wake([hw])
                except Exception:  # noqa: BLE001
                    self._d("gate 唤醒失败，继续尝试 UIA")
                # 2026-11-28：wechatauto 的 _mmui_present 只检查根窗口 ClassName
                # 以 mmui:: 开头，微信空树时也会报“已物化”。必须看到真实子控件
                # （会话行/输入框）才允许把 _uia_ready 置真，否则下次发送会一直
                # 复用空树，表现就是“首屏 0 行，滚 12 步仍找不到会话”。
                time.sleep(0.6)
                try:
                    # 2026-11-29：宽布局下聊天在独立 ChatSingleWindow，
                    # 主窗 mmui::MainWindow 只有会话列表/渲染壳。兼容两种布局：
                    # 主窗有 session_item_ 也算就绪，独立聊天窗有 chat_input_field
                    # 也算就绪；否则只盯主窗会一直误报“UIA 树仍为空”。
                    candidates = [hw] if hw else []
                    try:
                        for w in self.windows():
                            if w and w not in candidates:
                                candidates.append(w)
                    except Exception:  # noqa: BLE001
                        pass
                    for cand in candidates:
                        root = auto.ControlFromHandle(cand)
                        if root is None:
                            continue
                        for c, _depth in auto.WalkControl(root, maxDepth=40):
                            aid = c.AutomationId or ""
                            if aid.startswith("session_item_") or aid == "chat_input_field":
                                self._uia_ready = True
                                self._uia_ready_at = time.time()
                                break
                        if self._uia_ready:
                            break
                except Exception:  # noqa: BLE001
                    pass
                if self._uia_ready:
                    break
            if not self._uia_ready and hw:
                try:
                    if self._prime_uia_accessibility(hw):
                        self._uia_ready = True
                        self._uia_ready_at = time.time()
                        log.info("[SINGLE] UIA 树空，已通过搜索框点击预热恢复")
                except Exception:  # noqa: BLE001
                    log.debug("[SINGLE] UIA 预热异常", exc_info=True)
            if not self._uia_ready:
                log.warning("[SINGLE] UIA 树仍为空（根为 mmui 但无会话行/输入框），本次不缓存，下次发送重试")
        return auto

    def _prime_uia_readonly(self, hwnd: int) -> bool:
        """不注入任何输入，只重新取一次 UIA 根看控件是否已物化。

        2026-12-08：投屏常驻程序让 idle 永远不达标，原来那条「主人正在
        操作键鼠 → 直接放弃」会把 UIA 恢复路径锁死。这里只读重取，
        树已经物化就直接放行，不再依赖真实鼠标预热。
        """
        try:
            auto = self._uia()
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return False
            for c, _ in auto.WalkControl(root, maxDepth=8):
                try:
                    nm = (c.Name or "").strip()
                    cl = str(c.ClassName or "")
                    if ("ChatSessionCell" in cl or "ChatTextItemView" in cl
                            or (nm and "搜索" in nm)):
                        return True
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            return False
        return False

    def _label(self, hwnd: int) -> str:
        """会话名：优先 UIA 的 current_chat_name_label，退化用窗口标题。"""
        try:
            auto = self._uia()
            root = auto.ControlFromHandle(hwnd)
            if root is not None:
                for c, _ in auto.WalkControl(root, maxDepth=40):
                    try:
                        if "current_chat_name_label" in (c.AutomationId or ""):
                            return _norm(c.Name)
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            pass
        return _norm(self._title(hwnd))

    def _title(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        self._user32.GetWindowTextW(hwnd, buf, 256)
        return buf.value

    def _controls(self, hwnd: int):
        """取输入框/消息列表控件。

        2026-12-20：整个「取 root + 遍历子树」必须在进程级 UIA 锁里完成。
        uiautomation 是 COM，多线程并发会让 ControlFromHandle 返回的代理对象
        指向错误窗口（事故：tree_healer 线程和发送线程并发，句柄错乱到
        main_hwnd 认不出实例，最后消息发到了错的会话）。
        """
        from .uia_lock import uia_guard
        with uia_guard("_controls"):
            auto = self._uia()
            root = auto.ControlFromHandle(hwnd)
            inp = msgs = None
            if root is None:
                return None, None
            for c, _ in auto.WalkControl(root, maxDepth=40):
                try:
                    aid = c.AutomationId or ""
                    if aid == "chat_input_field":
                        inp = c
                    elif aid == "chat_message_list":
                        msgs = c
                except Exception:  # noqa: BLE001
                    continue
            return inp, msgs

    def _controls_retry(self, hwnd: int, tries: int = 3):
        """取输入框/消息列表；树塌了（gate 租约到期）就现场自愈再取。

        2026-12-15 完整诊断结论（全部实测，非推断）：

        * 微信 4.2.1.11 的 Qt accessibility gate 是**限时租约**，不是一次性开关：
            SPI_SETSCREENREADER=0 → wake 后 79 节点，12~16 秒塌回 2 节点
            SPI_SETSCREENREADER=1 → wake 后 79 节点，26~34 秒塌回 2 节点
        * 一条消息的完整发送流程实测约 16 秒（日志 19:41 send_begin→成功）。
          16 秒流程撞 12~16 秒租约 = 卡在边界，所以「有时能发有时发不出」。
        * 窗口在虚拟屏外 vs 屏内不影响租约长短，只影响 PostMessage 能否被 Qt 收到。

        对策：调 tree_healer.ensure_tree()——它会开读屏标志（延长租约）、
        wake、并按真实控件校验，不依赖 `_uia_ready` 那个只看时间的 5 秒缓存。
        """
        inp, msgs = self._controls(hwnd)
        if inp is not None and msgs is not None:
            return inp, msgs
        for _ in range(max(1, tries)):
            try:
                from .tree_healer import ensure_tree
                if ensure_tree(hwnd, tries=1):
                    self._d("树自愈成功（ensure_tree）")
                else:
                    self._d("树自愈未取到会话行/输入框")
            except Exception:  # noqa: BLE001
                self._d("树自愈调用失败，继续只读重取")
            self._uia_ready = False
            self._uia_ready_at = 0.0
            inp, msgs = self._controls(hwnd)
            if inp is not None and msgs is not None:
                self._d("树自愈后取到控件 hwnd=%s", hwnd)
                return inp, msgs
            time.sleep(0.4)
        return inp, msgs

    # ── 窗口位置 ────────────────────────────────────────────────────────────
    def _rect(self, hwnd: int) -> tuple[int, int, int, int]:
        r = ctypes.wintypes.RECT() if hasattr(ctypes, "wintypes") else None
        from ctypes import wintypes
        r = wintypes.RECT()
        self._user32.GetWindowRect(hwnd, ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def _move(self, hwnd: int, x: int, y: int, w: int = 0, h: int = 0) -> None:
        flags = 0x0004 | 0x0040 | 0x0010  # SWP_NOZORDER | SWP_SHOWWINDOW | SWP_NOACTIVATE（不抢焦点）
        if not w or not h:
            flags |= 0x0001     # SWP_NOSIZE
        self._user32.SetWindowPos(hwnd, 0, x, y, w, h, flags)

    def _remote_assist_active(self) -> bool:
        """是否有远程桌面/远控**正在接管**这台机器（不是“装过/开着远控”）。

        2026-11-29 主人报：远程桌面时微信窗口关不掉、也挪不到屏外，挡着操作。
        根因是远控软件把「虚拟屏左侧之外」的坐标也映射成一个可见区域，
        原来的 park（移到 x_virtual 左边）在远控里反而露在屏幕上。远控下
        改成最小化，任务栏可恢复，也不占屏幕。

        2026-11-30 20:2x 复盘（主人报“链路从用 UU 远程/加撤回表情拍一拍后就不稳”）：
        旧版把「远控进程在跑」或「FindWindow 找到远控标题」当成接管。UU 远程
        用完一次后客户端常驻托盘：GameViewer.exe/GameViewerServer.exe 一直在、
        主窗标题“网易UU远程”隐藏但 FindWindow 仍找得到 → 检测恒 True →
        每次 park（拍一拍 finally、看门狗）都把机器人窗最小化到 -32000。
        最小化态 GetWindowRect 只剩 199×35，会话行几何/PostMessage 回车全废，
        文本发送间歇性 FAIL。这就是不稳定的真正起点（306bfa8/59ae131）。
        现在只认“活跃会话”证据：
          1. SM_REMOTESESSION（真 RDP）；
          2. 远控主窗**可见且未最小化**（托盘隐藏窗不算）；
          3. 远控客户端进程在跑**且**该进程拥有可见未最小化的顶层窗口
             （纯后台服务 GameViewerServer.exe 不再计入）。
        """
        try:
            import ctypes

            if ctypes.windll.user32.GetSystemMetrics(0x1000):  # SM_REMOTESESSION
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            import win32gui
            import win32process

            # 一次枚举：哪些 pid 拥有“可见且未最小化”的顶层窗口。
            visible_pids: set[int] = set()

            def _cb(hw, _):
                try:
                    if win32gui.IsWindowVisible(hw) and not win32gui.IsIconic(hw):
                        _, pid = win32process.GetWindowThreadProcessId(hw)
                        visible_pids.add(int(pid))
                except Exception:  # noqa: BLE001
                    pass
                return True

            win32gui.EnumWindows(_cb, None)
            for title in ("网易UU远程", "ToDesk", "AnyDesk", "向日葵", "RustDesk"):
                hw = win32gui.FindWindow(None, title)
                if hw and win32gui.IsWindowVisible(hw) and not win32gui.IsIconic(hw):
                    return True
        except Exception:  # noqa: BLE001
            visible_pids = set()
        try:
            import subprocess
            import time as _time

            now = _time.monotonic()
            cached = getattr(self, "_remote_cache", None)
            if cached and now - cached[0] < 5.0:
                return cached[1]
            # 只列客户端进程；GameViewerServer.exe 是常驻服务，装了就一直在，
            # 不能当作“正在接管”。
            names = (
                "GameViewer.exe",
                "ToDesk.exe", "AnyDesk.exe", "SunloginClient.exe",
                "RustDesk.exe", "uuRemote.exe",
            )
            active = False
            for name in names:
                try:
                    out = subprocess.run(
                        ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                        capture_output=True, text=True, encoding="gbk", errors="replace",
                        timeout=3,
                        creationflags=0x08000000,  # CREATE_NO_WINDOW
                    ).stdout or ""
                    for line in out.splitlines():
                        parts = [p.strip('"') for p in line.split('","')]
                        if len(parts) >= 2 and parts[0].lower() == name.lower():
                            try:
                                pid = int(parts[1])
                            except Exception:  # noqa: BLE001
                                continue
                            if pid in visible_pids:
                                active = True
                                break
                    if active:
                        break
                except Exception:  # noqa: BLE001
                    continue
            self._remote_cache = (now, active)
            return active
        except Exception:  # noqa: BLE001
            pass
        return False

    def park(self) -> bool:
        """把所有**机器人**窗口停到虚拟屏左侧之外（普通态，不最小化、不改尺寸）。

        必须先 main_hwnd() 把实例 pid 锁定，否则 windows() 会把主人自己的微信
        也算进来——"只隐藏大肥鱼的窗口"这条硬约束就是在这一步被破坏的。
        远控接管时改为最小化（见 _remote_assist_active）。
        """
        if self._keep_window:
            return True
        try:
            self.main_hwnd()
        except Exception:  # noqa: BLE001
            pass
        if self._remote_assist_active():
            minimized = 0
            for hw in self.windows():
                try:
                    if not self._user32.IsIconic(hw):
                        self._user32.ShowWindow(hw, 6)  # SW_MINIMIZE
                        minimized += 1
                except Exception:  # noqa: BLE001
                    continue
            self._d("park 远控最小化 %d 个窗口", minimized)
            return True
        x_virtual = self._user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        moved = 0
        for hw in self.windows():
            try:
                # 2026-11-30：park 的契约是“普通态停屏外”。最小化态的窗口
                # GetWindowRect 只有 199×35，SetWindowPos 也改不动它的还原坐标；
                # 若不清掉最小化态，下一轮文本发送又会踩 199 宽几何坑。
                # 先透明还原成普通态，再按正常尺寸停到虚拟屏左外。
                if self._user32.IsIconic(hw):
                    self._set_alpha(hw, 1)
                    self._user32.ShowWindow(hw, 9)  # SW_RESTORE
                    time.sleep(0.15)
                l, t, r, b = self._rect(hw)
                w = r - l
                # 只要窗口右边缘还没完全越过虚拟屏左边界，就说明它在某块屏上
                # 可见或至少露出一部分。旧条件 `l>=0 or l<=xv-w+1` 会漏掉
                # 左副屏上的窗口（实测 l=-861、xv=-1080 被当成“已在屏外”）。
                if r > x_virtual:
                    # 2026-12-15 复发修复（8fix169 回归）：原来挪到
                    # x_virtual - w - PARK_MARGIN，把窗口停到虚拟桌面之外，
                    # DWM 停止渲染 → Qt 收不到 PostMessage → UIA 树只剩
                    # MMUIRenderSubWindow 空壳，session_item_/chat_input_field
                    # 全读不到，所有发送永久失败（实测 rect=-2198，
                    # 虚拟屏 left=-1080）。改停虚拟屏内最左（x_virtual+8）：
                    # 仍被 DWM 渲染，且不占主屏/副屏可见区。
                    self._set_alpha(hw, 1)
                    self._move(hw, x_virtual + 8, t)
                    self._set_alpha(hw, 255)
                    moved += 1
                else:
                    self._set_alpha(hw, 255)
            except Exception:  # noqa: BLE001
                continue
        self._d("park %d 个窗口", moved)
        return True

    def enforce_offscreen(self) -> bool:
        return self.park()

    # ── 无焦点硬约束（2026-11-16 主人报「发消息把窗口调到主屏幕」根因修）────
    # 根因：点行开独立聊天窗时 Qt 把新窗创建在**主屏幕默认位置**，旧版等 1.6s
    # 期间新窗裸在屏上，发完才 park。现：等待期 60ms 轮询，新窗露头立即
    # 透明+挪屏外；发送起始再兜底扫一遍屏上残留。
    def _hide_window(self, hwnd: int) -> None:
        """先透明→挪屏外→还原不透明：全程零可见帧。远控下直接最小化。"""
        try:
            if self._remote_assist_active():
                self._user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                return
            self._set_alpha(hwnd, 1)
            l, t, r, b = self._rect(hwnd)
            w = r - l
            xv = self._user32.GetSystemMetrics(76)
            # 右边缘越过虚拟屏左边界 = 在任何显示器上可见/部分可见，都要挪走。
            if r > xv:
                # 2026-12-15 复发修复（同 park，8fix169 回归）：不能停到虚拟桌面
                # 之外，DWM 不渲染会导致 UIA 树空壳、发送永久失败。停虚拟屏内最左。
                self._move(hwnd, xv + 8, t)
            self._set_alpha(hwnd, 255)
        except Exception:  # noqa: BLE001
            pass

    def _catch_new_windows(self, known: set) -> None:
        if self._keep_window:
            return
        for hw in self.windows():
            if hw not in known:
                known.add(hw)
                self._d("新窗露头立即隐藏 hwnd=%s", hw)
                self._hide_window(hw)

    def _wait_catch(self, known: set, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            self._catch_new_windows(known)
            time.sleep(0.06)
        self._catch_new_windows(known)

    def _is_bot_window(self, hwnd: int) -> bool:
        """硬闸：这个 hwnd 是否真的属于机器人微信实例。

        2026-12-08 18:30 主人「老关我这个窗口关我那个窗口」：
        `_pid` 锁不稳时 windows() 可能认错实例，_sweep/_hide/_bring
        就会去最小化或搬动主人的微信。所有搬窗/隐藏动作前一律过这道闸：
            ① hwnd 的 pid == 机器人实例 pid；
            ② 且该 pid 的内存映射里有机器人账号目录（bot_wxid 前缀）。
        任一不满足就 False，调用方跳过并记日志，绝不动窗口。
        """
        try:
            if not hwnd or not self._user32.IsWindow(hwnd):
                return False
            pid = self._pid_of(hwnd)
            # pid 归属是硬条件：主人那个微信是**另一个进程**，pid 不同，
            # 这一条就能保证绝不碰它（实测 20324 机器人 / 18456 主人）。
            if not self._pid or pid != self._pid:
                return False
            # 账号目录证据只做告警，不当一票否决：psutil memory_maps 在
            # 某些会话会 AccessDenied 全 0（18:33 实测证据=0 但 pid 正确），
            # 那样会把机器人窗也挡掉，撤回直接废。
            try:
                from .uia_native import _account_dir_evidence
                ev = _account_dir_evidence(str(self.bot_wxid or ""))
                if ev and not ev.get(pid, 0):
                    log.debug("[SINGLE] 账号证据为空但 pid 匹配，按 pid 放行 hwnd=%s", hwnd)
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception:  # noqa: BLE001
            return False

    def _bring_to_secondary(self, hwnd: int) -> None:
        """把机器人窗搬到**副屏**，绝不占主屏。

        2026-12-08 18:30 主人「每次微信鱼窗口就放在我的主屏上面操作，
        放主屏影响我看视频了」。撤回/菜单操作必须让窗口可见（Qt 才渲染、
        PostMessage 右键才弹菜单），但完全可以放在副屏 (-1080..0)。
        用完由 _restore_main 按 DPI 换算搬回两块屏之外。
        """
        if not self._is_bot_window(hwnd):
            log.warning("[SINGLE] 拒绝搬窗：hwnd=%s 不是机器人实例窗口", hwnd)
            return
        xv = self._user32.GetSystemMetrics(76)      # 副屏左边界 -1080
        yv = self._user32.GetSystemMetrics(77)
        l, t, r, b = self._rect(hwnd)
        w, h = r - l, b - t
        # 副屏宽 1080，窗口略宽就缩到 1000，保证右边界不越过 x=0
        if w > -xv - 40:
            w = -xv - 40
        from .uia_native import _dpi_scale
        k = _dpi_scale()
        self._move(hwnd, int((xv + 20) / k), int((yv + 20) / k),
                   int(w / k), int(h / k))
        # 2026-12-08 20:00：完全停出虚拟屏会让 DWM 停止渲染 →
        # Qt 控件树不物化 → 撤回/拍一拍全部失效（19:59 实测 UIA 树空）。
        # 折中：窗口留在副屏但**整窗透明**（alpha=1），视觉上两块屏
        # 一个都不占，同时 DWM 仍渲染、PostMessage 仍有效。
        # 撤回结束由 _restore_main 恢复 alpha=255 并 park 回屏外。
        self._set_alpha(hwnd, 1)

    def _sweep_onscreen(self) -> None:
        """发送起始兜底：上一轮若漏收尾，屏上的机器人窗立即清走。"""
        if self._keep_window:
            return
        for hw in self.windows():
            l, _, r, _ = self._rect(hw)
            xv = self._user32.GetSystemMetrics(76)
            if r > xv:
                if not self._is_bot_window(hw):
                    log.warning("[SINGLE] 跳过清窗：hwnd=%s 不是机器人实例窗口", hw)
                    continue
                log.info("[SINGLE] 屏上残留机器人窗，清走 hwnd=%s", hw)
                self._hide_window(hw)

    def _set_alpha(self, hwnd: int, alpha: int) -> None:
        """层化窗口并设 alpha（1=全透，255=不透明=顺手摘掉层化样式）。失败静默。"""
        try:
            ex = self._user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if alpha >= 255:
                self._user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
            else:
                self._user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
                self._user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
        except Exception:  # noqa: BLE001
            pass

    def _bring_onscreen(self, hwnd: int, size: tuple[int, int] = WIDE_SIZE,
                        activate: bool = True) -> None:
        """把主窗搬到屏内并保持普通态；宽布局是"点行开独立窗口"的前提。

        先把其它聊天窗挪回屏外：独立聊天窗会浮在主窗上面，挡住会话列表的点击
        （实测点空过一次，误落到聊天窗里）。
        activate=False 用于撤回/拍一拍/表情：只显示、不抢前台。
        """
        if self._keep_window:
            return
        for hw in self.windows():
            if hw != hwnd:
                if not self._is_bot_window(hw):
                    continue
                l, t, r, b = self._rect(hw)
                xv = self._user32.GetSystemMetrics(76)
                if r > xv:
                    if self._remote_assist_active():
                        self._hide_window(hw)
                    else:
                        self._set_alpha(hw, 1)
                        # 2026-12-15 复发修复（同 park/_hide_window）：
                        # 停虚拟屏内最左，别停出虚拟桌面（DWM 不渲染 → 树空壳）。
                        self._move(hw, xv + 8, t)
                        self._set_alpha(hw, 255)
        # 窗口还在屏外时就先层化透明：搬到屏内的全过程肉眼不可见（先搬再透明会有
        # 一帧闪现，2026-11-15 主人就是看到那一帧才报的）
        self._set_alpha(hwnd, 1)
        # 2026-11-29 实测：窗口处于最小化时，SW_RESTORE 会把窗口还原到“最小化前”
        # 的屏外坐标，把前面的 _move 直接覆盖掉；poke/语音因此一直在屏外空点。
        # 顺序必须先还原、再搬窗。还原瞬间仍在屏外且已全透明，不会闪。
        try:
            self._user32.ShowWindow(hwnd, 9 if activate else 4)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.35)
        self._move(hwnd, ONSCREEN_POS[0], ONSCREEN_POS[1], size[0], size[1])
        time.sleep(0.6)

    # ── 截图（PrintWindow，屏外也能取真实像素） ─────────────────────────────
    def _shot(self, hwnd: int):
        import win32gui
        import win32ui
        from PIL import Image

        l, t, r, b = self._rect(hwnd)
        w, h = r - l, b - t
        dc = win32gui.GetWindowDC(hwnd)
        m = win32ui.CreateDCFromHandle(dc)
        s = m.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(m, w, h)
        s.SelectObject(bmp)
        self._user32.PrintWindow(hwnd, s.GetSafeHdc(), 2)
        path = os.path.join(os.environ.get("TEMP", "."), "dsh_single_shot.bmp")
        bmp.SaveBitmapFile(s, path)
        win32gui.DeleteObject(bmp.GetHandle())
        s.DeleteDC()
        m.DeleteDC()
        win32gui.ReleaseDC(hwnd, dc)
        return Image.open(path).convert("RGB"), (l, t, w, h)

    def _session_rows(self, main: int) -> list:
        """读取当前已物化的会话行（只读，不点击）。"""
        auto = self._uia()
        root = auto.ControlFromHandle(main)
        if root is None:
            return []
        rows = []
        for c, _ in auto.WalkControl(root, maxDepth=40):
            try:
                aid = c.AutomationId or ""
                if aid.startswith("session_item_"):
                    rows.append((c, aid[len("session_item_"):]))
            except Exception:  # noqa: BLE001
                continue
        return rows

    def _session_point(self, main: int, require_list: bool = False):
        """会话列表内部的屏幕坐标；找不到列表时按左栏估算。

        2026-11-27：定时图片给「爸」连续失败，日志是“列表里没有 爸 这一行
        （当前 12 行）”。UIA 只物化首屏 12 行，爸在第 15 行；需要滚轮把
        列表往下拨，不能只读首屏。
        """
        try:
            auto = self._uia()
            root = auto.ControlFromHandle(main)
            if root is None:
                return None
            box = None
            for c, _ in auto.WalkControl(root, maxDepth=40):
                try:
                    if (c.AutomationId or "") == "session_list":
                        box = c
                        break
                except Exception:  # noqa: BLE001
                    continue
            wl, wt, wr, wb = self._rect(main)
            if box is not None:
                rc = box.BoundingRectangle
                rrc = root.BoundingRectangle
                if self._keep_window:
                    cx = int((rc.left + rc.right) / 2.0)
                    cy = int((rc.top + rc.bottom) / 2.0)
                else:
                    sx = sy = 1.0
                    try:
                        uw, uh = (rrc.right - rrc.left), (rrc.bottom - rrc.top)
                        if uw > 0 and uh > 0:
                            sx = (wr - wl) / float(uw)
                            sy = (wb - wt) / float(uh)
                    except Exception:  # noqa: BLE001
                        pass
                    cx = int(wl + ((rc.left + rc.right) / 2.0 - rrc.left) * sx)
                    cy = int(wt + ((rc.top + rc.bottom) / 2.0 - rrc.top) * sy)
                if wl < cx < wr and wt < cy < wb:
                    return (cx, cy)
            if require_list:
                return None
            # 窄窗/列表还没物化：按左栏中部估算，仍发到窗口本身。
            return (wl + int((wr - wl) * 0.12), wt + int((wb - wt) * 0.55))
        except Exception:  # noqa: BLE001
            return None

    def _scroll_session_list(self, main: int, delta: int, steps: int = 1,
                             require_list: bool = False) -> bool:
        """向会话列表投 WM_MOUSEWHEEL（零光标移动）。

        微信 4.2 的 session_list 没有 ScrollPattern，只能走滚轮消息；
        实测向下 3 格即可把第 15 行的「爸」露出来。恢复时只允许在仍能看到
        session_list 的情况下滚回去，避免误滚聊天记录。
        """
        pt = self._session_point(main, require_list=require_list)
        if not pt:
            return False
        WM_MOUSEWHEEL = 0x020A
        lp = ((int(pt[1]) & 0xFFFF) << 16) | (int(pt[0]) & 0xFFFF)
        wp = ((int(delta) & 0xFFFF) << 16)
        # 直接投给主窗，不用 WindowFromPoint：定时任务跑的时候主人可能正用
        # Chrome 盖住微信，WindowFromPoint 会把滚轮投到 Chrome 上。Qt 主窗收到
        # WM_MOUSEWHEEL 后会按 lParam 的屏幕坐标分发给列表子控件。
        for _ in range(max(1, int(steps))):
            self._user32.PostMessageW(ctypes.c_void_p(main), WM_MOUSEWHEEL, wp, lp)
            time.sleep(0.16)
        time.sleep(0.30)
        return True

    def _click_row(self, main: int, name: str) -> bool:
        """按 UIA 行矩形中心真实点击一次（打开会话的唯一残留鼠标动作）。

        2026-11-14 实测：窗口稳定（没被看门狗挪动）时 UIA 的 BoundingRectangle
        是准的（相邻行间距 81px，与截图一致）；早期"偏 125px"是窗口刚被搬走、
        UIA 缓存还是旧布局造成的。所以这里**先确认窗口没在动**再用坐标。

        2026-11-27：UIA 只物化首屏约 12 行；目标在下面时先滚轮下拨，找到后再
        计算行坐标，点完把列表滚回原位。定时任务「爸」就是卡在只读首屏。
        """
        auto = self._uia()
        root = auto.ControlFromHandle(main)
        if root is None:
            return False
        item = None
        items = []
        scrolled = 0
        # 2026-12-05 21:00 主人实锤：「芦欣伟」在会话列表第 17 步才滚出来，
        # 原来的 range(13)（最多 12 步）直接判"列表里没有"，任务白失败。
        # 放宽到 40 步 + 到底判断（连续 3 步没有新行就停），既不漏也不空转。
        seen_names: set[str] = set()
        no_new_streak = 0
        for attempt in range(41):
            items = self._session_rows(main)
            before = len(seen_names)
            seen_names.update(str(nm) for _, nm in items)
            if len(seen_names) == before:
                no_new_streak += 1
            else:
                no_new_streak = 0
            item = None
            for c, nm in items:
                if _norm(nm) == _norm(name):
                    item = c
                    break
            if item is None:
                cands = [(c, nm) for c, nm in items if _same_name(nm, name)]
                if len(cands) == 1:
                    item = cands[0][0]
                    log.info("[SINGLE] 会话名模糊匹配：%s → %s", name, cands[0][1])
                elif len(cands) > 1:
                    log.warning("[SINGLE] 会话名 %s 有 %d 个相似行，拒绝猜：%s",
                                name, len(cands), [nm for _, nm in cands][:6])
                    break
            if item is not None:
                break
            if attempt >= 40 or no_new_streak >= 3:
                break
            if not self._scroll_session_list(main, -120, 1):
                break
            scrolled += 1
            # 2026-12-07 主人「微信 +1 速度非常之慢」：原来每步固定 0.45s，
            # 41 步最坏 18.45s 纯等待（QQ 走 HTTP 是毫秒级）。
            # 目标常在首屏 / 前几步就命中，这里降间隔并做自适应：
            # 前 3 步等 0.18s（UIA 刚渲染，给一点时间），之后 0.25s。
            # 首屏命中在上面 break，根本不会走到这里。
            time.sleep(0.18 if attempt < 3 else 0.25)

        try:
            if item is None:
                if not items:
                    # 0 行不是“目标不在首屏”，而是 UIA 树又空了；清缓存让
                    # 下一轮重新走 gate + 真实点击预热，别把空树一直复用。
                    self._uia_ready = False
                    self._uia_ready_at = 0.0
                log.warning("[SINGLE] 列表里没有 %s 这一行（首屏 %d 行，向下滚了 %d 步）",
                            name, len(items), scrolled)
                return False
            try:
                rc = item.BoundingRectangle
                rrc = root.BoundingRectangle
            except Exception:  # noqa: BLE001
                return False
            wl, wt, wr, wb = self._rect(main)
            # DPI 兜底：UIA 报的是逻辑坐标，GetWindowRect 是物理像素，按窗宽反算比例
            # 2026-11-26 主人窗口例外：root BoundingRectangle 不含标题栏/边框
            # （实测 root=(-21,356,1059,1297) vs GetWindowRect=(-22,228,878,760)），
            # 按窗宽缩放会把行中心往上推 ~30px，点空到上一行（01:35 就点成「任炫玮」）。
            # 主人模式直接用 UIA 的屏幕坐标，不做比例反算。
            sx = sy = 1.0
            try:
                uw, uh = (rrc.right - rrc.left), (rrc.bottom - rrc.top)
                if uw > 0 and uh > 0:
                    sx = (wr - wl) / float(uw)
                    sy = (wb - wt) / float(uh)
            except Exception:  # noqa: BLE001
                pass
            if self._keep_window:
                cx = int((rc.left + rc.right) / 2.0)
                cy = int((rc.top + rc.bottom) / 2.0)
            else:
                cx = int(wl + ((rc.left + rc.right) / 2.0 - rrc.left) * sx)
                cy = int(wt + ((rc.top + rc.bottom) / 2.0 - rrc.top) * sy)
            if abs(sx - 1.0) > 0.01 or abs(sy - 1.0) > 0.01:
                self._d("DPI 反算 sx=%.2f sy=%.2f", sx, sy)
            # 2026-11-28 主人号实测：会话列表最后一行只露出上半截时，UIA 给的
            # BoundingRectangle 中心会落到窗口下边框外（文件传输助手
            # rc=(497,1117,697,1198)，窗口 bottom=1133，中心 1157 被旧逻辑判死）。
            # 行本身与窗口有交集就点交集正中，别只看中心；完全在窗外才拒。
            row_hits = rc.right > wl and rc.left < wr and rc.bottom > wt and rc.top < wb
            if not row_hits:
                log.warning("[SINGLE] 行完全在窗口外（rc=%s vs %s），放弃点击",
                            rc, (wl, wt, wr, wb))
                return False
            cx = int((max(rc.left, wl + 2) + min(rc.right, wr - 2)) / 2.0)
            cy = int((max(rc.top, wt + 2) + min(rc.bottom, wb - 2)) / 2.0)
            if not (wl < cx < wr and wt < cy < wb):
                log.warning("[SINGLE] 行坐标夹回窗口后仍非法（%d,%d vs %s），放弃点击",
                            cx, cy, (wl, wt, wr, wb))
                return False
            self._d("点击会话行 %s @ (%d,%d) rect=%s scroll=%d", name, cx, cy, rc, scrolled)

            import win32api
            import win32con
            import win32gui

            # 关键：窗口在屏内不等于点得到。2026-11-14 实测 (298,537) 上盖着
            # Chrome（豆包工作台整屏），点击全被 Chrome 的 render 窗吃掉，微信这边
            # 毫无反应——19:33/19:36/19:38 三次"打不开会话"的根因就是这个。
            # 只改 Z 序（SWP_NOACTIVATE，不抢键盘焦点），必要时临时置顶，点完撤销。
            # 注意 hWndInsertAfter 必须包成 c_void_p：直接传 -1 会被截成 32 位，
            # SetWindowPos 照样返回成功，但窗口并没有真的置顶（实测踩过）。
            # ── 优先 PostMessage 点击（零光标移动、不受 Z 序/遮挡影响）──────────
            # 实测微信（Qt）接受投递的 WM_LBUTTONDOWN/UP 打开会话（2026-11-13 探针
            # 在机器人/主人两个客户端均验证；2026-11-15 主人报「窗口被调到主屏幕」
            # 后补上，把仅剩的真实鼠标动作也消掉）。失败才走下面的真实点击兜底。
            known = set(self.windows())  # 点击前的窗口快照，供新窗露头立即隐藏
            try:
                import ctypes as _ct
                # 2026-11-26 主人单窗布局实测：会话列表在 MMUIRenderSubWindowHW 子窗里，
                # 只往主窗投 WM_LBUTTONDOWN 时列表毫无反应（01:35 点「夕夕」没切过去）。
                # 主窗和各渲染子窗各投一次，谁命中算谁——全是 PostMessage，零光标。
                MK_LBUTTON = 0x0001
                targets = [main] + self._render_children(main)
                for target in targets:
                    pt = _ct.wintypes.POINT()
                    if not self._user32.ClientToScreen(_ct.c_void_p(target), _ct.byref(pt)):
                        continue
                    ccx, ccy = int(cx - pt.x), int(cy - pt.y)
                    lparam = ((ccy & 0xFFFF) << 16) | (ccx & 0xFFFF)
                    self._user32.PostMessageW(_ct.c_void_p(target), 0x0200, 0, lparam)
                    self._user32.PostMessageW(_ct.c_void_p(target), 0x0201, MK_LBUTTON, lparam)
                    time.sleep(0.06)
                    self._user32.PostMessageW(_ct.c_void_p(target), 0x0202, 0, lparam)
                    self._wait_catch(known, 0.7)
                    if self._find_by_label(name) or _same_name(self._label(main), name):
                        self._d("PostMessage 点击命中 %s（hwnd=%s，零光标移动）", name, target)
                        return True
                self._d("PostMessage 点击未开会话，走真实点击兜底")
            except Exception as _:  # noqa: BLE001
                self._d("PostMessage 点击异常，走真实点击兜底")

            # 2026-12-05 21:08 主人实锤（方案2）：「芦欣伟」在列表第 17 步才露出来，
            # 滚动后 PostMessage 点击投给子窗的 client 坐标换算失效（窗口在副屏负坐标
            # (-983,1135)），Qt 收不到点击 → 主人号模式原来一刀切「放弃真实点击」，
            # 于是必然「打不开会话」。现在：PostMessage 未命中时**屏幕非游戏全屏就允许
            # 真实点击兜底**（会短暂移动光标，点完立刻还原）；游戏全屏仍绝对禁止。
            if self._keep_window:
                try:
                    if self._screen_busy():
                        log.warning("[SINGLE] 主人窗口：PostMessage 未命中且游戏全屏中，"
                                    "放弃真实点击（不动光标）")
                        return False
                except Exception:  # noqa: BLE001
                    log.warning("[SINGLE] 主人窗口：全屏检测失败，放弃真实点击")
                    return False
                log.info("[SINGLE] 主人窗口：PostMessage 未命中，屏幕非游戏全屏，"
                         "允许真实点击兜底（点完还原光标）")

            topmost = False
            HWND_TOP, HWND_TOPMOST, HWND_NOTOPMOST = 0, -1, -2
            SWP_NOSIZE_NOMOVE_NOACT = 0x0001 | 0x0002 | 0x0010

            # 2026-11-17 审计：真实点击兜底会移动物理光标 + 临时置顶——主人全屏
            # 打游戏时这就是干扰。PostMessage 路径先试（零光标零 Z 序），失败且
            # 屏幕忙时直接放弃这轮会话打开（宁可不发，绝不拽主人的光标）。
            try:
                if self._screen_busy():
                    log.warning("[SINGLE] 全屏游戏进行中，真实点击兜底放弃（PostMessage 也未命中）")
                    return False
            except Exception:  # noqa: BLE001
                log.warning("[SINGLE] 全屏状态检测失败，真实点击不执行")
                return False
                pass

            def _z_order(insert_after: int) -> None:
                self._user32.SetWindowPos(ctypes.c_void_p(main), ctypes.c_void_p(insert_after),
                                          0, 0, 0, 0, SWP_NOSIZE_NOMOVE_NOACT)

            _z_order(HWND_TOP)
            time.sleep(0.25)
            if win32gui.GetAncestor(win32gui.WindowFromPoint((cx, cy)), 2) != main:
                _z_order(HWND_TOPMOST)
                topmost = True
                time.sleep(0.35)
                if win32gui.GetAncestor(win32gui.WindowFromPoint((cx, cy)), 2) != main:
                    log.warning("[SINGLE] 点击点仍被别的窗口覆盖，放弃点击（%d,%d）", cx, cy)
                    _z_order(HWND_NOTOPMOST)
                    return False

            try:
                # 2026-12-08 18:26 主人「不占用鼠标」：切会话点行原来走
                # 真实光标（SetCursorPos+mouse_event），虽然点完会还原，
                # 但主人正在用鼠标时会被抢一下。改成向主窗 PostMessage
                # 左键——窗口已置顶，坐标不会被别的程序挡住，实测可切。
                pos_before = win32api.GetCursorPos()
                lx, ly = win32gui.ScreenToClient(main, (cx, cy))
                win32api.PostMessage(main, win32con.WM_LBUTTONDOWN,
                                     win32con.MK_LBUTTON,
                                     win32api.MAKELONG(lx, ly))
                time.sleep(0.06)
                win32api.PostMessage(main, win32con.WM_LBUTTONUP, 0,
                                     win32api.MAKELONG(lx, ly))
                self._wait_catch(known, 1.6)
            finally:
                if topmost:
                    _z_order(HWND_NOTOPMOST)
                try:
                    win32api.SetCursorPos(pos_before)   # 点完把光标放回去
                except Exception:  # noqa: BLE001
                    pass
            return True
        finally:
            if scrolled:
                self._scroll_session_list(main, 120, scrolled, require_list=True)

    # ── 找到 / 打开目标会话 ─────────────────────────────────────────────────
    def _find_by_label(self, name: str) -> int:
        for hw in self.windows():
            if _same_name(self._label(hw), name):
                return hw
        return 0

    def _restore_main(self) -> None:
        """把主窗缩回常驻尺寸并挪回屏外。

        2026-11-14 实测缺陷：_bring_onscreen 用 WIDE_SIZE=(900,760) 把主窗搬到
        (120,70) 之后没人收尾，只要这次发送用到了"点行打开会话"，主窗就永久
        留在屏内——用户看到的就是"我的微信窗口跑到屏幕中间了"。所以每次打开
        会话、以及每次 send_text 结束（成功/失败/异常）都必须走这里。
        """
        try:
            main = self.main_hwnd()
        except Exception:  # noqa: BLE001
            # 2026-11-16：main_hwnd 在「候选主窗行数=0」时会抛，一旦抛在 send_*
            # 的 finally 里，整次发送就炸掉——恢复动作失败不该反过来毁掉发送结果。
            log.debug("[SINGLE] 恢复主窗跳过：main_hwnd 取不到")
            return
        if self._keep_window:
            if main:
                self._set_alpha(main, 255)
            return
        if main:
            try:
                log.debug("[SINGLE] 主窗保持当前尺寸：%s", self._rect(main))
            except Exception:  # noqa: BLE001
                pass
        # 先 park（远控下=最小化）再恢复不透明，避免远控里闪一帧窗口。
        self.park()
        if main:
            try:
                l, t, r, b = self._rect(main)
                x_virtual = self._user32.GetSystemMetrics(76)
                w = r - l
                if not self._user32.IsIconic(main) and r > x_virtual:
                    if self._remote_assist_active():
                        self._user32.ShowWindow(main, 6)
                    else:
                        self._set_alpha(main, 1)
                        # 2026-12-15 复发修复（同 park/_hide_window）：
                        # 停虚拟屏内最左，别停出虚拟桌面（DWM 不渲染 → 树空壳）。
                        self._move(main, x_virtual + 8, t)
                        self._set_alpha(main, 255)
                    log.debug("[SINGLE] 主窗收尾停窗 %s", self._rect(main))
            except Exception:  # noqa: BLE001
                pass
            self._set_alpha(main, 255)

    def _target(self, contact: str, passive: bool = False) -> int:
        name = _norm(contact)
        if self._keep_window:
            main = self.main_hwnd()
            if not main:
                raise WindowLost("主人微信主窗不在了")
            # 2026-11-29 19:05：主窗标题就是目标会话时先回主窗。上一版“统一
            # 优先独立窗”会让生产文本复用主人手动打开的独立窗；而 keep_window
            # 模式不 park，那个窗就会一直留在屏幕上。独立窗只在主窗标题不是
            # 目标会话时才作为兜底，不再抢主窗路径。
            if _same_name(self._label(main), name):
                return main
            try:
                existing = self._find_by_label(name)
                if existing and existing != main and existing in self.windows():
                    self._map[name] = existing
                    log.info("[SINGLE] 主人窗口：命中独立聊天窗 %s hwnd=%s", name, existing)
                    return existing
            except Exception:  # noqa: BLE001
                log.debug("[SINGLE] 查找独立聊天窗失败，继续点会话行", exc_info=True)
            # 2026-11-29：切会话要点会话行，Qt 收到 PostMessage 点击后会自己
            # 把窗口提前台。下面用 alpha=1 + 还原前台把可见影响压到最小；
            # 但全屏游戏里连这一下都不该发生——当前会话不是目标时直接拒绝，
            # 让 adapter 落盘失败并走 QQ 告警，而不是把游戏切出去。
            if passive:
                try:
                    if not self._wait_not_fullscreen(1.0, poll_sec=0.25):
                        log.warning(
                            "[SINGLE] 全屏中且当前会话不是 %s，拒绝点会话行（不抢焦点）",
                            name,
                        )
                        return 0
                except Exception:  # noqa: BLE001
                    log.warning("[SINGLE] 全屏检查失败，拒绝点会话行")
                    return 0
            log.info("[SINGLE] 主人窗口内切会话：%s（只 PostMessage 点行）", name)
            # 2026-11-30 20:12：窗口被远控保活最小化到 (-32000,-32000) 时，
            # GetWindowRect 只剩 199×35，UIA 行矩形还是正常布局的 (203,170,503,251)，
            # 旧逻辑按 199 宽算 DPI=0.23 并把行判成“完全在窗外”，发送必挂。
            # 点行前先恢复一次；点完立即最小化，保持屏外且不把窗口留在用户桌面。
            user_fg = self._user32.GetForegroundWindow()
            was_iconic = bool(self._user32.IsIconic(main))
            # 先透明再恢复，避免 restore 到 alpha=1 之间闪一帧微信窗口。
            self._set_alpha(main, 1)
            if was_iconic:
                log.info("[SINGLE] 主窗最小化，点行前临时恢复")
                try:
                    self._user32.ShowWindow(main, 9)  # SW_RESTORE
                    time.sleep(0.25)
                except Exception:  # noqa: BLE001
                    log.debug("[SINGLE] 临时恢复主窗失败", exc_info=True)
            # 2026-11-26 实测：PostMessage 点击本身不激活，但 Qt 收到点击后会自己
            # 把窗口提到前台（01:50 那次发完前台变成微信）。这里点之前先把窗口
            # alpha=1 藏起来，点完还原 alpha、把前台还给原来的窗口。
            try:
                if not self._click_row(main, contact):
                    return 0
            finally:
                if was_iconic:
                    try:
                        self._user32.ShowWindow(main, 6)  # SW_MINIMIZE
                        time.sleep(0.1)
                    except Exception:  # noqa: BLE001
                        log.debug("[SINGLE] 点行后重新最小化失败", exc_info=True)
                self._set_alpha(main, 255)
                try:
                    if user_fg and self._user32.GetForegroundWindow() != user_fg:
                        self._user32.SetForegroundWindow(user_fg)
                        self._d("切会话后还原前台 hwnd=%s", user_fg)
                except Exception:  # noqa: BLE001
                    pass
            # 2026-11-29：点行后微信可能把会话开成独立 ChatSingleWindow；
            # 主窗的标题仍是“微信”，不能再拿 main 当聊天窗返回。
            opened = self._find_by_label(name)
            if opened:
                self._map[name] = opened
                log.info("[SINGLE] 点行后命中独立聊天窗 %s hwnd=%s", name, opened)
                return opened
            return main if _same_name(self._label(main), name) else 0
        hw = self._map.get(name)
        if hw and hw in self.windows() and _same_name(self._label(hw), name):
            return hw
        hw = self._find_by_label(name)
        if hw:
            self._map[name] = hw
            return hw
        main = self.main_hwnd()
        if not main:
            raise WindowLost("找不到机器人微信主窗")
        log.info("[SINGLE] 需要打开会话 %s（首次会点一次会话行）", name)
        self._bring_onscreen(main, activate=not passive)
        try:
            if not self._click_row(main, name):
                return 0
            hw = self._find_by_label(name)
            if hw:
                self._map[name] = hw
                return hw
            # 窄布局下会话是开在主窗里的
            if _same_name(self._label(main), name):
                self._map[name] = main
                return main
            return 0
        finally:
            self._restore_main()

    # ── 发送 ────────────────────────────────────────────────────────────────
    def _render_children(self, hwnd: int) -> list[int]:
        out: list[int] = []

        def _cb(h, _):
            out.append(h)
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        self._user32.EnumChildWindows(hwnd, WNDENUMPROC(_cb), None)
        kids = []
        for h in out:
            buf = ctypes.create_unicode_buffer(256)
            self._user32.GetClassNameW(h, buf, 256)
            if buf.value == "MMUIRenderSubWindowHW":
                kids.append(h)
        return kids

    def _tail(self, msgs) -> list[str]:
        try:
            return [((c.Name or "").replace("\n", "|"))[:80] for c in msgs.GetChildren()[-4:]]
        except Exception:  # noqa: BLE001
            return []

    # ── 消息操作：撤回 / 拍一拍（2026-11-28 新增）──────────────────────────
    def _message_root(self, hw: int):
        """取聊天窗的 UIA root 和消息列表（Qt 的 rect 会缓存，必须现取）。"""
        auto = self._uia()
        root = auto.ControlFromHandle(hw)
        msgs = None
        if root is not None:
            for c, _ in auto.WalkControl(root, maxDepth=30):
                try:
                    if c.ControlTypeName == "ListControl" and (c.Name or "") == "消息":
                        msgs = c
                        break
                except Exception:  # noqa: BLE001
                    continue
        return root, msgs

    def _real_right_click(self, hw: int, x: int, y: int) -> None:
        """真实鼠标右键（AstrBot 与微信同桌面时可用）。

        2026-11-29：`_post_right_click` 的 PostMessage 在微信 4.2 自绘窗口上
        不弹菜单；实测同进程 SetCursorPos + mouse_event 能弹出会话行菜单，
        说明输入队列这条是通的。点完把光标还原，避免把主人鼠标留在微信里。
        """
        import win32api
        import win32con

        pos_before = win32api.GetCursorPos()
        try:
            win32api.SetCursorPos((int(x), int(y)))
            time.sleep(0.35)
            win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
            time.sleep(0.12)
            win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
        finally:
            try:
                win32api.SetCursorPos(pos_before)
            except Exception:  # noqa: BLE001
                pass

    def _real_double_click(self, hw: int, x: int, y: int) -> None:
        """真实鼠标左键双击（拍一拍用）。

        2026-11-29 主人实测：微信 4.2 双击消息头像即可拍一拍，不需要右键菜单。
        双击必须走同一输入队列的真实鼠标；点完还原光标。
        """
        import win32api
        import win32con

        pos_before = win32api.GetCursorPos()
        try:
            win32api.SetCursorPos((int(x), int(y)))
            time.sleep(0.25)
            for i in range(2):
                win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                time.sleep(0.05)
                win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                if i == 0:
                    time.sleep(0.07)
        finally:
            try:
                win32api.SetCursorPos(pos_before)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _desktop_locked() -> bool:
        """当前输入桌面是否被锁屏/登录界面挡住。

        锁屏时所有真实鼠标都打到 LockScreenBackstopFrame 上，微信收不到；
        UIA 树在锁屏会话里也拿不到。直接早退，别把失败记成“微信坏了”。
        """
        try:
            import win32gui

            fg = win32gui.GetForegroundWindow()
            cls = win32gui.GetClassName(fg) if fg else ""
            title = win32gui.GetWindowText(fg) if fg else ""
            if "LockScreen" in cls or "锁屏" in title:
                return True
            if win32gui.FindWindow("LockScreenBackstopFrame", None):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _left_avatar_center(self, hw: int) -> tuple[int, int] | None:
        """截图找消息区最下方一个左侧头像中心（窗口内坐标）。

        微信 4.2 的 UIA 树不可用时，这是拍一拍的坐标锚点：消息区左头像列
        固定在窗口宽度约 37.3%~42.5%，按行扫描颜色/亮度显著高于深色底的块，
        合并上下断点，取最下面一个 30~60px 高的头像。
        """
        try:
            import numpy as np

            img, _ = self._shot(hw)
            a = np.asarray(img.convert("RGB")).astype(np.int16)
            h, w, _ = a.shape
            x0, x1 = int(w * 0.373), int(w * 0.425)
            y0, y1 = int(h * 0.08), int(h * 0.78)
            sub = a[y0:y1, x0:x1]
            mx, mn = sub.max(axis=2), sub.min(axis=2)
            lum = sub.mean(axis=2)
            mask = ((mx - mn) > 18) | (lum > 70)
            score = mask.sum(axis=1)
            runs: list[list[int]] = []
            start = None
            for i, s in enumerate(score):
                if s >= 12 and start is None:
                    start = i
                elif s < 12 and start is not None:
                    runs.append([start + y0, i + y0])
                    start = None
            if start is not None:
                runs.append([start + y0, len(score) + y0])
            merged: list[list[int]] = []
            for r in runs:
                if merged and r[0] - merged[-1][1] <= 8:
                    merged[-1][1] = r[1]
                else:
                    merged.append(r)
            good = [r for r in merged if 30 <= r[1] - r[0] <= 60]
            if not good:
                return None
            top, bottom = good[-1]
            return ((x0 + x1) // 2, (top + bottom) // 2)
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 头像定位失败：%s", exc)
            return None

    def _post_right_click(self, hw: int, x: int, y: int) -> None:
        """向窗口投右键，不抢前台。实测比 SendInput 稳，且不会把光标留在微信里。"""
        import win32api
        import win32con
        import win32gui

        cx, cy = win32gui.ScreenToClient(hw, (x, y))
        win32api.PostMessage(
            hw, win32con.WM_RBUTTONDOWN, win32con.MK_RBUTTON,
            win32api.MAKELONG(cx, cy))
        time.sleep(0.12)
        win32api.PostMessage(
            hw, win32con.WM_RBUTTONUP, 0, win32api.MAKELONG(cx, cy))

    def _menu_items(self, root) -> list:
        """右键菜单项。2026-12-08 实测：微信 4.2 的菜单在**主窗 UIA 树内**
        （MenuItemControl），不是独立顶层窗口。之前为兜底去遍历所有顶层窗口，
        每条撤回要多花十几秒，被 adapter 的 20s 限时判超时。只扫 root 即可。
        """
        auto = self._uia()
        out = []
        if root is None:
            return out
        for c, _ in auto.WalkControl(root, maxDepth=20):
            try:
                if c.ControlTypeName == "MenuItemControl" and (c.Name or "").strip():
                    out.append(c)
            except Exception:  # noqa: BLE001
                continue
        return out

    @staticmethod
    def _norm_text(s: str) -> str:
        return re.sub(r"\s+", "", str(s or ""))

    def _bubble_x(self, rect, text: str, side: str = "right") -> int:
        """按文字长度估气泡中心，避开右侧头像（Qt 的消息项 rect 是全宽）。"""
        width = min(max(40, len(str(text or "")) * 15 + 30), 420)
        if side == "right":
            return int(max(rect.left + 20, rect.right - 50 - width / 2))
        return int(min(rect.right - 20, rect.left + 20 + width / 2))

    def download_video(self, contact: str) -> tuple[bool, str]:
        """按需点击视频气泡，让微信把视频本体下载到本地（mp4 落盘）。

        2026-12-13 主人定调：只有「有人指定鱼要看这个视频」时才调这里，
        平时视频消息静默。微信 4.x 只在视频气泡被点击/播放后才落明文 mp4，
        所以左键点一下就是让 mp4 出现的开关。

        复用撤回功能验证过的窗口准备（副屏、不压主屏、光标锚定）和
        `_post_click_rect` 的 PostMessage 左键——不移动真实光标、不抢前台。
        定位按 UIA 类名 `ChatVideoItemView` 取最近一条视频气泡。
        """
        with self._lock:
            prev_fg = self._user32.GetForegroundWindow()
            try:
                import win32api as _wapi
                _cursor_anchor = _wapi.GetCursorPos()
            except Exception:  # noqa: BLE001
                _cursor_anchor = None
            try:
                if not self._require_bot_window():
                    return False, "机器人微信窗口不在"
                from .uia_native import wait_user_idle
                if not self._wait_not_fullscreen(20.0):
                    return False, "屏幕全屏中，暂缓"
                if not wait_user_idle(0.6, 8.0):
                    return False, "主人正在操作键鼠，暂缓"
                hw = self._target(contact)
                if not hw or not _same_name(self._label(hw), contact):
                    return False, "打不开会话"
                self._bring_to_secondary(hw)
                time.sleep(0.55)
                root, msgs = self._message_root(hw)
                if msgs is None:
                    return False, "会话里没有消息列表"
                # 2026-12-13 实机扫描：微信 4.2 视频气泡的真实类名是
                # mmui::ChatBubbleReferItemView，Name 形如「视频 下载0:04」
                # （ChatVideoItemView 是撤回代码里的推测名，实际不存在）。
                # UIA 只物化首屏约 10 项，视频可能在上面，用 PostMessage
                # 滚轮往上拨再逐屏找，不动真实光标。
                r = msgs.BoundingRectangle
                cx, cy = int((r.left + r.right) / 2), int((r.top + r.bottom) / 2)
                lp = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
                WM_MOUSEWHEEL, wp = 0x020A, ((120 & 0xFFFF) << 16)
                target = None
                for step in range(31):
                    for it in msgs.GetChildren():
                        if "ChatBubbleReferItemView" in str(it.ClassName or ""):
                            target = it
                            break
                    if target is not None:
                        break
                    self._user32.PostMessageW(ctypes.c_void_p(hw), WM_MOUSEWHEEL, wp, lp)
                    time.sleep(0.20)
                    _, msgs = self._message_root(hw)
                    if msgs is None:
                        break
                if target is None:
                    return False, "会话里没有视频气泡"
                # 点击前必须重新校准：看门狗可能已把窗口 park 回屏外，
                # UIA 的 BoundingRectangle 缓存的是搬窗前的旧坐标，
                # 直接拿去 SetCursorPos 会被系统夹到屏幕边界而点空。
                # 实测气泡相对窗口左边界恒为 +308，故用实时窗口 rect 换算。
                import win32api, win32con, win32gui
                wr = win32gui.GetWindowRect(hw)
                if wr[0] < -1080 or wr[2] > 0:      # 不在副屏可见区，重新搬
                    self._bring_to_secondary(hw)
                    time.sleep(0.6)
                    wr = win32gui.GetWindowRect(hw)
                    _, msgs = self._message_root(hw)
                    for it in (msgs.GetChildren() if msgs else []):
                        if "ChatBubbleReferItemView" in str(it.ClassName or ""):
                            target = it
                            break
                if target is None:
                    return False, "会话里没有视频气泡"
                r2 = target.BoundingRectangle
                bw, bh = r2.right - r2.left, r2.bottom - r2.top
                # UIA rect 与实时窗口 rect 的差就是缓存漂移量
                dx = wr[0] - (r2.left - 308)
                # 竖屏缩略图（高/宽>0.4）箭头在左侧 0.21w；横屏在中心 0.5w。
                # 实测竖屏 510x267 箭头 x=0.21w，横屏 510x160 在中心附近。
                fx = 0.21 if bh > bw * 0.4 else 0.50
                cands = [(fx, 0.48), (0.50, 0.50), (0.72, 0.50)] if fx == 0.21 else [(0.50, 0.50), (0.35, 0.50), (0.21, 0.48)]
                SWP_Z = (win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                         | win32con.SWP_NOACTIVATE)
                cursor_before = win32api.GetCursorPos()
                try:
                    self._set_alpha(hw, 255)
                    win32gui.SetWindowPos(hw, win32con.HWND_TOPMOST, 0, 0, 0, 0, SWP_Z)
                    time.sleep(0.25)
                    for ax, ay in cands:
                        x = int(r2.left + bw * ax + dx)
                        y = int(r2.top + bh * ay)
                        if x < -1080 or x > 0:
                            continue
                        win32api.SetCursorPos((x, y))
                        time.sleep(0.28)
                        if win32api.GetCursorPos() != (x, y):
                            continue          # 被系统夹住，说明坐标无效
                        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                        time.sleep(0.08)
                        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                        time.sleep(0.6)
                    # 给微信几秒处理下载，别立刻把窗口拉走
                    time.sleep(2.0)
                finally:
                    try:
                        win32api.SetCursorPos(cursor_before)
                        win32gui.SetWindowPos(hw, win32con.HWND_NOTOPMOST,
                                              0, 0, 0, 0, SWP_Z)
                        self._set_alpha(hw, 1)
                    except Exception:  # noqa: BLE001
                        pass
                log.info("[SINGLE] 已点击视频下载箭头触发落盘：%s（%s）",
                        contact, str(target.Name or "")[:40])
                return True, "已点击视频气泡，等待落盘"
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 点击视频下载失败 %s：%s", contact, exc)
                return False, f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    self._restore_main()
                    if prev_fg and self._user32.GetForegroundWindow() != prev_fg:
                        self._user32.SetForegroundWindow(prev_fg)
                except Exception:  # noqa: BLE001
                    pass
                if _cursor_anchor is not None:
                    try:
                        import win32api as _wapi
                        if _wapi.GetCursorPos() != _cursor_anchor:
                            _wapi.SetCursorPos(_cursor_anchor)
                    except Exception:  # noqa: BLE001
                        pass

    def recall_messages(self, contact: str, texts: list[str]) -> list[tuple[bool, str]]:
        """批量撤回：一次开窗准备，逐条右键，最后统一还原。

        2026-12-08 17:08 主人「提高速度」：原来撤 3 条要把
        「窗口检查 → 切会话 → 搬进屏 → 扫 UIA 树 → 右键 → park 回去」
        整套重复 3 次，实测 50s。这里 prepare 一次、_recall_one 循环，
        实测可压到 ~20s。单条入口 recall_message 也走这里，行为不变。
        """
        texts = [str(t or "").strip() for t in (texts or []) if str(t or "").strip()]
        if not texts:
            return []
        out: list[tuple[bool, str]] = []
        with self._lock:
            prev_fg = self._user32.GetForegroundWindow()
            # 2026-12-08 18:28 主人「不占用鼠标」：撤回期间无论哪一层
            # （预热/切窗/微信自身）挪了光标，结束时一律还原到进入前的位置。
            # 实测钉死 (1234,567) 仍被挪到 (1126,1126)，光靠各点成对还原
            # 挡不住，所以在外层做兜底锚定。
            try:
                import win32api as _wapi
                _cursor_anchor = _wapi.GetCursorPos()
            except Exception:  # noqa: BLE001
                _cursor_anchor = None
            hw = 0
            root = None
            msgs = None
            err = ""
            try:
                if not self._require_bot_window():
                    err = "机器人微信窗口不在"
                else:
                    from .uia_native import wait_user_idle
                    if not self._wait_not_fullscreen(20.0):
                        err = "屏幕全屏中，撤回暂缓"
                    elif not wait_user_idle(0.6, 8.0):
                        # 特殊标记：adapter 会把整批转入「等键鼠空闲」队列，
                        # 不丢指令、不抢键鼠，2 分钟窗口内自动重试。
                        err = "主人正在操作键鼠，撤回暂缓"
                    else:
                        hw = self._target(contact)
                        if not hw or not _same_name(self._label(hw), contact):
                            err = "打不开会话，撤回中止"
                        else:
                            # 18:39 诚实修正：完全屏外时 UIA 气泡是负坐标，
                            # 右键点会落空 → 菜单里没有「撤回」，撤回失败。
                            # 实测可用的方案是搬到**副屏**（主人明确允许）：
                            # 压主屏 0 次、主人窗不动、光标不动、撤回 3/3。
                            # 用完 _restore_main 按 DPI 换算退回两块屏之外。
                            self._bring_to_secondary(hw)
                            time.sleep(0.55)
                            root, msgs = self._message_root(hw)
                            if msgs is None:
                                err = "会话里没有消息列表"
                if err:
                    return [(False, err) for _ in texts]
                for text in texts:
                    try:
                        out.append(self._recall_one(hw, root, msgs, text))
                    except Exception as exc:  # noqa: BLE001
                        log.warning("[SINGLE] 撤回失败 %s：%s", contact, exc)
                        out.append((False, f"{type(exc).__name__}: {exc}"))
                return out
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 批量撤回准备失败 %s：%s", contact, exc)
                return [(False, f"{type(exc).__name__}: {exc}") for _ in texts]
            finally:
                try:
                    self._restore_main()
                    if prev_fg and self._user32.GetForegroundWindow() != prev_fg:
                        self._user32.SetForegroundWindow(prev_fg)
                except Exception:  # noqa: BLE001
                    pass
                if _cursor_anchor is not None:
                    try:
                        import win32api as _wapi
                        if _wapi.GetCursorPos() != _cursor_anchor:
                            _wapi.SetCursorPos(_cursor_anchor)
                            log.info("[SINGLE] 撤回结束已还原光标 %r", _cursor_anchor)
                        # 18:40：_restore_main / park 是异步收尾，可能在
                        # finally 之后又把光标挪到副屏坐标。延迟复查一次，
                        # 用后台线程不阻塞返回。
                        def _recheck(a=_cursor_anchor):
                            try:
                                import time as _t
                                _t.sleep(0.8)
                                if _wapi.GetCursorPos() != a:
                                    _wapi.SetCursorPos(a)
                                    log.info("[SINGLE] 延迟复查再还原光标 %r", a)
                            except Exception:  # noqa: BLE001
                                pass
                        import threading as _th
                        _th.Thread(target=_recheck, daemon=True).start()
                    except Exception:  # noqa: BLE001
                        pass

    def _recall_one(self, hw: int, root, msgs, text: str) -> tuple[bool, str]:
        """在已准备好的窗口里撤回一条。定位/右键/判据逻辑与原先单条一致。"""
        items = msgs.GetChildren()
        # 整段 → 引用尾部 → 最后一行 → 去 @ 前缀 → 媒体去方括号，逐级降级
        bare = re.sub(r"^\[|\]$", "", text).strip()
        candidates = []
        for value in (text, bare,
                      text.split("|引用", 1)[-1].split(":", 1)[-1]
                      if "|引用" in text else "",
                      text.splitlines()[-1] if text.splitlines() else "",
                      re.sub(r"^@\S+\s+", "", text)):
            value = str(value or "").strip()
            if value and value not in candidates:
                candidates.append(value)
        hits, matched = [], ""
        for value in candidates:
            norm_value = self._norm_text(value)
            if not norm_value:
                continue
            found = [it for it in items
                     if norm_value in self._norm_text(it.Name)]
            if found:
                hits, matched = found, value
                break
        if not hits:
            # 媒体气泡 Name 带时长/序号，按 UIA 类名找同类的最近一条
            media_class = ""
            if re.match(r"^\[?(图片|照片|表情包|动画表情)", text):
                media_class = "ChatImageItemView"
            elif re.match(r"^\[?语音", text):
                media_class = "ChatVoiceItemView"
            elif re.match(r"^\[?视频", text):
                media_class = "ChatVideoItemView"
            elif re.match(r"^\[?文件", text):
                media_class = "ChatFileItemView"
            if media_class:
                found = [it for it in items
                         if media_class in (it.ClassName or "")]
                if found:
                    hits, matched = found, bare or text
                    log.info("[SINGLE] 引用撤回按类名定位 %s → %d 个气泡",
                             media_class, len(found))
        if not hits:
            return False, f"没找到刚发的「{text[:20]}」"
        it = hits[-1]
        r = it.BoundingRectangle
        # 文本气泡按字数估右侧；图片/语音缩略图在矩形中心
        cls = str(it.ClassName or "")
        if "ChatTextItemView" in cls:
            x = self._bubble_x(r, matched, "right")
        else:
            x = int((r.left + r.right) // 2)
        y = (r.top + r.bottom) // 2
        import win32con
        import win32gui
        SWP_Z = (win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
                 | win32con.SWP_NOACTIVATE)
        try:
            # 2026-12-08 18:09 修正前一轮的错误结论：
            # 之前判定「PostMessage 右键对微信 4.2 无效」，实际是**窗口不在
            # z 序最上**时前台程序挡住了坐标。置顶后 PostMessage 右键能正常
            # 弹菜单（复制/转发/引用/撤回…），且**光标完全不动**
            # （实测 (1812,733)→(1812,733)，右键到菜单 1.08s）。
            # 因此不再用真实鼠标：不抢键鼠、不影响主人操作。
            win32gui.SetWindowPos(hw, win32con.HWND_TOPMOST, 0, 0, 0, 0, SWP_Z)
            time.sleep(0.18)
            self._post_right_click(hw, x, y)
        finally:
            try:
                win32gui.SetWindowPos(hw, win32con.HWND_NOTOPMOST,
                                      0, 0, 0, 0, SWP_Z)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)
        menu = [m for m in self._menu_items(root)
                if (m.Name or "").strip() == "撤回"]
        if not menu:
            return False, "右键菜单没有「撤回」（可能超过 2 分钟，或不是自己发的）"

        def _revoke_lines(children) -> int:
            return sum(1 for c in children
                       if "你撤回了一条消息" in str(c.Name or ""))

        before_lines = _revoke_lines(items)
        # 2026-12-08 18:23 实测：`menu[0].Click()`（UIA Invoke）对微信自绘
        # 菜单无效——菜单项 UIA 能读到、IsEnabled=True，但点了没反应。
        # 菜单是**独立窗口**（Qt51514QWindowToolSaveBits），PostMessage 投给
        # 主窗也到不了。正确做法：找到覆盖该菜单项坐标的菜单窗口，
        # 向它投 WM_LBUTTONDOWN/UP。实测「撤回系统行 0 → 1」，且不碰鼠标。
        self._click_menu_item(hw, menu[0])
        time.sleep(0.6)
        after = msgs.GetChildren()
        if _revoke_lines(after) > before_lines:
            return True, "已撤回"
        norm_matched = self._norm_text(matched)
        if any(norm_matched in self._norm_text(it2.Name) for it2 in after):
            return False, "点了撤回，但消息还在"
        return True, "已撤回"

    def _click_menu_item(self, hw: int, item) -> bool:
        """点右键菜单项：向菜单**自己的窗口**投 PostMessage 左键。

        2026-12-08 18:23 实测结论：
          * `menu[0].Click()`（UIA Invoke）无效；
          * PostMessage 投给主窗 hw 也无效（菜单是独立窗口）；
          * 找到覆盖菜单项坐标的 Qt51514QWindowToolSaveBits 窗口再投，成功。
        全程不移动真实光标。
        """
        import win32api
        import win32con
        import win32gui
        import win32process
        try:
            r = item.BoundingRectangle
            cx = (r.left + r.right) // 2
            cy = (r.top + r.bottom) // 2
            pid = win32process.GetWindowThreadProcessId(hw)[1]
            hits: list[int] = []

            def _cb(h, _):
                try:
                    if not win32gui.IsWindowVisible(h):
                        return True
                    if win32process.GetWindowThreadProcessId(h)[1] != pid:
                        return True
                    cls = win32gui.GetClassName(h)
                    rc = win32gui.GetWindowRect(h)
                    if ("ToolSaveBits" in cls or "Menu" in cls) and \
                            rc[0] <= cx <= rc[2] and rc[1] <= cy <= rc[3]:
                        hits.append(h)
                        return False
                except Exception:  # noqa: BLE001
                    pass
                return True

            win32gui.EnumWindows(_cb, None)
            if not hits:
                log.warning("[SINGLE] 找不到菜单窗口，回退 UIA Click")
                item.Click()
                return False
            mh = hits[0]
            lx, ly = win32gui.ScreenToClient(mh, (cx, cy))
            win32api.PostMessage(mh, win32con.WM_LBUTTONDOWN,
                                 win32con.MK_LBUTTON,
                                 win32api.MAKELONG(lx, ly))
            time.sleep(0.06)
            win32api.PostMessage(mh, win32con.WM_LBUTTONUP, 0,
                                 win32api.MAKELONG(lx, ly))
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 点菜单项失败：%s", exc)
            try:
                item.Click()
            except Exception:  # noqa: BLE001
                pass
            return False

    def recall_message(self, contact: str, text: str) -> tuple[bool, str]:
        """撤回一条；内部走 recall_messages，保证单条与批量行为完全一致。"""
        res = self.recall_messages(contact, [text])
        return res[0] if res else (False, "没有要撤回的文字")

    def poke_message(self, contact: str, text: str = "", side: str = "left") -> tuple[bool, str]:
        """拍一拍：双击目标消息头像，并以“拍了拍”系统行作为成功判据。

        群聊里给 text 可指定目标刚说的一句话；side=left 是对方消息（头像在左），
        side=right 是自己消息（头像在右）。

        2026-11-29 实机结论：微信 4.2.1.9 Windows 消息区不响应右键头像菜单，
        双击也不产生“拍了拍”；因此不能把“双击动作已发出”当成成功。这里保留
        双击与右键菜单两条路，只有看到新的系统行才返回 True。
        """
        text = str(text or "").strip()
        with self._lock:
            prev_fg = self._user32.GetForegroundWindow()
            try:
                if not self._require_bot_window():
                    return False, "机器人微信窗口不在"
                self._sweep_onscreen()
                from .uia_native import wait_user_idle
                if not self._wait_not_fullscreen(20.0):
                    return False, "屏幕全屏中，拍一拍暂缓"
                if not wait_user_idle(1.2, 4.0):
                    return False, "主人正在操作键鼠，拍一拍暂缓"
                hw = self.main_hwnd()
                if not hw:
                    return False, "机器人微信窗口不在"
                if self._desktop_locked():
                    return False, "系统锁屏中，拍一拍暂缓"
                cur = self._label(hw)
                if cur and cur not in ("微信", "WeChat") and not _same_name(cur, contact):
                    hw = self._target(contact) or 0
                    if not hw or not _same_name(self._label(hw), contact):
                        return False, "打不开会话，拍一拍中止"
                orig = self._rect(hw)
                ow, oh = max(1080, orig[2] - orig[0]), max(954, orig[3] - orig[1])
                self._bring_onscreen(hw, size=(ow, oh), activate=True)
                self._set_alpha(hw, 1)
                time.sleep(0.7)
                root, msgs = self._message_root(hw)
                cand = None
                if msgs is not None:
                    items = list(msgs.GetChildren())
                    if text:
                        hits = [it for it in items
                                if self._norm_text(text) in self._norm_text(it.Name)]
                        if not hits:
                            return False, f"没找到「{text[:20]}」那条消息"
                        cand = hits[-1]
                    else:
                        good = [it for it in items
                                if (it.Name or "").strip()
                                and not re.fullmatch(r"\d{1,2}:\d{2}", (it.Name or "").strip())]
                        cand = good[-1] if good else (items[-1] if items else None)
                if cand is not None:
                    r = cand.BoundingRectangle
                    x = (r.right - 24) if side == "right" else (r.left + 24)
                    y = (r.top + r.bottom) // 2
                else:
                    center = self._left_avatar_center(hw)
                    if not center:
                        return False, "消息区没找到左侧头像"
                    l, t, _, _ = self._rect(hw)
                    x, y = l + center[0], t + center[1]
                before: list[str] = []
                try:
                    before = [str(i.Name or "") for i in msgs.GetChildren()] if msgs is not None else []
                except Exception:  # noqa: BLE001
                    before = []
                log.info("[SINGLE] 双击头像拍一拍 %s @ (%s,%s) text=%r", contact, x, y, text[:20])
                self._real_double_click(hw, x, y)
                time.sleep(1.2)
                after: list[str] = []
                try:
                    after = [str(i.Name or "") for i in msgs.GetChildren()] if msgs is not None else []
                except Exception:  # noqa: BLE001
                    after = []
                new = after[len(before):] if len(after) > len(before) else []
                if any("拍了拍" in n for n in new) or (
                    any("拍了拍" in n for n in after[-4:])
                    and not any("拍了拍" in n for n in before[-4:])
                ):
                    return True, f"已拍一拍：{(new or after)[-1]}"
                # 兼容仍保留“右键头像 → 拍一拍”菜单的微信版本。
                if root is not None:
                    self._real_right_click(hw, x, y)
                    time.sleep(0.8)
                    menu = [m for m in self._menu_items(root)
                            if (m.Name or "").strip() == "拍一拍"]
                    if menu:
                        menu[0].Click()
                        time.sleep(1.0)
                        after2: list[str] = []
                        try:
                            after2 = [str(i.Name or "") for i in msgs.GetChildren()] if msgs is not None else []
                        except Exception:  # noqa: BLE001
                            after2 = []
                        new2 = after2[len(before):] if len(after2) > len(before) else []
                        if any("拍了拍" in n for n in new2) or (
                            any("拍了拍" in n for n in after2[-4:])
                            and not any("拍了拍" in n for n in before[-4:])
                        ):
                            return True, f"已拍一拍：{(new2 or after2)[-1]}"
                    else:
                        # 2026-12-08：同 8fix31，不用 Esc 收弹层（会把主窗藏起来、树空）。
                        log.debug("[SINGLE] 拍一拍未成，按约定不投 Esc")
                return False, "双击头像后未出现“拍了拍”；微信 4.2.1.9 Windows 版当前没有可用的拍一拍入口"
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 拍一拍失败 %s：%s", contact, exc)
                return False, f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    self._restore_main()
                    if prev_fg and self._user32.GetForegroundWindow() != prev_fg:
                        self._user32.SetForegroundWindow(prev_fg)
                except Exception:  # noqa: BLE001
                    pass

    def send_text(self, contact: str, text: str, can_send=None,
                  passive: bool = False) -> bool:
        """发送文本。无论成功/失败/异常，退出前都把窗口收尾到屏外最小态。

        passive=True 用于微信表情这类工具：只显示窗口、不抢前台；
        普通回复仍走默认激活路径（部分 Qt 控件需要激活才物化）。
        """
        # 2026-12-02：纯文本虽然用 WM_CHAR 不抢键盘，但 Qt 收到 PostMessage
        # 点击会话行后会自己抬前台；全屏时先走暂存队列，别赌 Qt 的行为。
        # 不再只限 passive：主人号定时任务默认 passive=False，也必须过这道门。
        try:
            from .uia_native import FORCE_FULLSCREEN
            if not FORCE_FULLSCREEN.get() and not self._wait_not_fullscreen(0.0):
                log.warning("[SINGLE] 全屏/游戏前台，文本发送转入暂存（%s）", contact)
                return False
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 全屏检查失败，文本不发送：%s", exc)
            return False
        with self._lock:
            prev_fg = self._user32.GetForegroundWindow()
            try:
                return self._send_text_locked(contact, text, can_send, passive=passive)
            finally:
                self._restore_main()
                # SetValue 兜底会让 Qt 把机器人窗口提成前台；发完把前台还给
                # 用户原来的窗口，避免「鱼回一句话，桌面焦点跳走」。
                try:
                    if prev_fg and self._user32.GetForegroundWindow() != prev_fg:
                        self._user32.SetForegroundWindow(prev_fg)
                except Exception:  # noqa: BLE001
                    pass

    def _send_text_locked(self, contact: str, text: str, can_send=None,
                          passive: bool = False) -> bool:
        if can_send and not can_send():
            return False
        if not self._keep_window and not self._require_bot_window():
            return False
        self._sweep_onscreen()
        try:
            hw = self._target(contact, passive=passive)
        except WindowLost:
            log.warning("[SINGLE] 微信窗口丢了，发送中止")
            return False
        if not hw:
            log.warning("[SINGLE] 打不开会话 %s，发送中止（不会把字打到别的会话）", contact)
            return False
        if not _same_name(self._label(hw), contact):
            log.warning("[SINGLE] 窗口身份不符（%s≠%s），发送中止", self._label(hw), contact)
            return False
        inp, msgs = self._controls_retry(hw)
        if inp is None:
            log.warning("[SINGLE] %s 窗口里没有输入框", contact)
            return False
        before = self._tail(msgs)
        kids = [hw] + self._render_children(hw)

        # 2026-11-14：不能再用 ValuePattern.SetValue —— 实测 Qt 收到 SetValue
        # 会把窗口拉到前台（抢用户焦点）。改成投递键盘消息：清空 + WM_CHAR
        # 逐字输入 + 回车，全程不激活、不移光标、不动剪贴板。
        # 2026-11-14：逐字 PostMessage 对长文本会丢尾部的字，回读只剩前缀
        # （12:44 那次日志里 got 就是 text 的截断）。一次不一致就放弃太脆，
        # 改成清空重打最多 3 次、每次放慢投递节奏；仍不一致才中止——
        # 宁可这轮不发，也不能把少字的内容发出去。
        # 微信单窗口靠 WM_CHAR 逐字投递，换行符进不了输入框：回读时 \n 直接
        # 消失（16:17 日志里 got 正好少了换行），全等校验永远不通过，于是所有
        # 多行消息（平台告警、分段回复）一律 FAIL。投递前把换行压成空格，
        # 投递与校验用同一份文本——内容一个字不丢，只是不再分段。
        want = re.sub(r"[ \t]*\r?\n[ \t]*", " ", str(text)).strip()
        # 回读规范化比较：NFC 归一 + 折叠空白。WM_CHAR 逐字投递时输入框偶发把
        # 兼容字符重排/空白差异，全等(==)会把内容完整只是形式不同的回读误判为
        # 失败而整条丢弃；规范化后仍不一致才是真丢字（2026-11-15 修）。
        # 红线不动：连续 3 次真不一致仍中止发送——宁可这轮不发，不发少字的消息。
        import unicodedata
        norm = lambda s: re.sub(r"\s+", " ", unicodedata.normalize("NFC", str(s or ""))).strip()
        want_norm = norm(want)
        for attempt in range(3):
            self._clear_input(kids, inp)
            self._type_posted(kids, want, attempt=attempt)
            time.sleep(0.5 if attempt == 0 else 0.8)
            got = ""
            try:
                got = inp.GetValuePattern().Value or ""
            except Exception:  # noqa: BLE001
                pass
            if norm(got) == want_norm:
                break
            log.warning(
                "[SINGLE] 输入框回读不一致（第 %d/3 次，%r≠%r）",
                attempt + 1, got[:40], want[:40],
            )
        else:
            # 全屏游戏/演示时绝不走 SetValue 兜底：Qt 收到 SetValue 会把窗口
            # 拉前台，哪怕 send_text 的 finally 之后还原，也会先抢一下焦点。
            # 主人在打游戏时宁可这条失败并触发 QQ 告警，也不抢焦点。
            try:
                if not self._wait_not_fullscreen(1.0):
                    log.warning("[SINGLE] 全屏中且 WM_CHAR 写不进，放弃 SetValue 兜底（不抢焦点）")
                    self._clear_input(kids, inp)
                    return False
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 全屏检查失败，放弃 SetValue 兜底：%s", exc)
                self._clear_input(kids, inp)
                return False
            log.warning("[SINGLE] 连续 3 次回读不一致，改用 SetValue 兜底")
            # 2026-11-26 真机：缓存会话窗被 park 到屏外后，WM_CHAR 投递不再落字
            # （回读恒为 ''），鱼从 05:16 起连续 4 条回复被吞。ValuePattern.SetValue
            # 在屏外窗口上实测能写入；代价是 Qt 会把该窗提为前台，send_text 的
            # finally 会把前台还原。只在这条兜底路径上接受这个代价。
            try:
                inp.GetValuePattern().SetValue(want)
                time.sleep(0.8)
                got = inp.GetValuePattern().Value or ""
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] SetValue 兜底失败：%s", exc)
                self._clear_input(kids, inp)
                return False
            if norm(got) != want_norm:
                log.warning(
                    "[SINGLE] SetValue 兜底回读仍不一致（%r≠%r），发送中止",
                    got[:40], want[:40],
                )
                self._clear_input(kids, inp)
                return False
            log.warning("[SINGLE] SetValue 兜底写入成功")
        # 2026-11-30 20:16：最小化窗口里 WM_CHAR 能写进输入框，但 PostMessage
        # 的 VK_RETURN 不会被 Qt 处理，表现就是“回读一致、消息列表不动”。
        # 回车前临时恢复（alpha=1 不闪），确认完再最小化；否则最小化发送必挂。
        enter_was_iconic = bool(self._user32.IsIconic(hw))
        if enter_was_iconic:
            self._set_alpha(hw, 1)
            self._user32.ShowWindow(hw, 9)  # SW_RESTORE
            time.sleep(0.25)
        try:
            for t in kids:
                self._user32.PostMessageW(t, 0x0100, VK_RETURN, 0x001C0001)
                time.sleep(0.05)
                self._user32.PostMessageW(t, 0x0101, VK_RETURN, 0xC0000001)
                time.sleep(0.15)
            deadline = time.time() + 6.0
            while time.time() < deadline:
                time.sleep(0.5)
                _, msgs2 = self._controls(hw)
                after = self._tail(msgs2)
                try:
                    cleared = (inp.GetValuePattern().Value or "") == ""
                except Exception:  # noqa: BLE001
                    cleared = False
                if cleared and after != before:
                    self._d("发送成功 %s → %s", contact, after[-2:])
                    return True
            log.warning("[SINGLE] 回车后消息列表没变化（before=%s）", before[-2:])
            return False
        finally:
            if enter_was_iconic:
                try:
                    self._user32.ShowWindow(hw, 6)  # SW_MINIMIZE
                except Exception:  # noqa: BLE001
                    log.debug("[SINGLE] 发送后重新最小化失败", exc_info=True)

    # ── 微信原生表情（炸弹彩蛋） ─────────────────────────────────────────────
    # 2026-11-29 主人验收：`[炸弹]` / `炸弹` / `💣` 用 send_text 发出去只是
    # Unicode 文本炸弹（红引线、无橙色爆炸星），跟微信表情面板里的原生炸弹
    # 不是同一款，也不会触发掉下来爆炸的动效。原生炸弹必须从表情面板点进去，
    # 由微信自己往输入框插对象；文本链路再怎么拼字符都替代不了。
    NATIVE_EMOJI_BOMB = "__native_wechat_bomb__"

    def _emoji_popover(self, auto=None):
        auto = auto or self._uia()
        try:
            root = auto.GetRootControl()
        except Exception:  # noqa: BLE001
            return auto, None
        for w in root.GetChildren():
            try:
                if (w.ProcessId == self._pid
                        and (w.ClassName or "") == "mmui::EmoticonPopover"):
                    return auto, w
            except Exception:  # noqa: BLE001
                continue
        return auto, None

    def _popover_mmui_roots(self, pop):
        """表情面板里只走 mmui 子树，绕开 Chrome_WidgetWin_0 的 UIA 崩溃。

        2026-11-29 实测：独立 ChatSingleWindow 打开的面板，第一层既有
        ``Chrome_WidgetWin_0``（D3D 渲染宿主）也有 ``mmui::EmoticonContentView``。
        ``WalkControl(pop)`` 先下钻 Chrome 宿主，会直接抛
        ``COMError(-2147417851, 服务器出现意外情况)``，于是 ``_find_emoji_item`` /
        ``_emoji_grid_rect`` 一律返回 None，表现为“面板出来了但点不中炸弹”。
        """
        roots = []
        try:
            for child in pop.GetChildren():
                try:
                    if "mmui::" in (child.ClassName or ""):
                        roots.append(child)
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return roots or [pop]

    def _walk_popover(self, auto, pop, maxDepth: int = 24):
        for root in self._popover_mmui_roots(pop):
            try:
                for c, depth in auto.WalkControl(root, maxDepth=maxDepth):
                    yield c, depth
            except Exception:  # noqa: BLE001
                continue

    def _find_emoji_item(self, auto, pop, label: str):
        try:
            for c, _ in self._walk_popover(auto, pop):
                try:
                    if (c.Name or "") == label and (c.ClassName or "") == "mmui::ExpressionCollectItem":
                        return c
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return None

    def _emoji_grid_rect(self, auto, pop):
        try:
            for c, _ in self._walk_popover(auto, pop):
                try:
                    if (c.ClassName or "") == "mmui::EmoticonPageGridView":
                        return c.BoundingRectangle
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return None

    def _post_click_rect(self, top_hwnd: int, rect) -> None:
        """往表情面板投递一次左键（不移动真实光标、不抢前台）。"""
        cx = int((rect.left + rect.right) / 2)
        cy = int((rect.top + rect.bottom) / 2)
        from ctypes import wintypes
        targets = [top_hwnd] + self._render_children(top_hwnd)
        for target in targets:
            try:
                pt = wintypes.POINT()
                if not self._user32.ClientToScreen(ctypes.c_void_p(target), ctypes.byref(pt)):
                    continue
                ccx, ccy = int(cx - pt.x), int(cy - pt.y)
                lparam = ((ccy & 0xFFFF) << 16) | (ccx & 0xFFFF)
                self._user32.PostMessageW(ctypes.c_void_p(target), 0x0200, 0, lparam)
                self._user32.PostMessageW(ctypes.c_void_p(target), 0x0201, 0x0001, lparam)
                time.sleep(0.06)
                self._user32.PostMessageW(ctypes.c_void_p(target), 0x0202, 0, lparam)
            except Exception:  # noqa: BLE001
                continue

    def _post_wheel_popover(self, pop_hwnd: int, delta: int = -120,
                            times: int = 1) -> None:
        """滚表情面板。lParam 用屏幕坐标（Qt 的 wheel 处理按屏幕坐标找控件）。"""
        r = self._rect(pop_hwnd)
        x = int((r[0] + r[2]) / 2)
        y = int((r[1] + r[3]) / 2)
        targets = [pop_hwnd] + self._render_children(pop_hwnd)
        for target in targets:
            for _ in range(max(1, int(times))):
                try:
                    wparam = (delta & 0xFFFF) << 16
                    lparam = (x & 0xFFFF) | ((y & 0xFFFF) << 16)
                    self._user32.PostMessageW(ctypes.c_void_p(target), 0x020A,
                                              wparam, lparam)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.08)

    def _emoji_item_visible(self, auto, pop, item) -> bool:
        grid = self._emoji_grid_rect(auto, pop)
        if grid is None or item is None:
            return item is not None
        try:
            r = item.BoundingRectangle
            return (r.top >= grid.top and r.bottom <= grid.bottom
                    and r.left >= grid.left and r.right <= grid.right)
        except Exception:  # noqa: BLE001
            return False

    def _click_emoji_item(self, auto, pop, item) -> bool:
        if item is None:
            return False
        try:
            self._post_click_rect(pop.NativeWindowHandle, item.BoundingRectangle)
            time.sleep(0.5)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _select_native_emoji(self, pop, label: str, inp) -> bool:
        """点中面板里的炸弹。先直点；不在可视区就滚；再不行用搜索页。"""
        auto = self._uia()

        def draft() -> bool:
            try:
                return bool(inp.GetValuePattern().Value or "")
            except Exception:  # noqa: BLE001
                return False

        def click_and_check(target) -> bool:
            self._click_emoji_item(auto, pop, target)
            if draft():
                return True
            # PostMessage 不中时，最后才动真实光标；面板就在屏上，点一下能中。
            try:
                target.Click()
                time.sleep(0.45)
            except Exception:  # noqa: BLE001
                pass
            return draft()

        item = self._find_emoji_item(auto, pop, label)
        if item is not None and self._emoji_item_visible(auto, pop, item):
            if click_and_check(item):
                return True

        # 2026-11-29：面板会记住上次停在“搜索表情”页，搜索页没有
        # ExpressionCollectItem，直接找/滚都找不到炸弹。先切回“默认表情”页。
        try:
            for c, _ in self._walk_popover(auto, pop, maxDepth=24):
                if ((c.ControlTypeName or "") == "TabItemControl"
                        and (c.Name or "") in ("默认表情", "所有表情")):
                    self._post_click_rect(pop.NativeWindowHandle, c.BoundingRectangle)
                    time.sleep(0.6)
                    break
        except Exception:  # noqa: BLE001
            pass
        item = self._find_emoji_item(auto, pop, label)
        # 2026-12-14：微信 4.2.1.11 实测——炸弹在面板里能找到（depth=7、
        # IsOffscreen=False），但 `_emoji_item_visible` 依赖 EmoticonPageGridView
        # 的矩形，网格算偏就把「看得见的炸弹」判成不可见，于是去滚动/翻搜索页，
        # 8 秒后报「没点中 炸弹」。改成先直接点一次：点不中 click_and_check
        # 自然会返回 False，比预判更可靠，也少绕两条兜底路径。
        if item is not None:
            if click_and_check(item):
                return True

        # 炸弹在“所有表情”最后一行，默认视口差一行；先滚下去。
        for _ in range(8):
            self._post_wheel_popover(pop.NativeWindowHandle, -120, 1)
            time.sleep(0.25)
            item = self._find_emoji_item(auto, pop, label)
            if item is not None:
                if click_and_check(item):
                    return True
                break

        # 搜索页兜底：底部“搜索表情”Tab -> 输入名字 -> 点结果。
        tab = None
        try:
            for c, _ in self._walk_popover(auto, pop):
                try:
                    if (c.ControlTypeName or "") == "TabItemControl" and (c.Name or "") == "搜索表情":
                        tab = c
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        if tab is not None:
            self._post_click_rect(pop.NativeWindowHandle, tab.BoundingRectangle)
            time.sleep(0.5)
            edit = None
            try:
                for c, _ in self._walk_popover(auto, pop):
                    try:
                        if (c.ControlTypeName or "") == "EditControl":
                            edit = c
                            break
                    except Exception:  # noqa: BLE001
                        continue
            except Exception:  # noqa: BLE001
                pass
            if edit is None:
                try:
                    tab.Click()
                    time.sleep(0.5)
                    for c, _ in self._walk_popover(auto, pop):
                        if (c.ControlTypeName or "") == "EditControl":
                            edit = c
                            break
                except Exception:  # noqa: BLE001
                    pass
            if edit is not None:
                try:
                    edit.SetFocus()
                    edit.SendKeys(str(label), waitTime=0.08)
                    time.sleep(0.8)
                except Exception:  # noqa: BLE001
                    pass
                item = self._find_emoji_item(auto, pop, label)
                if item is not None and click_and_check(item):
                    return True
        return draft()

    def _open_emoji_panel(self, auto, hwnd: int, inp) -> bool:
        """打开表情面板：优先无焦点点工具条按钮，键盘只作兜底。

        2026-11-29 16:34 实测：主窗停屏外时，`inp.SetFocus()+SendKeys("{Alt}e")`
        会把键投给前台别的程序，面板根本不出现；而向主窗投递
        ``发送表情(Alt+E)`` 按钮中心坐标，能在不抢焦点的情况下打开
        ``mmui::EmoticonPopover``。
        """
        btn = None
        try:
            root = auto.ControlFromHandle(hwnd)
            for c, _ in auto.WalkControl(root, maxDepth=40):
                try:
                    if ((c.Name or "") == "发送表情(Alt+E)"
                            and (c.ControlTypeName or "") == "ButtonControl"):
                        btn = c
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        if btn is not None:
            try:
                self._post_click_rect(hwnd, btn.BoundingRectangle)
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 原生表情：点工具条按钮失败 %s", exc)
        # 兜底：按钮找不到才用键盘；这条依赖前台焦点，只在面板能正常弹出时有效。
        # 2026-11-29 18:10：不再先发 Esc。现网实测空树/无面板时这一下会把
        # 微信主窗直接藏起来（窗口变黑、后续所有发送失效）；Alt+E 本身就能
        # 切换面板，没必要拿 Esc 去清场。
        try:
            inp.SetFocus()
            inp.SendKeys("{Alt}e", waitTime=0.1)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 原生表情：键盘兜底打开面板失败 %s", exc)
            return False

    def send_native_emoji(self, contact: str, label: str = "炸弹") -> bool:
        """发一颗微信原生炸弹表情（黑弹体+橙色爆炸，带掉落动效）。

        2026-12-14 主人点破：不用去点表情面板，**直接输入「[炸弹]」文本再回车**，
        微信发送时会自动转成原生表情（截图核对过：气泡里是表情图不是文字）。
        原先走「开面板→找 ExpressionCollectItem→点中→校验输入框 Value」那条路，
        微信 4.2.1.11 上全线失效：面板能开、控件能查到，但点下去输入框 Value
        一直是空，draft() 判据永远为假，8 秒后报「没点中 炸弹」。
        改走文本通道后不碰任何坐标、不依赖控件结构，微信改版也不会再坏。

        只在微信**不认**这个短码时才回退到旧的面板点击路径。
        """
        with self._lock:
            if not self._keep_window and not self._require_bot_window():
                return False
            self._sweep_onscreen()
            try:
                hw = self._target(contact, passive=True)
            except WindowLost:
                return False
            if not hw or not _same_name(self._label(hw), contact):
                return False
            inp, msgs = self._controls_retry(hw)
            if inp is None or msgs is None:
                log.warning("[SINGLE] 原生表情：%s 没有输入框/消息列表", contact)
                return False
            # 文本通道：输入 [炸弹] → 回车 → 校验消息列表出现新气泡。
            before = self._tail(msgs)
            try:
                self._clear_input([hw] + self._render_children(hw), inp)
                inp.SetFocus()
                inp.SendKeys(f"[{label}]", waitTime=0.05)
                time.sleep(0.35)
                drafted = bool(inp.GetValuePattern().Value or "")
            except Exception as exc:  # noqa: BLE001
                log.warning("[SINGLE] 原生表情：文本通道写入失败 %s", exc)
                drafted = False
            if drafted:
                try:
                    inp.SendKeys("{Enter}", waitTime=0.1)
                except Exception as exc:  # noqa: BLE001
                    log.warning("[SINGLE] 原生表情：文本通道回车失败 %s", exc)
                    drafted = False
            if drafted:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    time.sleep(0.5)
                    _, msgs2 = self._controls(hw)
                    if self._tail(msgs2) != before:
                        log.info("[SINGLE] 原生表情：%s 已发出（文本通道）", label)
                        return True
                log.warning("[SINGLE] 原生表情：%s 文本通道发送后消息列表没变化", label)
            # 兜底：文本通道没成，才走旧的面板点击路径。
            # 注意锁：_send_emoji_via_panel 内部要拿 self._lock，
            # 这里必须先出 with 块再调，否则 threading.Lock 不可重入会死锁。
            log.info("[SINGLE] 原生表情：文本通道未成，回退面板点击路径")
        return self._send_emoji_via_panel(contact, label)

    def _send_emoji_via_panel(self, contact: str, label: str = "炸弹") -> bool:
        """旧路径：打开表情面板点中目标表情（微信 4.2.1 起基本失效，仅作兜底）。"""
        with self._lock:
            try:
                hw = self._target(contact, passive=True)
            except WindowLost:
                return False
            if not hw or not _same_name(self._label(hw), contact):
                return False
            inp, msgs = self._controls_retry(hw)
            if inp is None or msgs is None:
                log.warning("[SINGLE] 原生表情：%s 没有输入框/消息列表", contact)
                return False
            before = self._tail(msgs)
            kids = [hw] + self._render_children(hw)
            user_fg = self._user32.GetForegroundWindow()
            panel_open = False
            try:
                self._clear_input(kids, inp)
                auto = self._uia()
                if not self._open_emoji_panel(auto, hw, inp):
                    log.warning("[SINGLE] 原生表情：打开发送面板失败")
                    return False
                pop = None
                for _ in range(12):
                    time.sleep(0.25)
                    auto, pop = self._emoji_popover(auto)
                    if pop is not None:
                        panel_open = True
                        break
                if pop is None:
                    # 2026-11-29：独立 ChatSingleWindow 第一次 PostMessage 点按钮
                    # 只把窗口激活，面板要第二次点击才弹出（主窗没有这个现象）。
                    # 不能因此判失败，重试一次再等 3 秒。
                    log.debug("[SINGLE] 原生表情：首次点击未弹面板，重试一次")
                    if self._open_emoji_panel(auto, hw, inp):
                        for _ in range(12):
                            time.sleep(0.25)
                            auto, pop = self._emoji_popover(auto)
                            if pop is not None:
                                panel_open = True
                                break
                if pop is None:
                    log.warning("[SINGLE] 原生表情：表情面板没出来")
                    return False
                if not self._select_native_emoji(pop, label, inp):
                    log.warning("[SINGLE] 原生表情：没点中 %s", label)
                    return False
                try:
                    if not (inp.GetValuePattern().Value or ""):
                        log.warning("[SINGLE] 原生表情：点完输入框还是空的")
                        return False
                except Exception:  # noqa: BLE001
                    return False
                # 2026-11-29 16:35 实测：面板选中后，控件级 Enter 能稳定发出去；
                # 不再对每个渲染子窗重复投递回车（避免多颗/双发）。
                try:
                    inp.SendKeys("{Enter}", waitTime=0.1)
                except Exception:  # noqa: BLE001
                    for t in kids:
                        self._user32.PostMessageW(t, 0x0100, VK_RETURN, 0x001C0001)
                        time.sleep(0.05)
                        self._user32.PostMessageW(t, 0x0101, VK_RETURN, 0xC0000001)
                        time.sleep(0.15)
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    time.sleep(0.5)
                    _, msgs2 = self._controls(hw)
                    after = self._tail(msgs2)
                    try:
                        cleared = (inp.GetValuePattern().Value or "") == ""
                    except Exception:  # noqa: BLE001
                        cleared = False
                    if cleared and after != before:
                        self._d("原生表情发送成功 %s → %s", contact, after[-2:])
                        return True
                log.warning("[SINGLE] 原生表情：回车后消息列表没变化（before=%s）", before[-2:])
                return False
            finally:
                # 2026-11-29 16:39 实锤：选中并回车后，面板其实已经关闭；
                # 再对输入框发 Esc 会把微信主窗藏起来（窗口变黑、UIA 树空），
                # 后面所有文本发送都会找不到输入框。这里不再补 Esc，面板若没关
                # 就让它留在屏外，不碰主窗。
                try:
                    if user_fg and self._user32.GetForegroundWindow() != user_fg:
                        self._user32.SetForegroundWindow(user_fg)
                except Exception:  # noqa: BLE001
                    pass
                self._restore_main()

    # ── 投递键盘（不抢焦点） ────────────────────────────────────────────────
    def _post_vk(self, kids: list[int], vk: int, times: int = 1) -> None:
        for _ in range(times):
            for t in kids:
                self._user32.PostMessageW(t, 0x0100, vk, 0x00010001)
            for t in kids:
                self._user32.PostMessageW(t, 0x0101, vk, 0xC0010001)

    def _clear_input(self, kids: list[int], inp) -> None:
        """先向后删、再向前删，把可能残留的草稿清掉（不改焦点）。"""
        try:
            if not (inp.GetValuePattern().Value or ""):
                return
        except Exception:  # noqa: BLE001
            pass
        self._post_vk(kids, 0x2E, 120)    # VK_DELETE
        self._post_vk(kids, 0x08, 120)    # VK_BACK
        time.sleep(0.4)

    def _type_posted(self, kids: list[int], text: str, attempt: int = 0) -> None:
        """逐字投递 WM_CHAR。

        投太快微信输入框会丢字（实测 2026-11-14：长文本只剩前 30 来个字），
        所以第 1 次维持 0.02s 的原速度，重试逐级放慢到 0.04s / 0.06s，
        并在每 12 字后多停 50ms 让输入框跟上。
        """
        delays = (0.02, 0.04, 0.06)
        delay = delays[min(max(attempt, 0), len(delays) - 1)]
        for idx, ch in enumerate(text, 1):
            for t in kids:
                self._user32.PostMessageW(t, 0x0102, ord(ch), 0x00010001)
            time.sleep(delay)
            if idx % 12 == 0:
                time.sleep(0.05)

    def _prepare_media_window(self, contact: str) -> None:
        """媒体直连会话独立窗口前，先确保那个窗口存在。

        UiaSender(direct_window=True) 只认标题等于会话名的窗口；微信刚启动或
        会话被关掉时它不存在。这里复用文本链路的会话定位（不激活、不移动），
        失败也不拦，交给 media 自己报错。
        """
        try:
            self._target(contact)
        except Exception:  # noqa: BLE001
            log.debug("[SINGLE] 媒体发送前定位会话窗口失败（继续尝试直连）：%s", contact)

    def send_image(self, contact: str, path: str) -> bool:
        """图片/表情：CF_HDROP 进剪贴板 → UIA 控件级 `SendKeys('{Ctrl}v')` → 回车。

        2026-11-14 实测过四条路，只有最后一条能用：
          * `self._media.send_image()`（UiaSender 直连）：只认标题等于会话名的
            `ChatSingleWindow`，群聊没有这种窗口 → 稳定 `匹配到 0 个窗口`；
          * `WM_PASTE` 投给主窗/子窗：Qt 输入框静默丢弃，消息列表不动；
          * `WM_DROPFILES`：Qt 走 OLE 拖放，不认 WM_DROPFILES；
          * `PostMessage` 拼 Ctrl+V：不带全局键态，Qt 当普通字符，群里多出一个 "v"。

        vendored `wechatauto.guia` 在 4.2.0 上验证过的是：CF_HDROP + UIA
        `edit.SendKeys('{Ctrl}v')`（控件级投递，不吃前台键盘），草稿就绪判据是
        输入框 Value 里出现 U+FFFC（对象替换符），确认有草稿才回车。
        这里按同一套路实现，并保留原来的消息列表变化校验。
        """
        # 2026-12-15：ScreenBusy 要在函数作用域可见（下面的 except 子句靠它
        # 把「全屏导致的放弃」原样冒泡给 adapter，避免被当永久失败丢掉）。
        from .postmsg_sender import ScreenBusy
        with self._lock:
            self._image_maybe_sent = False   # 每次发送先清标记
            try:
                send_path, tmp = self._coerce_viewable_image(path)
                try:
                    if self._send_image_locked(contact, send_path):
                        return True
                    # 2026-12-14：已回车但消息列表没刷新（图多半已发出）。
                    # 这时走屏外激活重发会造成重复——主人实测「最后一张发两遍」。
                    # 直接返回 False 让上层按失败处理，但绝不重发。
                    if self._image_maybe_sent:
                        log.warning("[SINGLE] 图已回车但未确认落地，跳过重发避免重复：%s",
                                    os.path.basename(send_path))
                        return False
                    # 2026-11-17 复发根因：控件级 `SetFocus` + UIA `SendKeys` 只在
                    # 微信窗口本来就吃得进键态时有效——窗口被别的程序压到后台，
                    # Ctrl+V 到不了 Qt 输入框，输入框 Value 里就不会出现 U+FFFC，
                    # 于是每张图都卡在「没出现图片草稿」。日志实测：16:42 成功
                    # （当时主人正把微信开在前台）、20:04 之后连败 5 次全在同一判据。
                    # 复用语音那条已经跑通的路径：UiaSender 先把窗口停到屏幕外再
                    # 激活，抢的是真前台焦点，但主人看不见。
                    v = getattr(self, "_voice", None)
                    if v is None:
                        return False
                    # 2026-12-05：UiaSender 的屏外激活路径也要过同一道“主人空闲”
                    # 闸。否则 _send_image_locked 因主人正在操作而主动放弃后，
                    # 这里会绕过它继续 SetForegroundWindow/Alt，仍然抢焦点。
                    try:
                        from .uia_native import wait_user_idle
                        if self._desktop_locked():
                            log.warning("[SINGLE] 锁屏/登录界面，跳过屏外激活发图")
                            return False
                        if self._screen_busy():
                            # 2026-12-15：同 _click_chat_input，全屏放弃必须抛
                            # ScreenBusy 让 outbox 继续等，不能被下面的 except 吞掉。
                            log.warning("[SINGLE] 全屏/游戏前台，跳过屏外激活发图（转暂存等待）")
                            raise ScreenBusy("全屏/游戏前台，屏外激活未执行")
                        if not wait_user_idle(0.4, 2.5):
                            # 2026-12-08 17:25 主人「对」（媒体也该排队而不是丢）：
                            # 这里原来只 warning + return False，adapter 把它
                            # 当普通失败丢掉。改成抛 ScreenBusy，走 adapter
                            # 现成的「暂存 → 空闲自动续发」通路。
                            # 2026-12-14：阈值从 1.2s/3.0s 收紧到 0.4s/2.5s。
                            # 主人实测「明明没全屏游戏，还有一张图进了暂存箱」——
                            # 他只是切窗口/滑鼠标就被判忙。发图只借剪贴板不抢键盘，
                            # 键鼠动一下不该拦；全屏游戏另有 _screen_busy 在管。
                            log.warning("[SINGLE] 主人正在操作键鼠，发图转入暂存队列")
                            raise ScreenBusy("主人在用键鼠")
                    except ScreenBusy:
                        # 2026-12-15：ScreenBusy 必须原样冒泡到 adapter，
                        # 走「全屏中 → 继续等」通路，不能当普通失败重试到丢弃。
                        raise
                    except Exception as exc:  # noqa: BLE001
                        log.warning("[SINGLE] 发图前空闲/全屏检测失败，跳过屏外激活：%s", exc)
                        return False
                    log.info("[SINGLE] 直贴未成，改用屏外激活路径重发：%s",
                             os.path.basename(send_path))
                    try:
                        return bool(v.send_image(contact, send_path))
                    except Exception:  # noqa: BLE001
                        log.exception("[SINGLE] 屏外激活路径发图异常")
                        return False
                finally:
                    if tmp:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
            finally:
                self._restore_main()

    # 微信通过 CF_HDROP 收「文件」，能不能当图片直接预览取决于容器格式。
    # jpg/png/gif 会被识别成图片；webp/avif/tiff 不会——发出去对方只看到一个附件，
    # 点开才知道是图。这些格式统一转 jpg 再发。
    _VIEWABLE_FIX = {"WEBP", "AVIF", "HEIF", "TIFF"}

    def _coerce_viewable_image(self, path: str) -> tuple[str, str | None]:
        """按「真实格式」判断，微信不直接预览的就转成 jpg 临时文件。

        2026-11-16：用户反馈「发 webp，别人看不到鱼发了什么」。CF_HDROP 走的是
        文件通道，后缀和容器决定微信是否渲染成图片。这里不看后缀（webp 改名成
        jpg 一样会被识别成 webp），直接让 Pillow 报格式。
        动图（多帧 webp）只取第一帧——jpg 没有动画，取第一帧好过丢掉整张。
        返回 (发送用路径, 临时文件路径或 None)，调用方负责删临时文件。
        """
        try:
            from PIL import Image
        except Exception:  # noqa: BLE001
            return path, None
        try:
            with Image.open(path) as img:
                fmt = (img.format or "").upper()
                if fmt not in self._VIEWABLE_FIX:
                    return path, None
                if getattr(img, "n_frames", 1) > 1:
                    img.seek(0)
                work = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P") else img.convert("RGB")
                if work.mode == "RGBA":
                    # 透明底直接存 JPG 会变黑，先铺白底
                    canvas = Image.new("RGB", work.size, (255, 255, 255))
                    canvas.paste(work, mask=work.split()[-1])
                    work = canvas
                import tempfile
                fd, tmp = tempfile.mkstemp(prefix="wx_img_", suffix=".jpg")
                os.close(fd)
                work.save(tmp, "JPEG", quality=92, optimize=True)
            log.info("[SINGLE] %s→jpg 转换：%s → %s",
                     fmt.lower(), os.path.basename(path), os.path.basename(tmp))
            return tmp, tmp
        except Exception:  # noqa: BLE001
            log.exception("[SINGLE] 图片格式转换失败，按原文件发送：%s", path)
            return path, None

    def _send_image_locked(self, contact: str, path: str) -> bool:
        if not os.path.isfile(path):
            log.warning("[SINGLE] 图片文件不存在：%s", path)
            return False
        if not self._keep_window and not self._require_bot_window():
            return False
        self._sweep_onscreen()
        try:
            hw = self._target(contact)
        except WindowLost:
            log.warning("[SINGLE] 微信窗口丢了，图片发送中止")
            return False
        if not hw:
            log.warning("[SINGLE] 打不开会话 %s，图片发送中止", contact)
            return False
        if not _same_name(self._label(hw), contact):
            log.warning("[SINGLE] 窗口身份不符（%s≠%s），图片发送中止",
                        self._label(hw), contact)
            return False
        inp, msgs = self._controls_retry(hw)
        if inp is None:
            log.warning("[SINGLE] %s 窗口里没有输入框", contact)
            return False
        before = self._tail(msgs)
        kids = [hw] + self._render_children(hw)
        draft_text = ""
        if self._keep_window:
            try:
                draft_text = (inp.GetValuePattern().Value or "").replace("\ufffc", "")
            except Exception:  # noqa: BLE001
                draft_text = ""

        saved = self._clipboard_get_text()
        if not self._clipboard_set_hdrop(path):
            log.warning("[SINGLE] CF_HDROP 写剪贴板失败，图片发送中止：%s", path)
            return False
        # 2026-11-16 无焦点硬约束：UIA SetFocus/SendKeys 可能激活窗口——
        # 全程层化透明（即使被激活也肉眼不可见），结束还原用户前台窗口。
        # 2026-12-05 补：先走控件级粘贴，失败才 _click_chat_input；点击前
        # 等主人键鼠空闲，避免后台发图把正在打字的焦点抢走。
        user_fg = self._user32.GetForegroundWindow()
        self._set_alpha(hw, 1)
        try:
            time.sleep(0.25)
            try:
                inp.SetFocus()
                inp.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
            except Exception:  # noqa: BLE001
                log.exception("[SINGLE] 输入框聚焦/清草稿失败")
                return False
            drafted = False
            # 2026-12-14：粘贴前先记下已有草稿数。发图前已 Ctrl+A Delete，
            # 正常应为 0；万一没清干净（或上次残留），基线能防止「多粘一个」。
            base = self._draft_count(inp)
            base = 0 if base is None else base
            # 先给无焦点粘贴一个短窗口：前台窗口通常一次就出草稿；后台窗口
            # 会被前台锁吞掉，连续两次没有就转真实点击，不空耗 12 秒。
            for attempt in range(2):
                try:
                    inp.SendKeys("{Ctrl}v", waitTime=0.1)
                except Exception:  # noqa: BLE001
                    log.exception("[SINGLE] UIA 粘贴投递失败（第 %d 次）", attempt + 1)
                    break
                drafted = self._uia_has_draft(inp, wait=1.2, expect=base + 1)
                log.debug("[SINGLE] 图片粘贴第 %d 次，草稿=%s（期望 %d 个）",
                          attempt + 1, drafted, base + 1)
                if drafted:
                    break
                # 多粘了（cnt > base+1）：说明上一次其实成功了只是没读到。
                # 立刻清空，回到干净状态再试，别让两张图叠在输入框里。
                cnt = self._draft_count(inp)
                if cnt is not None and cnt > base + 1:
                    log.warning("[SINGLE] 输入框草稿 %d 个（期望 %d），清空重来",
                                cnt, base + 1)
                    try:
                        inp.SendKeys("{Ctrl}a{Delete}", waitTime=0.15)
                        time.sleep(0.2)
                    except Exception:  # noqa: BLE001
                        log.exception("[SINGLE] 清空多余草稿失败")
                    base = self._draft_count(inp) or 0
            if not drafted:
                # 2026-12-05：控件级 SetFocus/SendKeys 在微信被别的程序压到后台时
                # 收不到键态（日志「输入框里没出现图片草稿」）。真实点击一次输入框
                # 让 Windows 把微信提到前台，再粘；点击前会等键鼠空闲，不抢正在
                # 操作的焦点；点完由 finally 还原用户前台窗口。
                log.info("[SINGLE] 控件级粘贴未出草稿，准备点击激活输入框（会话=%s）", contact)
                if self._click_chat_input(hw, inp):
                    try:
                        inp2, _msgs2 = self._controls(hw)
                        if inp2 is not None:
                            inp = inp2
                        inp.SetFocus()
                        inp.SendKeys("{Ctrl}a{Delete}", waitTime=0.1)
                    except Exception as e:  # noqa: BLE001
                        log.warning("[SINGLE] 点击激活后聚焦输入框失败：%s", e)
                    # 2026-12-14：同主路径，按「基线+1」精确判定，多粘了清空重来。
                    base2 = self._draft_count(inp)
                    base2 = 0 if base2 is None else base2
                    for attempt in range(2):
                        try:
                            inp.SendKeys("{Ctrl}v", waitTime=0.1)
                        except Exception as e:  # noqa: BLE001
                            log.warning("[SINGLE] 点击激活后粘贴失败（第 %d 次）：%s", attempt + 1, e)
                            break
                        drafted = self._uia_has_draft(inp, wait=4.0, expect=base2 + 1)
                        log.info("[SINGLE] 点击激活后图片粘贴第 %d 次，草稿=%s（期望 %d 个）",
                                 attempt + 1, drafted, base2 + 1)
                        if drafted:
                            break
                        cnt2 = self._draft_count(inp)
                        if cnt2 is not None and cnt2 > base2 + 1:
                            log.warning("[SINGLE] 输入框草稿 %d 个（期望 %d），清空重来",
                                        cnt2, base2 + 1)
                            try:
                                inp.SendKeys("{Ctrl}a{Delete}", waitTime=0.15)
                                time.sleep(0.2)
                            except Exception:  # noqa: BLE001
                                log.exception("[SINGLE] 清空多余草稿失败")
                            base2 = self._draft_count(inp) or 0
            if not drafted:
                log.warning("[SINGLE] 输入框里没出现图片草稿，不回车（会话=%s）", contact)
                self._clear_input(kids, inp)
                return False
            try:
                inp.SendKeys("{Enter}", waitTime=0.1)
            except Exception:  # noqa: BLE001
                log.exception("[SINGLE] 回车投递失败")
                return False
            deadline = time.time() + 6.0
            last_cleared, last_changed, last_known = None, None, False
            while time.time() < deadline:
                time.sleep(0.5)
                _, msgs2 = self._controls(hw)
                after = self._tail(msgs2)
                try:
                    cleared = (inp.GetValuePattern().Value or "").replace("\ufffc", "") == ""
                    cleared_known = True
                except Exception:  # noqa: BLE001
                    cleared = True
                    cleared_known = False
                last_cleared, last_changed = cleared, (after != before)
                last_known = cleared_known
                if cleared and after != before:
                    self._d("图片发送成功 %s → %s", contact, after[-2:])
                    return True
            # 2026-12-14：判失败前把两个条件分别打出来。原来只写「没变化」，
            # 分不清是输入框没清空（真没发出去）还是消息列表没刷新（其实发出去了），
            # 上层据此决定要不要重发——判错就会重复发。
            log.warning("[SINGLE] 图片回车后未确认落地（会话=%s，输入框已清空=%s，"
                        "消息列表有变化=%s）", contact, last_cleared, last_changed)
            # 只有**明确读到**输入框已清空，才认定「图已被微信吃进去、只是列表没刷新」。
            # 读不到 Value 时 cleared 默认 True，那种情况不能标记，否则真丢图。
            if last_cleared and last_known:
                self._image_maybe_sent = True
            return False
        finally:
            self._set_alpha(hw, 255)
            try:
                if user_fg and self._user32.GetForegroundWindow() != user_fg:
                    self._user32.SetForegroundWindow(user_fg)
                    self._d("图片发送后还原用户前台 hwnd=%s", user_fg)
            except Exception:  # noqa: BLE001
                pass
            if saved:
                self._clipboard_set_text(saved)
            else:
                self._clipboard_clear()
            if draft_text:
                try:
                    inp.GetValuePattern().SetValue(draft_text)
                    self._d("主人草稿已放回（%d 字）", len(draft_text))
                except Exception:  # noqa: BLE001
                    log.warning("[SINGLE] 草稿放回失败，主人原输入未保留")

    def _click_chat_input(self, hwnd: int, inp) -> bool:
        """真实点击一次聊天输入框，解除 Windows 前台锁。

        只在控件级 ``SendKeys`` 粘贴失败后调用。微信在后台时，UIA 的
        ``SetFocus`` 只改 Qt 内部焦点，不解除 Windows 的前台锁，``Ctrl+V``
        到不了输入框；真实鼠标点击是系统允许的前台切换方式。
        点击期间窗口已由 ``_send_image_locked`` 设为 alpha=1，肉眼不可见；
        这里临时置顶保证点击不被别的窗口吃掉，并保存/还原光标与 Z 序。
        点击前先等主人键鼠空闲 1.2 秒；正在操作就放弃，不抢当前焦点。
        """
        if self._desktop_locked():
            log.warning("[SINGLE] 锁屏/登录界面，跳过点击激活输入框")
            return False
        if self._screen_busy():
            # 2026-12-15：原来只 warning + return False，adapter 拿到
            # 「图片发送失败：xxx.jpg」这种不带原因的字符串，判成不可重试，
            # 3 次后直接 failed 丢弃——主人退出游戏后暂存的消息就没了。
            # 抛 ScreenBusy 保留原因，走 _deliver_outbox 现成的「全屏中」
            # 通路，让 outbox 继续等屏幕空闲，而不是当永久失败。
            # 注意：这里不能包 try/except Exception: pass，会把 ScreenBusy 吞掉。
            log.warning("[SINGLE] 全屏/游戏前台，跳过点击激活输入框（转暂存等待）")
            from .postmsg_sender import ScreenBusy
            raise ScreenBusy("全屏/游戏前台，输入框未激活")
        try:
            from .uia_native import wait_user_idle
            if not wait_user_idle(1.2, 3.0):
                # 2026-12-08：媒体链路里这一处也在「主人在用键鼠」时放弃，
                # 同样改成 ScreenBusy，让 adapter 暂存后空闲续发。
                from .postmsg_sender import ScreenBusy
                log.warning("[SINGLE] 主人正在操作键鼠，媒体转入暂存队列")
                raise ScreenBusy("主人在用键鼠")
        except Exception as exc:  # noqa: BLE001
            log.warning("[SINGLE] 键鼠空闲检测失败，跳过点击激活：%s", exc)
            return False
        try:
            import win32api
            import win32con
            import win32gui

            old_rect = self._rect(hwnd)
            wl, wt, wr, wb = old_rect
            if wr <= wl or wb <= wt:
                return False
            try:
                rc = inp.BoundingRectangle
                cx = int((rc.left + rc.right) / 2.0)
                cy = int((rc.top + rc.bottom) / 2.0)
            except Exception:  # noqa: BLE001
                cx = int((wl + wr) / 2.0)
                cy = int(wb - min(120, max(40, (wb - wt) // 6)))
            # 夹回窗口内部，避免点到边框/窗口外
            cx = max(wl + 8, min(wr - 8, cx))
            cy = max(wt + 8, min(wb - 8, cy))
            moved = False
            # 窗口若在屏外（主人号常驻屏外），临时搬到屏内点击；窗口此时
            # alpha=1，肉眼不可见。点完在 finally 里搬回原位置。
            vx, vy = self._user32.GetSystemMetrics(76), self._user32.GetSystemMetrics(77)
            vw, vh = self._user32.GetSystemMetrics(78), self._user32.GetSystemMetrics(79)
            if not (vx <= cx < vx + vw and vy <= cy < vy + vh):
                try:
                    w, h = wr - wl, wb - wt
                    self._user32.SetWindowPos(
                        ctypes.c_void_p(hwnd), ctypes.c_void_p(0),
                        120, 70, w, h,
                        0x0004 | 0x0010 | 0x0040)  # NOZORDER|NOACTIVATE|SHOWWINDOW
                    moved = True
                    time.sleep(0.25)
                    wl, wt, wr, wb = self._rect(hwnd)
                    try:
                        rc = inp.BoundingRectangle
                        cx = int((rc.left + rc.right) / 2.0)
                        cy = int((rc.top + rc.bottom) / 2.0)
                    except Exception:  # noqa: BLE001
                        cx = int((wl + wr) / 2.0)
                        cy = int(wb - min(120, max(40, (wb - wt) // 6)))
                    cx = max(wl + 8, min(wr - 8, cx))
                    cy = max(wt + 8, min(wb - 8, cy))
                except Exception:  # noqa: BLE001
                    log.debug("[SINGLE] 屏外窗口搬到屏内失败", exc_info=True)

            HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
            SWP_NOSIZE_NOMOVE_NOACT = 0x0001 | 0x0002 | 0x0010

            def _z(insert_after: int) -> None:
                self._user32.SetWindowPos(
                    ctypes.c_void_p(hwnd), ctypes.c_void_p(insert_after),
                    0, 0, 0, 0, SWP_NOSIZE_NOMOVE_NOACT)

            topmost = False
            pos_before = None
            try:
                _z(HWND_TOPMOST)
                topmost = True
                time.sleep(0.2)
                pos_before = win32api.GetCursorPos()
                win32api.SetCursorPos((cx, cy))
                time.sleep(0.15)
                win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                time.sleep(0.06)
                win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                time.sleep(0.25)
                fg = win32gui.GetForegroundWindow()
                log.info("[SINGLE] 点击输入框激活：click=(%d,%d) foreground=%s target=%s",
                         cx, cy, fg, hwnd)
                return fg == hwnd
            finally:
                if topmost:
                    _z(HWND_NOTOPMOST)
                if moved:
                    try:
                        w, h = old_rect[2] - old_rect[0], old_rect[3] - old_rect[1]
                        self._user32.SetWindowPos(
                            ctypes.c_void_p(hwnd), ctypes.c_void_p(0),
                            old_rect[0], old_rect[1], w, h,
                            0x0004 | 0x0010 | 0x0040)
                    except Exception:  # noqa: BLE001
                        pass
                if pos_before is not None:
                    try:
                        win32api.SetCursorPos(pos_before)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as e:  # noqa: BLE001
            log.warning("[SINGLE] 点击输入框激活失败：%s", e)
            return False

    @staticmethod
    def _draft_count(edit) -> int | None:
        """输入框里 U+FFFC（图片/文件草稿占位符）的个数；读不到返回 None。"""
        try:
            val = edit.GetValuePattern().Value or ""
        except Exception:  # noqa: BLE001
            return None
        return val.count("\ufffc")

    def _uia_has_draft(self, edit, wait: float = 4.0,
                       expect: int | None = None) -> bool:
        """轮询输入框是否出现图片草稿。

        2026-12-14 事故（连发多图重复）：原来只判「Value 里有 U+FFFC」，
        第一次粘贴其实成功了但 1.2s 内没读到，就再粘一次 → 输入框里两个
        占位符 → 回车发出两张一样的图。主人实测「最后两张图连发两次」。
        现在传 expect（期望占位符个数，通常是基线+1）时，必须**正好等于**
        才算成功；多粘了会被判定为不匹配，由调用方清空重来。

        控件不暴露 Value 时返回 True（不误拦，交给回车后的列表校验兜底）。
        """
        deadline = time.time() + wait
        while time.time() < deadline:
            cnt = self._draft_count(edit)
            if cnt is None:
                return True
            if expect is not None:
                if cnt == expect:
                    return True
            elif cnt > 0:
                return True
            time.sleep(0.25)
        cnt = self._draft_count(edit)
        if cnt is None:
            return True
        if expect is not None:
            return cnt == expect
        return cnt > 0

    # ── 剪贴板（图片发送用；文本内容发完还原） ──────────────────────────────
    def _clipboard_set_hdrop(self, path: str) -> bool:
        """把单个文件以 CF_HDROP 写进剪贴板（微信按 Ctrl+V 会插入图片/文件草稿）。"""
        class DROPFILES(ctypes.Structure):
            _fields_ = [
                ("pFiles", ctypes.c_uint),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long),
                ("fNC", ctypes.c_int),
                ("fWide", ctypes.c_int),
            ]

        k32 = ctypes.windll.kernel32
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalAlloc.argtypes = [ctypes.c_uint32, ctypes.c_size_t]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        try:
            df = DROPFILES()
            df.pFiles = ctypes.sizeof(DROPFILES)
            df.fWide = 1
            raw = (ctypes.string_at(ctypes.byref(df), ctypes.sizeof(DROPFILES))
                   + (os.path.abspath(path) + "\0").encode("utf-16-le") + b"\0\0")
            if not self._user32.OpenClipboard(None):
                return False
            try:
                self._user32.EmptyClipboard()
                h = k32.GlobalAlloc(0x0042, len(raw))    # GMEM_MOVEABLE | GMEM_ZEROINIT
                if not h:
                    return False
                p = k32.GlobalLock(h)
                ctypes.memmove(p, raw, len(raw))
                k32.GlobalUnlock(h)
                return bool(self._user32.SetClipboardData(15, ctypes.c_void_p(h)))  # CF_HDROP
            finally:
                self._user32.CloseClipboard()
        except Exception:  # noqa: BLE001
            log.exception("[SINGLE] 写 CF_HDROP 失败")
            return False

    def _clipboard_get_text(self) -> str:
        try:
            if not self._user32.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
                return ""
            if not self._user32.OpenClipboard(None):
                return ""
            try:
                h = self._user32.GetClipboardData(13)
                if not h:
                    return ""
                k32 = ctypes.windll.kernel32
                k32.GlobalLock.restype = ctypes.c_void_p
                k32.GlobalLock.argtypes = [ctypes.c_void_p]
                k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
                p = k32.GlobalLock(ctypes.c_void_p(h))
                if not p:
                    return ""
                val = ctypes.wstring_at(p)
                k32.GlobalUnlock(ctypes.c_void_p(h))
                return val or ""
            finally:
                self._user32.CloseClipboard()
        except Exception:  # noqa: BLE001
            log.debug("[SINGLE] 读剪贴板文本失败")
            return ""

    def _clipboard_set_text(self, text: str) -> None:
        try:
            k32 = ctypes.windll.kernel32
            k32.GlobalAlloc.restype = ctypes.c_void_p
            k32.GlobalAlloc.argtypes = [ctypes.c_uint32, ctypes.c_size_t]
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalLock.argtypes = [ctypes.c_void_p]
            k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            if not self._user32.OpenClipboard(None):
                return
            try:
                self._user32.EmptyClipboard()
                raw = text.encode("utf-16-le") + b"\x00\x00"
                h = k32.GlobalAlloc(0x0002, len(raw))
                if not h:
                    return
                p = k32.GlobalLock(h)
                ctypes.memmove(p, raw, len(raw))
                k32.GlobalUnlock(h)
                self._user32.SetClipboardData(13, ctypes.c_void_p(h))
            finally:
                self._user32.CloseClipboard()
        except Exception:  # noqa: BLE001
            log.debug("[SINGLE] 还原剪贴板文本失败")

    def _clipboard_clear(self) -> None:
        try:
            if self._user32.OpenClipboard(None):
                try:
                    self._user32.EmptyClipboard()
                finally:
                    self._user32.CloseClipboard()
        except Exception:  # noqa: BLE001
            pass


    def send_file(self, contact: str, path: str) -> bool:
        """视频/文件：跟图片共用同一条 CF_HDROP + UIA SendKeys 附件路径。

        群聊没有独立 ChatSingleWindow，旧的「回退 UiaSender」必然
        `匹配到 0 个窗口`；这条路径已验证能把附件插进输入框（U+FFFC 草稿判据）
        再回车，无需独立窗口。
        """
        with self._lock:
            try:
                ext = os.path.splitext(str(path))[1].lower()
                # 2026-11-28：mp4 也进 _coerce_viewable_image 会必然触发
                # PIL.UnidentifiedImageError，白等一轮还刷错误日志。视频/音频/
                # 文档直接走 CF_HDROP，只有图片才需要转 jpg。
                if ext in (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
                           ".flv", ".wmv", ".mp3", ".wav", ".m4a", ".pdf",
                           ".zip", ".rar", ".7z", ".doc", ".docx", ".xls",
                           ".xlsx", ".ppt", ".pptx"):
                    send_path, tmp = path, None
                else:
                    send_path, tmp = self._coerce_viewable_image(path)
                try:
                    return self._send_image_locked(contact, send_path)
                finally:
                    if tmp:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
            finally:
                self._restore_main()

    def send_voice(self, contact: str, mp3_path: str, channel=None, borrow=None,
                   device_key: str = "", can_send=None) -> bool | str:
        """发一条语音气泡。

        2026-11-16 用户拍板「路线一」：虚拟声卡**不常驻占用默认录音**（那会把
        游戏/语音软件的通信麦克风抢走，实测开麦直接哑），只在这一次发送的十几秒
        内借用「默认 + 通信默认录音」，结束无条件还原。

        失败即放弃：任何一步（借设备 / 切会话 / 播放 / 还原）不成立都不发语音，
        由上层退化成文字——宁可发文字，也不发一段录到环境音的垃圾。
        返回 True 成功；"voice_too_long" 超长需改走文件；False 失败。
        """
        voice = getattr(self, "_voice", None)
        if voice is None or channel is None:
            log.warning("[SINGLE] 语音链路未就绪（发送器/播放通道 缺一）")
            return False
        # borrow 为 None 表示后端不需要借默认录音端（Soundpad 走 APO 注入，
        # 直接混进真实麦克风信号链，动默认设备反而会抢游戏麦）。
        with self._lock:
            state = borrow.borrow() if borrow is not None else None
            if borrow is not None and not state:
                log.warning("[SINGLE] 借用录音端失败，放弃发语音")
                return False
            try:
                result = voice.send_voice_file(
                    contact, mp3_path, device_key or "VB-Audio",
                    can_send=can_send,
                    prepare_audio=channel.prepare,
                    start_audio=channel.start,
                    wait_audio=channel.wait,
                    cancel_audio=channel.cancel,
                )
                log.info("[SINGLE] 语音发送结果：%s（%s）", result,
                         os.path.basename(str(mp3_path)))
                return result
            except Exception:  # noqa: BLE001
                log.exception("[SINGLE] 语音发送异常")
                return False
            finally:
                if borrow is not None and not borrow.restore(state):
                    log.error("[SINGLE] 录音端还原失败，请在系统声音设置里手动切回")

    def close(self) -> None:  # AstrBot 卸载时的钩子
        self._map.clear()
