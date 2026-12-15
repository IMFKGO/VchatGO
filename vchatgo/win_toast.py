# -*- coding: utf-8 -*-
"""Windows 系统通知（Toast）——用自注册的 AUMID，确保真能送达。

## 为什么必须注册 AUMID（2026-12-16 实测）

`CreateToastNotifier('随便一个名字')` 的 API **永远返回成功**，但 Windows
只给「已注册的 AppUserModelID」投递通知，未注册的直接静默丢弃。

实测对照（同一台机器、同一时刻）：
    CreateToastNotifier('微信鱼')        → API 返回 shown，事件日志无任何记录 ❌
    CreateToastNotifier('DSH.WechatFish') → 事件日志「delivered to ... on session 1」✅

所以主人一直收不到「系统通知失败」那条，根因就是 AUMID 没注册。

## 注册需要两步（缺一不可）

1. `HKCU\\Software\\Classes\\AppUserModelId\\<AUMID>` 下写 `DisplayName`
2. 开始菜单放一个带该 AUMID 的快捷方式（Windows 靠它确认归属）

第 2 步的 AUMID 写进 .lnk 的 `System.AppUserModel.ID` 属性，需要用
IPropertyStore（WScript.Shell 不支持），所以走一段内联 C#。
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


def _lnk_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{DISPLAY_NAME}.lnk"


def is_registered() -> bool:
    """AUMID 是否已注册（注册表 + 快捷方式都在）。"""
    key = rf"HKCU:\Software\Classes\AppUserModelId\{AUMID}"
    rc, out, _ = _run_ps(
        f"if (Test-Path '{key}') {{ Write-Output 'yes' }} else {{ Write-Output 'no' }}",
        timeout=15)
    return rc == 0 and "yes" in out and _lnk_path().is_file()


def register(force: bool = False) -> tuple[bool, str]:
    """注册 AUMID（幂等）。返回 (成功, 说明)。"""
    if not force and is_registered():
        return True, "已注册"

    lnk = _lnk_path()
    key = rf"HKCU:\Software\Classes\AppUserModelId\{AUMID}"

    # 1) 注册表 DisplayName
    s1 = (
        f"$k='{key}';"
        "if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null };"
        f"Set-ItemProperty -Path $k -Name 'DisplayName' -Value '{DISPLAY_NAME}';"
        "Write-Output 'ok';"
    )
    rc1, out1, err1 = _run_ps(s1, timeout=20)
    if rc1 != 0:
        return False, f"写注册表失败 rc={rc1} {err1}"

    # 2) 开始菜单快捷方式（借 powershell.exe 作为宿主，只为了归属校验）
    host_exe = _ps_exe()
    s2 = (
        f"$ws = New-Object -ComObject WScript.Shell;"
        f"$s = $ws.CreateShortcut('{lnk}');"
        f"$s.TargetPath = '{host_exe}';"
        "$s.Arguments = '-NoProfile -WindowStyle Hidden';"
        f"$s.IconLocation = '{host_exe},0';"
        f"$s.Description = '{DISPLAY_NAME}';"
        "$s.Save();"
        "Write-Output 'ok';"
    )
    rc2, out2, err2 = _run_ps(s2, timeout=25)
    if rc2 != 0 or not lnk.is_file():
        return False, f"建快捷方式失败 rc={rc2} {err2}"

    # 3) 把 AUMID 写进 .lnk 的 System.AppUserModel.ID（需要 IPropertyStore）
    s3 = rf"""
$ErrorActionPreference='Stop'
$code = @'
using System;
using System.Runtime.InteropServices;
public class LnkAumid {{
    [DllImport("shell32.dll", CharSet=CharSet.Unicode)]
    static extern int SHGetPropertyStoreFromParsingName(
        string pszPath, IntPtr pbc, int flags, ref Guid riid, out IPropertyStore ppv);
    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {{
        int GetCount(out uint c);
        int GetAt(uint i, out PROPERTYKEY k);
        int GetValue(ref PROPERTYKEY k, out PROPVARIANT v);
        int SetValue(ref PROPERTYKEY k, ref PROPVARIANT v);
        int Commit();
    }}
    [StructLayout(LayoutKind.Sequential, Pack=4)]
    struct PROPERTYKEY {{ public Guid fmtid; public uint pid; }}
    [StructLayout(LayoutKind.Explicit)]
    struct PROPVARIANT {{
        [FieldOffset(0)] public ushort vt;
        [FieldOffset(8)] public IntPtr pwszVal;
    }}
    public static void Set(string path, string aumid) {{
        Guid iid = new Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99");
        IPropertyStore store;
        int hr = SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, 2, ref iid, out store);
        if (hr != 0) throw new Exception("SHGetPropertyStore hr=" + hr);
        PROPERTYKEY key;
        key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
        key.pid = 5;
        PROPVARIANT pv = new PROPVARIANT();
        pv.vt = 31;
        pv.pwszVal = Marshal.StringToCoTaskMemUni(aumid);
        store.SetValue(ref key, ref pv);
        int c = store.Commit();
        Marshal.FreeCoTaskMem(pv.pwszVal);
        if (c != 0) throw new Exception("Commit hr=" + c);
    }}
}}
'@
Add-Type -TypeDefinition $code -Language CSharp
[LnkAumid]::Set('{lnk}', '{AUMID}')
Write-Output 'ok'
"""
    rc3, out3, err3 = _run_ps(s3, timeout=45)
    if rc3 != 0:
        return False, f"写 AUMID 失败 rc={rc3} {err3}"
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
