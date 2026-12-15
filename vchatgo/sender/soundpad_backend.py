# -*- coding: utf-8 -*-
"""微信语音的 Soundpad 后端。

为什么不走虚拟声卡：VB-CABLE 方案必须把默认录音临时切成 CABLE Output，那段
时间里游戏/语音软件的通信麦克风会被抢走（用户实测开麦直接哑）。Soundpad 不是
独立声卡，它的注入驱动挂在**真实麦克风端点**上（注册表 UniteFx 下就是 DJI
Mic Mini 的录音端点 GUID），播放时由 APO 混进麦克风信号链，默认录音设备完全
不用改。

2026-11-17 实测（DJI WASAPI 16k 采集流）：
  - ``DoPlaySound(286,false,true)`` 播 2s/1000Hz 纯音 → 频谱峰 1000Hz、占比 0.573
    （b.. 前 peak 0.0205，播时 0.3923）
  - 把同一路径的 mp3 覆盖成纯音再播，读到的就是新内容 → **每次播放都重新读盘**，
    所以插件只要把新语音覆盖写到固定路径即可，不需要动 Soundpad 库。

两个坑（都已在代码里处理）：
  - 直接运行 Soundpad.exe 会被 DRM 拦成空壳（弹「请首先运行 Steam」），此时
    ``-rc`` 会卡满 25 秒。必须先用 ``steam://rungameid/<appid>`` 拉起 Steam 实例。
  - 库文件是明文 XML，但 CLI 没有 DoAddSound，伪造条目会被静默丢弃。所以条目
    由用户在 GUI 里拖一次建好，这里只负责按 title 反查它的 1-based 序号。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from astrbot.api import logger as log

from .voice_playback import MAX_VOICE_SEC, VoicePlaybackChannel

STEAM_URI = "steam://rungameid/{appid}"

# 2026-11-18（主人反馈「声音太小，后面还有一段莫名其妙的空白」）：
# 火山 TTS 原始输出实测 mean -12.5dB / max -1.6dB，本来就不算响；转码成 64k
# 再掉到 -16dB，微信里听着就发虚。尾部那段空白是 TTS 自带的收尾静音，
# 以前只是原样截到 60 秒，没人管首尾。这里统一裁掉首尾静音再拉到 -14 LUFS
# （接近播客语音的响度），并把比特率提到 96k 保留齿音。
VOICE_AF = (
    "silenceremove=start_periods=1:start_duration=0.05:start_threshold=-45dB,"
    "areverse,"
    "silenceremove=start_periods=1:start_duration=0.05:start_threshold=-45dB,"
    "areverse,"
    # 2026-11-18 实测对比（同一段 5.2s 语音）：
    #   仅裁静音 -15.4dB / loudnorm -16.8dB / dynaudnorm -15.9dB / volume+6dB -10.8dB
    # 火山出来的音频峰值本来就在 -1.6dB，不能大抬，+6dB 配 alimiter 是最稳的一档。
    "volume=6dB,alimiter=limit=0.92"
)


class SoundpadChannel(VoicePlaybackChannel):
    """与 VoicePlaybackChannel 同接口，但播放交给 Soundpad 的 APO 注入。"""

    def __init__(self, exe: str = "", appid: str = "629520", voice_file: str = "",
                 title: str = "wechat_voice", ffmpeg_dir: str = "") -> None:
        super().__init__(ffmpeg_dir=ffmpeg_dir)
        self.exe = str(exe or "")
        self.appid = str(appid or "629520")
        self.voice_file = str(voice_file or "")
        self.title = str(title or "wechat_voice")
        self._index_cache: tuple[float, int] = (0.0, 0)

    # ── 库文件与序号 ──────────────────────────────────────────────────────
    @staticmethod
    def _library_path() -> Path:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "Leppsoft" / "soundlist.spl"

    def resolve_index(self) -> int:
        """按 title 反查条目在根列表的 1-based 序号；找不到返回 0。

        序号必须从库文件现算：用户在列表前面插入/删除音效都会让写死的值失效。
        结果按库文件的 mtime 缓存，库没变就不重读。
        """
        p = self._library_path()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            log.error("[soundpad] 找不到库文件：%s", p)
            return 0
        if self._index_cache[0] == mtime and self._index_cache[1]:
            return self._index_cache[1]
        try:
            txt = p.read_text(encoding="utf-8-sig")
        except Exception as e:  # noqa: BLE001
            log.error("[soundpad] 读库失败：%s", e)
            return 0
        m = re.search(r'<Sound [^>]*title="' + re.escape(self.title) + r'"[^>]*/>', txt)
        if not m:
            log.error("[soundpad] 库里没有 title=%r 的条目（先在 GUI 里拖一次音频进去）",
                      self.title)
            return 0
        idx = txt[: m.start()].count("<Sound ") + 1
        self._index_cache = (mtime, idx)
        log.info("[soundpad] 条目 %r → 序号 %d", self.title, idx)
        return idx

    # ── 进程 ──────────────────────────────────────────────────────────────
    @staticmethod
    def _running() -> bool:
        try:
            # 2026-12-15 修：tasklist 输出是 GBK（中文 Windows），text=True
            # 用 utf-8 解码会在读线程抛 UnicodeDecodeError → 返回 False，
            # 导致明明 Soundpad 在跑却误判为没跑、又去 Steam 拉一次。
            # 与同文件 _rc() 的 12-08 修复保持一致：收 bytes 手动解码。
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Soundpad.exe", "/NH"],
                               capture_output=True, text=False, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (r.stdout or b"").decode("gbk", errors="replace")
        except Exception:  # noqa: BLE001
            return False
        return "Soundpad.exe" in out

    def _ensure_running(self, timeout: float = 45.0) -> bool:
        if self._running():
            return True
        log.info("[soundpad] 未运行，通过 Steam 拉起（appid=%s）", self.appid)
        try:
            os.startfile(STEAM_URI.format(appid=self.appid))  # noqa: S606
        except Exception as e:  # noqa: BLE001
            log.error("[soundpad] 调用 Steam 失败：%s", e)
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._running():
                # 2026-12-03：2 秒只够进程出现，不够 Soundpad 主窗加载完。
                # 实测进程起来后约 4 秒 Soundpad 窗口才弹到前台，正好在
                # 微信被 activate 之后把焦点顶走，语音被守卫否决。这里等
                # 8 秒，让 Steam/Soundpad 的首启抢焦点窗口彻底过去。
                log.info("[soundpad] 进程已起，等 Soundpad 窗口/驱动稳定 8s")
                time.sleep(8.0)
                return True
            time.sleep(1.0)
        log.error("[soundpad] 等了 %.0fs 仍没起来", timeout)
        return False

    def _rc(self, command: str, timeout: float = 6.0) -> tuple[int, str]:
        if not self.exe or not Path(self.exe).is_file():
            return -1, f"Soundpad.exe 不存在：{self.exe}"
        try:
            # 2026-12-08：Soundpad -rc 的 stdout 是中文 GBK，text=True 的
            # reader thread 用 utf-8 解码会抛 UnicodeDecodeError（实测语音
            # 发送成功但日志里炸两条线程异常）。改成收 bytes 再手动解码。
            r = subprocess.run([self.exe, "-rc", command], capture_output=True,
                               text=False, timeout=timeout,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return -2, "rc 超时"
        def _dec(b) -> str:
            if not b:
                return ""
            for enc in ("utf-8", "gbk"):
                try:
                    return b.decode(enc)
                except UnicodeDecodeError:
                    continue
            return b.decode("utf-8", "replace")
        return r.returncode, (_dec(r.stdout) + _dec(r.stderr)).strip()

    # ── 准备 ──────────────────────────────────────────────────────────────
    def prepare(self, path: str, device: str = "") -> tuple[str, str, str]:
        """校验时长 → 把音频覆盖写到 Soundpad 引用的固定路径 → 解析序号。"""
        if not self.voice_file:
            return "", "未配置 soundpad_voice_file", "config_missing"
        try:
            rate = 44100
            pcm, duration = self._load_pcm(path, rate)
        except ValueError:
            return "", f"{int(MAX_VOICE_SEC)} 秒超过微信语音上限", "voice_too_long"
        except Exception as e:  # noqa: BLE001
            log.error("[soundpad] 解码失败 %s：%s", os.path.basename(path), e)
            return "", f"解码失败：{e}", "decode_failed"
        del pcm

        idx = self.resolve_index()
        if not idx:
            return "", f"库里没有 {self.title!r}", "entry_missing"
        if not self._ensure_running():
            return "", "Soundpad 没能启动", "process_missing"

        # 原子替换：先写临时文件再 os.replace，避免 Soundpad 播到写了一半的音频
        target = Path(self.voice_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        # 临时名以 .tmp 结尾，ffmpeg 猜不出容器格式，必须显式 -f mp3
        cmd = [self._ffmpeg_path(), "-y", "-v", "error", "-i", str(path),
               "-t", str(int(MAX_VOICE_SEC)), "-ac", "2", "-ar", "44100",
               "-af", VOICE_AF,
               "-b:a", "96k", "-f", "mp3", str(tmp)]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            return "", f"转码异常：{e}", "encode_failed"
        if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
            tmp.unlink(missing_ok=True)
            err = (r.stderr or b"").decode("utf-8", "replace").strip()[-300:]
            return "", f"转码失败 rc={r.returncode} {err}", "encode_failed"
        try:
            os.replace(tmp, target)
        except Exception as e:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            return "", f"写入 {target.name} 失败：{e}", "write_failed"

        # 2026-11-18：裁静音会改变长度，沿用转码前的旧时长会让右 Alt 多按住
        # （多录的环境音就是主人听到的那段「莫名其妙的空白」）。用成品再测一次。
        try:
            _pcm2, duration = self._load_pcm(str(target), rate)
            del _pcm2
        except Exception as e:  # noqa: BLE001
            log.warning("[soundpad] 转码后测长失败，沿用 %.2fs：%s", duration, e)

        rid = uuid.uuid4().hex[:12]
        with self._lock:
            self._jobs[rid] = {
                "path": str(target), "index": idx, "duration": duration,
                "stop": time.monotonic(), "done": None, "error": "", "started": False,
            }
        log.info("[soundpad] 预检通过：%s → %s（%.1fs，序号 %d）",
                 os.path.basename(path), target.name, duration, idx)
        return rid, "", ""

    # ── 播放 ──────────────────────────────────────────────────────────────
    def start(self, request_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False
        rc, msg = self._rc(f"DoPlaySound({job['index']},false,true)")
        job["started_at"] = time.monotonic()
        if rc != 0:
            job["error"] = f"rc={rc} {msg}"
            log.error("[soundpad] 播放指令失败 %s", job["error"])
            return False
        return True

    def wait(self, request_id: str, timeout: float, can_continue=None) -> tuple[bool, str]:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False, "作业丢失"
        dur = float(job.get("duration") or 0) or 2.0
        # 2026-11-18（主人反馈「后面有莫名其妙的空白」）：以前这里把 deadline 算成
        # dur+5 再空转等到点，而 uia_sender 要等 wait 返回才松开右 Alt —— 等于每条
        # 语音都多录约 5 秒环境音。播完就该收口，按音频时长 + 0.4s 缓冲即可；
        # 中途要中断仍走 can_continue() 的 cancel 分支。
        # 2026-11-26 审计 WF-05：作业只进不出，_jobs 按语音条数单调增长。
        # 与 voice_playback 同口径，任何出口都在 finally 里清掉本次作业。
        try:
            deadline = time.monotonic() + max(2.0, dur + 0.4)
            while time.monotonic() < deadline:
                if can_continue is not None and not can_continue():
                    self.cancel(request_id)
                    return False, "会话状态已变化"
                time.sleep(0.1)
            # 播放是 Soundpad 自己的线程，指令返回不代表播完；按音频时长兜底等
            elapsed = time.monotonic() - float(job.get("started_at") or time.monotonic())
            if elapsed < dur and job.get("error"):
                return False, job["error"]
            return True, ""
        finally:
            with self._lock:
                self._jobs.pop(request_id, None)

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(request_id)
        if not job:
            return False
        self._rc("DoStopSound()")
        return True
