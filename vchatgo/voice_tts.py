# -*- coding: utf-8 -*-
"""火山引擎 TTS（seed-icl-2.0 单向流接口）客户端。

配置沿用 AstrBot 的 volc-tts provider 字段：
    appid / token / voice / resource

接口返回 NDJSON：每行 {"code":0,"data":"<base64 mp3 分片>"}，
把分片拼起来就是完整 MP3。
"""
from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path

from astrbot.api import logger as log

API_BASE = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"

class VolcanoTTS:
    def __init__(self, appid: str, token: str, speaker: str,
                 resource: str = "seed-icl-2.0", timeout: float = 40.0,
                 speech_rate: int = 0) -> None:
        self.appid = str(appid or "")
        self.token = str(token or "")
        self.speaker = str(speaker or "")
        self.resource = str(resource or "seed-icl-2.0")
        self.timeout = timeout
        # 2026-12-07：语速可配（实测复刻音色只认 speech_rate，
        # loudness_rate/pitch/emotion 被静默忽略，所以不放开那几个）。
        try:
            self.speech_rate = max(-100, min(200, int(speech_rate or 0)))
        except (TypeError, ValueError):
            self.speech_rate = 0

    @property
    def ready(self) -> bool:
        return bool(self.appid and self.token and self.speaker)

    async def synth(self, text: str, out_dir: str) -> str:
        """文本 → 本地 mp3 路径；失败返回空串。"""
        text = (text or "").strip()
        if not text:
            return ""
        if not self.ready:
            log.warning("[tts] 火山 TTS 未配置（appid/token/voice 缺一不可）")
            return ""

        import aiohttp

        headers = {
            "Content-Type": "application/json",
            # 2026-11-29：bridge 的 _volcano_tts 实测用的是 X-Api-App-Key。
            # 这里同时带上 Id/Key 两个 appid 头，避免不同火山端点只认其中一个。
            "X-Api-App-Id": self.appid,
            "X-Api-App-Key": self.appid,
            "X-Api-Access-Key": self.token,
            "X-Api-Resource-Id": self.resource,
        }
        audio = {"format": "mp3", "sample_rate": 24000}
        if self.speech_rate:
            audio["speech_rate"] = self.speech_rate
        payload = {
            "user": {"uid": str(uuid.uuid4())},
            "req_params": {
                "text": text,
                "speaker": self.speaker,
                "audio_params": audio,
            },
        }
        chunks: list[bytes] = []
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(API_BASE, json=payload, headers=headers) as resp:
                    if resp.status != 200:
                        body = (await resp.text())[:300]
                        log.error("[tts] HTTP %s：%s", resp.status, body)
                        return ""
                    async for raw_line in resp.content:
                        line = raw_line.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        code = obj.get("code")
                        # 火山 v3 单向流用 20000000 表示「正常结束」，不是错误。
                        # 2026-11-16 实测：把它当错误会让每次合成都返回空 mp3。
                        if code not in (0, 20000000, None):
                            log.error("[tts] 返回错误 code=%s msg=%s", code, obj.get("message"))
                            return ""
                        data = obj.get("data")
                        if data:
                            chunks.append(base64.b64decode(data))
        except Exception as e:  # noqa: BLE001
            log.error("[tts] 合成失败：%s", e)
            return ""

        if not chunks:
            log.error("[tts] 合成结果为空")
            return ""

        out = Path(out_dir) / f"tts_{uuid.uuid4().hex[:12]}.mp3"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"".join(chunks))
        log.info("[tts] 语音合成 %d 字节 → %s（%d 字）", out.stat().st_size, out.name, len(text))
        return str(out)

class EdgeTTS:
    """微软 Edge 在线 TTS（免费、无需凭据），火山未配置时的自动兜底。

    2026-12-08 主人睡前：「醒来我要看到鱼能正常说话发图发语音」。
    三条发送链路（文本/图片/语音）都已用微信库内容级验收通过，
    但 `voice_tts_appid/token/voice` 全空 → 模型输出 [[voice]] 时
    `_tts_to_mp3` 返回空串，鱼永远不会主动开口。环境里 edge_tts 已装，
    实测可合成中文 mp3，故接成兜底，让「想说话」就能真的发声。
    """
    def __init__(self, voice: str = "zh-CN-XiaoxiaoNeural",
                 rate: str = "+0%", timeout: float = 45.0) -> None:
        self.voice = str(voice or "zh-CN-XiaoxiaoNeural")
        self.rate = str(rate or "+0%")
        self.timeout = float(timeout)

    @property
    def ready(self) -> bool:
        try:
            import edge_tts  # noqa: F401
            return True
        except ImportError:
            return False

    async def synth(self, text: str, out_dir: str) -> str:
        text = (text or "").strip()
        if not text or not self.ready:
            return ""
        import asyncio
        import uuid
        import edge_tts
        out = Path(out_dir) / f"tts_edge_{uuid.uuid4().hex[:12]}.mp3"
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            comm = edge_tts.Communicate(text, self.voice, rate=self.rate)
            await asyncio.wait_for(comm.save(str(out)), timeout=self.timeout)
        except Exception as e:  # noqa: BLE001
            log.error("[tts] Edge TTS 合成失败：%s", e)
            return ""
        if not out.is_file() or out.stat().st_size < 512:
            return ""
        log.info("[tts] Edge TTS 合成 %d 字节 → %s（%d 字，voice=%s）",
                 out.stat().st_size, out.name, len(text), self.voice)
        return str(out)

