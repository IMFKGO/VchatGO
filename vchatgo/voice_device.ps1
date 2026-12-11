# -*- coding: utf-8 -*-
# voice_device.ps1 —— 微信发语音期间的录音端借用 / 还原
# 用法：
#   pwsh -NoProfile -File voice_device.ps1 snapshot
#   pwsh -NoProfile -File voice_device.ps1 borrow   -DeviceName "CABLE Output"
#   pwsh -NoProfile -File voice_device.ps1 restore  -OrigDefaultId "<id>" -OrigCommId "<id>"
# 输出：单行 JSON（字段 defaultId / commId / defaultName / commName [/ targetId / targetName]）
param(
    [Parameter(Mandatory = $true)][ValidateSet("snapshot", "borrow", "restore")][string]$Action,
    [string]$DeviceName = "CABLE Output",
    [string]$OrigDefaultId = "",
    [string]$OrigCommId = ""
)

$ErrorActionPreference = "Stop"

$mod = "$env:USERPROFILE\Documents\PowerShell\Modules\AudioDeviceCmdlets\3.1.0.2\AudioDeviceCmdlets.psd1"
if (-not (Test-Path -LiteralPath $mod)) {
    $cand = Get-ChildItem -LiteralPath "$env:USERPROFILE\Documents\PowerShell\Modules\AudioDeviceCmdlets" `
        -Recurse -Filter "AudioDeviceCmdlets.psd1" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cand) { $mod = $cand.FullName }
}
Import-Module $mod -Force

function Get-RecState {
    $all = Get-AudioDevice -List | Where-Object { $_.Type -eq "Recording" }
    $def = $all | Where-Object { $_.Default } | Select-Object -First 1
    $com = $all | Where-Object { $_.DefaultCommunication } | Select-Object -First 1
    [pscustomobject]@{
        defaultId   = if ($def) { $def.ID } else { "" }
        commId      = if ($com) { $com.ID } else { "" }
        defaultName = if ($def) { $def.Name } else { "" }
        commName    = if ($com) { $com.Name } else { "" }
    }
}

switch ($Action) {
    "snapshot" {
        $st = Get-RecState
        $tgt = Get-AudioDevice -List | Where-Object {
            $_.Type -eq "Recording" -and $_.Name -like "*$DeviceName*"
        } | Select-Object -First 1
        [pscustomobject]@{
            defaultId = $st.defaultId; commId = $st.commId
            defaultName = $st.defaultName; commName = $st.commName
            targetId = if ($tgt) { $tgt.ID } else { "" }
            targetName = if ($tgt) { $tgt.Name } else { "" }
        } | ConvertTo-Json -Compress
    }
    "borrow" {
        $tgt = Get-AudioDevice -List | Where-Object {
            $_.Type -eq "Recording" -and $_.Name -like "*$DeviceName*"
        } | Select-Object -First 1
        if (-not $tgt) { throw "target recording device not found: $DeviceName" }
        Set-AudioDevice -ID $tgt.ID | Out-Null
        $st = Get-RecState
        [pscustomobject]@{
            defaultId = $st.defaultId; commId = $st.commId
            defaultName = $st.defaultName; commName = $st.commName
        } | ConvertTo-Json -Compress
    }
    "restore" {
        if ($OrigDefaultId) { Set-AudioDevice -ID $OrigDefaultId -DefaultOnly | Out-Null }
        if ($OrigCommId) { Set-AudioDevice -ID $OrigCommId -CommunicationOnly | Out-Null }
        $st = Get-RecState
        [pscustomobject]@{
            defaultId = $st.defaultId; commId = $st.commId
            defaultName = $st.defaultName; commName = $st.commName
        } | ConvertTo-Json -Compress
    }
}
