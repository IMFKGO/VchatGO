# -*- coding: utf-8 -*-
"""WcdbSource：托管 source_wcdb_helper.py 助手进程直读微信 4.x 消息库。

关键机制（2026-11-13 夜间逆向实测，详见 docs/ASTRWECHAT-REVERSE.md §6）：
  * wcdb_api.dll 校验宿主进程映像名——只有叫 AstrWeChat.exe 的进程能开库
    （python.exe 一律 SecurityStatus:2 → open_account -1005；提权/关应用都不影响）。
  * 所以插件在 vendor/ 里放一份改名 python（AstrWeChat.exe，启动时从系统
    Python312 自动拷贝生成）跑 helper；helper 纯标准库，密钥经环境变量注入。
  * 首轮只建基线不吐存量；基线在 helper 侧落盘，AstrBot 重启后按
    backfill_minutes 决定补投（标 backfill，平台侧只入上下文不回复）。
  * 助手崩溃自动重启（指数退避）；连续 3 次启动/开库失败抛 SourceUnavailable，
    让 source_mode=auto 真正能回退到 WeFlow SSE（旧实现里异常永远不抛，
    回退分支形同虚设）。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from astrbot.api import logger as log

from . import obs

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
_HELPER_EXE = _PLUGIN_DIR / "vendor" / "AstrWeChat.exe"
_HELPER_PY = Path(__file__).with_name("source_wcdb_helper.py")
_SYS_PYTHON = Path(r"C:\Program Files\Python312\python.exe")
_DEFAULT_STATE = _PLUGIN_DIR / "data" / "wechat-baseline.json"


class SourceUnavailable(RuntimeError):
    """WCDB 源不可用（连续开库/启动失败）——auto 模式据此回退。"""


_IMG_SUFFIX_ORDER = ("", "_h", "_t")


def _parse_voice_transcript(packed: bytes) -> str:
    """packed_info_data 的 protobuf：field5（len-delim）→ 内层 field2 = 转写文本。

    最小手写解析（varint 标签 + 定长段），不引 protobuf 依赖。
    """
    def fields(buf: bytes):
        i = 0
        while i < len(buf):
            tag, shift = 0, 0
            while True:
                b = buf[i]
                i += 1
                tag |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            fno, wire = tag >> 3, tag & 7
            if wire == 2:
                ln, shift = 0, 0
                while True:
                    b = buf[i]
                    i += 1
                    ln |= (b & 0x7F) << shift
                    shift += 7
                    if not b & 0x80:
                        break
                if i + ln > len(buf):
                    return
                yield fno, buf[i:i + ln]
                i += ln
            elif wire == 0:
                v, shift = 0, 0
                while True:
                    b = buf[i]
                    i += 1
                    v |= (b & 0x7F) << shift
                    shift += 7
                    if not b & 0x80:
                        break
                yield fno, v
            else:
                return

    try:
        for fno, val in fields(packed):
            if fno == 5 and isinstance(val, bytes):
                for f2, v2 in fields(val):
                    if f2 == 2 and isinstance(v2, bytes):
                        return v2.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001 解析失败按无转写处理
        return ""
    return ""


def _find_image_on_disk(md5: str, db_root: str, my_wxid: str) -> str:
    """按 md5 文件名扫盘找图片 .dat。

    2026-11-16 实测事故：图 22:02:06 就落盘了（缩略 +22:03:55 原图），
    DLL 的 hardlink 解析仍返回空，消息在 pending 队列里白等到 90s TTL，
    最后只发出「微信还没下载到本地」占位 —— 鱼等于看不见图。
    这里的兜底不依赖 DLL：微信落盘结构固定
    `<account>\\msg\\attach\\<hash>\\<YYYY-MM>\\Img\\<md5>.dat`（缩略 `_t`、高清 `_h`），
    文件名就是 md5，双端账号目录还会互相同步，所以把所有 wxid_* 都扫一遍。
    """
    if not md5:
        return ""
    base = Path(str(db_root or ""))
    roots: list[Path] = []
    if my_wxid:
        roots.append(base / my_wxid)
    if base.is_dir():
        for sub in base.iterdir():
            try:
                if sub.is_dir() and sub.name.startswith("wxid_") and sub not in roots:
                    roots.append(sub)
            except OSError:
                continue
    for suffix in _IMG_SUFFIX_ORDER:
        for r in roots:
            for pat in (f"msg/attach/*/*/Img/{md5}{suffix}.dat",
                        f"msg/attach/*/Img/{md5}{suffix}.dat"):
                try:
                    for p in r.glob(pat):
                        if p.is_file() and p.stat().st_size > 0:
                            return str(p)
                except OSError:
                    continue
    return ""



class WcdbSource:
    def __init__(self, cfg: dict, emit, on_status=None):
        self.cfg = cfg
        self.emit = emit
        self._on_status = on_status or (lambda **kw: None)
        self._proc: asyncio.subprocess.Process | None = None
        self._stop = asyncio.Event()
        self._seen: set[str] = set()
        # 语音补解队列：微信只把「界面上播放/接收过」的语音写进 VoiceInfo，
        # 消息一到就解多半取不到（2026-11-17 主人实测「发语音她解不出来」）。
        self._voice_retry: list[dict] = []
        # 2026-12-13：视频补投队列。消息到达时 mp4 往往还没落盘（要点开播放
        # 才有），DLL 恒返回 {}；等落盘后再补投，窗口 60 分钟、10s 一跳。
        self._video_retry: list[dict] = []
        # 2026-12-13：补投成功后通知 adapter 放行扣住的原消息，
        # 避免原消息先答「看不见」、补投画面后到又答「看见了」。
        self._video_watch_callbacks: dict[str, object] = {}
        # 2026-11-26 审计 WF-09：图片落盘等待从读取循环里挪出来，走独立队列
        self._image_queue: asyncio.Queue | None = None
        self._image_backlog_warned = 0.0
        self._open_ok = False
        self._last_open_err = ""
        self._sessions_fut: asyncio.Future | None = None
        self._contacts_fut: asyncio.Future | None = None
        self._contacts_lock = asyncio.Lock()
        # 2026-12-13：history 只读查询。stdout 是所有事件共用的一条流，
        # 必须靠 req_id 配对，否则同时两条在飞就串包。
        self._history_fut: asyncio.Future | None = None
        self._history_req_id = ""
        self._history_lock = asyncio.Lock()

    # ── 助手进程 ────────────────────────────────────────────────────────────
    def _ensure_helper_exe(self) -> Path:
        if _HELPER_EXE.exists() and _HELPER_EXE.stat().st_size > 50_000:
            return _HELPER_EXE
        if not _SYS_PYTHON.exists():
            raise RuntimeError("找不到系统 Python312（vendor/AstrWeChat.exe 也缺失）")
        _HELPER_EXE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_SYS_PYTHON, _HELPER_EXE)
        cfgp = _HELPER_EXE.parent / "pyvenv.cfg"
        cfgp.write_text(f"home = {_SYS_PYTHON.parent}\n", encoding="utf-8")
        log.info("[wcdb] 助手宿主已生成：%s（源自 %s）", _HELPER_EXE, _SYS_PYTHON)
        return _HELPER_EXE

    def _helper_env(self) -> dict:
        from .keychain import get_db_key

        env = dict(os.environ)
        env["WEFLOW_DB_KEY"] = get_db_key()
        env["PYTHONHOME"] = str(_SYS_PYTHON.parent)
        env["PYTHONPATH"] = ""
        return env

    def _helper_cfg(self) -> dict:
        return {
            "sessions": [str(s) for s in (self.cfg.get("sessions") or [])],
            "db_root": str(self.cfg.get("db_root") or ""),
            "my_wxid": str(self.cfg.get("my_wxid") or ""),
            "bot_wxid": str(self.cfg.get("bot_wxid") or ""),
            "batch": 8,
            "poll_sec": max(2, int(self.cfg.get("poll_sec") or 5)),
            "poll_sec_max": max(1, int(self.cfg.get("poll_sec_max") or 2)),
            "backfill_minutes": max(0, int(self.cfg.get("backfill_minutes") or 0)),
            "state_file": str(self.cfg.get("state_file") or _DEFAULT_STATE),
            "status_file": str(self.cfg.get("status_file") or ""),
            "avatar_file": str(self.cfg.get("avatar_file") or ""),
            # 2026-11-26 审计 WF-10：这项原来根本没下发，helper 恒走默认 300s
            "avatar_refresh_sec": max(30, min(3600, int(self.cfg.get("avatar_refresh_sec") or 300))),
        }

    # ── 生命周期 ────────────────────────────────────────────────────────────
    async def run(self):
        fails = 0
        log.info("[wcdb] 源启动（sessions=%s poll=%ss backfill=%smin）",
                 len(self.cfg.get("sessions") or []), self._helper_cfg()["poll_sec"],
                 self._helper_cfg()["backfill_minutes"])
        retry_task = asyncio.create_task(self._voice_retry_loop())
        video_task = asyncio.create_task(self._video_retry_loop())
        # 2026-11-26 审计 WF-09：读循环只负责把图片消息入队；等图 60s 的代价
        # 只落在这条图自己身上，后面的文本/语音不再陪等。
        self._image_queue = asyncio.Queue()
        image_task = asyncio.create_task(self._image_pipeline())
        try:
            while not self._stop.is_set():
                try:
                    await self._spawn()
                    await self._read_loop()
                    if self._stop.is_set():
                        break
                    raise RuntimeError(self._last_open_err or "助手进程意外退出")
                except asyncio.CancelledError:
                    break
                except SourceUnavailable:
                    raise
                except Exception as e:  # noqa: BLE001
                    if self._stop.is_set():
                        break
                    fails = 0 if self._open_ok else fails + 1
                    self._open_ok = False
                    self._on_status(state="degraded", source="wcdb", dbOpen=False,
                                    helperPid=None, last_error=str(e))
                    log.warning("[wcdb] 助手异常：%s（连续失败 %s/3）", e, fails)
                    await self._kill()
                    if fails >= 3:
                        raise SourceUnavailable(f"WCDB 连续 3 次启动失败：{e}") from e
                    await self._sleep(3 * max(1, fails))
        finally:
            retry_task.cancel()
            video_task.cancel()
            image_task.cancel()
        await self._kill()

    async def _spawn(self):
        self._last_open_err = ""
        self._open_ok = False
        exe = await asyncio.to_thread(self._ensure_helper_exe)
        env = await asyncio.to_thread(self._helper_env)
        cfg_line = json.dumps(self._helper_cfg(), ensure_ascii=False)
        log.info("[wcdb] 助手启动：%s source_wcdb_helper.py", exe)
        self._proc = await asyncio.create_subprocess_exec(
            str(exe), str(_HELPER_PY),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            cwd=str(_PLUGIN_DIR),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._proc.stdin.write((cfg_line + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _read_loop(self):
        assert self._proc is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                return
            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001 非协议行原样进日志
                log.info("[wcdb] helper: %s", line.decode("utf-8", "replace").rstrip()[:300])
                continue
            kind = obj.get("type")
            if kind == "status":
                if obj.get("ok"):
                    self._open_ok = True
                    self._last_open_err = ""
                    self._on_status(state="up", source="wcdb", dbOpen=True,
                                    helperPid=self._proc.pid, last_error="")
                    log.info("[wcdb] 助手已开库 handle=%s sessions=%s poll=%ss",
                             obj.get("handle"), obj.get("sessions"), obj.get("poll_sec"))
                else:
                    self._open_ok = False
                    self._last_open_err = str(obj.get("err") or "open_account failed")
                    self._on_status(state="degraded", source="wcdb", dbOpen=False,
                                    helperPid=self._proc.pid, last_error=self._last_open_err)
                    log.error("[wcdb] 助手开库失败：%s（image=%s key_len=%s）",
                              obj.get("err"), str(obj.get("image"))[:80], obj.get("key_len"))
            elif kind == "pollerr":
                log.warning("[wcdb] 轮询异常 %s rc=%s", obj.get("session"), obj.get("rc"))
            elif kind == "messages":
                for item in obj.get("items") or []:
                    tid = obs.touch(item)
                    try:
                        await self._attach_video_frames(item)
                        # 2026-11-26 审计 WF-09：图片（ltype 低 32 位 = 3）走流水线，
                        # 读循环不等它落盘，后面的消息照原顺序立刻发出去。
                        # 2026-12-03：引用图片（appmsg type=3）同样要等落盘，否则
                        # 只把「（引用 某人：[图片]）」占位喂给模型，鱼会答「图没加载」。
                        quote = item.get("quote") if isinstance(item.get("quote"), dict) else {}
                        obs.inc("inbound")
                        obs.event(
                            "source", "inbound_raw", trace=tid,
                            session=str(item.get("session") or ""),
                            sender=str(item.get("sender") or ""),
                            ltype=str(item.get("ltype") or ""),
                            local_id=item.get("local_id"),
                            server_id=item.get("server_id"),
                            quote_type=quote.get("type"),
                            quote_name=quote.get("name"),
                            quote_image_svrid=quote.get("image_svrid"),
                            text=obs.preview(item.get("content") or ""),
                            backfill=bool(item.get("backfill")),
                        )
                        if ((int(str(item.get("ltype") or 0)) & 0xFFFFFFFF) == 3
                                or (quote.get("type") == "3" and quote.get("image_svrid"))):
                            await self._queue_image(item)
                            continue
                        abm = await self._build_abm(item)
                        if abm is not None:
                            await self.emit(abm)
                    except Exception as exc:  # noqa: BLE001 单条失败不许打死读循环
                        obs.failure(
                            "source", "ITEM_PROCESS_FAILED", exc, trace=tid,
                            retryable=False,
                            session=str(item.get("session") or ""),
                            ltype=str(item.get("ltype") or ""),
                            local_id=item.get("local_id"),
                            server_id=item.get("server_id"),
                        )
                        log.exception("[wcdb] 单条消息处理失败，继续读下一条 trace=%s", tid)
                obs.flush_metrics()
            elif kind == "sessions":
                if self._sessions_fut and not self._sessions_fut.done():
                    self._sessions_fut.set_result(obj.get("items") or [])
            elif kind == "contacts":
                if self._contacts_fut and not self._contacts_fut.done():
                    self._contacts_fut.set_result(obj.get("items") or [])
            elif kind == "history":
                # 2026-12-13：req_id 必须与等待中的一致才配对。串包的典型场景是
                # 上一条超时后回包才到，若只按 type 配对会把旧结果交给新请求。
                rid = str(obj.get("req_id") or "")
                if self._history_fut and not self._history_fut.done():
                    if rid and rid == self._history_req_id:
                        if int(obj.get("rc") or 0) != 0:
                            self._history_fut.set_exception(
                                SourceUnavailable(
                                    f"读历史失败：{str(obj.get('error') or obj.get('rc'))[:120]}"))
                        else:
                            self._history_fut.set_result(obj.get("items") or [])
                    else:
                        obs.failure(
                            "helper", "HISTORY_REQ_MISMATCH",
                            f"回包 req_id={rid[:24]} 与等待中 {self._history_req_id[:24]} 不一致",
                            retryable=False,
                            got=rid[:40], want=self._history_req_id[:40])
                        log.warning("[wcdb] history 回包 req_id 不匹配，丢弃：got=%s want=%s",
                                    rid[:24], self._history_req_id[:24])
            elif kind == "recall":
                self._note_recall(obj)

    # ── 图片流水线（2026-11-26 审计 WF-09）─────────────────────────────────
    async def _queue_image(self, item: dict) -> None:
        """图片消息入队。积压超过 24 条就退回串行处理——宁可慢，也不让队列无限长。"""
        tid = obs.touch(item)
        q = self._image_queue
        obs.inc("imageQueued")
        obs.set_gauge("imageQueueDepth", 0 if q is None else q.qsize())
        obs.event("media", "image_queue", trace=tid,
                  queueDepth=0 if q is None else q.qsize(),
                  session=str(item.get("session") or ""),
                  local_id=item.get("local_id"),
                  server_id=item.get("server_id"),
                  reason="quote" if (item.get("quote") or {}).get("image_svrid") else "plain")
        if q is None or q.qsize() >= 24:
            if q is not None and time.monotonic() - self._image_backlog_warned > 600:
                self._image_backlog_warned = time.monotonic()
                log.warning("[wcdb] 图片队列积压 %d 条，本条改回串行处理", q.qsize())
            obs.event("media", "image_queue_overflow", trace=tid, level="warning",
                      queueDepth=0 if q is None else q.qsize())
            abm = await self._build_abm(item)
            if abm is not None:
                await self.emit(abm)
            return
        q.put_nowait(item)

    async def _image_pipeline(self) -> None:
        """按到达顺序逐条处理图片：等落盘、解 .dat、降级缩略图都在这里做。"""
        q = self._image_queue
        assert q is not None
        while True:
            item = await q.get()
            tid = obs.touch(item)
            obs.set_gauge("imageQueueDepth", q.qsize())
            try:
                abm = await self._build_abm(item)
                if abm is not None:
                    await self.emit(abm)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 单条图失败不许打死流水线
                obs.failure("media", "IMAGE_PIPELINE_FAILED", exc, trace=tid,
                            retryable=False,
                            session=str(item.get("session") or ""),
                            local_id=item.get("local_id"),
                            server_id=item.get("server_id"))
                log.warning("[wcdb] 图片消息处理失败：%s", exc)

    def _note_recall(self, obj: dict) -> None:
        """把撤回转交给 dsh_bridge 的撤回守卫。

        不走 self.emit()：撤回不是一条新消息，塞进 AstrBot 事件流会被
        angel_heart / group_chat_plus 等一堆 on_message 插件当成发言处理。
        改用文件 IPC（与 super-mode.json 同一套约定），由 dsh_bridge 尾随。
        """
        try:
            import importlib.util
            from pathlib import Path as _P

            guard_path = os.environ.get("DSH_RECALL_GUARD", "").strip()
            if not guard_path:
                return
            guard = _P(guard_path)
            if not guard.exists():
                return
            spec = importlib.util.spec_from_file_location("_dsh_recall_guard", guard)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.note_recall(
                "wechat", str(obj.get("session") or ""),
                text=obj.get("orig_text") or "",
                sender=obj.get("orig_sender") or "",
                msg_id=str(obj.get("local_id") or ""),
                revoker=obj.get("revoker") or "",
                ts=obj.get("revoke_ts"),
            )
            log.info("[wcdb] 撤回：%s 撤回了 %r",
                     obj.get("revoker"), (obj.get("orig_text") or "")[:40])
        except Exception as exc:  # noqa: BLE001
            log.warning("[wcdb] 撤回转交失败：%s", exc)

    async def stop(self):
        self._stop.set()
        for fut in (self._sessions_fut, self._contacts_fut):
            if fut and not fut.done():
                fut.set_exception(SourceUnavailable("源已停止"))
        await self._kill()
        # 2026-11-27 审计 WF-19：语音库对象常驻，源停掉后必须放引用
        self._release_voice_db()

    def _release_voice_db(self) -> None:
        """放掉懒加载的 WeChatDB（vendor 里没有 close()，有就一并调）。"""
        db = getattr(self, "_vdb", None)
        if db is None:
            return
        close = getattr(db, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                log.warning("[wcdb] 关闭语音库失败", exc_info=True)
        self._vdb = None

    async def _kill(self):
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.stdin.write(b"stop\n")
                await self._proc.stdin.drain()
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._proc.kill()
        self._proc = None

    async def _sleep(self, sec: float):
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=sec)
        except asyncio.TimeoutError:
            pass

    # ── 扩展能力：发送目标显示名 ─────────────────────────────────────────────
    async def resolve_contacts(self, usernames: list[str], timeout: float = 8.0) -> list[dict]:
        """批量取显示名（发送端要用群名切会话，@chatroom id 搜不到）。

        2026-11-13：postmsg 拿 ``123456789@chatroom`` 当搜索词，微信搜不到就
        把正文打进当前会话——群里 @ 的回复因此没到目标群。这里按 username
        查 contact 库拿 ``nickName/remark``，发送前替换成可搜索的名字。
        """
        if not (self._proc and self._proc.returncode is None):
            raise SourceUnavailable("WCDB 助手未运行（源可能处于回退/停止状态）")
        users = [str(u) for u in dict.fromkeys(usernames) if str(u or "")]
        if not users:
            return []
        async with self._contacts_lock:
            loop = asyncio.get_running_loop()
            self._contacts_fut = loop.create_future()
            try:
                payload = json.dumps({"cmd": "contacts", "usernames": users}, ensure_ascii=False)
                self._proc.stdin.write((payload + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
                return await asyncio.wait_for(self._contacts_fut, timeout=timeout)
            except asyncio.TimeoutError:
                raise SourceUnavailable("读取联系人显示名超时") from None
            finally:
                self._contacts_fut = None

    # ── 扩展能力：会话列表（设置页的会话选择器） ────────────────────────────
    async def list_sessions(self, timeout: float = 12.0) -> list[dict]:
        if not (self._proc and self._proc.returncode is None):
            raise SourceUnavailable("WCDB 助手未运行（源可能处于回退/停止状态）")
        loop = asyncio.get_running_loop()
        self._sessions_fut = loop.create_future()
        try:
            self._proc.stdin.write(b'{"cmd":"sessions"}\n')
            await self._proc.stdin.drain()
            return await asyncio.wait_for(self._sessions_fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise SourceUnavailable("读取会话列表超时（助手可能正在开库或轮询卡住）") from None
        finally:
            self._sessions_fut = None

    async def fetch_history(self, session: str, limit: int = 30,
                            timeout: float = 8.0) -> list[dict]:
        """按会话拉最近 N 条历史（只读，不影响轮询与去重）。

        2026-12-13：助手要能回头确认「刚才那句原话」「上一条谁发的」。
        返回按 ts 升序，非文本 content 是占位（`[图片]` 等），不解密不落盘。
        """
        if not (self._proc and self._proc.returncode is None):
            raise SourceUnavailable("WCDB 助手未运行（源可能处于回退/停止状态）")
        sid = str(session or "").strip()
        if not sid:
            return []
        try:
            n = max(1, min(200, int(limit or 30)))
        except (TypeError, ValueError):
            n = 30
        async with self._history_lock:
            loop = asyncio.get_running_loop()
            rid = f"h-{int(time.time() * 1000)}-{id(self) & 0xFFFF}"
            self._history_req_id = rid
            self._history_fut = loop.create_future()
            try:
                payload = json.dumps({"cmd": "history", "session": sid,
                                      "limit": n, "req_id": rid},
                                     ensure_ascii=False)
                self._proc.stdin.write((payload + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
                return await asyncio.wait_for(self._history_fut, timeout=timeout)
            except asyncio.TimeoutError:
                raise SourceUnavailable(f"读历史超时（{n} 条，{timeout:.0f}s）") from None
            finally:
                self._history_fut = None
                self._history_req_id = ""

    # ── 语音 ────────────────────────────────────────────────────────────────
    def _voice_db(self):
        """懒加载 WeChatDB，只有碰到语音才开，常态不多占一份库。

        2026-11-17：必须显式钉住大肥鱼自己的账号——不传 account 时 WeChatDB
        按「db 最近修改时间」挑账号，主人自己的微信一活跃就会挑错库，
        Name2Id 里找不到会话，转写/ silk 全部静默落空。
        """
        db = getattr(self, "_vdb", None)
        if db is not None:
            return db
        sys.path.insert(0, str(_PLUGIN_DIR / "vendor"))
        from wechatauto.db import WeChatDB

        db = WeChatDB(
            db_dir=str(self.cfg.get("db_root") or ""),
            account=str(self.cfg.get("my_wxid") or "") or None,
            workdir=str(Path(os.environ.get("TEMP") or ".") / "wechatauto_db_voice"),
        )
        self._vdb = db
        return db

    def _image_md5_from_packed(self, session: str, local_id=None, server_id=None) -> str:
        """图片消息的真实落盘 md5：``message`` 库 ``packed_info_data``。

        2026-11-25 实测：图片 XML 里的 ``md5``（如 ``fcb518...``）不是
        ``msg/attach/.../Img/<md5>.dat`` 的文件名；文件名在 ``packed_info_data``
        的 32 位 hex 里（如 ``228b1eaa...``）。helper 用 XML md5 调 DLL/扫盘必然
        落空，图片在盘上也会被当成「微信没下载」占位。这里按 local_id 回读
        消息行，拿到 packed md5 再交给上层扫盘，不依赖 helper 的解析口径。
        """
        try:
            lid = int(local_id) if local_id not in (None, "") else 0
        except (TypeError, ValueError):
            lid = 0
        try:
            svr = int(server_id) if server_id not in (None, "") else 0
        except (TypeError, ValueError):
            svr = 0
        if not session or (lid <= 0 and svr <= 0):
            return ""
        try:
            table = f"Msg_{hashlib.md5(session.encode()).hexdigest()}"
            db = self._voice_db()
            rel_cache = getattr(self, "_image_md5_rel", "")
            rels = ([rel_cache] if rel_cache else []) + [
                rel for rel, path, _ in db._db_files
                if os.path.basename(path).startswith("message_") and rel != rel_cache
            ]
            for rel in rels:
                try:
                    conn = db._open(rel)
                except Exception:  # noqa: BLE001
                    continue
                try:
                    row = None
                    if lid:
                        row = conn.execute(
                            f'SELECT packed_info_data FROM "{table}" '
                            f'WHERE local_id=? AND local_type=3 LIMIT 1', (lid,)).fetchone()
                    if row is None and svr > 0:
                        row = conn.execute(
                            f'SELECT packed_info_data FROM "{table}" '
                            f'WHERE server_id=? AND local_type=3 LIMIT 1', (svr,)).fetchone()
                except Exception:  # noqa: BLE001 此分片没有该表
                    continue
                finally:
                    conn.close()
                if row is None:
                    continue
                if rel != rel_cache:
                    self._image_md5_rel = rel
                if not row[0]:
                    return ""
                m = re.search(rb"[0-9a-fA-F]{32}", bytes(row[0]))
                return m.group(0).decode().lower() if m else ""
        except Exception as e:  # noqa: BLE001 图片解析失败不能炸读循环
            log.warning("[wcdb] 图片 packed md5 读取失败：%s", e)
        return ""

    async def _resolve_quoted_image(self, session: str, quote: dict,
                                    trace: str = "") -> str:
        """引用图片 → 本地可读图片路径。

        微信 4.x 的 appmsg 引用图片只把 ``<refermsg><type>3</type>`` 和原图 XML
        塞在 ``content`` 里；此前 helper 把它压成 ``[图片]`` 占位，Image 组件
        根本没进消息链，模型只能说「图没加载」。这里按 refermsg 的 ``svrid``
        回读原图消息行的 ``packed_info_data``（真实落盘 md5），再走与普通图片
        相同的扫盘/解密/等落盘路径。

        引用图不保证微信已自动下载；最多等 60s，拿不到就保留原文字（由上层
        决定是否继续回复），不把整条消息吞掉。
        """
        from .wx_dat import is_low_res, materialize

        tid = str(trace or quote.get("trace_id") or "")
        md5 = str(quote.get("image_md5") or "")
        aeskey = str(quote.get("image_aeskey") or "")
        svrid = quote.get("image_svrid")
        obs.event("media", "quote_image_resolve_start", trace=tid,
                  session=session, svrid=svrid,
                  xml_md5=md5[:12] or "-")
        if svrid:
            packed = await asyncio.to_thread(
                self._image_md5_from_packed, session, None, svrid)
            if packed:
                md5 = packed
                log.info("[wcdb] 引用图片指纹改用 packed_info：%s", md5[:12])
                obs.event("media", "quote_image_packed_md5", trace=tid,
                          packed_md5=md5[:12])
        if not md5:
            obs.failure("media", "QUOTE_IMAGE_NO_MD5", trace=tid, retryable=False,
                        session=session, svrid=svrid)
            return ""

        db_root = str(self.cfg.get("db_root") or "")
        my_wxid = str(self.cfg.get("my_wxid") or "")
        path = ""
        local = ""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            found = await asyncio.to_thread(
                _find_image_on_disk, md5, db_root, my_wxid)
            if found:
                path = found
            if path:
                candidate = await asyncio.to_thread(materialize, path)
                if not candidate and aeskey:
                    candidate = await asyncio.to_thread(materialize, path, aeskey)
                if candidate:
                    local = candidate
                    if not is_low_res(local):
                        break
            await asyncio.sleep(3)

        if local:
            low = is_low_res(local)
            log.info("[wcdb] 引用图片已解析：%s（低清=%s）",
                     Path(local).name, low)
            obs.inc("imageResolved")
            obs.event("media", "quote_image_resolved", trace=tid,
                      file=Path(local).name, size=Path(local).stat().st_size,
                      lowRes=bool(low), svrid=svrid)
        else:
            log.info("[wcdb] 引用图片未拿到：md5=%s svrid=%s",
                     md5[:12] or "-", svrid or "-")
            obs.inc("imageMissing")
            obs.failure("media", "QUOTE_IMAGE_NOT_FOUND", trace=tid,
                        retryable=True, session=session, svrid=svrid,
                        md5=md5[:12] or "-")
        return local

    def _voice_svr_by_local(self, session: str, local_id) -> int:
        """local_id → 19 位 server_id。

        2026-11-18：DLL 给的 item["id"] 是 10 位短号，而 Msg_<md5> 的 server_id
        和 VoiceInfo.svr_id 都是 19 位长号，两者对不上。消息行自己带 local_id
        （表内唯一），先用它换出长号再查音频/转写。
        """
        try:
            lid = int(local_id)
        except (TypeError, ValueError):
            return 0
        try:
            table = f"Msg_{hashlib.md5(session.encode()).hexdigest()}"
            db = self._voice_db()
            for rel, path, _ in db._db_files:
                if not os.path.basename(path).startswith("message_"):
                    continue
                try:
                    conn = db._open(rel)
                except Exception:  # noqa: BLE001
                    continue
                try:
                    row = conn.execute(
                        f'SELECT server_id FROM "{table}" WHERE local_id=? AND local_type=34 LIMIT 1',
                        (lid,)).fetchone()
                except Exception:  # noqa: BLE001
                    row = None
                finally:
                    conn.close()
                if row and row[0]:
                    try:
                        return int(row[0])
                    except (TypeError, ValueError):
                        return 0
        except Exception:  # noqa: BLE001
            return 0
        return 0

    def _voice_wav(self, session: str, server_id, local_id=None) -> str:
        """语音 silk → 24k 单声道 wav，落 attachments_dir。取不到返回空串。

        微信的语音只把「界面上播放/接收过」的写进 VoiceInfo，没落盘的可能取不到；
        这时返回空串，让上层退化成"[语音]"而不是抛异常把这条消息吞掉。
        2026-11-18 修：优先用 local_id 换 19 位 server_id 再查 VoiceInfo。
        """
        try:
            svr = int(server_id)
        except (TypeError, ValueError):
            svr = 0
        if local_id:
            svr = self._voice_svr_by_local(session, local_id) or svr
        if svr <= 0:
            return ""
        try:
            import wave

            import pysilk

            db = self._voice_db()
            blob = None
            for rel, path, _ in db._db_files:
                if not os.path.basename(path).startswith("media_"):
                    continue
                conn = db._open(rel)
                try:
                    cid = conn.execute(
                        "SELECT rowid FROM Name2Id WHERE user_name=?", (session,)
                    ).fetchone()
                    if not cid:
                        continue
                    row = conn.execute(
                        "SELECT voice_data FROM VoiceInfo WHERE chat_name_id=? AND svr_id=? "
                        "ORDER BY create_time DESC LIMIT 1", (cid[0], svr)
                    ).fetchone()
                    if row and row[0]:
                        blob = bytes(row[0])
                        break
                finally:
                    conn.close()
            if not blob:
                return ""
            out_dir = Path(str(self.cfg.get("attachments_dir") or "") or
                           (Path(os.environ.get("TEMP") or ".") / "wx_voice"))
            out_dir.mkdir(parents=True, exist_ok=True)
            wav_path = out_dir / f"voice_{svr}_{int(time.time())}.wav"
            pcm = io.BytesIO()
            pysilk.decode(io.BytesIO(blob), pcm, 24000)
            data = pcm.getvalue()
            with wave.open(str(wav_path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(data)
            log.info("[wcdb] 语音已解码：%s（%.2fs）",
                     wav_path.name, len(data) / 2.0 / 24000)
            return str(wav_path)
        except Exception as e:  # noqa: BLE001
            log.warning("[wcdb] 语音解码失败 %s：%s", session[-20:], e)
            return ""

    # ── 语音：微信自带转写 ────────────────────────────────────────────────
    def _voice_transcript(self, session: str, server_id, local_id=None) -> str:
        """微信自动转文字的落库位置：message 库 Msg_<md5(session)> 表的
        packed_info_data（protobuf field5 → field2 = 转写文本）。

        2026-11-17 主人开了「自动转文字」后实测：02:27 的语音转写
        「大飞，你发条语音。」就在这个字段里，消息行自身是 zstd 的 voicemsg XML，
        VoiceInfo 只存 silk 音频，两处都没有的才真的听不到。
        读不到（还没转出来/库忙/checkpoint）返回空串，上层走 silk 兜底。

        2026-11-18 修：DLL 回给 item["id"] 的 server_id 是 10 位短号
        （如 2803000917），表里 server_id 却是 19 位（如 2715227606390915841），
        拿短号查 19 位列永远落空——群语音 14/14 占位就是这么来的。
        现在优先用 local_id（表内唯一）定位，server_id 只作兜底。
        """
        try:
            svr = int(server_id)
        except (TypeError, ValueError):
            svr = 0
        if not session or (svr <= 0 and not local_id):
            return ""
        try:
            table = f"Msg_{hashlib.md5(session.encode()).hexdigest()}"
            db = self._voice_db()
            rel_cache = getattr(self, "_voice_trans_rel", "")
            rels = ([rel_cache] if rel_cache else []) + [
                rel for rel, path, _ in db._db_files
                if os.path.basename(path).startswith("message_") and rel != rel_cache
            ]
            for rel in rels:
                try:
                    conn = db._open(rel)
                except Exception:  # noqa: BLE001 库忙（checkpoint）就换下一个
                    continue
                try:
                    row = None
                    lid = None
                    if local_id:
                        try:
                            lid = int(local_id)
                        except (TypeError, ValueError):
                            lid = None
                    if lid:
                        row = conn.execute(
                            f'SELECT packed_info_data FROM "{table}" '
                            f'WHERE local_id=? AND local_type=34 LIMIT 1', (lid,)).fetchone()
                    if row is None and svr > 0:
                        row = conn.execute(
                            f'SELECT packed_info_data FROM "{table}" '
                            f'WHERE server_id=? AND local_type=34 LIMIT 1', (svr,)).fetchone()
                except Exception:  # noqa: BLE001 此库无此表 → 试下一个
                    continue
                if row is None:
                    continue
                if rel != rel_cache:
                    self._voice_trans_rel = rel
                if row[0]:
                    return _parse_voice_transcript(bytes(row[0]))
                return ""  # 行在但 packed 还空 = 转写没回来
        except Exception as e:  # noqa: BLE001 WeChatDB 建不起来等，绝不让语音炸掉读循环
            log.warning("[wcdb] 语音转写读取失败：%s", e)
        return ""

    # ── 语音补解队列 ──────────────────────────────────────────────────────
    # 2026-11-17 实测：VoiceInfo 只在主人于微信界面点开播放后才落盘（自动转文字走
    # 服务器 ASR，不触发本地解码）；主人常常过好一阵才回听，窗口给到 60 分钟。
    _VOICE_RETRY_WINDOW_SEC = 3600
    _VOICE_RETRY_TICK_SEC = 10.0

    def _queue_voice_retry(self, item: dict) -> None:
        if len(self._voice_retry) >= 50:
            self._voice_retry.pop(0)  # 队满丢最老，别让长尾语音无限堆积
        self._voice_retry.append({"item": dict(item), "first_ts": time.time()})

    async def _voice_retry_loop(self):
        """每 10s 补解一次队列里的语音；VoiceInfo 落盘即重投。

        重投复用 _build_abm，先 discard _seen 绕过 mid 去重；补投的 item 不带
        backfill 标记，适配器按活消息处理，她会照常接话。
        """
        while not self._stop.is_set():
            await self._sleep(self._VOICE_RETRY_TICK_SEC)
            if self._stop.is_set() or not self._voice_retry:
                continue
            now = time.time()
            keep = []
            for r in self._voice_retry:
                if now - r["first_ts"] <= self._VOICE_RETRY_WINDOW_SEC:
                    keep.append(r)
                else:
                    log.warning("[wcdb] 语音补解放弃（%.0fs 没落盘）：svr=%s",
                                now - r["first_ts"],
                                str(r["item"].get("id") or "")[-18:])
            self._voice_retry = keep
            for rec in list(self._voice_retry):
                item = rec["item"]
                mid = str(item.get("id") or "")
                # 去重键是 mid:local_id，discard 必须用同一个键；
                # 只 discard(mid) 删不到，补投会被 duplicate_skip 吞掉。
                _lid = str(item.get("local_id") or "")
                self._seen.discard(f"{mid}:{_lid}" if _lid else mid)
                try:
                    abm = await self._build_abm(item)
                except Exception:  # noqa: BLE001 单条失败不影响其余
                    log.exception("[wcdb] 语音补解异常：svr=%s", mid[-18:])
                    continue
                if abm is not None:
                    txt = str(getattr(abm, "message_str", "") or "")
                    has_voice = any(type(c).__name__ == "Record"
                                    for c in (abm.message or []))
                    # 补投成功 = 拿到了音频（Record）或拿到了转写文本（不再是占位）
                    if has_voice or (txt and "没解出来" not in txt):
                        self._voice_retry.remove(rec)
                        log.info("[wcdb] 语音补解成功，补投 svr=%s", mid[-18:])
                        await self.emit(abm)

    # 2026-12-13：视频补投队列。只在主人明确指定要看某个视频时按需入队，
    # 不再常驻等待；窗口 2 分钟、10s 一跳，mp4 落盘即抽帧补投。
    _VIDEO_RETRY_WINDOW_SEC = 120
    _VIDEO_RETRY_TICK_SEC = 10.0

    def request_video_watch(self, session: str, svrid: str = "",
                             on_done=None) -> None:
        """主人指定要看视频：把被引用的那条视频消息放进按需补投队列。

        点击气泡后微信才落 mp4，这里给 2 分钟窗口让补投循环发现它。
        落盘 md5 从消息库 packed_info_data 取（实测直接含 32 位 hex）。
        2026-12-13：引用消息带 refermsg svrid 时必须按它精确回查，
        否则「最近一条视频」会在引用更早的视频时补错画面。
        """
        md5 = ""
        try:
            import hashlib
            table = f"Msg_{hashlib.md5(session.encode()).hexdigest()}"
            db = self._voice_db()
            where = "WHERE server_id=? AND local_type=43" if svrid else "WHERE local_type=43"
            args = (svrid,) if svrid else ()
            sql = (f'SELECT packed_info_data FROM "{table}" {where} '
                   f'ORDER BY create_time DESC LIMIT 1')
            for rel, path, _ in db._db_files:
                if not str(path).replace("\\", "/").endswith(("message_0.db",)):
                    continue
                try:
                    conn = db._open(rel)
                    row = conn.execute(sql, args).fetchone()
                    conn.close()
                except Exception:  # noqa: BLE001
                    continue
                if row and row[0]:
                    m = re.search(rb"[0-9a-fA-F]{32}", bytes(row[0]))
                    if m:
                        md5 = m.group(0).decode().lower()
                        break
        except Exception as e:  # noqa: BLE001
            log.warning("[wcdb] 按需视频查落盘 md5 失败：%s", e)
        item = {"session": session, "id": f"video-watch-{int(time.time())}",
                "local_id": "", "ltype": "43", "content": "[视频]",
                "ts": int(time.time()), "backfill": False,
                "media_md5": md5, "media_disk_md5": md5, "media_sec": 0}
        self._queue_video_retry(item)
        log.info("[wcdb] 按需视频入队：session=%s md5=%s", session[-20:], md5[:12] or "-")
        if on_done is not None and md5:
            self._video_watch_callbacks[md5] = on_done

    def pop_video_watch_callback(self, md5: str):
        """取走并删除该视频的补投完成回调。"""
        return self._video_watch_callbacks.pop(md5, None)

    def _queue_video_retry(self, item: dict) -> None:
        if len(self._video_retry) >= 50:
            self._video_retry.pop(0)
        self._video_retry.append({"item": dict(item), "first_ts": time.time()})

    async def _video_retry_loop(self):
        """每 10s 复查视频补投队列；mp4 落盘即重投，让模型看到 9 帧拼图。"""
        while not self._stop.is_set():
            await self._sleep(self._VIDEO_RETRY_TICK_SEC)
            if self._stop.is_set() or not self._video_retry:
                continue
            now = time.time()
            keep = []
            for r in self._video_retry:
                if now - r["first_ts"] <= self._VIDEO_RETRY_WINDOW_SEC:
                    keep.append(r)
                else:
                    log.info("[wcdb] 视频补投放弃（%.0fs 没落盘）：svr=%s",
                             now - r["first_ts"],
                             str(r["item"].get("id") or "")[-18:])
            self._video_retry = keep
            for rec in list(self._video_retry):
                item = rec["item"]
                mid = str(item.get("id") or "")
                disk_md5 = str(item.get("media_disk_md5") or "")
                path = str(item.get("media_path") or "")
                acct = str(Path(str(self.cfg.get("db_root") or "")) /
                           str(self.cfg.get("my_wxid") or ""))
                # 重新找 mp4：优先 helper 给的落盘 md5，其次 XML md5
                if not path:
                    path = await asyncio.to_thread(
                        lambda: (self._find_video_on_disk(disk_md5, acct)
                                 or self._find_video_on_disk(
                                     str(item.get("media_md5") or ""), acct)))
                if not path:
                    continue
                item["media_path"] = path
                # 补投前把附件 AveFrames 挂上；复用 _attach_video_frames 的抽帧
                await self._attach_video_frames(item)
                if not str(item.get("sheet_path") or ""):
                    continue
                # 去重键是 mid:local_id，discard 必须用同一个键；
                # 只 discard(mid) 删不到，补投会被 duplicate_skip 吞掉。
                _lid = str(item.get("local_id") or "")
                self._seen.discard(f"{mid}:{_lid}" if _lid else mid)
                try:
                    abm = await self._build_abm(item)
                except Exception:  # noqa: BLE001
                    log.exception("[wcdb] 视频补投异常：svr=%s", mid[-18:])
                    continue
                if abm is not None:
                    self._video_retry.remove(rec)
                    log.info("[wcdb] 视频补解成功，补投 svr=%s（9 帧拼图）", mid[-18:])
                    await self.emit(abm)
                    # 原消息被 adapter 扣住等这一刻；现在画面已进上下文，放行它。
                    cb = self.pop_video_watch_callback(str(disk_md5 or ""))
                    if callable(cb):
                        try:
                            res = cb()
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:  # noqa: BLE001
                            log.exception("[wcdb] 视频补投回调异常")

    @staticmethod
    def _find_video_on_disk(md5: str, account_dir: str) -> str:
        """按落盘 md5 扫 msg/video/<月>/<md5>.mp4，纯文件系统、不依赖 DLL。"""
        if not md5 or not account_dir:
            return ""
        base = Path(account_dir) / "msg" / "video"
        if not base.is_dir():
            return ""
        for pat in (f"*/{md5}.mp4", f"*/{md5}_raw.mp4"):
            for p in sorted(base.glob(pat)):
                try:
                    if p.is_file() and p.stat().st_size > 1024:
                        return str(p)
                except OSError:
                    continue
        return ""

    async def _attach_video_frames(self, item: dict) -> None:
        """视频消息：找出本地 mp4 并抽 9 帧拼图（线程里做，别堵事件循环）。

        微信只在播放/下载后才有明文 mp4；拿不到就把 sheet_path 留空，
        _build_abm 会给出「还没下载」的诚实说明，而不是假装看过。
        """
        try:
            lo = int(str(item.get("ltype") or 0)) & 0xFFFFFFFF
        except ValueError:
            return
        if lo != 43:
            return
        from . import wx_video

        md5 = str(item.get("media_md5") or "")
        path = str(item.get("media_path") or "")
        account_dir = ""
        try:
            account_dir = str(Path(str(self.cfg.get("db_root") or "")) / str(self.cfg.get("my_wxid") or ""))
        except Exception:  # noqa: BLE001
            account_dir = ""
        # 2026-12-13：helper 用 cdnthumblength 反查到的落盘 md5（封面名），
        # 比 XML md5 更能找到 mp4。优先用它再扫一次盘。
        disk_md5 = str(item.get("media_disk_md5") or "")
        if not path and disk_md5:
            path = wx_video.find_local_video(disk_md5, account_dir)
        if not path:
            # 封面：helper 已定位的优先，否则按 XML md5 兜底找
            thumb = str(item.get("media_thumb") or "") or wx_video.find_thumb(md5, account_dir)
            if not thumb and disk_md5:
                thumb = wx_video.find_thumb(disk_md5, account_dir)
            if thumb:
                item["sheet_path"] = thumb
                item["sheet_kind"] = "thumb"
            return
        sheet = await asyncio.to_thread(wx_video.prepare, path, md5 or disk_md5,
                                       int(item.get("media_sec") or 0))
        if sheet:
            item["sheet_path"] = sheet
            item["sheet_kind"] = "sheet"

    # ── 消息构造（helper 已规范化字段） ──────────────────────────────────────
    @staticmethod
    def _looks_like_file(content: str) -> bool:
        """判断这条 appmsg 是不是文件消息。

        2026-12-05 19:47 实测：正文是 `<![CDATA[2026.12.5-1真正的财富  是留下的善意.docx]]>`
        这种形态（appmsg XML 被 CDATA 包着，文件名裸露），第一版只认 `[文件]` 和
        `<appmsg>/<file`，结果没命中 → 鱼拿不到真实路径，自己编了一个 workspace 路径，
        任务执行时「图片不存在」失败。
        现在补：CDATA 里的裸文件名（常见文档/压缩/音频后缀）也算文件消息。
        """
        import re as _re
        c = str(content or "")
        if "[文件]" in c:
            return True
        low = c.lower()
        if "<appmsg" in low and ("filetype" in low or "<file" in low):
            return True
        # CDATA / 裸文件名形态
        inner = _re.sub(r"^\s*<!\[CDATA\[", "", c)
        inner = _re.sub(r"\]\]>\s*$", "", inner).strip()
        if inner and len(inner) < 200 and "\n" not in inner:
            if _re.search(
                r"\.(docx?|pdf|xlsx?|pptx?|zip|rar|7z|mp3|wav|m4a|txt|csv|md|"
                r"apk|exe|psd|ai|mp4|mov)$", inner, _re.I):
                return True
        return False

    def _resolve_inbound_file(self, content: str, ts: int) -> tuple[str, str]:
        """从消息正文解析文件名，并在微信文件目录里回扫出本地路径。

        返回 (文件名, 本地绝对路径)；拿不到路径时路径为空串。
        """
        import re as _re
        c = str(content or "")
        fname = ""
        m = _re.search(r"\[文件\]\s*([^\n\r（(]+)", c)
        if m:
            fname = m.group(1).strip()
        if not fname:
            m = _re.search(r"<title>\s*([^<]+?)\s*</title>", c, _re.I)
            if m:
                fname = m.group(1).strip()
        if not fname:
            # CDATA 包裹的裸文件名（19:47 实测形态）
            inner = _re.sub(r"^\s*<!\[CDATA\[", "", c)
            inner = _re.sub(r"\]\]>\s*$", "", inner).strip()
            if inner and len(inner) < 200 and "\n" not in inner:
                fname = inner
        if not fname:
            return "", ""
        try:
            from datetime import datetime
            month = datetime.fromtimestamp(ts or 0).strftime("%Y-%m")
        except Exception:  # noqa: BLE001
            month = ""
        roots = []
        try:
            base = Path(str(self.cfg.get("db_root") or "")) / str(self.cfg.get("my_wxid") or "")
            roots = [base / "msg" / "file" / month, base / "msg" / "file"]
        except Exception:  # noqa: BLE001
            roots = []
        for root in roots:
            if not root.is_dir():
                continue
            for cand in root.rglob(fname):
                if cand.is_file():
                    return fname, str(cand)
        return fname, ""

    async def _build_abm(self, item: dict):
        from astrbot.api.message_components import Image, Plain
        from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType

        tid = obs.touch(item)
        session = str(item.get("session") or "")
        sender = str(item.get("sender") or "")
        ltype = str(item.get("ltype") or "1")
        content = str(item.get("content") or "")
        ts = int(item.get("ts") or 0)
        mid = str(item.get("id") or "")
        # 2026-12-05 主人 19:22 实锤：微信「文字 + 文件」组合消息两条共用同一个
        # server_id（item["id"]），但 local_id 不同（916 文本 / 917 文件）。
        # 只用 mid 去重会把文件那条当重复丢掉——她只看到「1分钟后把这个文件发给爸」，
        # 于是回「文件没跟着过来呀」，主人白等一轮。
        # 去重键改成 mid + local_id：同 svrid 的不同消息不再互相吞掉。
        local_id = str(item.get("local_id") or "")
        dedup_key = f"{mid}:{local_id}" if local_id else mid
        if dedup_key and dedup_key in self._seen:
            obs.event("abm", "duplicate_skip", trace=tid, message_id=mid,
                      local_id=local_id)
            return None  # 助手重启后的重复投递过滤
        if dedup_key:
            if len(self._seen) > 8000:
                # 2026-11-26 审计 WF-04：原来这里整表清空，清空后助手重投的旧消息
                # 能再次穿过本地去重。改成只挤掉一部分，保留最近的大多数。
                for _ in range(2000):
                    self._seen.pop()
            self._seen.add(dedup_key)
        is_group = session.endswith("@chatroom")

        abm = AstrBotMessage()
        abm.self_id = str(self.cfg.get("bot_wxid") or "")
        # 昵称：helper 用通讯录解出真名（备注 > 昵称），解不出才退回 wxid。
        # 以前这里直接拿 wxid 当昵称，群聊上下文全是 wxid_xxx，她分不清谁是谁。
        display = str(item.get("nick") or "").strip() or sender or session
        abm.sender = MessageMember(sender or session, display)
        abm.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
        abm.session_id = session
        abm.message_id = mid or f"{ts}"
        abm.timestamp = ts
        abm.raw_message = item
        if is_group:
            abm.group_id = session
            abm.group = type("Group", (), {"group_id": session, "group_name": None})()
        comps = []
        lo = int(ltype or 0) & 0xFFFFFFFF      # 低 32 位 = 真实类型（3=图片）
        media_path = str(item.get("media_path") or "")
        quote = item.get("quote") if isinstance(item.get("quote"), dict) else {}
        if lo == 49 and quote.get("type") == "3":
            # 引用图片：正文仍是「（引用 某人：[图片]）…」，但把被引用的原图
            # 一并挂进 message，模型才能看图回答「这是什么型号」。
            qlocal = await self._resolve_quoted_image(session, quote, trace=tid)
            if qlocal:
                comps.append(Image(file=qlocal))
                obs.event("media", "quote_image_attached", trace=tid,
                          file=Path(qlocal).name)
        if lo == 3:
            # 图片：三级降级（2026-11-15 实测定级）：
            #   全图 .dat → 可能没落盘（微信群聊不自动下载全图）或全图密钥不同
            #   缩略图 _t.dat → 总是自动落盘、账号密钥能解（分辨率低但真实内容）
            #   占位文字 → 最后兜底
            # 实测：全图 .dat 用账号密钥解出乱码（微信 4.x 群图用不同加密），
            #       缩略图 _t.dat 同密钥解出 JPEG ✅
            # 2026-11-16 追加：helper 的 DLL 解析经常拿不到路径（图其实已落盘），
            #   media_path 为空时按 packed_info md5 直接扫盘，避免白等 TTL 只发占位。
            # 2026-11-25：helper 的 XML md5 不是落盘文件名；这里按 local_id 回读
            #   packed_info_data 的真实 md5 再扫盘，图片在盘上就不会再被误判。
            from .wx_dat import materialize, is_low_res, image_size, is_flat

            md5 = str(item.get("media_md5") or "")
            aeskey = str(item.get("media_aeskey") or "")
            has_big = item.get("media_big")
            # 先账号密钥，失败才用 XML 单图密钥。2026-11-26 实测：群图 .dat
            # 的账号密钥能解成 1080×2392，反而 XML 的 aeskey 解不出来；不能一上来
            # 就用单图密钥，否则会把本来能看的全图打成空白。
            def _mat(path: str) -> str:
                got = materialize(path)
                if got or not aeskey:
                    return got
                return materialize(path, aeskey)
            # helper 拿的是图片 XML 的 md5，不是落盘文件名。先按 local_id 回读
            # packed_info_data 的 32 位 hex；这是微信实际写在 Img/<md5>.dat 的指纹。
            packed_md5 = await asyncio.to_thread(
                self._image_md5_from_packed, session, item.get("local_id"), mid)
            if packed_md5:
                if packed_md5 != md5:
                    log.info("[wcdb] 图片指纹改用 packed_info：%s -> %s",
                             md5[:12] or "-", packed_md5[:12])
                md5 = packed_md5
                item["media_md5"] = md5
            if media_path and not Path(media_path).is_file():
                media_path = ""
            if md5:
                found = _find_image_on_disk(
                    md5,
                    str(self.cfg.get("db_root") or ""),
                    str(self.cfg.get("my_wxid") or ""),
                )
                if found:
                    media_path = found
                    log.info("[wcdb] 图片按 packed md5 扫盘命中：%s", Path(found).name)
            local = ""
            if media_path or md5:
                # 2026-11-26 主人定：看图不是「主人特权」——不管谁发的图，
                # 都得等微信把全图落盘再交给她。此前主人 60s、其他人 20s，
                # 群友的图经常只拿到 180×95 缩略图，她自然看不清。
                # 现在统一 60s（可用 image_wait_sec 覆盖），期间只要兄弟
                # .dat 变成清晰件就提前结束，不会每条都白等满窗口。
                # 另外 pending 10s 到期仍可能一个文件都没有：这里不能只在
                # media_path 非空时等，md5 已知就继续每 3s 扫一次盘。
                # image_wait_sec 现在登记进 DEFAULTS（默认 0 = 用内部默认 60s）。
                # 0 必须当「没设」处理，否则 max(1, 0) 会把等待窗口压成 1 秒，
                # 又回到只拿到缩略图的老问题。
                try:
                    wait_override = int(self.cfg.get("image_wait_sec") or 0)
                except (TypeError, ValueError):
                    wait_override = 0
                wait_sec = min(120, wait_override) if wait_override > 0 else 60
                # 2026-11-26：XML 没有 cdnbigimgurl 的，基本是表情/贴纸，
                # 不会有更清的原图；别让它们也白等 60 秒。
                if has_big is False:
                    wait_sec = 1
                deadline = time.monotonic() + wait_sec
                while time.monotonic() < deadline:
                    if not media_path and md5:
                        found = await asyncio.to_thread(
                            _find_image_on_disk, md5,
                            str(self.cfg.get("db_root") or ""),
                            str(self.cfg.get("my_wxid") or ""))
                        if found:
                            media_path = found
                            log.info("[wcdb] 图片等待中扫盘命中：%s",
                                     Path(found).name)
                    if not media_path:
                        await asyncio.sleep(3)
                        continue
                    candidate = await asyncio.to_thread(_mat, media_path)
                    if candidate:
                        local = candidate
                        if not is_low_res(local):
                            break
                        # 全图 .dat 本身就是小图（表情/贴纸，最长边 <500），
                        # 再等也不会变清；直接收，避免每条表情都卡满 60 秒。
                        if media_path.endswith(".dat") \
                                and not media_path.endswith("_t.dat"):
                            w, h = image_size(local)
                            if 0 < max(w, h) < 500:
                                log.info("[wcdb] 小图已是全图，不再等：%s",
                                         Path(local).name)
                                break
                        # 盘上只有缩略图 _t.dat：全图 .dat 可能还没落盘。
                        if media_path.endswith("_t.dat"):
                            orig = media_path[: -len("_t.dat")] + ".dat"
                            better = await asyncio.to_thread(_mat, orig)
                            if better and not is_low_res(better):
                                local = better
                                break
                    await asyncio.sleep(3)
                if local and is_low_res(local):
                    log.info("[wcdb] 图片等到最后只有缩略画质：%s", local[-60:])
                elif local:
                    log.info("[wcdb] 图片已等到清晰件：%s", Path(local).name)
            if not local and media_path:
                # 降级：缩略图（把 .dat 换成 _t.dat）
                thumb_path = media_path.replace(".dat", "_t.dat")
                if Path(thumb_path).is_file():
                    local = await asyncio.to_thread(_mat, thumb_path)
                    if local:
                        log.info("[wcdb] 全图不可用，降级用缩略图：%s", thumb_path[-60:])
            # 2026-11-26 现场（23:41 主人在群里发图，鱼答「图一片白」）：全图 wxgf
            # 解成纯色时（alpha 流被当主画面、或微信只落了白底占位），缩略图里反而
            # 有真内容——以「非纯色」为准换过去，别把白图交给模型。
            if local and is_flat(local):
                thumb_path = ""
                if media_path.endswith(".dat") and not media_path.endswith("_t.dat"):
                    thumb_path = media_path[:-4] + "_t.dat"
                if thumb_path and Path(thumb_path).is_file():
                    cand = await asyncio.to_thread(_mat, thumb_path)
                    if cand and not is_flat(cand):
                        log.info("[wcdb] 全图解成纯色，改用缩略图：%s", Path(cand).name)
                        local = cand
            if local:
                # 2026-11-16 糊图根因修：微信群不自动下载原图，盘上「原图」.dat
                # 实为 504px 中图。低清时先试兄弟原图变体；拿不到更清的就用现有图，
                # 不再把「只有缩略画质」写进消息文本——用户明确要求看不到就算了。
                if is_low_res(local):
                    # 全图 .dat 自己也可能只是微信下发的预览版；同目录的 _h.dat
                    # 才是真正标清/原图，优先换过去再判一次画质。
                    if media_path.endswith(".dat") \
                            and not media_path.endswith("_t.dat") \
                            and not media_path.endswith("_h.dat"):
                        orig = media_path[:-4] + "_h.dat"
                        if Path(orig).is_file():
                            better = await asyncio.to_thread(_mat, orig)
                            if better and not is_low_res(better):
                                local = better
                    for suf in ("_h.dat", "_t.dat"):
                        if media_path.endswith(suf):
                            orig = media_path[: -len(suf)] + ".dat"
                            better = await asyncio.to_thread(_mat, orig)
                            if better and not is_low_res(better):
                                local = better
                            break
                    if is_low_res(local):
                        log.info("[wcdb] 图片只有缩略画质：%s", local[-60:])
                comps.append(Image(file=local))
                obs.inc("imageResolved")
                obs.event("media", "image_resolved", trace=tid,
                          file=Path(local).name,
                          size=Path(local).stat().st_size,
                          lowRes=bool(is_low_res(local)),
                          source="plain")
                text = "[图片]"
            else:
                # 2026-11-25 主人反馈：图拿不到就别第一时间说「看不到」。
                # 纯图片消息直接静默丢弃，不把占位文案喂给模型；带文字的消息
                # 仍由微信另一条文本消息进入链路，不受影响。
                log.info("[wcdb] 图片未拿到，静默丢弃：path=%s note=%s",
                         (media_path or "-")[-60:], str(item.get("media_note") or "-")[:60])
                obs.inc("imageMissing")
                obs.failure("media", "IMAGE_NOT_FOUND", trace=tid,
                            retryable=True, session=session,
                            local_id=item.get("local_id"),
                            server_id=item.get("server_id"),
                            media_md5=str(md5 or "")[:12],
                            note=str(item.get("media_note") or "")[:120])
                return None
        elif lo == 43:
            # 2026-12-13 主人定调：没看到视频就别自报家门。
            # 视频消息默认静默——不塞「没下载/没落盘/别猜内容」这类负面文案，
            # 也不进常驻补投队列。只有主人明确指定要看某个视频时，才由
            # adapter 走「点击气泡触发下载 → mp4 落盘 → 抽帧补投」的路径。
            # 封面只是届时按需挂的线索，平时不打扰模型上下文。
            sec = int(item.get("media_sec") or 0)
            sheet = str(item.get("sheet_path") or "")
            kind = str(item.get("sheet_kind") or "")
            tag = f"[视频{(' ' + str(sec) + ' 秒') if sec else ''}]"
            if sheet and Path(sheet).is_file() and kind == "sheet":
                comps.append(Image(file=sheet))
                text = f"{tag}（附 9 帧拼图，没有声音）"
            elif content and content not in ("[视频]", "[空消息]"):
                text = content
            else:
                text = tag
            comps.append(Plain(text))
        elif lo == 34:
            # 语音：silk 从 media_*.db 的 VoiceInfo 按 svr_id 取，解成 24k mono wav，
            # 包成 Record 交给 AstrBot。preprocess_stage 会用 provider_stt_settings
            # 里配的 whisper-local（本机 6191 的 SenseVoice）自动转成文字再喂给模型，
            # 所以这里不用自己调 ASR，转写失败也能退回"[语音]"不崩。
            from astrbot.api.message_components import Record

            # 转写优先（微信自动转文字，不用等播放）；silk 兜底（主人播放后落盘）
            lid = item.get("local_id")
            transcript = await asyncio.to_thread(self._voice_transcript, session, mid, lid)
            if transcript:
                comps.append(Plain(transcript))
                text = transcript
                self._voice_retry = [r for r in self._voice_retry
                                     if str(r["item"].get("id") or "") != mid]
                log.info("[wcdb] 语音走微信转写：%s", transcript[:40])
            else:
                wav = await asyncio.to_thread(self._voice_wav, session, mid, lid)
                if wav:
                    comps.append(Record.fromFileSystem(wav))
                    text = "[语音]"
                    # 解出来了就把补解队列里同一条撤掉，防止补投重复
                    self._voice_retry = [r for r in self._voice_retry
                                         if str(r["item"].get("id") or "") != mid]
                else:
                    comps.append(Plain("[语音]"))
                    text = "[语音]（这条音频没解出来，听不见内容）"
                    log.warning("[wcdb] 语音取不到音频：session=%s svr=%s（进补解队列）",
                                session[-24:], str(mid)[-18:])
                    self._queue_voice_retry(item)
        elif lo == 49 and self._looks_like_file(content):
            # 2026-12-05 主人 19:22 实锤：文件消息（ltype 低 32 位 = 49）以前只落成
            # `[文件] 文件名` 的 Plain 文本，鱼知道有文件却拿不到本体，
            # 「把这个文件发给爸」这类任务就做不了。
            # 微信 4.x 把收到的文件落在 <db_root>/<my_wxid>/msg/file/YYYY-MM/，
            # 这里按消息里的文件名回扫盘，找到就挂 File 组件 + 把路径写进正文，
            # 桥的 wechat_schedule 才能拿 file 参数排定时转发。
            fname, fpath = self._resolve_inbound_file(content, ts)
            if fpath:
                try:
                    from astrbot.api.message_components import File as _FileComp
                    comps.append(_FileComp(file=fpath, name=fname))
                except Exception:  # noqa: BLE001
                    pass
                text = f"[文件] {fname}（本地路径 {fpath}）"
                obs.event("media", "inbound_file_attached", trace=tid,
                          file=fname, path=fpath)
                log.info("[wcdb] 收到文件并落盘定位：%s → %s", fname, fpath)
            else:
                text = f"[文件] {fname}（微信还没落盘，暂时拿不到本体）" if fname \
                    else (content or "[文件]")
            comps.append(Plain(text))
        else:
            comps.append(Plain(content or "[空消息]"))
            text = content or "[空消息]"
        abm.message = comps
        abm.message_str = text
        comps_name = [type(c).__name__ for c in comps]
        obs.inc("abmBuilt")
        if comps_name == ["Plain"]:
            obs.inc("inboundPlainOnly")
        obs.event("abm", "built", trace=tid,
                  message_id=mid, session=session,
                  components=comps_name,
                  text=obs.preview(text),
                  quote_type=quote.get("type") if quote else None,
                  image_count=comps_name.count("Image"))
        try:
            abm.dsh_trace_id = tid
        except Exception:  # noqa: BLE001
            pass
        return abm
