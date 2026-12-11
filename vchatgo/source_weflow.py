# -*- coding: utf-8 -*-
"""WeFlowPushSource：订阅 WeFlow(5031) 的 SSE 推送（wcdb 源不可用时的回退源）。

SSE 端点 /api/v1/push/messages?access_token=…；事件数据 JSON 与 WeFlow REST 消息
同构（sessionId/talkerId/sourceName/groupName/content/type/serverId/localId/timestamp/
isSend）。图片经 /api/v1/messages?talker&media=true 定位 mediaUrl 下载（还原自
bridge_core._fetch_wechat_image）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import aiohttp

from astrbot.api import logger as log


class WeFlowPushSource:
    def __init__(self, cfg: dict, emit, on_status=None):
        self.cfg = cfg
        self.emit = emit
        self._on_status = on_status or (lambda **kw: None)
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def run(self):
        base = str(self.cfg.get("weflow_base_url") or "http://127.0.0.1:5031").rstrip("/")
        token = str(self.cfg.get("weflow_access_token") or "")
        url = f"{base}/api/v1/push/messages?access_token={token}"
        backoff = 3
        while not self._stop.is_set():
            try:
                timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=None)
                async with aiohttp.ClientSession(timeout=timeout) as http:
                    async with http.get(url) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"SSE HTTP {resp.status}")
                        log.info("[weflow] SSE 已连接 %s", base)
                        self._on_status(state="up", source="weflow", dbOpen=None,
                                        helperPid=None, last_error="")
                        backoff = 3
                        buffer = b""
                        async for chunk in resp.content.iter_any():
                            if self._stop.is_set():
                                break
                            buffer += chunk
                            while b"\n" in buffer:
                                line, buffer = buffer.split(b"\n", 1)
                                line = line.strip()
                                if not line.startswith(b"data:"):
                                    continue
                                data = line[5:].strip()
                                if not data or data == b"[DONE]":
                                    continue
                                try:
                                    payload = json.loads(data.decode("utf-8", "replace"))
                                except Exception:
                                    continue
                                abm = await self._build_abm(payload, http)
                                if abm is not None:
                                    await self.emit(abm)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("[weflow] SSE 断开：%s（%ss 后重连）", e, backoff)
                self._on_status(state="degraded", source="weflow", last_error=str(e))
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    backoff = min(backoff + 2, 30)

    async def stop(self):
        self._stop.set()
        if self._task:
            self._task.cancel()

    # ── 消息构造 ────────────────────────────────────────────────────────────
    def _is_own(self, payload: dict) -> bool:
        if payload.get("isSend") in (True, 1, "1"):
            return True
        name = str(payload.get("sourceName") or "")
        return name and name in [str(n) for n in (self.cfg.get("bot_nicknames") or [])]

    async def _build_abm(self, payload: dict, http: aiohttp.ClientSession):
        from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType
        from astrbot.api.message_components import Image, Plain

        if self._is_own(payload):
            return None
        session = str(payload.get("sessionId") or payload.get("talkerId") or "")
        if not session:
            return None
        name = str(payload.get("sourceName") or session)
        mtype = str(payload.get("type") or payload.get("msgType") or "text")
        content = str(payload.get("content") or "")
        ts = int(payload.get("timestamp") or 0) or int(time.time() * 1000)
        ts_s = ts // 1000 if ts > 1e12 else ts
        is_group = session.endswith("@chatroom")

        comps: list = []
        text = content or "[空消息]"
        if mtype == "image" or (mtype != "text" and "图片" in content and len(content) < 12):
            path = await self._fetch_image(payload, http)
            if path:
                comps.append(Image.fromFileSystem(path))
                text = "[图片]"
            else:
                comps.append(Plain("[图片]"))
                text = "[图片]"
        elif mtype == "emoji":
            comps.append(Plain("[表情包]"))
            text = "[表情包]"
        elif mtype == "file":
            comps.append(Plain(f"[文件:{content}]"))
            text = f"[文件:{content}]"
        elif mtype == "voice":
            comps.append(Plain("[语音]"))
            text = "[语音]"
        else:
            comps.append(Plain(content or "[空消息]"))

        abm = AstrBotMessage()
        abm.self_id = str(self.cfg.get("bot_wxid") or "")
        abm.sender = MessageMember(str(payload.get("talkerId") or session), name)
        abm.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
        abm.session_id = session
        abm.message_id = str(payload.get("serverId") or payload.get("rawid") or f"{ts}")
        abm.timestamp = ts_s
        abm.raw_message = payload
        if is_group:
            abm.group_id = session
            abm.group = type("Group", (), {"group_id": session,
                                           "group_name": str(payload.get("groupName") or None)})()
        abm.message = comps
        abm.message_str = text
        return abm

    async def _fetch_image(self, payload: dict, http: aiohttp.ClientSession) -> str | None:
        """还原 bridge_core._fetch_wechat_image：定位 mediaUrl → 下载落盘。"""
        base = str(self.cfg.get("weflow_base_url") or "").rstrip("/")
        token = str(self.cfg.get("weflow_access_token") or "")
        talker = str(payload.get("sessionId") or payload.get("talkerId") or "")
        if not (base and token and talker):
            return None
        server_id = payload.get("serverId") or payload.get("rawid")
        local_id = payload.get("localId")
        ts = int(payload.get("timestamp") or 0)
        # 2026-11-26 审计 WF-08：attachments_dir 为空时 Path("") / "wechat_images"
        # 是进程 CWD 下的相对目录，图会落在谁也想不到的地方（AstrBot 的 CWD 是
        # 安装目录，里面混进聊天图）。兜底改到 TEMP 下固定子目录，至少位置可预期。
        base_dir = str(self.cfg.get("attachments_dir") or "").strip()
        if not base_dir:
            import tempfile

            base_dir = str(Path(tempfile.gettempdir()) / "vchatgo")
        save_dir = Path(base_dir) / "wechat_images"
        save_dir.mkdir(parents=True, exist_ok=True)

        for attempt, delay in enumerate((0.0, 0.45, 0.8, 1.6), start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                params = {"access_token": token, "talker": talker,
                          "media": "true", "limit": 30}
                if attempt < 4:
                    if server_id:
                        params["server_id"] = str(server_id)
                    if local_id:
                        params["local_id"] = str(local_id)
                elif ts > 0:
                    params["start"] = str(max(0, ts // 1000 - 20))
                    params["end"] = str(ts // 1000 + 30)
                async with http.get(f"{base}/api/v1/messages", params=params) as r:
                    if r.status != 200:
                        continue
                    data = await r.json(content_type=None)
                messages = data if isinstance(data, list) else data.get("messages") or data.get("data") or []
                selected = self._select_media_message(messages, payload, attempt < 4)
                media_url = str((selected or {}).get("mediaUrl") or "").strip()
                if not media_url:
                    continue
                if media_url.startswith("/"):
                    media_url = base + media_url
                sep = "&" if "?" in media_url else "?"
                dl = media_url if "access_token=" in media_url else f"{media_url}{sep}access_token={token}"
                async with http.get(dl) as r2:
                    if r2.status != 200:
                        continue
                    body = await r2.read()
                ctype = r2.headers.get("Content-Type", "").lower()
                ext = ".jpg"
                for probe, e in (("png", ".png"), ("gif", ".gif"), ("webp", ".webp")):
                    if probe in ctype:
                        ext = e
                ident = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(server_id or local_id or int(time.time() * 1000)))[:80]
                path = save_dir / f"wechat_{ident}_{int(time.time() * 1000)}{ext}"
                path.write_bytes(body)
                log.info("[weflow] 图片已保存 %s（attempt=%s）", path, attempt)
                return str(path)
            except Exception as e:
                log.warning("[weflow] 图片获取异常 attempt=%s：%s", attempt, e)
        return None

    def _select_media_message(self, messages, payload: dict, exact: bool):
        if not isinstance(messages, list):
            return None
        sid = str(payload.get("serverId") or payload.get("rawid") or "")
        lid = str(payload.get("localId") or "")
        for m in messages:
            if not isinstance(m, dict):
                continue
            if exact and sid and str(m.get("serverId") or "") == sid and str(m.get("localId") or "") == lid:
                return m
        if exact:
            return None
        ts = int(payload.get("timestamp") or 0) // 1000
        best, best_diff = None, 10**9
        for m in messages:
            if not isinstance(m, dict) or not (m.get("mediaUrl") or m.get("mediaType") == "image"):
                continue
            diff = abs(int(m.get("timestamp") or 0) // 1000 - ts)
            if diff < best_diff:
                best, best_diff = m, diff
        return best if best_diff <= 60 else None
