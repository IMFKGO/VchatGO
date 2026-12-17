# -*- coding: utf-8 -*-
"""Windows 系统通知（Toast）——用自注册的 AUMID，确保真能送达。

## 为什么必须注册 AUMID（2026-12-16 实测）

`CreateToastNotifier('随便一个名字')` 的 API **永远返回成功**，但 Windows
只给「已注册的 AppUserModelID」投递通知，未注册的直接静默丢弃。

实测对照（同一台机器、同一时刻）：
    CreateToastNotifier('微信鱼')        → API 返回 shown，事件日志无任何记录 ❌
    CreateToastNotifier('DSH.WechatFish') → 事件日志「delivered to ... on session 1」✅

所以主人一直收不到「系统通知失败」那条，根因就是 AUMID 没注册。

## 注册只需要一步（2026-12-17 更正）

原来我以为还需要「开始菜单放一个带 AUMID 的快捷方式」，用 IPropertyStore 写
`System.AppUserModel.ID`。**实测证明不需要**：

    [A] 快捷方式在开始菜单 → 通知 delivered ✅
    [B] 快捷方式临时移走   → 通知 delivered ✅   ← 关键
    [C] 还原               → delivered ✅

只写注册表 DisplayName 就够了。所以现在**只注册表，不建快捷方式**——
那个快捷方式 TargetPath 指向 powershell.exe，放在开始菜单里，主人点一下就
弹出一个 PowerShell 窗口，纯属副作用。（2026-12-17 主人截图报的就是这个。）
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

AUMID = "DSH.WechatFish"
DISPLAY_NAME = "微信鱼"

_PS_CANDIDATES = (
    r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    "powershell.exe",
)


def _ps_exe() -> str:
    for p in _PS_CANDIDATES:
        if p == "powershell.exe" or Path(p).is_file():
            return p
    return "powershell.exe"


def _run_ps(script: str, timeout: float = 40.0) -> tuple[int, str, str]:
    """执行一段 PowerShell（-EncodedCommand，避开引号转义地狱）。"""
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        r = subprocess.run(
            [_ps_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (r.stdout or b"").decode("utf-8", "ignore").strip()
        err = (r.stderr or b"").decode("utf-8", "ignore").strip()
        # PowerShell 的进度流会以 CLIXML 形式塞进 stderr，过滤掉
        if err.startswith("#< CLIXML"):
            err = ""
        return r.returncode, out, err
    except Exception as exc:  # noqa: BLE001
        return -1, "", f"{type(exc).__name__}: {exc}"


def is_registered() -> bool:
    """AUMID 是否已注册（只看注册表，不需要快捷方式）。"""
    key = rf"HKCU:\Software\Classes\AppUserModelId\{AUMID}"
    rc, out, _ = _run_ps(
        f"if (Test-Path '{key}') {{ Write-Output 'yes' }} else {{ Write-Output 'no' }}",
        timeout=15)
    return rc == 0 and "yes" in out


def register(force: bool = False) -> tuple[bool, str]:
    """注册 AUMID（幂等）。只写注册表 DisplayName，不建快捷方式。

    2026-12-17 对照实验证明：开始菜单快捷方式**不是送达的必要条件**
    （移走后通知照样 delivered）。原实现建的那个快捷方式 TargetPath 指向
    powershell.exe，主人点开始菜单的「微信鱼」会弹出 PowerShell 窗口，
    是纯粹的副作用，已删除。
    """
    if not force and is_registered():
        return True, "已注册"

    key = rf"HKCU:\Software\Classes\AppUserModelId\{AUMID}"
    s1 = (
        f"$k='{key}';"
        "if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null };"
        f"Set-ItemProperty -Path $k -Name 'DisplayName' -Value '{DISPLAY_NAME}';"
        "Write-Output 'ok';"
    )
    rc1, out1, err1 = _run_ps(s1, timeout=20)
    if rc1 != 0 or "ok" not in out1:
        return False, f"写注册表失败 rc={rc1} {err1}"
    return True, "注册完成"


def toast(title: str, body: str, timeout: float = 25.0) -> bool:
    """发一条系统通知。未注册会先自动注册。"""
    try:
        ok, _msg = register()
        if not ok:
            # 注册失败就退回 PowerShell 自己的 AUMID（至少能弹出，虽然显示 PowerShell）
            appid = ("{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
                     "\\WindowsPowerShell\\v1.0\\powershell.exe")
        else:
            appid = AUMID
    except Exception:  # noqa: BLE001
        appid = ("{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
                 "\\WindowsPowerShell\\v1.0\\powershell.exe")

    def _esc(s: str, n: int) -> str:
        return (str(s)[:n]
                .replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace("'", "&apos;"))

    script = (
        "$ErrorActionPreference='Stop';"
        "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime] | Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime] | Out-Null;"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f"$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\">"
        f"<text>{_esc(title, 80)}</text><text>{_esc(body, 400)}</text>"
        "</binding></visual></toast>');"
        "$t = [Windows.UI.Notifications.ToastNotification]::new($xml);"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{appid}').Show($t);"
        "Write-Output 'ok';"
    )
    rc, out, err = _run_ps(script, timeout=timeout)
    return rc == 0 and "ok" in out


if __name__ == "__main__":
    print(f"注册状态: {is_registered()}")
    print(f"注册: {register(force='--force' in sys.argv)}")
    print(f"发送测试: {toast('微信鱼', '系统通知通道测试')}")
