# -*- coding: utf-8 -*-
"""微信发语音时「临时借用录音端」，结束后无条件还原。

背景（2026-11-16 用户拍板）：虚拟声卡不常驻占用默认录音，否则会把游戏/语音
软件的通信麦克风抢走（实测游戏开麦直接哑掉）。改为：
    borrow()  → 把 Default + DefaultCommunication 录音都切到 CABLE Output
    restore() → 按借之前的 ID 精确切回（两个角色分别还原）

实现走 AudioDeviceCmdlets（IPolicyConfig 在本机是空壳，SetDefaultEndpoint 返回
0x32；模块能正常设置默认与通信默认，2026-11-16 实测 borrow/restore 往返成功）。
PowerShell 侧脚本是同目录的 voice_device.ps1。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from astrbot.api import logger as log

_HERE = Path(__file__).resolve().parent
_PS1 = _HERE / "voice_device.ps1"

# 已实测可用的 pwsh 7 路径优先（AudioDeviceCmdlets 装在 PowerShell 7 的模块目录）
_PWSH_CANDIDATES = (
    r"C:\WeGameApps\pwsh\7\pwsh.exe",
    r"C:\Program Files\PowerShell\7\pwsh.exe",
)


def _find_pwsh() -> str:
    env = (os.environ.get("WEFLOW_PWSH") or "").strip()
    if env and Path(env).is_file():
        return env
    for c in _PWSH_CANDIDATES:
        if Path(c).is_file():
            return c
    found = shutil.which("pwsh")
    if found:
        return found
    # 5.1 兜底：脚本内部会自己去找模块文件，不需要 relying on PSModulePath
    win = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(win) if win.is_file() else ""


class RecordingBorrow:
    """录音端借用器。不可用时 available() 返回 False，调用方降级为不发语音。"""

    def __init__(self, device_name: str = "CABLE Output", ps1: str = "",
                 pwsh: str = "", timeout: float = 25.0) -> None:
        self.device_name = str(device_name or "CABLE Output").strip()
        self.ps1 = str(ps1 or _PS1)
        self.pwsh = pwsh or _find_pwsh()
        self.timeout = float(timeout)

    def available(self) -> bool:
        return bool(self.pwsh and Path(self.pwsh).is_file() and Path(self.ps1).is_file())

    # ── PowerShell 调用 ───────────────────────────────────────────────────
    def _run(self, action: str, **kw) -> dict | None:
        if not self.available():
            log.warning("[voice-dev] 设备守卫不可用（pwsh=%s ps1=%s）",
                        self.pwsh or "-", self.ps1)
            return None
        cmd = [self.pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", self.ps1, action]
        for key, val in kw.items():
            if val:
                cmd += [f"-{key}", str(val)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=self.timeout, encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:  # noqa: BLE001
            log.error("[voice-dev] %s 调用异常：%s", action, e)
            return None
        if r.returncode != 0:
            log.error("[voice-dev] %s 失败 rc=%s err=%s", action, r.returncode,
                      (r.stderr or r.stdout or "").strip()[-400:])
            return None
        for line in reversed((r.stdout or "").strip().splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
        log.error("[voice-dev] %s 没拿到有效 JSON：%s", action, (r.stdout or "")[:300])
        return None

    # ── 对外接口 ──────────────────────────────────────────────────────────
    def snapshot(self) -> dict | None:
        return self._run("snapshot", DeviceName=self.device_name)

    def borrow(self) -> dict | None:
        """切到虚拟录音端；返回借之前的状态（供 restore）。失败返回 None。"""
        snap = self.snapshot()
        if not snap:
            return None
        target = str(snap.get("targetId") or "")
        if not target:
            log.error("[voice-dev] 找不到虚拟录音端 %r，无法发语音", self.device_name)
            return None
        before = {"defaultId": str(snap.get("defaultId") or ""),
                  "commId": str(snap.get("commId") or "")}
        after = self._run("borrow", DeviceName=self.device_name)
        if not after:
            log.error("[voice-dev] 切到虚拟录音端失败，放弃发语音")
            return None
        if str(after.get("defaultId") or "") != target:
            log.error("[voice-dev] 切换后默认录音不是目标设备（%s），放弃",
                      after.get("defaultName") or "-")
            self.restore(before)
            return None
        log.info("[voice-dev] 借用录音端：%s → %s",
                 before.get("defaultId") and snap.get("defaultName") or "-",
                 after.get("defaultName") or "-")
        return before

    def restore(self, state: dict | None) -> bool:
        """无条件还原。state 为空视为失败。"""
        if not state:
            log.error("[voice-dev] 还原失败：没有借之前的设备记录")
            return False
        ok = self._run("restore",
                       OrigDefaultId=str(state.get("defaultId") or ""),
                       OrigCommId=str(state.get("commId") or ""))
        if not ok:
            log.error("[voice-dev] 还原录音端失败！默认录音可能仍停在虚拟声卡")
            return False
        log.info("[voice-dev] 录音端已还原：%s / %s",
                 ok.get("defaultName") or "-", ok.get("commName") or "-")
        return True
