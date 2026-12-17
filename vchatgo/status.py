# -*- coding: utf-8 -*-
"""运行状态总线：插件 →（状态 JSON + 消息 JSONL）→ Astr 仪表盘。

为什么需要它：插件化后 WeFlow 5031 / bridge.log / OB11 都不存在，看板原来的
探活全部失效（恒显示离线）。这里由适配器自己吐心跳，看板只读事实：
  * state/wechat-status.json：10s 一次，含源/开库/助手 PID/发送后端/收发计数/最近错误；
  * data/messages-wechat-YYYY-MM-DD.jsonl：与看板既有行同 schema，入站/出站各落一行。

路径都可配（status_file / message_dir），空 = 关闭，插件不依赖看板也能独立运行。
"""
from __future__ import annotations

import asyncio
import threading
import json
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from astrbot.api import logger as log

PLUGIN_VERSION = "0.2.4"


class StatusBus:
    def __init__(self, cfg: dict):
        self.cfg = dict(cfg or {})
        self.state = "starting"
        self.source = ""
        self.source_mode = str(self.cfg.get("source_mode") or "")
        self.db_open: bool | None = None
        self.helper_pid: int | None = None
        self.sender_ready: bool | None = None
        self.client_running: bool | None = None
        self.window_offscreen: bool | None = None
        self.last_error = ""
        self.last_in_at = 0
        self.last_out_at = 0
        self.last_in_text = ""
        self.last_out_text = ""
        self.in_count = 0
        self.out_count = 0
        self._day = datetime.now().strftime("%Y-%m-%d")
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._last_client_check = 0.0
        self._last_write = 0.0
        self._recent = deque(maxlen=12)
        self.started_at = int(time.time())

    # ── 外部更新 ────────────────────────────────────────────────────────────
    _ALIASES = {
        "dbOpen": "db_open",
        "helperPid": "helper_pid",
        "senderReady": "sender_ready",
        "clientRunning": "client_running",
        "windowOffscreen": "window_offscreen",
        "lastError": "last_error",
    }

    def update(self, **kw) -> None:
        for key, val in kw.items():
            attr = self._ALIASES.get(key, key)
            if hasattr(self, attr):
                setattr(self, attr, val)
        if kw.get("state") == "up":
            self.last_error = str(kw.get("last_error") or kw.get("lastError") or self.last_error or "")

    def note_in(self, abm, backfill: bool = False) -> None:
        try:
            session = str(getattr(abm, "session_id", "") or "")
            sender_obj = getattr(abm, "sender", None)
            sender = str(getattr(sender_obj, "user_id", "") or "")
            # 2026-11-28：消息流以前把 userId 直接当 name，看板全是 wxid_xxx。
            # raw_message 里的 nick 是 helper 用通讯录解出来的（备注 > 昵称），
            # 比 sender.nickname 更可靠；没有才退回 MessageMember 的字段。
            raw = getattr(abm, "raw_message", None)
            name = str(raw.get("nick") or "").strip() if isinstance(raw, dict) else ""
            if not name:
                name = str(
                    getattr(sender_obj, "nickname", "")
                    or getattr(sender_obj, "display_name", "")
                    or getattr(sender_obj, "nick", "")
                    or ""
                ).strip()
            name = name or sender
            text = str(getattr(abm, "message_str", "") or "")
            ts = int(getattr(abm, "timestamp", 0) or time.time())
            self._roll_day()
            self.in_count += 1
            self.last_in_at = ts
            self.last_in_text = text[:120]
            self._recent.append({"ts": ts, "dir": "in", "session": session, "text": text[:80]})
            self._append_message({
                "ts": ts, "dir": "in", "kind": self._kind(session),
                "platform": "wechat", "groupId": session, "userId": sender,
                "name": name, "text": text,
                **({"backfill": True} if backfill else {}),
            })
        except Exception:  # noqa: BLE001 状态失败不影响收发
            log.exception("[status] note_in 异常")

    def note_out(self, session: str, text: str) -> None:
        try:
            self._roll_day()
            self.out_count += 1
            self.last_out_at = int(time.time())
            self.last_out_text = str(text or "")[:120]
            names = [str(n) for n in (self.cfg.get("bot_nicknames") or []) if str(n).strip()]
            bot_name = names[0] if names else "bot"
            self._append_message({
                "ts": self.last_out_at, "dir": "out", "kind": self._kind(session),
                "platform": "wechat", "groupId": str(session), "userId": "bot",
                "name": bot_name, "text": str(text or ""),
            })
        except Exception:  # noqa: BLE001
            log.exception("[status] note_out 异常")

    # ── 快照与落盘 ──────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        self._roll_day()
        # 2026-11-21：state 以前只表示「插件起了、库能开」，微信客户端退出后
        # 仍然是 up，平台页和看板一片绿，主人只能靠「她不回消息」反推掉线。
        # 现在把「号没登」并进 state：clientRunning 明确为 False 就降级。
        state = self.state
        if state == "up" and self.client_running is False:
            state = "degraded"
        last_error = self.last_error
        if state == "degraded" and not last_error:
            last_error = "微信客户端未登录或已退出：没有 Weixin 进程持有本账号的 db_storage"
        try:
            from . import obs
            obs_snapshot = obs.snapshot()
        except Exception:  # noqa: BLE001
            obs_snapshot = {}
        return {
            "ts": int(time.time()),
            "state": state,
            "adapter": "weixin_vchatgo",
            "id": str(self.cfg.get("id") or "vchatgo"),
            "version": PLUGIN_VERSION,
            "startedAt": self.started_at,
            "source": self.source or self.source_mode,
            "sourceMode": self.source_mode,
            "dbOpen": self.db_open,
            "helperPid": self.helper_pid,
            "sendBackend": str(self.cfg.get("send_backend") or "single"),
            "senderReady": self.sender_ready,
            "clientRunning": self.client_running,
            "windowOffscreen": self.window_offscreen,
            "pollSec": self.cfg.get("poll_sec"),
            "sessions": len(self.cfg.get("sessions") or []),
            "lastMsgAt": self.last_in_at,
            "lastMsgText": self.last_in_text,
            "lastOutAt": self.last_out_at,
            "lastOutText": self.last_out_text,
            "inCount": self.in_count,
            "outCount": self.out_count,
            "lastError": last_error,
            "obs": obs_snapshot,
            "recent": list(self._recent),
        }

    def _roll_day(self) -> None:
        day = datetime.now().strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self.in_count = 0
            self.out_count = 0

    @staticmethod
    def _kind(session: str) -> str:
        return "group" if str(session or "").endswith("@chatroom") else "private"

    def _append_message(self, row: dict) -> None:
        message_dir = str(self.cfg.get("message_dir") or "").strip()
        if not message_dir:
            return
        try:
            path = Path(message_dir) / f"messages-wechat-{datetime.now().strftime('%Y-%m-%d')}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            log.warning("[status] 消息流水写入失败：%s", exc)

    def write(self) -> None:
        status_file = str(self.cfg.get("status_file") or "").strip()
        if not status_file:
            return
        try:
            path = Path(status_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(path, json.dumps(self.snapshot(), ensure_ascii=False, indent=1))
            self._last_write = time.time()
        except Exception as exc:  # noqa: BLE001
            log.warning("[status] 心跳写入失败：%s", exc)

    @staticmethod
    def _atomic_write(path: Path, text: str, retries: int = 10) -> None:
        """临时文件 + os.replace 原子落盘，遇 WinError 5/32 退避重试（总窗约 1.1s）。

        Windows 上 os.replace 到**正被读者打开**的目标会抛 [WinError 5] 拒绝访问
        （看板/巡检同时在读 wechat-status.json；偶尔还有 AV/索引扫描短暂占用）。
        读者多为短开短关、窗口几毫秒，但偶发长占用——故给到约 1.1s 的退避窗
        （20+40+…+200ms），足以覆盖瞬时争用。此前完全不重试 → 每遇一次读锁丢一拍
        心跳，累计 28 次实测（2026-11-15）；加 6 次/210ms 重试后 5.5h 仅残留 1 次，
        本次再加宽窗口兜住最后一档。write() 只在心跳 daemon 线程 / asyncio.to_thread
        里调用，不占主事件循环，阻塞约 1s 无副作用。
        """
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        last: Exception | None = None
        for i in range(retries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:  # WinError 5/32：目标被占用
                last = exc
                time.sleep(0.02 * (i + 1))
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if last is not None:
            raise last

    # ── 后台循环 ────────────────────────────────────────────────────────────
    def _heartbeat_loop(self) -> None:
        # 独立线程心跳：主事件循环被第三方插件同步阻塞（stall）时仍按时写 ts，
        # 避免下游 platform_guard 按心跳老化误判「假离线」（2026-11-15 治本）。
        try:
            self.write()
        except Exception:
            log.warning("[status] 初始状态写入失败，心跳继续", exc_info=True)
        while not self._stopping:
            time.sleep(5)
            now = time.time()
            if now - self._last_client_check > 30:
                self._last_client_check = now
                prev = self.client_running
                self.client_running = _wechat_client_running(self.cfg)
                # 只在状态翻转时吭一声，避免每 30 秒刷一行
                if prev is not False and self.client_running is False:
                    log.warning(
                        "[status] 微信客户端不可用：没有 Weixin 进程持有 %s 的 db_storage"
                        "（号没登 / 客户端已退），状态降级为 degraded",
                        self.cfg.get("my_wxid") or "本账号",
                    )
                elif prev is False and self.client_running is True:
                    log.info("[status] 微信客户端恢复：号已在线，状态回到 up")
            if now - self._last_write >= 10:
                try:
                    self.write()
                except Exception:
                    # 文件被看板短暂占用时不能把心跳线程写死；否则 ts 会永久停在
                    # 上一秒，platform_guard 会把真实的在线号误判成离线。
                    log.warning("[status] 状态文件写入失败，下一轮重试", exc_info=True)

    async def run(self) -> None:
        self._thread = threading.Thread(
            target=self._heartbeat_loop, daemon=True, name="wechat-status-heartbeat")
        self._thread.start()
        try:
            # 协程挂起让出主循环，心跳由独立线程负责；被 cancel 时 finally 停线程
            await asyncio.Event().wait()
        finally:
            self._stopping = True

    async def stop(self) -> None:
        self._stopping = True
        if self._thread:
            await asyncio.to_thread(self._thread.join, 8)
        await asyncio.to_thread(self.write)


def _wechat_client_running(cfg: dict | None = None) -> bool | None:
    """微信客户端是否在跑**且登录的是本插件要用的那个号**。

    2026-11-19 连撞两次假在线：
    1. 原先只查 `Weixin.exe` 进程名，进程活着但停在扫码登录框时也返回 True，
       于是 state=up / clientRunning=true 一路绿灯，实际上一条消息都收不到；
    2. 补了窗口尺寸判断之后，主人扫码登进来的是**他自己的号**，不是大肥鱼的号，
       窗口正常、进程正常，于是又绿了一次。

    所以现在是三重判断：进程在 → 有主窗口 → 活跃账号就是 my_wxid。
    缩到托盘时没有可见窗口，那一档按保守判为已登录（宁可漏报不误报）。
    """
    cfg = dict(cfg or {})
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return None
    try:
        names = {"weixin.exe", "wechat.exe"}
        pids = {
            int(p.info["pid"])
            for p in psutil.process_iter(["pid", "name"])
            if str(p.info.get("name") or "").lower() in names
        }
        if not pids:
            return False
        sizes = _visible_window_sizes(pids)
        # 丢掉托盘/提示类的碎窗（微信常驻一个 159×27 的隐藏条），它们不是聊天窗
        sizes = [(w, h) for w, h in sizes if w >= 100 and h >= 100]
        if sizes and not any(w >= 600 and h >= 480 for w, h in sizes):
            return False           # 只剩小窗（扫码/登录框）→ 没登

        # 窗口这一关过了，再看登的是哪个号
        db_root = str(cfg.get("db_root") or "").strip()
        my_wxid = str(cfg.get("my_wxid") or "").strip()
        if db_root and my_wxid:
            acct = Path(db_root) / my_wxid
            active = _wechat_account_active(acct)
            if active is False:
                return False       # 号没登，或登的是别的号
            if active is None:
                return None        # 句柄读不到，不下结论
        return True
    except Exception:  # noqa: BLE001
        return None


def _wechat_account_active(account_dir: Path, fresh_sec: int = 180) -> bool | None:
    """这个账号目录是不是正被某个微信进程抱着库在用。

    2026-11-20 修正（主人在看板上连撞三条「微信适配器离线」后当场指正：
    「大肥鱼的号一直登着呢，你误报了」）。

    旧判据是 `db_storage/session/session.db` 和它的 -wal 的 mtime，超过 180 秒
    没刷新就当没登。错在把「安静」当成「离线」——号好好登着，只要没人给它发
    消息，session.db 就一动不动。今天实测：11:49:46 之后三小时没写一个字节，
    可 PID 6572 实实在在抱着 wxid_bot_example 的 db_storage，号一直在线。
    这也顺带修正了上一版注释里对 -shm 的误解（-shm 旧不代表没人持有）。

    现在改判「有没有微信进程打开着这个账号的 db_storage 文件」：没登录、
    停在扫码框的号根本不会开库，所以这个判据既不会把「登着」判成「没登」，
    也能继续挡住「登的是别人号」。

    2026-11-21 二次修正：读不到句柄时原先返回 True（当成在线），结果大肥鱼的号
    已经退了、AstrBot 照样报 state=up 一片绿。改成返回 None 表示「不知道」，
    由调用方决定怎么显示，不要把「没证据」写成「正常」。
    """
    name = Path(account_dir).name
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return None
    try:
        procs = list(psutil.process_iter(["pid", "name"]))
    except Exception:  # noqa: BLE001
        return None
    scanned = 0
    denied = 0
    for proc in procs:
        if str(proc.info.get("name") or "").lower() not in {"weixin.exe", "wechat.exe"}:
            continue
        try:
            files = proc.open_files()
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, psutil.AccessDenied):
                denied += 1
            continue            # 单个进程读不到就跳过，别因此否定整个账号
        scanned += 1
        for f in files:
            p = str(getattr(f, "path", "") or "")
            if name and name in p and "db_storage" in p:
                return True
    if scanned == 0 or denied:
        return None             # 句柄读不全/读不到 → 不知道，别硬说离线
    return False


def _visible_window_sizes(pids: set[int]) -> list[tuple[int, int]]:
    """给定进程集合，返回其可见顶层窗口的 (宽, 高) 列表。取不到返回空。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # noqa: BLE001
        return []

    user32 = ctypes.windll.user32

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    sizes: list[tuple[int, int]] = []

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return 1
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) not in pids:
                return 1
            r = _RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)):
                w, h = int(r.right - r.left), int(r.bottom - r.top)
                if w > 0 and h > 0:
                    sizes.append((w, h))
        except Exception:  # noqa: BLE001
            pass
        return 1

    try:
        proto = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HWND, wintypes.LPARAM)
        # 必须持有引用：临时对象会被 GC 回收，EnumWindows 随之中断（只剩个别窗口）。
        cb = proto(_cb)
        user32.EnumWindows(cb, 0)
    except Exception:  # noqa: BLE001
        return []
    return sizes
