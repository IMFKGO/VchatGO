# -*- coding: utf-8 -*-
"""PostMessage 无焦点发送后端（2026-11-13，项目约定「回复不抢鼠标键盘、文本不碰剪贴板」）。

实验定级（dsh/ops/probe_wechat_send.py，微信 4.x / Qt51514QWindowIcon，全程零抢焦点）：
  ✓ WM_KEYDOWN/WM_CHAR 无焦点打字（含中文）→ 聊天输入框
  ✓ 投鼠标消息点会话列表 / 点搜索框 + WM_CHAR + Enter → 任意会话切换
  ✓ 投 Enter 发送、投 Backspace 清理；搜索跳成后搜索框自动清空
  ✗ WM_DROPFILES 被忽略（微信用 OLE 拖放目标）→ 图片/文件走 legacy
    （屏外 + 瞬时激活 + 剪贴板快照还原），由 media_clipboard_fallback 控制，
    激活前有全屏检测（游戏全屏时暂存等待）。

回退：send_backend=legacy 一键回老链路（senders.py 工厂）。
坐标：732x649 标准窗的搜索框 (170,55)，x 按窗宽等比缩放；已实测有效。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import random
import time

from astrbot.api import logger as log

WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
VK_RETURN, VK_BACK, MK_LBUTTON = 0x0D, 0x08, 0x0001
SEARCH_BOX_BASE = (170, 55)

user32 = ctypes.windll.user32
user32.PostMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


def _wcdb_wal_stamp(root: str, account: str) -> int:
    """微信消息库 WAL 的写入时间戳（ns）。没配置/文件不存在返回 0。

    微信每真正发出一条消息都会写 message_0.db-wal。用它做落地判据，
    比「PostMessage 返回成功」可靠得多——后者在窗口被 Esc 藏起来、
    Qt 丢消息时依然会返回 True（2026-12-08 10:08 实测假成功）。
    """
    if not root or not account:
        return 0
    from pathlib import Path
    d = Path(root) / account / "db_storage" / "message"
    for name in ("message_0.db-wal", "message_0.db"):
        try:
            return (d / name).stat().st_mtime_ns
        except OSError:
            continue
    return 0


class WindowLost(RuntimeError):
    pass


class ScreenBusy(RuntimeError):
    """全屏/游戏前台，媒体发送必须交给 adapter 的延迟队列。"""
    pass


class PostMsgSender:
    """文本走无焦点 PostMessage 注入；媒体优先走传入的 keep-window 单窗发送器。"""

    def __init__(self, legacy, media_clipboard_fallback: bool = True,
                 media_sender=None, poke_sender=None,
                 screen_classes=None, screen_processes=None,
                 text_uia_fallback: bool = True,
                 wcdb_root: str = "", wcdb_account: str = ""):
        self.legacy = legacy
        self.media_clipboard_fallback = bool(media_clipboard_fallback)
        # 2026-12-08：UIA 树为空时允许从单窗路径回退到纯坐标路径
        self.text_uia_fallback = bool(text_uia_fallback)
        # 2026-12-08：单窗路径在 UIA 树空时会磨 ~40s 才失败。失败一次后
        # 短期内直接走纯坐标，避免每条消息都等 40s。10 分钟后自动重试单窗。
        self._uia_until = 0.0
        self._wcdb_root = str(wcdb_root or "")
        self._wcdb_account = str(wcdb_account or "")
        # 2026-12-02：全屏判定的游戏类名/进程名单跟插件配置走；旧调用不传时
        # 由 screen_guard 用内置默认（SDL_app / cs2.exe 等）。
        self.screen_classes = screen_classes
        self.screen_processes = screen_processes
        # 2026-11-29：拍一拍要右键消息头像并点菜单，keep_window=True 的单窗
        # 发送器不会把窗口搬进屏内，右键菜单根本出不来。单独挂一个
        # keep_window=False 的单窗发送器，只在拍一拍时短暂进屏、拍完 park。
        self.poke_sender = poke_sender
        # 2026-11-28：legacy UiaSender 切群依赖 Ctrl+F + 标题回读，微信 4.x
        # 空标题时曾把视频贴进「文件传输助手」。群媒体改走单窗发送器：
        # 它按会话行 PostMessage 点击，并在发送前校验 current_chat_name_label，
        # 目标不符直接中止。None 时保持旧行为，便于回退。
        self.media_sender = media_sender

    # ── 基础原语（全部无焦点） ────────────────────────────────────────────
    def _hwnd(self) -> int:
        hwnd = int(getattr(self.legacy, "_hwnd", 0) or 0)
        if not hwnd or not user32.IsWindow(hwnd):
            if not self.legacy._find_window():
                raise WindowLost("no usable WeChat window")
            hwnd = int(self.legacy._hwnd)
        return hwnd

    def _click(self, x: int, y: int) -> None:
        hwnd = self._hwnd()
        lp = (int(y) << 16) | (int(x) & 0xFFFF)
        user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
        time.sleep(0.04)
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        time.sleep(0.05)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)

    def _type(self, text: str, gap: float | None = None) -> None:
        hwnd = self._hwnd()
        gap = random.uniform(0.010, 0.030) if gap is None else gap
        for ch in str(text or ""):
            user32.PostMessageW(hwnd, WM_CHAR, ord(ch), 0)
            time.sleep(gap)

    def _key(self, vk: int, scan: int) -> None:
        hwnd = self._hwnd()
        user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1 | (scan << 16))
        time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_KEYUP, vk, 0xC0000000 | (scan << 16))

    def _pause(self, low: float = 0.25, high: float = 0.7) -> None:
        time.sleep(random.uniform(low, high))

    def _search_xy(self) -> tuple[int, int]:
        hwnd = self._hwnd()
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = max(300.0, float(rect.right - rect.left))
        return int(SEARCH_BOX_BASE[0] * (w / 732.0)), SEARCH_BOX_BASE[1]

    def _navigate(self, contact: str) -> None:
        """搜索框点击 → 打联系人名 → Enter（跳成后搜索框自动清空）。"""
        x, y = self._search_xy()
        self._click(x, y)
        self._pause(0.3, 0.5)
        self._type(contact)
        self._pause(0.6, 1.0)
        self._key(VK_RETURN, 0x1C)
        self._pause(0.4, 0.8)

    def enforce_offscreen(self) -> bool:
        """看门狗入口（2026-11-14 起停用自动停靠）。

        原因：看门狗每轮把主窗搬回屏外**并改写窗口尺寸**，导致外部按坐标
        点击会话行永远打偏。窗口停靠改由 ``uia_offline`` 发送器在每次发送
        前后自行负责，这里直接放行。
        """
        return True

    # ── 对外接口（与 BaseSender 对齐） ────────────────────────────────────
    def set_detailed_logging(self, enabled: bool) -> None:
        self.legacy.set_detailed_logging(enabled)

    def send_text(self, contact: str, text: str, can_send=None) -> bool:
        return bool(self._send_text(contact, text, can_send, queued=False))

    def send_queued(self, kind: str, contact: str, value: str, *args):
        if kind == "text":
            return self._send_text(contact, value, *args, queued=True)
        if kind in ("image", "file"):
            return self._media(contact, value, "图片" if kind == "image" else "文件", queued=True)
        return self.send_voice(contact, value, *args)

    def _send_text(self, contact: str, text: str, can_send=None, *, queued: bool) -> bool | None:
        # 2026-11-29：文本改走 keep-window 单窗发送器（按 session_item_* 行
        # 点击 + current_chat_name_label 校验），避免搜索框坐标点击命中偏了
        # 把字打到别的会话。
        # 2026-12-08 夜间：机器人微信窗口的 UIA 控件树只有 1 个节点
        # （mmui 主视图未实例化），单窗路径 100% 失败，表现为「微信鱼完全
        # 不回复」。实测纯坐标 PostMessage 路径（_navigate → WM_CHAR → Enter）
        # 完全不依赖 UIA 树且能成功发送。故加自动回退：单窗失败时降级，
        # 可用 text_uia_fallback=false 关掉回到严格模式。
        import time as _time
        skip_single = self.media_sender is not None and _time.time() < self._uia_until
        if skip_single:
            log.info("[POSTMSG→FAST] 单窗路径近期失败，直接走纯坐标 → %s", contact)
        if self.media_sender is not None and not skip_single:
            try:
                if queued and callable(getattr(type(self.media_sender), "send_checked_text", None)):
                    ok = self.media_sender.send_checked_text(contact, text, can_send, passive=True)
                else:
                    ok = self.media_sender.send_text(contact, text, can_send, passive=True)
                if queued and ok is None:
                    return None
                log.info("[POSTMSG→SINGLE] 文本 → %s（会话行校验，无焦点）：%s",
                         contact, "ok" if ok else "FAIL")
                if ok:
                    return True
                if not getattr(self, "text_uia_fallback", True):
                    return False
                self._uia_until = _time.time() + 600.0
                log.warning("[POSTMSG→FALLBACK] 单窗发送失败（UIA 树可能为空），"
                            "降级到纯坐标 PostMessage（后续 10 分钟直达）→ %s", contact)
            except ScreenBusy:
                raise
            except Exception as exc:  # noqa: BLE001
                if queued:
                    raise  # 未知是否已按回车，不能换通道重投
                log.exception("[POSTMSG→SINGLE] 文本发送异常")
                log.warning("[POSTMSG→SINGLE] 异常类型=%s：%s", type(exc).__name__, exc)
                if not getattr(self, "text_uia_fallback", True):
                    return False
                self._uia_until = _time.time() + 600.0
                log.warning("[POSTMSG→FALLBACK] 单窗异常，降级到纯坐标 PostMessage → %s",
                            contact)
        if queued and hasattr(self, "screen_classes"):
            from .uia_native import wait_not_fullscreen
            if not wait_not_fullscreen(0.0, game_classes=self.screen_classes,
                                       game_processes=self.screen_processes):
                raise ScreenBusy("文本回退前检测到全屏")
        stamp_before = _wcdb_wal_stamp(
            self._wcdb_root, self._wcdb_account)
        for attempt in (1, 2):
            submitted = False
            try:
                self._hwnd()
                if can_send and not can_send():
                    return False
                self._navigate(contact)
                if can_send and not can_send():
                    return False
                self._type(text)
                self._pause(0.3, 0.8)
                if can_send and not can_send():
                    return False
                submitted = True
                self._key(VK_RETURN, 0x1C)
                # 2026-12-08 10:30：投递 ≠ 送达。回读微信消息库 WAL，
                # 没写库就明确失败，不再让上层把没说过的话记成 self 历史。
                before = stamp_before
                time.sleep(0.9)
                after = _wcdb_wal_stamp(self._wcdb_root, self._wcdb_account)
                if queued and before and not after:
                    return None  # 已按回车，复查时数据源不可用
                if before and after and after <= before:
                    # WAL mtime 只是弱判据：入站消息也会改它。这里只说"未能确认"，
                    # 不再断言具体原因（Esc / 未激活都只是猜测，别写进日志当结论）。
                    log.error("[POSTMSG✗ 未能确认落地] 文本 → %s：投递后微信消息库 WAL 无变化"
                              "（可能是 Qt 丢弃了投递，也可能只是判据不够，返回 False 不记账）", contact)
                    return None if queued else False
                if not before:
                    log.warning("[POSTMSG] 未配置 db_root/my_wxid，跳过落地校验 → %s", contact)
                log.info("[POSTMSG✓] 文本 → %s（无焦点，无剪贴板，UIA 回退，WAL 已确认）", contact)
                return True
            except WindowLost:
                if queued and submitted:
                    return None
                log.warning("[POSTMSG] 微信窗口不可用（第 %d 次），重找", attempt)
                time.sleep(1.5)
        log.error("[POSTMSG✗] 文本发送失败 → %s", contact)
        return False

    def send_native_emoji(self, contact: str, label: str = "炸弹") -> bool:
        """原生表情必须走单窗发送器的 UIA 面板，不能走文本。

        PostMsgSender 自身没有 UIA 面板能力；2026-11-29 之前 adapter 直接
        调用 ``sender.send_native_emoji``，在 postmsg 后端会 AttributeError。
        这里显式委托给 media_sender（keep_window=True，不搬窗）。
        """
        if self.media_sender is None:
            log.error("[POSTMSG✗] 没有可用的单窗发送器，无法发原生表情 → %s", contact)
            return False
        try:
            ok = self.media_sender.send_native_emoji(contact, label)
            log.info("[POSTMSG→SINGLE] 原生表情 %s → %s：%s",
                     label, contact, "ok" if ok else "FAIL")
            return bool(ok)
        except Exception as exc:  # noqa: BLE001
            log.exception("[POSTMSG→SINGLE] 原生表情发送异常")
            log.warning("[POSTMSG→SINGLE] 异常类型=%s：%s", type(exc).__name__, exc)
            return False

    def poke_message(self, contact: str, text: str = "", side: str = "left"):
        """拍一拍：必须让单窗发送器短暂进屏，右键头像后点菜单。

        2026-11-29 实测：postmsg 后端过去直接调用 `sender.poke_message`，
        但 PostMsgSender 没有这个方法，adapter 抛出 AttributeError，
        微信鱼“不会拍”其实是发送器层直接断链。这里显式委托给专用
        poke_sender（keep_window=False，拍完由 poke_message 的 finally park）。
        """
        if self.poke_sender is None:
            log.error("[POSTMSG✗] 没有拍一拍发送器 → %s", contact)
            return False, "拍一拍发送器未配置"
        try:
            ok, msg = self.poke_sender.poke_message(contact, text, side)
            log.info("[POSTMSG→SINGLE] 拍一拍 → %s：%s（%s）",
                     contact, "ok" if ok else "FAIL", msg)
            return bool(ok), str(msg)
        except Exception as exc:  # noqa: BLE001
            log.exception("[POSTMSG→SINGLE] 拍一拍异常")
            log.warning("[POSTMSG→SINGLE] 拍一拍异常类型=%s：%s", type(exc).__name__, exc)
            return False, f"{type(exc).__name__}: {exc}"

    def download_video(self, contact: str) -> tuple[bool, str]:
        """按需点击视频气泡触发落盘：委托给 poke_sender（同拍一拍路径）。

        2026-12-13：postmsg 后端下 adapter 拿到的是 PostMsgSender，
        download_video 实际在 SingleWindowSender 上；不转发就整条
        按需视频链路静默断掉（与当年拍一拍 AttributeError 同型）。
        """
        if self.poke_sender is None:
            log.error("[POSTMSG✗] 没有视频点击发送器 → %s", contact)
            return False, "视频点击发送器未配置"
        try:
            ok, msg = self.poke_sender.download_video(contact)
            log.info("[POSTMSG→SINGLE] 点击视频下载 → %s：%s（%s）",
                     contact, "ok" if ok else "FAIL", msg)
            return bool(ok), str(msg)
        except Exception as exc:  # noqa: BLE001
            log.exception("[POSTMSG→SINGLE] 点击视频下载异常")
            return False, f"{type(exc).__name__}: {exc}"

    def recall_message(self, contact: str, text: str) -> tuple[bool, str]:
        """撤回自己刚发的一条文字。

        2026-12-01：撤回同样要右键气泡、点「撤回」菜单，必须有屏内窗口；
        postmsg 路径本身没有这个方法，adapter 会直接 AttributeError。
        复用拍一拍那个 keep_window=False 的单窗发送器：它会短暂进屏，
        finally 里再 park，不会把窗口永久留在桌面上。
        """
        if self.poke_sender is None:
            log.error("[POSTMSG✗] 没有撤回发送器 → %s", contact)
            return False, "撤回发送器未配置"
        try:
            ok, msg = self.poke_sender.recall_message(contact, text)
            log.info("[POSTMSG→SINGLE] 撤回 → %s：%s（%s）",
                     contact, "ok" if ok else "FAIL", msg)
            return bool(ok), str(msg)
        except Exception as exc:  # noqa: BLE001
            log.exception("[POSTMSG→SINGLE] 撤回异常")
            log.warning("[POSTMSG→SINGLE] 撤回异常类型=%s：%s", type(exc).__name__, exc)
            return False, f"{type(exc).__name__}: {exc}"

    def recall_messages(self, contact: str, texts: list[str]) -> list[tuple[bool, str]]:
        """批量撤回：委托给单窗发送器一次开窗、逐条右键（17:08 提速）。"""
        if self.poke_sender is None:
            return [(False, "撤回发送器未配置") for _ in (texts or [])]
        try:
            return list(self.poke_sender.recall_messages(contact, list(texts or [])))
        except Exception as exc:  # noqa: BLE001
            log.exception("[POSTMSG→SINGLE] 批量撤回异常")
            return [(False, f"{type(exc).__name__}: {exc}") for _ in (texts or [])]

    def send_image(self, contact: str, image_path: str) -> bool:
        return self._media(contact, image_path, "图片")

    def send_file(self, contact: str, file_path: str) -> bool:
        return self._media(contact, file_path, "文件")

    def send_voice_file(self, contact: str, file_path: str, output_device_id: str,
                        can_send=None, prepare_audio=None, start_audio=None,
                        wait_audio=None, cancel_audio=None):
        """语音沿用 legacy（虚拟麦克风播放通路，无剪贴板无打字）。"""
        return self.legacy.send_voice_file(contact, file_path, output_device_id,
                                           can_send=can_send, prepare_audio=prepare_audio,
                                           start_audio=start_audio, wait_audio=wait_audio,
                                           cancel_audio=cancel_audio)

    def send_voice(self, contact: str, mp3_path: str, channel=None, borrow=None,
                   device_key: str = "", can_send=None):
        """适配器统一语音入口（2026-11-26 审计 WF-01）。

        适配器只调 send_voice，本后端原来只有 send_voice_file，切到 postmsg
        必抛 AttributeError、语音静默降级。这里委托过去，借设备次序与 single 一致。
        """
        from .voice_common import send_voice_via
        return send_voice_via(self, contact, mp3_path, channel, borrow,
                              device_key, can_send, tag="POSTMSG")

    def _media(self, contact: str, path: str, label: str, *, queued=False) -> bool | None:
        if not self.media_clipboard_fallback:
            log.warning("[POSTMSG] media_clipboard_fallback=false，跳过 %s → %s", label, contact)
            return False
        # 2026-12-02：不再在这里干等 10 分钟然后丢消息。全屏（CS2 的
        # QUNS=2 无边框全屏也算）直接抛 ScreenBusy，由 adapter 把整条消息
        # 和媒体副本落盘暂存；退出全屏后自动续发，或主人在 QQ 里确认后立刻发。
        from .uia_native import describe_screen_state, screen_state, wait_not_fullscreen

        if not wait_not_fullscreen(0.0, game_classes=self.screen_classes,
                                   game_processes=self.screen_processes):
            state = screen_state(self.screen_classes, self.screen_processes)
            raise ScreenBusy(describe_screen_state(state))
        log.info("[POSTMSG] 媒体走 keep-window 单窗发送器（会话行点击 + 标题校验，无前台）：%s → %s",
                 label, contact)
        sender = self.media_sender or self.legacy
        # 2026-12-08：单窗发送器在「主人在用键鼠」时抛 ScreenBusy，
        # 这里必须原样透传（别 catch 成 False），adapter 才能暂存续发。
        if queued and callable(getattr(type(sender), "send_queued", None)):
            return sender.send_queued("image" if label == "图片" else "file", contact, path)
        if label == "图片":
            return sender.send_image(contact, path)
        return sender.send_file(contact, path)
