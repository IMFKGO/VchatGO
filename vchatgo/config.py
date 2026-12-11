# -*- coding: utf-8 -*-
"""配置单一来源：默认值 ← 平台条目 ← 插件配置（AstrBotConfig）。

历史背景（2026-11-13 离线修复）：
  * 行为参数原本塞在 cmd_config.json 的平台条目里；插件化后设置页需要可写、
    可热应用，而 cmd_config.json 运行时写会被 AstrBot 覆盖（HANDOFF §7）。
  * 所以把「行为配置」搬到插件配置（AstrBot 的 AstrBotConfig，带 revision 保护），
    平台条目只保留 id/type/enable 用于拉起实例。
  * 首次运行（插件配置里没有 _seeded 标记）从平台条目把老值拷进来，避免丢白名单。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PLUGIN_NAME = "astrbot_plugin_vchatgo"
PLUGIN_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PLUGIN_DIR.parents[1]  # AstrBot data 目录
PLUGIN_CONFIG_PATH = DATA_DIR / "config" / f"{PLUGIN_NAME}_config.json"
CMD_CONFIG_PATH = DATA_DIR / "cmd_config.json"

# 与 adapter.default_config_tmpl 保持一致；新增项都写在这里，schema 同键同默认。
DEFAULTS: dict[str, Any] = {
    "source_mode": "auto",
    "poll_sec": 5,
    # 轮询间隔上限（秒）。2026-11-26 审计 WF-03：原来 helper 里写死 min(poll_sec,2)，
    # 设置页却允许 2-120，调大静默无效。上限本身是有道理的（实测首字延迟主要由它
    # 决定），所以留成显式配置项：默认 2（与旧行为一致），想放慢才去抬它。
    "poll_sec_max": 2,
    "weflow_base_url": "http://127.0.0.1:5031",
    "weflow_access_token": "",
    "db_root": "C:\\Tencent Chat History\\xwechat_files",
    "my_wxid": "",
    "bot_wxid": "",
    "bot_nicknames": [],
    "sessions": [],
    "send_backend": "single",
    "media_clipboard_fallback": True,
    "uia_keep_offscreen": False,
    # 2026-11-26 审计 WF-02：schema/现网都取 False（single 后端不读这个键）。
    "uia_offscreen_send": False,
    "uia_restore_clipboard": True,
    # 2026-11-26 审计 WF-02：tmpl 与现网都是 15（看门狗启用），DEFAULTS/schema 写成 0
    # 会让「按默认装的实例」和「按 tmpl 装的实例」行为不一致。统一到现网值。
    "offscreen_watch_sec": 15,
    "attachments_dir": "",
    "backfill_minutes": 30,
    "uia_detailed_logging": False,
    "status_file": "",
    "message_dir": "",
    # ── 语音气泡（2026-11-16 用户拍板「路线一」）────────────────────────────
    # 虚拟声卡不常驻占用录音端：只在一次发送的十几秒内借用「默认+通信默认录音」，
    # 发完无条件还原，避免抢走游戏/语音软件的麦克风。
    "voice_enabled": False,
    "voice_device_key": "VB-Audio",        # 播放端关键字（匹配虚拟声卡播放设备）
    "voice_record_device": "CABLE Output",  # 发送期间借用的录音端
    "voice_ffmpeg_dir": "",
    "voice_marker": "[[voice]]",           # 回复里带这个标记就改发语音
    "voice_tts_appid": "",
    "voice_tts_token": "",
    "voice_tts_voice": "",
    "voice_tts_resource": "seed-icl-2.0",
    # Soundpad 后端（默认）：走 APO 注入真实麦克风，不动默认录音设备
    "voice_backend": "soundpad",
    "soundpad_exe": "",
    "soundpad_appid": "629520",
    "soundpad_voice_file": "",
    "soundpad_title": "wechat_voice",
    # 语音发送失败时的降级：本地 SenseVoice（6191）转写 mp3 → 补发文字。
    # 空串 = 不降级（维持现状，宁可不说）。
    "voice_stt_url": "http://127.0.0.1:6191/v1/audio/transcriptions",
    # ── 全屏守门 / 延迟队列（2026-12-02 CS2 抢键鼠事故）────────────────────
    # 媒体/语音在全屏（含 CS2 的 QUNS=2 无边框全屏）时不再等 10 分钟丢消息，
    # 整条消息落盘暂存，退出全屏后自动续发；QQ 确认可让指定条立刻发。
    "fullscreen_defer_enabled": True,
    "fullscreen_defer_max_min": 480,       # 最长暂存 8 小时；超时告警并丢弃
    "fullscreen_confirm_qq_enabled": True,
    "fullscreen_owner_qq": "",             # 空 = 读 platform_guard 的 ownerQQ
    "fullscreen_qq_platform": "napcat-dsh",
    "fullscreen_game_classes": [
        "SDL_app", "UnityWndClass", "UnrealWindow", "CryENGINE", "D3D Window",
    ],
    "fullscreen_game_processes": ["cs2.exe", "csgo.exe"],
    # ── 2026-11-26 审计 WF-10：这三个键代码一直在读，却没进 DEFAULTS，─────
    # 设置页保存一次就会被 normalize_patch 静默丢掉，行为只能靠手改文件维持。
    "image_wait_sec": 0,           # 图片等全图落盘的秒数；0 = 用内部默认 60
    "avatar_refresh_sec": 300,     # 头像缓存刷新周期（helper 内 30-3600 夹紧）
    "avatar_file": "",             # 头像缓存文件；空 = data/wechat-avatars.json
    "owner_names": ["主人"],        # 主人号私聊在这台机器上的显示别名（窗口匹配用）
    # 2026-12-04：AstrBot 的权限体系只看 event.role（默认 member）。NapCat 会把
    # 群主/管理员标成 admin，微信没有这个字段，主人用微信时 PermissionType.ADMIN
    # 的插件命令会被一律拒绝。这里显式配置主人 wxid，命中就标 admin。
    "owner_wxid": "",
}

SECRET_KEYS = ("weflow_access_token", "voice_tts_token")
KEEP_TOKEN = "__KEEP__"
BOOL_KEYS = {
    "media_clipboard_fallback", "uia_keep_offscreen", "uia_offscreen_send",
    "uia_restore_clipboard", "uia_detailed_logging", "voice_enabled",
    "fullscreen_defer_enabled", "fullscreen_confirm_qq_enabled",
}
INT_RANGES = {
    "poll_sec": (2, 120),
    "poll_sec_max": (1, 120),
    "offscreen_watch_sec": (0, 3600),
    "backfill_minutes": (0, 120),
    # 全屏暂存最长 24h；默认 8h，避免任务跨天还在队列里。
    "fullscreen_defer_max_min": (1, 1440),
    # 2026-11-26 审计 WF-10：以下三项原来只有代码在读，DEFAULTS 里没有，
    # 设置页一保存就被 normalize_patch 丢掉（config.py:156 `if key not in DEFAULTS: continue`）。
    "image_wait_sec": (0, 120),        # 0 = 跟随内部默认 60s
    "avatar_refresh_sec": (30, 3600),
}


def _read_json(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001 配置坏了不能让插件起不来
        return {}


def read_plugin_config() -> dict:
    return _read_json(PLUGIN_CONFIG_PATH)


def read_platform_config() -> dict:
    """读 cmd_config.json 里的 weixin_vchatgo 平台条目（只读，不写）。"""
    cfg = _read_json(CMD_CONFIG_PATH)
    plats = cfg.get("platform") or []
    for p in plats:
        if isinstance(p, dict) and str(p.get("type") or "") == "weixin_vchatgo":
            return p
    for p in plats:
        if isinstance(p, dict) and str(p.get("id") or "") == "vchatgo":
            return p
    return {}


def effective_config(platform_cfg: dict | None = None) -> dict:
    """最终生效配置：默认 ← 平台条目 ← 插件配置（仅已 seed 的插件配置）。"""
    eff = dict(DEFAULTS)
    plat = platform_cfg if isinstance(platform_cfg, dict) and platform_cfg else read_platform_config()
    for key in DEFAULTS:
        if key in plat and plat[key] is not None:
            eff[key] = plat[key]
    plugin = read_plugin_config()
    if plugin.get("_seeded"):
        for key in DEFAULTS:
            if key in plugin and plugin[key] is not None:
                eff[key] = plugin[key]
    eff["id"] = str(plat.get("id") or "vchatgo")
    eff["enable"] = bool(plat.get("enable", True))
    return eff


def seed_patch(platform_cfg: dict | None = None) -> dict:
    """首启把平台条目里的老值搬进插件配置（只搬存在的键，空字符串不算）。"""
    plat = platform_cfg if isinstance(platform_cfg, dict) and platform_cfg else read_platform_config()
    patch: dict[str, Any] = {"_seeded": True}
    for key in DEFAULTS:
        if key not in plat:
            continue
        val = plat[key]
        if val is None:
            continue
        if isinstance(val, str) and not val.strip() and key not in ("weflow_access_token",):
            continue
        patch[key] = val
    return patch


def mask_config(cfg: dict) -> dict:
    """给前端看的配置：token 只露尾 4 位，另带 <key>_set 标记。"""
    out = {k: v for k, v in cfg.items() if k in DEFAULTS}
    for key in SECRET_KEYS:
        raw = str(out.get(key) or "")
        out[key] = "" if not raw else f"••••{raw[-4:]}"
        out[f"{key}_set"] = bool(raw)
    return out


def normalize_patch(patch: dict, current: dict | None = None) -> tuple[dict, list[str]]:
    """校验并规范化设置页提交的字段；返回 (clean, errors)。"""
    cur = dict(current or {})
    clean: dict[str, Any] = {}
    errors: list[str] = []

    for key, raw in (patch or {}).items():
        if key not in DEFAULTS:
            continue
        if key in SECRET_KEYS:
            text = str(raw or "")
            if text == KEEP_TOKEN or text.startswith("••••"):
                continue  # 前端没改 token：保持原值
            clean[key] = text.strip()
            continue
        if key in BOOL_KEYS:
            if isinstance(raw, str):
                clean[key] = raw.strip().lower() in ("1", "true", "yes", "on")
            else:
                clean[key] = bool(raw)
            continue
        if key in INT_RANGES:
            lo, hi = INT_RANGES[key]
            try:
                val = int(float(raw))
            except (TypeError, ValueError):
                errors.append(f"{key} 必须是整数")
                continue
            if not (lo <= val <= hi):
                errors.append(f"{key} 超出范围 {lo}-{hi}")
                continue
            clean[key] = val
            continue
        if key in ("sessions", "bot_nicknames", "owner_names",
                   "fullscreen_game_classes", "fullscreen_game_processes"):
            if isinstance(raw, str):
                items = [s.strip() for s in raw.replace("，", ",").replace("\n", ",").split(",")]
            elif isinstance(raw, list):
                items = [str(s).strip() for s in raw]
            else:
                errors.append(f"{key} 必须是列表")
                continue
            items = [s for s in items if s][:80]
            clean[key] = items
            continue
        # 其余按字符串处理，但保留 None 语义
        text = str(raw if raw is not None else "").strip()
        if key == "source_mode":
            if text not in ("auto", "wcdb", "weflow"):
                errors.append("source_mode 只能是 auto / wcdb / weflow")
                continue
        elif key == "send_backend":
            if text not in ("single", "postmsg", "legacy"):
                errors.append("send_backend 只能是 single / postmsg / legacy")
                continue
        elif key == "voice_backend":
            # 2026-11-27 审计 WF-21：这个键原来没有枚举校验，写成 soundpAd / vbcable
            # 之外的错拼会静默落到 VB-CABLE 后端（adapter 的 else 分支），
            # 录音端借用行为随之改变，设置页却看不到任何报错。
            if text not in ("soundpad", "vbcable"):
                errors.append("voice_backend 只能是 soundpad / vbcable")
                continue
        clean[key] = text

    # 交叉约束：wcdb 源必须有 db_root + my_wxid；weflow 源必须有 base_url + token
    merged = {**cur, **clean}
    if merged.get("source_mode") in ("wcdb", "auto"):
        for key in ("db_root", "my_wxid"):
            if not str(merged.get(key) or "").strip():
                errors.append(f"{key} 为空时 WCDB 源无法开库")
    if merged.get("source_mode") == "weflow":
        for key in ("weflow_base_url", "weflow_access_token"):
            if not str(merged.get(key) or "").strip():
                errors.append(f"{key} 为空时 WeFlow 推送源连不上")
    return clean, errors
