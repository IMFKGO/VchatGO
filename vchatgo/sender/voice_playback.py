# -*- coding: utf-8 -*-
"""微信语音气泡的音频播放通道（虚拟声卡版）。

微信「按住右 Alt」录音时，抓的是系统**默认录音设备**的声音。
把虚拟声卡（VB-CABLE）设为默认录音设备后，这里只要把 MP3 播到
CABLE Input（同名回环的另一端就是 CABLE Output），微信就能录到。

三个回调对应 uia_sender.send_voice_file 的签名：
    prepare_audio(path, device) -> (request_id, error, code)
    start_audio(request_id)     -> bool
    wait_audio(request_id, timeout, can_continue) -> (ok, error)
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path

from astrbot.api import logger as log

# 微信单条语音上限 60s；留 1s 余量，避免卡在边界被判超长
MAX_VOICE_SEC = 60.0

class VoicePlaybackChannel:
    def __init__(self, ffmpeg_dir: str = "") -> None:
        self._ffmpeg_dir = ffmpeg_dir
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        if ffmpeg_dir:
            os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")

    # ── 设备解析 ──────────────────────────────────────────────────────────
    @staticmethod
    def resolve_device(keyword: str) -> int | str | None:
        """把配置里的设备名映射成 sounddevice 的索引；默认录音设备另算。"""
        try:
            import sounddevice as sd
        except Exception as e:  # noqa: BLE001
            log.error("[voice] 缺少 sounddevice，无法播放语音：%s", e)
            return None
        devices = sd.query_devices()
        hits = []
        for idx, d in enumerate(devices):
            if d["max_output_channels"] <= 0:
                continue
            name = str(d["name"])
            if keyword and keyword.casefold() in name.casefold():
                hits.append((idx, name))
        if not hits:
            log.error("[voice] 找不到输出设备：%r", keyword)
            return None
        # 2026-11-16 实测（VB-CABLE 端点报 44100）：DirectSound 与 MME 能开能放，
        # WASAPI 因播放 48000 / 录音 44100 不一致报 Invalid sample rate，
        # WDM-KS 直接 DeviceIoControl 失败。按可用性排序，别让后者抢先命中。
        apis = sd.query_hostapis()
        devs = sd.query_devices()
        rank = {"Windows DirectSound": 0, "MME": 1, "Windows WASAPI": 5, "WDM-KS": 9}
        hits.sort(key=lambda t: rank.get(str(apis[devs[t[0]]["hostapi"]]["name"]), 4))
        for idx, _name in hits:
            for rate in (48000, 44100):
                try:
                    sd.check_output_settings(device=idx, samplerate=rate, channels=2)
                    return idx
                except Exception:
                    continue
        return hits[0][0]

    # ── 音频准备 ──────────────────────────────────────────────────────────
    def _ffmpeg_path(self) -> str:
        if self._ffmpeg_dir:
            p = Path(self._ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if p.is_file():
                return str(p)
        import shutil

        w = shutil.which("ffmpeg")
        if w:
            return w
        raise RuntimeError("找不到 ffmpeg（检查 voice_ffmpeg_dir）")

    def _load_pcm(self, path: str, rate: int = 44100):
        """MP3 → (numpy float32 双声道, duration)；按设备实际采样率重采样。

        2026-11-16 改用 ffmpeg 直出裸 PCM：之前走 pydub，pydub 要先调 ffprobe
        读元信息，而 D:\\AstrBot\\ffmpeg\\bin 里只有 ffmpeg.exe，于是每次都在
        ``from_file`` 处报 [WinError 2]，语音一条都发不出去。
        """
        import subprocess

        import numpy as np

        rate = int(rate) or 44100
        cmd = [self._ffmpeg_path(), "-v", "error", "-i", path,
               "-f", "s16le", "-ac", "2", "-ar", str(rate), "-"]
        r = subprocess.run(cmd, capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not r.stdout:
            err = (r.stderr or b"").decode("utf-8", "replace").strip()[-300:]
            raise RuntimeError(f"ffmpeg 解码失败 rc={r.returncode} {err}")
        raw = np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        if raw.size % 2:
            raw = raw[:-1]
        duration = raw.size / 2.0 / rate
        if duration > MAX_VOICE_SEC:
            raise ValueError("voice_too_long")
        return raw.reshape(-1, 2), duration

    def prepare(self, path: str, device: str) -> tuple[str, str, str]:
        """校验时长与设备，登记一个播放作业。"""
        dev = self.resolve_device(device)
        if dev is None:
            return "", f"输出设备不可用：{device}", "device_missing"
        try:
            import sounddevice as sd
            rate = int(round(float(sd.query_devices(dev)["default_samplerate"]))) or 44100
        except Exception:  # noqa: BLE001
            rate = 44100
        try:
            pcm, duration = self._load_pcm(path, rate)
        except ValueError:
            return "", f"{int(MAX_VOICE_SEC)} 秒超过微信语音上限", "voice_too_long"
        except Exception as e:  # noqa: BLE001
            log.error("[voice] 解码 MP3 失败 %s：%s", os.path.basename(path), e)
            return "", f"解码失败：{e}", "decode_failed"

        rid = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[rid] = {
                "path": path, "device": dev, "rate": rate, "duration": duration,
                "pcm": pcm,  # 解码一次就够，start 不再重复解
                "stop": threading.Event(), "thread": None, "done": threading.Event(),
                "error": "", "started": False,
            }
        log.info("[voice] 预检通过：%s（%.1fs，设备 %s）", os.path.basename(path), duration, dev)
        return rid, "", ""

    # ── 播放 ──────────────────────────────────────────────────────────────
    def start(self, request_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False
        pcm = job.get("pcm")
        if pcm is None:
            try:
                pcm, _ = self._load_pcm(job["path"], job.get("rate") or 44100)
            except Exception as e:  # noqa: BLE001
                job["error"] = f"重新解码失败：{e}"
                return False

        def run() -> None:
            try:
                import sounddevice as sd
                with sd.OutputStream(samplerate=int(job.get("rate") or 44100), channels=2,
                                     dtype="float32", device=job["device"]) as stream:
                    chunk = 4800  # 100ms
                    for i in range(0, len(pcm), chunk):
                        if job["stop"].is_set():
                            break
                        stream.write(pcm[i:i + chunk])
                if job["stop"].is_set():
                    job["error"] = "已取消"
            except Exception as e:  # noqa: BLE001
                job["error"] = str(e)
                log.error("[voice] 播放到虚拟声卡失败：%s", e)
            finally:
                job["done"].set()

        t = threading.Thread(target=run, name=f"wx-voice-{request_id}", daemon=True)
        job["thread"] = t
        job["started"] = True
        t.start()
        return True

    def wait(self, request_id: str, timeout: float, can_continue=None) -> tuple[bool, str]:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False, "作业丢失"
        # 2026-11-26 审计 WF-05：三条出口（会话变化 / 超时 / 正常）原来都不清理作业，
        # release() 定义了却全插件无人调用，整段 float32 PCM 按语音条数只增不减。
        # 收口放 finally，任何出口都释放；播放线程持的是本地引用，pop 不影响它跑完。
        try:
            deadline = time.monotonic() + max(1.0, timeout)
            while time.monotonic() < deadline:
                if job["done"].wait(0.15):
                    break
                if can_continue is not None and not can_continue():
                    job["stop"].set()
                    return False, "会话状态已变化"
            else:
                job["stop"].set()
                return False, "播放超时"
            err = job.get("error") or ""
            return (not err), err
        finally:
            self.release(request_id)

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False
        job["stop"].set()
        return True

    def release(self, request_id: str) -> None:
        with self._lock:
            self._jobs.pop(request_id, None)
