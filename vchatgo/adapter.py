# -*- coding: utf-8 -*-
"""VchatGOAdapter：微信平台适配器（收 = WeFlow SSE / WCDB 直读，发 = 无焦点引擎）。

实例化契约（core/platform/manager.py）：cls_type(platform_config, settings, event_queue)；
入站 commit_event 官方通路；出站 send_by_session 直调发送器——dsh_bridge 的
微信策略闸（scope.wechat*/峰时/限流/超雄）原样生效，无需任何中转协议。

2026-11-13 离线修复三件事：
  * 发送器懒加载：构造不再建 UiaSender（历史 03:01 因 venv 缺 uiautomation 直接
    把平台加载打挂），收消息链路与发送端解耦；
  * 源自愈：WcdbSource 连续失败抛 SourceUnavailable，auto 模式真正回退 SSE；
  * 状态总线：StatusBus 每 10s 吐心跳 + 收发流水，看板只读事实（不再假探活）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import threading
from collections import OrderedDict
from pathlib import Path

from astrbot.api.message_components import Image, Plain, Record
from astrbot.api.platform import (
    AstrBotMessage,
    AstrMessageEvent,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)

from .config import DEFAULTS, effective_config
from . import obs, outbox
from .sender import uia_sender as _uia_sender_mod
from .sender.fullscreen_outbox import MediaCopyError, OutboxStore
from .status import StatusBus

from astrbot.api import logger as log

_CURRENT_ADAPTER = None

# 2026-12-02：全屏暂存队列里的 QQ 确认提示由插件层注入（adapter 没有 context）。
_QQ_NOTIFIER = None


def set_qq_notifier(fn) -> None:
    """插件 initialize 时注入：fn(platform_id, session_id, text) -> Awaitable[bool]。"""
    global _QQ_NOTIFIER
    _QQ_NOTIFIER = fn


async def _notify_qq(platform_id: str, session_id: str, text: str,
                     images: list | None = None) -> bool:
    if _QQ_NOTIFIER is None:
        log.warning("[fullscreen-outbox] QQ 通知器未注入，跳过确认提示")
        return False
    try:
        return bool(await _QQ_NOTIFIER(platform_id, session_id, text, images or []))
    except TypeError:  # 兼容旧版三参数通知器
        try:
            return bool(await _QQ_NOTIFIER(platform_id, session_id, text))
        except Exception as exc:  # noqa: BLE001
            log.warning("[fullscreen-outbox] QQ 通知失败：%s", exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("[fullscreen-outbox] QQ 通知失败：%s", exc)
    return False

# 出站最后一道兜底：桥的暗号解析没跑到时，绝不能让 [[STICKER:卖萌]] 这种
# 控制标记原样进微信。只认已知暗号名，不碰普通方括号文本。
_CONTROL_MARKER_RE = re.compile(
    r"\[\[\s*(?:STICKER_SAVE|STICKER|SEND|PIC|MEME|DIARY|REMEMBER|SAVE|COLLECT|"
    r"TOPIC|THOUGHT|SOUL|SELF|SIGN|NOW|WIN|FAIL|SILENT|V|VOICE)\s*"
    r"(?::\s*[^\]\n]*)?\]\]",
    re.I,
)


def _strip_control_markers(text: str) -> tuple[str, bool]:
    """剥掉未兑现的暗号；返回 (干净正文, 是否动过)。"""
    if "[[" not in text:
        return text, False
    cleaned = _CONTROL_MARKER_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, cleaned != text




# 2026-11-29：发送失败不能只躺在微信日志里。adapter 只负责把“哪条、什么
# 错误码、trace、阶段、异常、日志在哪”原子落盘；platform_guard 每轮读取，
# 用仍在线的另一个平台私聊主人。这样微信发不出去时，QQ 鱼会主动报，且报的
# 是一句能直接定位的话，不需要主人再喊“查日志”。
_PLUGIN_DIR = Path(__file__).resolve().parents[1]
_SEND_FAILURE_FILE = Path(
    os.environ.get("DSH_WECHAT_SEND_FAILURE_FILE")
    or (_PLUGIN_DIR / "state" / "wechat-send-failures.json")
)
_SEND_LOG_PATH = os.environ.get("DSH_WECHAT_SEND_LOG") or str(
    _PLUGIN_DIR / "state" / "astrbot.log"
)
_SEND_FAILURE_LOCK = threading.Lock()


def _read_send_failures() -> dict:
    try:
        data = json.loads(_SEND_FAILURE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_send_failures(data: dict) -> None:
    _SEND_FAILURE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="wechat-send-failures.", suffix=".tmp",
                               dir=str(_SEND_FAILURE_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _SEND_FAILURE_FILE)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _keyboard_busy(idle_sec: float = 1.2) -> bool:
    """主人是否正在用键鼠（只读）。

    2026-12-08 17:25：媒体发送器在「主人在用键鼠」时放弃并抛 ScreenBusy，
    adapter 原来只按「全屏/游戏」决定是否暂存，键鼠忙的失败会被丢掉。
    """
    try:
        from .sender.uia_native import _idle_seconds
        return _idle_seconds() < idle_sec
    except Exception:  # noqa: BLE001
        return False


def _exc_text(exc: BaseException | str | None) -> str:
    """异常转一行人话；字符串原样返回，避免平台告警只剩异常类名。"""
    if exc is None:
        return ""
    if isinstance(exc, BaseException):
        return f"{type(exc).__name__}: {exc}"
    return str(exc)


def _record_send_failure(kind: str, contact: str, code: str, detail: str = "", *,
                         trace: str = "", stage: str = "sender",
                         retryable: bool = True, error_type: str = "",
                         extra: dict | None = None) -> None:
    """落盘一次发送失败；platform_guard 会把它转成 QQ/微信私聊告警。

    2026-12-03：不只写“哪条没落地”，还把 trace、阶段、异常类型和可重试性
    一起落盘。platform_guard 据此就能在 QQ/微信里报出可定位的一句话，而不是
    再把主人赶去翻 astrbot.log。
    """
    try:
        now = int(time.time())
        key = f"{kind}:{contact}"
        with _SEND_FAILURE_LOCK:
            data = _read_send_failures()
            active = [x for x in (data.get("active") or [])
                      if isinstance(x, dict) and x.get("key") != key]
            prev = next((x for x in (data.get("active") or [])
                         if isinstance(x, dict) and x.get("key") == key), {})
            row = {
                "key": key,
                "kind": kind,
                "contact": contact,
                "stage": str(stage or ""),
                "errorCode": code,
                "errorType": str(error_type or ""),
                "trace": str(trace or ""),
                "retryable": bool(retryable),
                "detail": str(detail or "")[:400],
                "log": _SEND_LOG_PATH,
                "ts": now,
                "firstTs": int(prev.get("firstTs") or prev.get("ts") or now),
                "count": int(prev.get("count") or 0) + 1 if prev else 1,
            }
            for k, v in (extra or {}).items():
                if v is not None and v != "":
                    row[str(k)] = v
            active.append(row)
            active = active[-20:]
            data = {"updatedAt": now, "active": active}
            _write_send_failures(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("[adapter] 写发送失败状态失败（不阻塞发送）：%s", exc)


def _clear_send_failure(kind: str, contact: str) -> None:
    try:
        key = f"{kind}:{contact}"
        with _SEND_FAILURE_LOCK:
            data = _read_send_failures()
            active = [x for x in (data.get("active") or [])
                      if isinstance(x, dict) and x.get("key") != key]
            if active:
                _write_send_failures({"updatedAt": int(time.time()), "active": active})
            else:
                try:
                    _SEND_FAILURE_FILE.unlink()
                except FileNotFoundError:
                    pass
    except Exception as exc:  # noqa: BLE001
        log.warning("[adapter] 清发送失败状态失败：%s", exc)


def get_current_adapter():
    """插件 Web API 拿当前活动适配器（平台管理器实例化时注册）。"""
    return _CURRENT_ADAPTER


# 平台接入页的字段标签：AstrBot 只有在注册时传 config_metadata 才会用
# description 当标签；否则退回原始键名（2026-11-27 主人反馈“全是英文”）。
# 标签短、说明长；字段 key 不改，排查时仍能对上配置。
_WECHAT_CONFIG_LABELS = {
    "source_mode": "消息源",
    "poll_sec": "WCDB 轮询间隔（秒）",
    "poll_sec_max": "轮询上限（秒）",
    "db_root": "微信数据目录",
    "my_wxid": "机器人库目录",
    "bot_wxid": "机器人微信号",
    "bot_nicknames": "机器人昵称 / 触发词",
    "owner_names": "主人别名",
    "sessions": "接收会话白名单",
    "weflow_base_url": "WeFlow 推送地址",
    "weflow_access_token": "WeFlow 访问令牌",
    "send_backend": "发送引擎",
    "media_clipboard_fallback": "图片/文件剪贴板回退",
    "uia_keep_offscreen": "常驻屏外看门狗",
    "uia_offscreen_send": "屏外发送（legacy）",
    "uia_restore_clipboard": "发送后还原剪贴板",
    "offscreen_watch_sec": "看门狗周期（秒）",
    "attachments_dir": "附件落盘目录",
    "backfill_minutes": "断线补投窗口（分钟）",
    "uia_detailed_logging": "发送器详细日志",
    "voice_stt_url": "语音转写地址",
}


def _platform_config_metadata() -> dict:
    """从插件 _conf_schema.json 派生平台配置页中文标签。

    只复制展示所需字段，不复制 default（默认值仍由 default_config_tmpl 负责）。
    任何 schema 读取失败都返回空表，让 AstrBot 退回原来的键名展示，不阻塞加载。
    """
    try:
        schema = json.loads(
            (_PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8-sig")
        )
    except Exception:
        return {}
    out: dict = {}
    for key, item in schema.items():
        if not isinstance(item, dict):
            continue
        desc = str(item.get("description") or key).strip()
        label = _WECHAT_CONFIG_LABELS.get(key, desc)
        meta = {
            "description": label,
            "type": item.get("type", "string"),
        }
        hint = str(item.get("hint") or "").strip()
        if hint:
            meta["hint"] = hint
        elif desc and desc != label:
            meta["hint"] = desc
        for extra in ("items", "labels", "secret", "show_key", "invisible", "condition"):
            if extra in item:
                meta[extra] = item[extra]
        out[key] = meta
    return out


@register_platform_adapter(
    "weixin_vchatgo",
    "VchatGO 微信（WCDB 直读 / WeFlow SSE 回退 + 无焦点发送）",
    default_config_tmpl={
        # 2026-11-26 审计 WF-02：不再手抄第二份默认值（曾有 3 个键与
        # DEFAULTS/schema 反向）。直接由 DEFAULTS 派生，顺手补上漏掉的
        # voice_stt_url。enable/id 只属于平台条目。
        **DEFAULTS,
        "enable": True,
        "id": "vchatgo",
    },
    config_metadata=_platform_config_metadata(),
    # 2026-12-04 主人定：机器人列表里跟 napcat-dsh 用同一个机器人图标。
    # AstrBot 前端只给已知平台类型配图标，自定义类型返回 undefined → 显示碎图。
    # 所以必须由 logo_path 供图：logo-onebot.png 就是 dist 里 aiocqhttp 用的 OneBot 图标副本。
    # 插件自己的鲸鱼 logo.png / logo.svg 仍留在插件目录，给插件管理列表和扩展页用。
    logo_path=str(_PLUGIN_DIR / "logo-onebot.png"),
    adapter_display_name="VchatGO 微信",
)
class VchatGOAdapter(Platform):
    def __init__(self, platform_config: dict, platform_settings: dict,
                 event_queue: asyncio.Queue) -> None:
        super().__init__(platform_config, event_queue)
        self.platform_cfg = dict(platform_config or {})
        self.cfg = effective_config(self.platform_cfg)
        self.metadata = PlatformMetadata(
            name="weixin_vchatgo",
            description="VchatGO 微信（WCDB 直读 / WeFlow SSE 回退 + 无焦点发送）",
            id=str(self.cfg.get("id") or "vchatgo"),
            adapter_display_name="VchatGO 微信",
            support_proactive_message=True,
            # 2026-12-04：AstrBot 里这项默认 True，但本适配器没有实现
            # send_streaming（基类实现是空操作）。声明 True 会让走流式输出的
            # 第三方插件以为能推流，实际一个字都发不出去。NapCat 同样声明 False。
            support_streaming_message=False,
        )
        self.bus = StatusBus(self.cfg)
        self.sender = None  # 懒加载：第一次发送时才建（见 _ensure_sender）
        self._sender_lock = threading.Lock()
        self.source = None
        self._source_override = ""
        self._weflow_fallback_at = 0.0
        self._reload_requested = False
        self._stopping = False
        self._send_names: dict[str, str] = {}
        # 2026-11-28：撤回/重编辑要知道自己刚发了什么。按会话保留最近几条
        # 文本；只用于主动撤回，不进模型上下文。
        self._sent_recent: "OrderedDict[str, list[tuple[float, str]]]" = OrderedDict()
        self._sent_recent_max = 64
        # 2026-12-08 17:08：主人在用键鼠时撤回不抢、也不丢，进队列等空闲补撤。
        # 微信只给 2 分钟窗口，过期项明确放弃并回执一次。
        self._recall_queue: list[dict] = []
        self._recall_task = None
        self._bg_tasks: set = set()
        # 2026-12-15：UIA 树自愈巡检器（运行时唤醒 gate，与进程启动无关）
        self._tree_healer = None
        # 2026-12-13：命中「要看视频」时扣住原消息，等补投画面进上下文再提交，
        # 否则旧请求先答「看不见」、补投后到又答「看见了」，自相矛盾。
        self._held_video_events: dict[str, object] = {}
        # 2026-11-27 审计 WF-15：这两个缓存原来只增不减——_send_names 按会话 id
        # 存显示名、_owner_senders 按 (主人号, hwnd) 存发送器；会话和窗口长期变化时
        # 会单调增长，旧发送器持有的 UIA/窗口资源也一直不释放。
        self._send_names_max = 512
        self._owner_senders_max = 16
        # 2026-11-26 审计 WF-04：两个消息源（wcdb / weflow）各自去重、互不相通，
        # auto 回退切回、以及 WeFlow 断线重连都可能把同一条消息递两次。
        # 在适配器这个唯一入口做短窗口去重，两个源都过这一关。
        self._inbound_seen: "OrderedDict[tuple, float]" = OrderedDict()
        self._inbound_seen_ttl = 180.0
        self._inbound_seen_max = 2048
        self._inbound_dup_count = 0
        self._status_task: asyncio.Task | None = None
        self._shutdown_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._media_task: asyncio.Task | None = None
        # 2026-12-02：全屏暂存队列。媒体路径复制到插件数据目录，进程重启仍可续发。
        outbox_root = Path(__file__).resolve().parents[3] / "plugin_data" / "astrbot_plugin_vchatgo"
        self._outbox_store = OutboxStore(
            outbox_root / "fullscreen-outbox.json",
            outbox_root / "fullscreen-outbox-media",
        )
        self._outbox_items: list[dict] = []
        self._outbox_task: asyncio.Task | None = None
        self._outbox_lock = asyncio.Lock()
        self._outbox_wake = asyncio.Event()
        self._outbox_storage_error = ""
        self._outbox_last_notice = 0.0

        global _CURRENT_ADAPTER
        _CURRENT_ADAPTER = self

    # ── 源 ──────────────────────────────────────────────────────────────────
    def _build_source(self, force_weflow: bool = False):
        mode = str(self.cfg.get("source_mode") or "auto").strip().lower()
        if not force_weflow and mode in ("wcdb", "auto"):
            try:
                from .source_wcdb import WcdbSource

                return WcdbSource(self.cfg, self._on_message, self._on_source_status)
            except Exception as e:  # noqa: BLE001
                if mode == "wcdb":
                    raise
                log.warning("[adapter] wcdb 源不可用（%s），回退 weflow 推送", e)
        from .source_weflow import WeFlowPushSource

        return WeFlowPushSource(self.cfg, self._on_message, self._on_source_status)

    def _on_source_status(self, **kw) -> None:
        self.bus.update(**kw)

    def _is_duplicate_inbound(self, abm: AstrBotMessage, comps: list[str]) -> bool:
        """短窗口跨源去重（2026-11-26 审计 WF-04）。

        key 用「会话 + 消息 id + 发送者 + 文本前 60 字 + 组件类型」，而不是只用 message_id：
        weflow 源在没有 serverId 时会把 message_id 退回成秒级时间戳，同一秒的几条消息 id 会撞车，
        只按 id 去重会误杀同秒的不同消息。
        """
        try:
            sender = str(getattr(abm.sender, "user_id", "") or "") if abm.sender else ""
        except Exception:  # noqa: BLE001
            sender = ""
        key = (
            str(getattr(abm, "session_id", "") or ""),
            str(getattr(abm, "message_id", "") or ""),
            sender,
            (abm.message_str or "").strip()[:60],
            ",".join(comps),
        )
        now = time.monotonic()
        while self._inbound_seen:
            oldest_key, oldest_ts = next(iter(self._inbound_seen.items()))
            if now - oldest_ts > self._inbound_seen_ttl:
                self._inbound_seen.popitem(last=False)
                continue
            break
        if key in self._inbound_seen:
            self._inbound_dup_count += 1
            log.warning("[adapter] 跨源重复入站已丢弃（累计 %d）：%s / %s",
                        self._inbound_dup_count, key[0][-24:], (key[1] or "-")[:20])
            return True
        self._inbound_seen[key] = now
        while len(self._inbound_seen) > self._inbound_seen_max:
            self._inbound_seen.popitem(last=False)
        return False

    async def _on_message(self, abm: AstrBotMessage) -> None:
        if abm.message_str is None:
            abm.message_str = ""
        raw = abm.raw_message if isinstance(abm.raw_message, dict) else {}
        tid = str(getattr(abm, "dsh_trace_id", "") or raw.get("trace_id") or "")
        if not tid:
            tid = obs.trace_id(local_id=raw.get("local_id"),
                               server_id=raw.get("server_id"),
                               message_id=getattr(abm, "message_id", ""))
        # 排查用：微信卡片/链接到底被下游解析成了什么组件（引用提示由此而来）。
        try:
            comps = [type(c).__name__ for c in (abm.message or [])]
        except Exception:  # noqa: BLE001
            comps = []
        # 2026-11-26 审计 WF-04：跨源去重放在这里——两个源最后的共同落点。
        if self._is_duplicate_inbound(abm, comps):
            obs.event("adapter", "duplicate_drop", trace=tid,
                      session=str(getattr(abm, "session_id", "") or ""),
                      components=comps,
                      text=obs.preview(abm.message_str))
            return
        self.bus.note_in(abm, backfill=bool(raw.get("backfill")))
        log.info(
            "[adapter] 入站组件=%s 文本=%r 会话=%s",
            comps,
            (abm.message_str or "")[:80],
            getattr(abm, "session_id", ""),
        )
        obs.event("adapter", "inbound", trace=tid,
                  session=str(getattr(abm, "session_id", "") or ""),
                  sender=str(getattr(getattr(abm, "sender", None), "user_id", "") or ""),
                  components=comps,
                  text=obs.preview(abm.message_str),
                  backfill=bool(raw.get("backfill")),
                  quote_type=(raw.get("quote") or {}).get("type") if isinstance(raw.get("quote"), dict) else None)
        event = VchatGOMessageEvent(
            message_str=abm.message_str,
            message_obj=abm,
            platform_meta=self.meta(),
            session_id=abm.session_id,
        )
        # 事件的 send() 要回到本适配器；event.platform 只存 PlatformMetadata，
        # 拿不到平台实例，所以直接把 adapter 挂上去。
        event._wechat_adapter = self
        event.dsh_trace_id = tid
        # 2026-12-04：AstrBot 的权限体系只看 event.role（基类默认 member）。
        # NapCat 会把群主/管理员标成 admin；微信没有角色字段，主人用微信时
        # PermissionType.ADMIN 的插件命令会被一律拒绝。按配置的 owner_wxid 兜底。
        # 只认精确 wxid，不用昵称——昵称可改、可重名，不能当权限凭据。
        owner_wxid = str(self.cfg.get("owner_wxid") or "").strip()
        sender_wxid = str(getattr(getattr(abm, "sender", None), "user_id", "") or "")
        if owner_wxid and sender_wxid == owner_wxid:
            event.role = "admin"
        # 引用消息：正文（含「（引用 某人：…）」前缀）给模型看，reply 只留本条
        # 自己的话——点名判定必须用它，否则被引用的旧话里那句「@大肥鱼」会被
        # 当成这次点名。
        try:
            if raw.get("quote"):
                event.set_extra("dsh_wechat_quote", raw["quote"])
            if raw.get("reply"):
                event.set_extra("dsh_wechat_reply_text", str(raw["reply"]))
            event.set_extra("dsh_trace_id", tid)
        except Exception:  # noqa: BLE001
            pass
        # 2026-12-13 主人定调：只有「有人指定鱼要看这个视频」时才触发下载。
        # 触发后微信把 mp4 落盘，source 的按需补投会抽 9 帧再补一条消息。
        # 原消息先扣住，等补投画面进上下文再一起提交（超时或点击失败则放行）。
        held = False
        try:
            if self._wants_video(raw, abm.message_str):
                self._held_video_events[tid] = event
                held = True
                task = asyncio.create_task(self._request_video_download(raw, tid))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
        except Exception:  # noqa: BLE001 按需视频不能影响正常入站
            log.exception("[adapter] 按需视频触发异常")
        if not held:
            self.commit_event(event)
        else:
            asyncio.create_task(self._held_video_timeout(tid))

    async def _held_video_timeout(self, tid: str, wait: float = 90.0) -> None:
        """扣住的原消息兜底：90 秒内没等到补投就放行，不能把消息吞掉。"""
        await asyncio.sleep(wait)
        self._release_held_video(tid, "timeout")

    def _release_held_video(self, tid: str, why: str = "done") -> None:
        ev = self._held_video_events.pop(tid, None)
        if ev is None:
            return
        log.info("[adapter] 放行扣住的原视频消息 trace=%s why=%s", tid, why)
        try:
            self.commit_event(ev)
        except Exception:  # noqa: BLE001
            log.exception("[adapter] 放行扣住消息失败")

    @staticmethod
    def _wants_video(raw: dict, text: str) -> bool:
        """是否有人明确指定要看某个视频。"""
        quote = raw.get("quote") if isinstance(raw.get("quote"), dict) else {}
        if str(quote.get("type") or "") == "43":
            return True
        reply = str(raw.get("reply") or text or "")
        return bool(re.search(r"(看|看看|瞧|播放|放一下|打开|分析)[^。！？\n]{0,8}(这个|这条|那个|上面|刚发|发的)?视频"
                              r"|视频[^。！？\n]{0,6}(里|中|在干|是什么|什么|看看)", reply))

    async def _request_video_download(self, raw: dict, tid: str) -> None:
        """点一下视频气泡触发落盘，并让 source 按需补投（不阻塞事件循环）。"""
        session = str(raw.get("session") or "")
        contact = str(raw.get("session_name") or session)
        sender = self.sender
        if sender is None:
            self._ensure_sender()
            sender = self.sender
        dl = getattr(sender, "download_video", None)
        if not callable(dl):
            return
        ok, why = await asyncio.to_thread(dl, contact)
        log.info("[adapter] 按需视频下载：ok=%s why=%s session=%s", ok, why, session[-20:])
        obs.event("adapter", "video_download_click", trace=tid,
                  session=session[-24:], ok=bool(ok), why=str(why)[:120])
        if not ok or self.source is None:
            self._release_held_video(tid, "click_failed")
            return
        fn = getattr(self.source, "request_video_watch", None)
        if not callable(fn):
            self._release_held_video(tid, "no_source")
            return
        quote = raw.get("quote") if isinstance(raw.get("quote"), dict) else {}
        svrid = str(quote.get("svrid") or "")
        fn(session, svrid, on_done=lambda: self._release_held_video(tid, "video_ready"))

    # ── 生命周期 ────────────────────────────────────────────────────────────
    async def run(self):
        if self._shutdown_task is not None:
            await asyncio.shield(self._shutdown_task)
            self._shutdown_task = None
        self._stopping = False
        _uia_sender_mod._ACTIVE = True
        # 2026-12-16：**已删除**「由 AstrBot 自己拉起微信」的后台任务。
        # 原因（实测）：从任何 Python 进程启动微信，父进程都是 Python，
        # 会被 agent 会话回收；即使加 CREATE_BREAKAWAY_FROM_JOB，AstrBot 在
        # Job 里重启时仍会把它带走。表现为「微信莫名消失」，反而制造混乱。
        # 现在只做两件事：树自愈（运行时唤醒 gate）+ 掉线通知（告知主人手动启动）。
        self._start_watchdog()
        self._start_media_sweeper()
        self._start_outbox()
        self._status_task = asyncio.create_task(self.bus.run())
        backoff = 5
        while not self._stopping:
            mode = str(self.cfg.get("source_mode") or "auto").strip().lower()
            self._reload_requested = False
            if mode != "auto":
                self._source_override = ""
            # 回退 weflow 原是单向阀（永不切回 wcdb）；定时 5 分钟清 override 重试主源，
            # wcdb 恢复后自动切回（2026-11-15 修）。
            if self._source_override == "weflow" and time.time() - self._weflow_fallback_at > 300:
                self._source_override = ""
                log.info("[adapter] 回退超时，重试 wcdb 主源")
            force = self._source_override == "weflow"
            try:
                self.source = self._build_source(force_weflow=force)
            except Exception as e:  # noqa: BLE001
                self.bus.update(state="degraded", last_error=str(e))
                log.exception("[adapter] 源构建失败：%s", e)
                await self._sleep(min(60, backoff))
                backoff = min(backoff * 2, 60)
                continue
            src_kind = "wcdb" if type(self.source).__name__ == "WcdbSource" else "weflow"
            self.bus.update(source=src_kind, source_mode=mode, state="starting")
            try:
                await self.source.run()
            except asyncio.CancelledError:
                if self._stopping:
                    break
                raise
            except Exception as e:  # noqa: BLE001
                from .source_wcdb import SourceUnavailable

                if isinstance(e, SourceUnavailable):
                    log.warning("[adapter] 主源不可用：%s", e)
                    self.bus.update(state="degraded", last_error=str(e))
                    if mode == "auto":
                        self._source_override = "weflow"
                        self._weflow_fallback_at = time.time()
                        log.warning("[adapter] 回退 WeFlow SSE 推送源（5 分钟后自动重试 wcdb）")
                        continue
                    await self._sleep(15)
                    continue
                log.exception("[adapter] 源异常：%s", e)
                self.bus.update(state="degraded", last_error=str(e))
            if self._stopping:
                break
            if self._reload_requested:
                backoff = 5
                continue
            await self._sleep(min(60, backoff))
            backoff = min(backoff * 2, 60)
        await self._shutdown()

    async def _sleep(self, sec: float) -> None:
        try:
            await asyncio.wait_for(self._stop_wait(), timeout=sec)
        except asyncio.TimeoutError:
            pass

    async def _stop_wait(self) -> None:
        while not self._stopping:
            await asyncio.sleep(0.2)

    # 2026-12-16：原 _ensure_bot_wechat_task（AstrBot 自启微信）已删除。
    # 实测从 Python 进程启动的微信父进程必然是 Python，会被会话回收；
    # 加 BREAKAWAY 也扛不住 AstrBot 在 Job 内重启。保留只会制造
    # 「起了又死」的假象。现在改为「只通知，请主人手动启动」。

    def _start_tree_healer(self) -> None:
        """启动 UIA 树自愈巡检 + 掉线监控。

        两件事：
          1. **树自愈**：gate 租约到期导致控件树塌成空壳 → 自动 wake 恢复。
             这是运行时自愈，跟微信进程在不在无关。
          2. **掉线通知**：机器人微信进程/登录态没了 → 通过 QQ 告知主人。
             进程启动受「会话回收」限制（agent 派生的进程随对话结束被杀），
             所以这里只通知、不尝试自启，避免制造「起了又死」的假象。
        """
        enabled = self.cfg.get("tree_heal_enabled", True)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() not in ("false", "0", "no", "off")
        interval = float(self.cfg.get("tree_heal_interval") or 10.0)
        try:
            from .sender.tree_healer import TreeHealer
            from .sender.uia_native import find_bot_wechat_hwnd
        except Exception:  # noqa: BLE001
            log.exception("[tree-heal] 导入失败")
            return

        bot_wxid = str(self.cfg.get("bot_wxid") or "")

        def _hwnd() -> int:
            try:
                return int(find_bot_wechat_hwnd(bot_wxid) or 0)
            except Exception:  # noqa: BLE001
                return 0

        self._tree_healer = TreeHealer(_hwnd, interval=interval, enabled=bool(enabled))
        self._tree_healer.start()
        # 掉线监控（独立节拍，默认 30 秒；比树巡检慢，避免日志噪音）
        notify_on = self.cfg.get("wechat_offline_notify", True)
        if isinstance(notify_on, str):
            notify_on = notify_on.strip().lower() not in ("false", "0", "no", "off")
        if notify_on:
            self._bg_tasks.add(asyncio.create_task(self._offline_watch_loop()))
            log.info("[tree-heal] 掉线通知已启用（QQ → 主人）")
            # 2026-12-20：把通知通道注入通用失败上报模块。
            # 解析失败、SQLite 卡死、UIA 错乱这类「有日志但没人看」的故障，
            # 现在会主动私信主人，而不是躺在日志文件里等人翻。
            try:
                from .failure_report import bind_notifier

                async def _failure_notify(title: str, body: str) -> None:
                    await self._notify_offline(body)

                bind_notifier(_failure_notify)
                log.info("[failure-report] 失败主动上报已启用")
            except Exception:  # noqa: BLE001
                log.exception("[failure-report] 注入通知通道失败")

    async def _offline_watch_loop(self) -> None:
        """机器人微信掉线/恢复时通过 QQ 告知主人。

        状态机：online → offline（发一次告警）→ online（发一次恢复）。
        只在**状态翻转**时发，不重复刷屏。首次检测到的状态不通知
        （避免插件刚启动就误报）。
        """
        from .sender.uia_native import find_bot_wechat_hwnd
        bot_wxid = str(self.cfg.get("bot_wxid") or "")
        interval = float(self.cfg.get("wechat_offline_check_sec") or 30.0)
        prev: bool | None = None
        offline_since = 0.0
        while not self._stopping:
            try:
                await asyncio.sleep(max(10.0, interval))
                if self._stopping:
                    break
                hwnd = await asyncio.to_thread(find_bot_wechat_hwnd, bot_wxid)
                now_online = bool(hwnd)
                if prev is None:
                    prev = now_online
                    continue
                if prev and not now_online:
                    offline_since = time.time()
                    prev = False
                    await self._notify_offline("机器人微信窗口消失（进程退出 / 号掉线 / 关到托盘）")
                elif not prev and now_online:
                    mins = (time.time() - offline_since) / 60 if offline_since else 0
                    prev = True
                    await self._notify_offline(
                        f"机器人微信已恢复（掉线约 {mins:.0f} 分钟）", recovered=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("[tree-heal] 掉线巡检异常：%s", exc)

    async def _notify_offline(self, reason: str, recovered: bool = False) -> None:
        """把掉线/恢复事件发给主人（QQ 优先，失败降级到系统通知）。"""
        head = "✅ 微信鱼恢复" if recovered else "⚠️ 微信鱼掉线"
        lines = [f"{head}", "", reason]
        if not recovered:
            lines += [
                "",
                "需要你手动处理：双击微信图标 → 点「进入微信」。",
                "（进程必须由 explorer 启动，我这边起的会被会话回收）",
            ]
        # 附上树自愈统计，方便判断是「树问题」还是「进程问题」
        healer = getattr(self, "_tree_healer", None)
        if healer is not None:
            snap = healer.snapshot()
            lines.append(f"\n树自愈：累计 {snap.get('healCount', 0)} 次，"
                         f"巡检{'在跑' if snap.get('alive') else '已停'}")
        text = "\n".join(lines)

        # 复用 _owner_qq()：优先 fullscreen_owner_qq，空则读 platform_guard 的 ownerQQ
        owner = self._owner_qq().strip()
        sent = False
        if owner:
            try:
                sent = await _notify_qq(self._qq_platform_id(), owner, text)
            except Exception:  # noqa: BLE001
                log.exception("[tree-heal] QQ 掉线通知失败")
        # 2026-12-16：QQ 不通时补发 Windows 系统通知（真 Toast，不是只写日志）。
        # 之前这里只 log.warning，等于没通知——主人报「系统通知失败」就是它。
        # 实现抄 platform_guard._toast（同一套 WinRT API），保证能弹出来。
        if not sent:
            await self._system_toast("微信鱼掉线" if not recovered else "微信鱼恢复", reason)
        log.info("[tree-heal] 掉线通知已发出（QQ=%s）：%s", sent, reason)

    async def _system_toast(self, title: str, body: str) -> bool:
        """Windows 系统通知（Toast）。不依赖任何 IM 平台，QQ 挂了也能提醒。

        2026-12-16 踩坑：`CreateToastNotifier('随便一个名字')` 的 API **永远
        返回成功**，但 Windows 只给已注册的 AppUserModelID 投递，未注册的直接
        静默丢弃。实测同一台机器同一时刻：
            CreateToastNotifier('微信鱼')        → 返回 shown，事件日志无记录 ❌
            CreateToastNotifier('DSH.WechatFish') → 「delivered to ... on session 1」✅
        所以必须先用 win_toast.register() 注册 AUMID（注册表 + 带 AUMID 的
        开始菜单快捷方式，两步缺一不可）。
        """
        try:
            from .win_toast import toast
            ok = await asyncio.to_thread(toast, title, body)
            if ok:
                log.info("[tree-heal] 已发系统通知：%s", title)
            else:
                log.warning("[tree-heal] 系统通知发送失败：%s", title)
            return ok
        except Exception as exc:  # noqa: BLE001
            log.warning("[tree-heal] 系统通知异常：%s", exc)
            return False

    def _start_watchdog(self) -> None:
        # 2026-12-15：UIA 树自愈巡检。与「启动微信进程」无关——这里只管
        # 树塌了（Qt accessibility gate 租约到期）就自动 wake 恢复。
        # 实测：树塌时 2 节点/0 aid → wake 后 167 节点/50 aid/5 会话行，
        # 一轮 0.76 秒恢复。租约 12~16 秒（无读屏标志）/26~34 秒（有），
        # 所以巡检间隔取 5 秒，保证任何时刻树的新鲜度都够覆盖 16 秒的发送流程。
        try:
            self._start_tree_healer()
        except Exception:  # noqa: BLE001
            log.exception("[adapter] 树自愈巡检启动失败")
        watch_sec = int(self.cfg.get("offscreen_watch_sec") or 0)
        keep = self.cfg.get("uia_keep_offscreen", True)
        if isinstance(keep, str):
            keep = keep.strip().lower() not in ("false", "0", "no", "off")
        if watch_sec <= 0 or not keep:
            return
        if self._watch_task and not self._watch_task.done():
            return
        self._watch_task = asyncio.create_task(self._offscreen_watch(watch_sec))

    def _stop_watchdog(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
            self._watch_task = None

    def _start_media_sweeper(self) -> None:
        """2026-11-26 审计 WF-08：TEMP 与附件目录里的中间产物没人回收。"""
        if self._media_task and not self._media_task.done():
            return
        self._media_task = asyncio.create_task(self._media_sweep_loop())

    def _stop_media_sweeper(self) -> None:
        if self._media_task:
            self._media_task.cancel()
            self._media_task = None

    # ── 全屏暂存队列（2026-12-02）────────────────────────────────────────────
    def _start_outbox(self) -> None:
        if self._outbox_task and not self._outbox_task.done():
            return
        try:
            self._outbox_items = self._outbox_store.load()
        except Exception as exc:
            self._pause_outbox(exc)
            return
        self._outbox_storage_error = ""
        self._outbox_closing = False
        self._outbox_task = asyncio.create_task(self._outbox_loop())

    async def _stop_outbox(self) -> None:
        self._outbox_closing = True
        task = self._outbox_task
        if task is not None and task is not asyncio.current_task():
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 入队或人工确认也可能正在写盘。重载前排空写入，不另存内存快照。
        async with self._outbox_lock:
            self._outbox_task = None

    def _pause_outbox(self, exc: Exception) -> None:
        self._outbox_storage_error = f"暂存读写失败，队列暂停，请检查磁盘后重载：{type(exc).__name__}"
        log.exception("[fullscreen-outbox] %s", self._outbox_storage_error)
        self.bus.update(last_error=self._outbox_storage_error)
        obs.failure("outbox", "OUTBOX_STORAGE_ERROR", exc, retryable=False)

    def _require_outbox(self) -> None:
        if getattr(self, "_outbox_closing", False):
            raise OSError("暂存队列正在关闭")
        if getattr(self, "_outbox_storage_error", ""):
            raise OSError(self._outbox_storage_error)

    def _cfg_bool(self, key: str, default: bool = True) -> bool:
        raw = self.cfg.get(key, default)
        if isinstance(raw, str):
            return raw.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(raw)

    def _defer_enabled(self) -> bool:
        return self._cfg_bool("fullscreen_defer_enabled", True)

    def _defer_max_sec(self) -> float:
        try:
            minutes = int(self.cfg.get("fullscreen_defer_max_min") or 480)
        except (TypeError, ValueError):
            minutes = 480
        return max(1, min(1440, minutes)) * 60.0

    def _screen_state(self) -> dict:
        try:
            from .sender.uia_native import screen_state

            return screen_state(
                game_classes=self.cfg.get("fullscreen_game_classes"),
                game_processes=self.cfg.get("fullscreen_game_processes"),
            )
        except Exception as exc:  # noqa: BLE001
            # 查询层坏掉属于极罕见路径；这里保留 fail-open 让普通收发送得出去，
            # 但必须留日志。真正的“不抢键鼠”红线在单窗发送器里是 fail-closed。
            log.warning("[adapter] 全屏状态查询失败，按空闲处理：%s", exc)
            return {"busy": False, "reason": "screen-state-error", "foreground": {}}

    def _owner_qq(self) -> str:
        own = str(self.cfg.get("fullscreen_owner_qq") or "").strip()
        if own:
            return own
        # 不复制 platform_guard 的配置；它没装/没配时才用空值。
        try:
            path = Path(__file__).resolve().parents[3] / "config" / "astrbot_plugin_platform_guard_config.json"
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return str(data.get("ownerQQ") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _qq_platform_id(self) -> str:
        return str(self.cfg.get("fullscreen_qq_platform") or "napcat-dsh").strip()

    @staticmethod
    def _media_names(item: dict) -> list[str]:
        names = []
        for key in ("images", "files"):
            for p in item.get(key) or []:
                names.append(Path(str(p)).name)
        for v in item.get("voices") or []:
            path = v.get("path") if isinstance(v, dict) else v
            names.append(Path(str(path or "")).name)
        return [n for n in names if n]

    @staticmethod
    def _preview_text(text: str, limit: int = 36) -> str:
        text = " ".join(str(text or "").split())
        return text[:limit] + ("…" if len(text) > limit else "")

    def _outbox_line(self, item: dict, seq: int = 0) -> str:
        """普通任务展示序号、目标和内容，待核对任务附具体段和完整 ID。"""
        media = self._media_names(item)
        preview = self._preview_text(item.get("text") or "")
        target = str(item.get("target") or item.get("contact") or "")
        if media:
            kinds = []
            for name in media[:3]:
                ext = Path(str(name)).suffix.lower()
                kinds.append("图片" if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp")
                             else "语音" if ext in (".mp3", ".wav", ".silk", ".amr")
                             else "文件")
            body = "、".join(kinds) + ("（含文字）" if preview else "")
        else:
            body = preview or "空内容"
        prefix = f"{seq}. " if seq else ""
        if item.get("status") == "unknown":
            body += f" ｜{item.get('inflight_part') or 'legacy'} ｜{item['id']}"
        return f"{prefix}{target}｜{body}"

    async def _notify_queue(self, reason: str, force: bool = False) -> None:
        if not self._cfg_bool("fullscreen_confirm_qq_enabled", True):
            return
        owner = self._owner_qq()
        if not owner:
            log.info("[fullscreen-outbox] 没配置 owner QQ，暂存提示只写日志")
            return
        now = time.monotonic()
        if not force and now - self._outbox_last_notice < 60.0:
            return
        self._outbox_last_notice = now
        items = list(self._outbox_items)
        if not items:
            return
        # 2026-12-13 主人定调：清单要「专业但不等于日志」。
        # 保留时间/目标/状态/序号这些能据以决策的信息；去掉 wxg- 内部 ID、
        # 文件名哈希、quns/game-class 这类机器参数。图片不再写文件名，直接随消息附上。
        shown = items[:5]
        lines = []
        for seq, i in enumerate(shown, 1):
            # 2026-12-13 主人：不要时间。这是入队时刻，不代表会那时发，
            # 写上去反而误导「到点会发」。
            status = {"approved": "已确认", "sending": "发送中", "failed": "失败", "unknown": "待核对"}.get(
                str(i.get("status")), "待发")
            lines.append(f"[{status}] " + self._outbox_line(i, seq))
        more = f"\n… 另有 {len(items) - 5} 条" if len(items) > 5 else ""
        reason_text = str(reason or "全屏/游戏前台")
        if "game-class=" in reason_text:
            cls = reason_text.split("game-class=", 1)[1].split("+", 1)[0]
            reason_text = f"全屏游戏（{cls}）"
        text = (
            f"【微信暂存】{reason_text}，{len(items)} 条待发\n"
            + "\n".join(lines) + more
            + ("\n待核对项不自动发，请用 /wxgate list 查看。" if
               any(i.get("status") == "unknown" for i in items)
               else "\n打完自动发；想现在就发，直接说一声即可。")
        )
        # 图片/文件随通知一并发出（最多 4 个），让主人看见内容而不是一串文件名
        media_paths = []
        for i in shown:
            for p in (i.get("images") or []) + (i.get("files") or []):
                if p and Path(str(p)).is_file():
                    media_paths.append(str(p))
            for v in i.get("voices") or []:
                p = str((v.get("path") if isinstance(v, dict) else v) or "")
                if p and Path(p).is_file():
                    media_paths.append(p)
        ok = await _notify_qq(self._qq_platform_id(), owner, text,
                               media_paths[:4] or None)
        log.info("[fullscreen-outbox] QQ 暂存提示 → %s：%s", owner, "ok" if ok else "FAIL")

    async def _outbox_save_locked(self) -> None:
        self._require_outbox()
        write = asyncio.create_task(asyncio.to_thread(self._outbox_store.save, self._outbox_items))
        try:
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await write  # 释放队列锁前等当前原子替换完成
                raise
        except Exception as exc:
            self._pause_outbox(exc)
            raise

    async def _enqueue_outbox(self, record: dict, reason: str) -> dict:
        """落盘并唤醒 worker；同内容已暂存时复用旧记录，避免重复发。"""
        self._require_outbox()
        record.setdefault("id", self._outbox_store.new_id())
        record.setdefault("created", time.time())
        record.setdefault("status", "pending")
        record.setdefault("attempts", 0)
        record.setdefault("sent_parts", [])
        record.setdefault("retry_after", 0)
        record.setdefault("last_error", "")
        record.setdefault("trace_id", obs.trace_id(message_id=record.get("id")))
        record["reason"] = reason
        async with self._outbox_lock:
            self._require_outbox()
            existing = None
            for item in self._outbox_items:
                # 兼容已有 JSON 的 dedupe_key；它不包含账号、实际目标和部分发送语义。
                if not record.get("dedupe_key") or item.get("dedupe_key") != record["dedupe_key"]:
                    continue
                scope = ("source", "account", "owner_wxid", "contact", "target", "text",
                         "text_after_media")
                if any(item.get(field) != record.get(field) for field in scope):
                    continue
                if not await asyncio.to_thread(OutboxStore.same_media, item, record):
                    continue
                existing = item
                break
            if existing:
                log.info("[fullscreen-outbox] 同内容已在队列，复用 %s", existing.get("id"))
                await asyncio.to_thread(self._outbox_store.cleanup, record.get("id") or "")
                return existing
            self._outbox_items.append(record)
            await self._outbox_save_locked()
        self._outbox_wake.set()
        log.info("[fullscreen-outbox] 暂存 %s → %s（%s）",
                 record["id"], record.get("target") or record.get("contact"), reason)
        # 纯文字全屏暂存不弹 QQ：文字本身不借前台，主人打完自动续发即可；
        # 只有图片/文件/语音这种“确认后要短暂借前台”的才值得打扰。
        if record.get("images") or record.get("files") or record.get("voices"):
            await self._notify_queue(reason)
        return record

    async def _outbox_mark_part(self, item: dict, part: str) -> None:
        async with self._outbox_lock:
            sent = item.setdefault("sent_parts", [])
            if part not in sent:
                sent.append(part)
            item["inflight_part"] = ""
            await self._outbox_save_locked()

    async def _outbox_set(self, item: dict, **changes) -> None:
        async with self._outbox_lock:
            item.update(changes)
            await self._outbox_save_locked()

    async def _queue_chat_message(self, *, contact: str, target: str, text: str,
                                  images: list[str], files: list[str],
                                  voices: list[str], reason: str,
                                  trace_id: str = "") -> dict:
        self._require_outbox()
        item_id = self._outbox_store.new_id()
        try:
            copied_images = await asyncio.to_thread(
                self._outbox_store.copy_media, item_id, images, "image")
            copied_files = await asyncio.to_thread(
                self._outbox_store.copy_media, item_id, files, "file")
            voice_paths = await asyncio.to_thread(
                self._outbox_store.copy_media, item_id, voices, "voice")
        except MediaCopyError as exc:
            self.bus.update(last_error=str(exc))
            obs.failure("outbox", "MEDIA_COPY_FAILED", str(exc), trace=trace_id,
                        retryable=False, outbox_id=item_id, target=target)
            _record_send_failure("outbox", target, "WC_MEDIA_COPY_FAILED", str(exc),
                                 trace=trace_id, stage="outbox", retryable=False)
            raise
        device_key = str(self.cfg.get("voice_device_key") or "")
        copied_voices = [{"path": path, "channel": "", "borrow": "", "device_key": device_key}
                         for path in voice_paths]
        record = {
            "id": item_id,
            "contact": contact,
            "target": target,
            "account": "bot",
            "owner_wxid": "",
            "text": text,
            "text_after_media": False,
            "images": copied_images,
            "files": copied_files,
            "voices": copied_voices,
            "dedupe_key": "|".join([
                str(contact), str(text),
                "/".join(str(x) for x in images),
                "/".join(str(x) for x in files),
                "/".join(str(x) for x in voices),
            ]),
            "source": "chat",
            "trace_id": trace_id or obs.trace_id(message_id=item_id),
        }
        if not (copied_images or copied_files or copied_voices or str(text or "").strip()):
            # 无正文也无附件时，不创建空任务。
            await asyncio.to_thread(self._outbox_store.cleanup, item_id)
            log.warning("[fullscreen-outbox] 暂存空记录，已放弃：%s → %s",
                        contact, target)
            return {"id": "", "target": target, "empty": True}
        return await self._enqueue_outbox(record, reason)

    async def _outbox_remove(self, item_id: str) -> None:
        async with self._outbox_lock:
            self._outbox_items[:] = [i for i in self._outbox_items if i.get("id") != item_id]
            await self._outbox_save_locked()
        await asyncio.to_thread(self._outbox_store.cleanup, item_id)

    def _outbox_pick(self, state: dict) -> dict | None:
        now = time.time()
        busy = bool(state.get("busy"))
        for item in self._outbox_items:
            status = str(item.get("status") or "pending")
            if status not in ("pending", "approved"):
                continue
            try:
                retry_after = float(item.get("retry_after") or 0)
            except (TypeError, ValueError):
                retry_after = 0
            if retry_after > now:
                continue
            # 普通暂存必须等屏幕空；QQ 已确认的 approved 可以立刻发（主人已授权借前台）。
            if busy and status != "approved":
                continue
            return item
        return None

    async def _outbox_expire(self) -> None:
        ttl = self._defer_max_sec()
        now = time.time()
        async with self._outbox_lock:
            expired = [i for i in self._outbox_items
                       if i.get("status") in ("pending", "approved", "failed")
                       and now - float(i.get("resumed_at") or i.get("created") or now) > ttl]
            if not expired:
                return
            self._outbox_items[:] = [i for i in self._outbox_items if i not in expired]
            await self._outbox_save_locked()
        for item in expired:
            await asyncio.to_thread(self._outbox_store.cleanup, item.get("id") or "")
            log.warning("[fullscreen-outbox] 暂存超时丢弃 %s（%s）",
                        item.get("id"), item.get("target"))
            obs.failure("outbox", "OUTBOX_EXPIRED", trace=str(item.get("trace_id") or ""),
                        retryable=False, outbox_id=item.get("id"),
                        target=item.get("target") or item.get("contact"),
                        created=item.get("created"), attempts=item.get("attempts"))
            _record_send_failure(
                "outbox", str(item.get("contact") or item.get("target") or ""),
                "WC_OUTBOX_EXPIRED",
                f"全屏暂存超 {int(ttl // 60)} 分钟未发出，已丢弃；"
                f"outbox={item.get('id')}；原目标={item.get('target') or item.get('contact')}",
                trace=str(item.get("trace_id") or ""), stage="outbox",
                retryable=False, error_type="OutboxExpired",
                extra={"outboxId": item.get("id")},
            )
        await self._notify_queue(f"暂存超过 {int(ttl // 60)} 分钟，已丢弃 {len(expired)} 条")

    async def _outbox_loop(self) -> None:
        log.info("[fullscreen-outbox] worker 启动")
        if any(i.get("status") == "unknown" for i in self._outbox_items):
            try:
                await self._notify_queue("重启后有消息待核对，输入 /wxgate list 查看", force=True)
            except Exception:
                log.exception("[fullscreen-outbox] 恢复通知失败")
        while not self._stopping and not getattr(self, "_outbox_storage_error", ""):
            try:
                await asyncio.wait_for(self._outbox_wake.wait(), timeout=0.5)
                self._outbox_wake.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break
            if self._stopping:
                break
            try:
                await self._outbox_expire()
                state = self._screen_state()
                item = self._outbox_pick(state)
                if item is None:
                    continue
                if state.get("busy") and str(item.get("status")) != "approved":
                    continue
                # 2026-12-08 17:25：原来只等「全屏解除」，主人在用键鼠时照样
                # 发送 → 既抢键鼠又大概率失败。加一道闸：键鼠不安静就不发，
                # 除非主人在 QQ 里明确批准过（approved）。
                if (str(item.get("status")) != "approved"
                        and _keyboard_busy(1.5)):
                    continue
                async with self._outbox_lock:
                    if self._outbox_pick(state) is not item or self._stopping:
                        continue
                    item["approved"] = item.get("status") == "approved"
                    item.update(status="sending", inflight_part="")
                    item["attempts"] = int(item.get("attempts") or 0) + 1
                    await self._outbox_save_locked()
                log.info("[fullscreen-outbox] 开始发送 %s → %s（第 %d 次，屏幕=%s）",
                         item.get("id"), item.get("target"), item.get("attempts"),
                         state.get("reason"))
                ok, err = await self._deliver_outbox(item, force=bool(item.get("approved")))
                if item.get("status") == "unknown":
                    await self._notify_queue(f"{item['id']} 发送结果待核对，不会重发", force=True)
                    continue
                if ok:
                    await self._outbox_remove(item.get("id") or "")
                    log.info("[fullscreen-outbox] 发送成功 %s", item.get("id"))
                    continue
                # 失败：全屏导致就继续等；其他错误最多重试 3 次。
                retryable = err.startswith("SCREEN_BUSY ")
                attempts = max(0, int(item.get("attempts") or 0) - int(retryable))
                # 2026-12-12：主人已在 QQ 里显式批准（approved）的条目，重试时
                # **保留授权**。原先这里无条件 approved=False，一次失败就把主人的
                # 「现在发」作废，之后每轮被键鼠闸静默 continue，主人只看到
                # 「已确认」却永远收不到消息。授权不因失败而失效。
                was_approved = bool(item.get("approved")) or str(item.get("status")) == "approved"
                # 缺件不会因重试恢复，直接进入现有 failed 列表供人工处理。
                if not err.startswith("MEDIA_MISSING ") and (retryable or attempts < 3):
                    # 2026-12-05 20:30 主人实测：首轮失败静默 7 分钟（20:30→20:37），
                    # 直到第 3 次失败才发 QQ 提示，主人完全不知道任务没发出去。
                    # 首轮非全屏失败（如"打不开会话"）立刻提示一次，后面重试照常。
                    if attempts <= 1 and not retryable:
                        await self._notify_queue(
                            f"{item.get('id')} 首次发送失败：{str(err)[:80]}（正在重试）",
                            force=True)
                    # 2026-12-12：重试间隔 10s/120s 太慢，主人要求「1 分钟内发完」。
                    # 已授权的条目压缩到 2s，普通暂存 5s；连续失败仍退到 30s 防打转。
                    _gap = 2 if was_approved else 5
                    if attempts >= 3:
                        _gap = 30
                    await self._outbox_set(item,
                                          status="approved" if was_approved else "pending",
                                          approved=was_approved, attempts=attempts,
                                          last_error=str(err)[:300],
                                          retry_after=time.time() + _gap)
                else:
                    await self._outbox_set(item, status="failed", approved=False,
                                           last_error=str(err)[:300])
                    await self._notify_queue(
                        f"{item.get('id')} 发送失败：{str(err)[:80]}", force=True)
                log.warning("[fullscreen-outbox] 发送失败 %s：%s", item.get("id"), err)
                if str(item.get("status")) == "failed":
                    obs.failure("outbox", "OUTBOX_SEND_FAILED", str(err),
                                trace=str(item.get("trace_id") or ""),
                                retryable=False, outbox_id=item.get("id"),
                                target=item.get("target") or item.get("contact"),
                                attempts=item.get("attempts"),
                                last_error=str(err)[:200])
                    _record_send_failure(
                        "outbox", str(item.get("contact") or item.get("target") or ""),
                        "WC_OUTBOX_SEND_FAILED",
                        f"暂存消息第 {item.get('attempts')} 次尝试未完成：{str(err)[:240]}；"
                        f"outbox={item.get('id')}",
                        trace=str(item.get("trace_id") or ""), stage="outbox",
                        retryable=False, error_type="OutboxSendFailed",
                        extra={"outboxId": item.get("id")},
                    )
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                log.exception("[fullscreen-outbox] worker 异常")
                await asyncio.sleep(2)

    async def _deliver_outbox(self, item: dict, force: bool = False) -> tuple[bool, str]:
        """依序提交，只跳过已确认的段。未拿到明确结果时等待手工核对。"""
        from .sender.postmsg_sender import ScreenBusy
        from .sender.uia_native import FORCE_FULLSCREEN

        target = str(item.get("target") or item.get("contact") or "").strip()
        if not target:
            return False, "target 为空"
        tid = str(item.get("trace_id") or "")
        obs.event("outbox", "deliver_start", trace=tid,
                  outbox_id=item.get("id"), target=target,
                  parts=[k for k in ("text", "images", "files", "voices")
                         if item.get(k)])
        if item.get("status") == "unknown":
            return False, "待核对，禁止自动重发"
        parts = outbox.remaining(item)
        for part in parts:
            if part.missing():
                return False, f"MEDIA_MISSING {part.key} 暂存附件缺失"
        if not parts:
            return True, ""
        account = str(item.get("account") or "bot").strip().lower()
        try:
            if account in ("owner", "me", "self", "主人"):
                hwnd = await asyncio.to_thread(self._owner_hwnd)
                sender, err = await asyncio.to_thread(
                    self._owner_sender, str(item.get("owner_wxid") or ""), int(hwnd or 0))
                if not sender:
                    return False, err or "主人号发送器未就绪"
            else:
                sender = await asyncio.to_thread(self._ensure_sender)
        except Exception as exc:  # noqa: BLE001
            return False, f"发送器未就绪：{exc}"

        token = FORCE_FULLSCREEN.set(True) if force else None
        try:
            for part in parts:
                if part.kind == "image" and part.key != "image:0":
                    await asyncio.sleep(0.8)  # 保留连续粘贴之间的稳定时间
                if part.missing():
                    return False, f"MEDIA_MISSING {part.key} 暂存附件缺失"
                args = (target, part.value)
                if part.kind == "text":
                    args += (None,)
                elif part.kind == "voice":
                    channel = part.options.get("channel")
                    borrow = part.options.get("borrow")
                    if not channel:
                        try:
                            channel, borrow = await asyncio.to_thread(self._voice_runtime)
                        except Exception as exc:
                            return False, f"语音通道未就绪：{type(exc).__name__}"
                    args += (channel, borrow, str(part.options.get("device_key") or ""))

                # 先持久化具体段，再调用微信。异常退出时绝不凭时间推断结果。
                await self._outbox_set(item, status="sending", inflight_part=part.key)
                try:
                    ok = await asyncio.to_thread(outbox.submit, sender, part.kind, *args)
                    as_file = part.kind == "voice" and ok == "voice_too_long"
                    if as_file:
                        ok = await asyncio.to_thread(outbox.submit, sender, "file", target, part.value)
                    if ok is not True and ok is not False:
                        raise RuntimeError("发送器没有返回明确结果")
                except ScreenBusy as exc:
                    await self._outbox_set(item, inflight_part="")
                    return False, f"SCREEN_BUSY 全屏中：{exc}"
                except Exception as exc:
                    error = f"发送结果不明 {part.key} ({type(exc).__name__})"
                    await self._outbox_set(item, status="unknown", approved=False, last_error=error)
                    obs.failure("outbox", "OUTBOX_UNKNOWN", error, trace=tid,
                                retryable=False, outbox_id=item.get("id"), part=part.key)
                    return False, error
                if not ok:
                    await self._outbox_set(item, inflight_part="")
                    return False, f"{part.key} 发送失败"
                await self._outbox_mark_part(item, part.key)
                # 与直发一致，每个确认成功的段计一次。统计故障不得触发重发。
                try:
                    contact = str(item.get("contact") or target)
                    preview = part.value
                    if part.kind == "image":
                        preview = "[图片]"
                    elif part.kind == "file" or (part.kind == "voice" and as_file):
                        preview = f"[文件] {Path(part.value).name}"
                    elif part.kind == "voice":
                        preview = "[语音]"
                    self.bus.note_out(contact, preview)
                except Exception:
                    log.exception("[outbox] 记录补发统计失败")
                obs.event("outbox", "part_submitted", trace=tid,
                          outbox_id=item.get("id"), part=part.key)

            obs.event("outbox", "deliver_done", trace=tid,
                      outbox_id=item.get("id"), target=target,
                      sentParts=list(item.get("sent_parts") or []))
            return True, ""
        finally:
            if token is not None:
                FORCE_FULLSCREEN.reset(token)

    async def deferred_list(self) -> str:
        if getattr(self, "_outbox_storage_error", ""):
            return self._outbox_storage_error
        async with self._outbox_lock:
            items = list(self._outbox_items)
        active = [i for i in items if str(i.get("status")) in ("pending", "approved", "sending", "failed", "unknown")]
        if not active:
            return "微信暂存队列为空。"
        state = self._screen_state()
        lines = [f"微信暂存 {len(active)} 条；屏幕：{'忙' if state.get('busy') else '空闲'}"]
        for seq, item in enumerate(active, 1):
            if seq > 10 and item.get("status") != "unknown":
                continue
            status = {"pending": "待发", "approved": "已确认", "sending": "发送中",
                      "failed": "失败", "unknown": "待核对"}.get(str(item.get("status")), str(item.get("status")))
            lines.append(f"[{status}] " + self._outbox_line(item, seq))
        hidden = sum(i.get("status") != "unknown" for i in active[10:])
        if hidden:
            lines.append(f"… 另有 {hidden} 条")
        if any(i.get("status") == "unknown" for i in active):
            lines.append("核对微信后用 /wxgate resolve <完整ID> sent|retry|discard。"
                         "sent 标记该段已发，retry 允许补发，discard 放弃余下任务。")
        return "\n".join(lines)

    def _active_outbox(self) -> list[dict]:
        return [i for i in self._outbox_items
                if str(i.get("status")) in ("pending", "approved", "sending", "failed", "unknown")]

    def _select_outbox(self, spec: str) -> list[dict]:
        spec = str(spec or "").strip()
        if spec.casefold() in ("all", "全部", "*"):
            return [i for i in self._outbox_items if str(i.get("status")) in ("pending", "approved", "failed")]
        # 2026-12-13：清单改成人看的序号，选择也认序号（「发第 3 条」）。
        # ID 仍保留向后兼容，/wxgate send wxg-... 照用。
        m = re.search(r"(?:第)?\s*(\d+)\s*(?:条|个)?", spec)
        if m and re.fullmatch(r"(?:第)?\s*\d+\s*(?:条|个)?", spec):
            active = self._active_outbox()
            n = int(m.group(1))
            return [active[n - 1]] if 1 <= n <= len(active) else []
        return [i for i in self._outbox_items if str(i.get("id")) == spec]

    async def deferred_resolve(self, item_id: str, decision: str) -> tuple[bool, str]:
        """只供主人核对单条完整 ID，普通批准和 LLM 批量操作均不能代替。"""
        async with self._outbox_lock:
            if getattr(self, "_outbox_storage_error", ""):
                return False, self._outbox_storage_error
            item = next((i for i in self._outbox_items if i.get("id") == item_id), None)
            if item is None or not item_id.startswith("wxg-"):
                return False, "请指定待核对任务的完整 ID"
            try:
                done = outbox.resolve(item, decision, time.time())
            except ValueError as exc:
                return False, str(exc)
            if done:
                self._outbox_items.remove(item)
            await self._outbox_save_locked()
        obs.event("outbox", "resolved", outbox_id=item_id, decision=decision)
        if done:
            await asyncio.to_thread(self._outbox_store.cleanup, item_id)
            return True, "已放弃剩余内容" if decision == "discard" else "已核对完成"
        self._outbox_wake.set()
        return True, "已核对，余下内容等待空闲发送"

    async def deferred_confirm(self, spec: str = "all") -> tuple[bool, str]:
        if not self._defer_enabled():
            return False, "全屏暂存已关闭（fullscreen_defer_enabled=false）"
        async with self._outbox_lock:
            if getattr(self, "_outbox_storage_error", ""):
                return False, self._outbox_storage_error
            hits = [i for i in self._select_outbox(spec)
                    if i.get("status") in ("pending", "approved", "failed")]
            if not hits:
                return False, f"没找到暂存消息：{spec or '(空)'}"
            for item in hits:
                item["status"] = "approved"
                item["approved"] = True
                item["retry_after"] = 0
            await self._outbox_save_locked()
        self._outbox_wake.set()
        return True, f"已确认 {len(hits)} 条；屏幕忙时会立刻发送（会短暂借前台）。"

    async def deferred_drop(self, spec: str = "all") -> tuple[bool, str]:
        async with self._outbox_lock:
            if getattr(self, "_outbox_storage_error", ""):
                return False, self._outbox_storage_error
            hits = [i for i in self._select_outbox(spec)
                    if i.get("status") in ("pending", "approved", "failed")]
            if not hits:
                return False, f"没找到暂存消息：{spec or '(空)'}"
            ids = {str(i.get("id")) for i in hits}
            self._outbox_items[:] = [i for i in self._outbox_items if str(i.get("id")) not in ids]
            await self._outbox_save_locked()
        for item in hits:
            await asyncio.to_thread(self._outbox_store.cleanup, item.get("id") or "")
        self._outbox_wake.set()
        return True, f"已取消 {len(hits)} 条暂存。"

    async def _media_sweep_loop(self) -> None:
        from . import media_cleanup

        attach = str(self.cfg.get("attachments_dir") or "")
        while not self._stopping:
            try:
                done = await asyncio.to_thread(media_cleanup.sweep, attach)
                if done and done[0]:
                    log.info("[adapter] 媒体回收：清理 %d 个 / %.1f MB",
                             done[0], (done[1] or 0) / 1024 / 1024)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("[adapter] 媒体回收异常")
            # 6 小时一轮；启动时先扫一次，进程刚起来就把上次残留收掉
            await self._sleep(6 * 3600)

    async def _offscreen_watch(self, sec: int):
        from .sender.uia_native import enforce_bot_window_offscreen, restore_owner_window

        bot_wxid = str(self.cfg.get("bot_wxid") or "")
        while not self._stopping:
            await asyncio.sleep(sec)
            try:
                ok = await asyncio.to_thread(enforce_bot_window_offscreen, bot_wxid)
                self.bus.window_offscreen = bool(ok)
            except Exception:  # noqa: BLE001
                log.exception("[adapter] 屏外看门狗异常")
            try:
                # 2026-11-24：主人自己那个微信若被压到屏外，按健康时的矩形放回来。
                # 同一轮里先确保机器人停好，再救人，避免把机器人窗口误当主人窗口。
                if await asyncio.to_thread(restore_owner_window, bot_wxid):
                    log.info("[adapter] 主人微信窗口曾在屏外，已放回屏内")
            except Exception:  # noqa: BLE001
                log.exception("[adapter] 主人窗口兜底异常")

    async def _shutdown(self) -> None:
        # terminate() 与 run() 退出可能重叠。首次调用在让出事件循环前登记清理任务。
        task = getattr(self, "_shutdown_task", None)
        if task is None:
            self._stopping = True
            task = self._shutdown_task = asyncio.create_task(self._shutdown_once())
        await asyncio.shield(task)

    async def _shutdown_once(self) -> None:
        _uia_sender_mod._ACTIVE = False
        # 2026-12-15：停树自愈巡检（daemon 线程，但仍要干净收尾）
        try:
            if getattr(self, "_tree_healer", None) is not None:
                self._tree_healer.stop()
                self._tree_healer = None
        except Exception:  # noqa: BLE001
            log.warning("[adapter] 停树自愈巡检失败", exc_info=True)
        self._stop_watchdog()
        self._stop_media_sweeper()
        await self._stop_outbox()
        self._drop_voice_runtime()
        # 2026-11-27 审计 WF-15：主人号发送器缓存要显式关，不等 GC
        for key, snd in list(getattr(self, "_owner_senders", {}).items()):
            try:
                if snd is not None and hasattr(snd, "close"):
                    snd.close()
            except Exception:  # noqa: BLE001
                log.warning("[adapter] 关闭主人号发送器失败 %s", key, exc_info=True)
        if getattr(self, "_owner_senders", None):
            self._owner_senders.clear()
        try:
            if self.source:
                await self.source.stop()
        except Exception:  # noqa: BLE001
            log.exception("[adapter] 源停止异常")
        global _CURRENT_ADAPTER
        status_task, self._status_task = self._status_task, None
        try:
            if status_task is not None:
                await self.bus.stop()
        finally:
            if _CURRENT_ADAPTER is self:
                _CURRENT_ADAPTER = None
            if status_task is not None:
                status_task.cancel()
                await asyncio.gather(status_task, return_exceptions=True)

    async def terminate(self):
        await self._shutdown()

    # ── 元数据 ──────────────────────────────────────────────────────────────
    def meta(self) -> PlatformMetadata:
        return self.metadata

    # ── 热应用（设置页保存后调用，不重载插件） ──────────────────────────────
    def _source_sig(self) -> tuple:
        return tuple((k, self.cfg.get(k)) for k in (
            "source_mode", "poll_sec", "db_root", "my_wxid", "bot_wxid",
            "sessions", "weflow_base_url", "weflow_access_token", "backfill_minutes",
        ))

    def _send_sig(self) -> tuple:
        return tuple((k, self.cfg.get(k)) for k in (
            "send_backend", "media_clipboard_fallback", "uia_offscreen_send",
            "uia_restore_clipboard", "attachments_dir", "uia_detailed_logging",
        ))

    def _watch_sig(self) -> tuple:
        return tuple((k, self.cfg.get(k)) for k in ("uia_keep_offscreen", "offscreen_watch_sec"))

    def _voice_sig(self) -> tuple:
        """WF-06：语音通道的建造成本参数。变了就得丢掉旧通道重建。

        `voice_device_key` 不在里面——它每次发送现读，不参与建造（见 _voice_runtime）。
        """
        return tuple((k, self.cfg.get(k)) for k in (
            "voice_enabled", "voice_backend", "voice_ffmpeg_dir", "voice_record_device",
            "soundpad_exe", "soundpad_appid", "soundpad_voice_file", "soundpad_title",
            "voice_stt_url", "voice_marker",
        ))

    def _drop_voice_runtime(self) -> None:
        """丢掉惰性语音通道，下次发语音按新配置重建。

        通道是无状态播放器；RecordingBorrow 的借用记录在发送协程里，由它自己的
        finally 还原，所以这里只丢引用，不碰默认录音设备。
        """
        chan = getattr(self, "_voice_chan", None)
        borrow = getattr(self, "_voice_borrow", None)
        self._voice_chan = None
        self._voice_borrow = None
        if chan is not None or borrow is not None:
            log.info("[adapter] 语音参数变更，丢弃旧通道（%s）",
                     type(chan).__name__ if chan is not None else "仅借用器")

    def apply_settings(self, new_cfg: dict) -> dict:
        old_source, old_send, old_watch = self._source_sig(), self._send_sig(), self._watch_sig()
        old_voice = self._voice_sig()
        self.cfg = dict(new_cfg)
        self.bus.cfg = self.cfg
        self.bus.source_mode = str(self.cfg.get("source_mode") or "")
        changed = []
        if self._source_sig() != old_source:
            self._source_override = ""
            self._reload_requested = True
            changed.append("source")
            if self.source:
                asyncio.create_task(self.source.stop())
        if self._send_sig() != old_send:
            with self._sender_lock:
                self.sender = None
            self.bus.sender_ready = None
            changed.append("sender")
        if self._watch_sig() != old_watch:
            self._stop_watchdog()
            self._start_watchdog()
            changed.append("watchdog")
        if self._voice_sig() != old_voice:
            self._drop_voice_runtime()
            changed.append("voice")
        return {"changed": changed, "status": self.bus.snapshot()}

    def restart_source(self) -> None:
        """设置页「重新连接源」：强制重建源（不重载插件）。"""
        self._source_override = ""
        self._reload_requested = True
        if self.source:
            asyncio.create_task(self.source.stop())

    # ── 发送器（懒加载） ────────────────────────────────────────────────────
    def _ensure_sender(self):
        with self._sender_lock:
            if self.sender is None:
                from .sender import build_sender

                self.sender = build_sender(self.cfg)
            return self.sender

    async def test_send(self, contact: str, text: str) -> dict:
        """设置页「测试发送」：直连发送器，不经过任何策略闸。"""
        try:
            sender = await asyncio.to_thread(self._ensure_sender)
            self.bus.sender_ready = True
        except Exception as e:  # noqa: BLE001
            self.bus.update(sender_ready=False, last_error=f"发送器未就绪：{e}")
            return {"ok": False, "error": f"发送器未就绪：{e}"}
        try:
            ok = await asyncio.to_thread(sender.send_text, await self._send_target(str(contact)), str(text), None)
        except Exception as e:  # noqa: BLE001
            self.bus.update(last_error=f"测试发送失败：{e}")
            return {"ok": False, "error": str(e)}
        if ok:
            self.bus.note_out(contact, text)
        return {"ok": bool(ok), "error": "" if ok else "sender.send_text 返回 False"}

    def _owner_hwnd(self) -> int:
        """主人自己那个微信实例的主窗 hwnd（＝除机器人外的另一个实例）。

        双开时两个窗口标题都叫「微信」，靠 find_other_wechat_hwnd 的
        「排掉机器人、只剩一个才算数」来定，认不准就返回 0，绝不猜。
        """
        try:
            from .sender.uia_native import find_other_wechat_hwnd

            return int(find_other_wechat_hwnd(str(self.cfg.get("bot_wxid") or "")) or 0)
        except Exception:  # noqa: BLE001
            log.exception("[adapter] 解析主人微信窗口失败")
            return 0

    def _owner_sender(self, owner_wxid: str, hwnd: int):
        """按 hwnd 绑定一个「主人号」发送器：复用微信鱼那套 SingleWindowSender。

        2026-11-26 主人点名「像微信鱼一样别占前台，窗口原来什么状态发完还是
        什么状态」：不再用 UiaSender（那套是"停屏外再激活"，会把窗口搬来搬去，
        还有一次停靠/还原把尺寸弄丢）。SingleWindowSender 的 keep_window 模式：
          * 不搬窗、不缩放、不 park、不 SetCursorPos；
          * 文本：控件级 PostMessage 投字 + 回车，全程不激活；
          * 图片：CF_HDROP 进剪贴板 → 控件级 Ctrl+V → 判 U+FFFC 草稿 → 回车，
            发送那几秒窗口 alpha=1（肉眼不可见），结束还原 alpha/前台/剪贴板；
          * 主人正在输入框里打的草稿会先记下、发完放回。
        会话切换只 PostMessage 点会话行，失败宁可这轮不发，绝不真实点击动光标。
        """
        cache = getattr(self, "_owner_senders", None)
        if cache is None:
            cache = {}
            self._owner_senders = cache
        key = (str(owner_wxid or ""), int(hwnd))
        hit = cache.get(key)
        if hit is not None:
            return hit, ""
        try:
            from .sender.single_window import SingleWindowSender
            from .sender.uia_sender import UiaSender

            # 2026-12-05：主人号图片发送缺「微信鱼同款」兜底——SingleWindowSender
            # 的 send_image 首贴失败后靠 self._voice（UiaSender 屏外激活+剪贴板）
            # 重发；微信鱼构造时传了 voice_sender，主人号没传，于是主人号发图
            # 直接 return False（日志只有「输入框里没出现图片草稿」）。
            # 这里按 hwnd 绑定同一个主人窗口，补上同款兜底。
            voice = UiaSender(
                detailed_logging=bool(self.cfg.get("uia_detailed_logging", False)),
                direct_window=False,
                bot_wxid=str(owner_wxid or ""),
                offscreen_send=True,
                restore_clipboard=True,
                keep_offscreen=False,
                hwnd_hint=int(hwnd),
            )
            sender = SingleWindowSender(
                bot_wxid=str(owner_wxid or ""),
                detailed_logging=bool(self.cfg.get("uia_detailed_logging", False)),
                hwnd_hint=int(hwnd),
                keep_window=True,
                voice_sender=voice,
            )
        except Exception as e:  # noqa: BLE001
            log.exception("[adapter] 主人号发送器启动失败")
            return None, f"主人号发送器起不来：{e}"
        cache[key] = sender
        limit = int(getattr(self, "_owner_senders_max", 16) or 16)
        if len(cache) > limit:
            # 超上限先把最旧的发送器关掉再丢引用，否则 UIA/窗口资源只增不减
            for old_key in list(cache)[: len(cache) - limit]:
                old = cache.pop(old_key, None)
                try:
                    if old is not None and hasattr(old, "close"):
                        old.close()
                except Exception:  # noqa: BLE001
                    log.warning("[adapter] 关闭旧主人号发送器失败 %s", old_key,
                                exc_info=True)
        return sender, ""

    async def send_media(self, contact: str, image: str = "", text: str = "",
                         dry: bool = False, account: str = "bot",
                         owner_wxid: str = "") -> dict:
        """定时任务/运维直发：发一张图（可带一句话），完全走现成的 sender。

        为什么不让外部脚本自己 import sender：UIA 发送器是单实例、带窗口锁的，
        脚本再建一个会和 AstrBot 里这个抢焦点、抢剪贴板。所以只暴露这个方法，
        真正干活的是已经在跑的适配器。

        dry=True 只解析目标、不发送，用来验证「这个 wxid 能不能搜到」。

        account="owner" 时改用主人自己那个微信实例发（2026-11-25 主人点名
        「默认使用我的账号」）：他的号和机器人号在同一台电脑上双开，窗口分别
        是独立进程，所以这里给第二个 UiaSender 显式绑 hwnd，不碰机器人那个窗。
        代价是那条发送会短暂抢一次焦点（要往输入框里打字）。
        """
        contact = str(contact or "").strip()
        if not contact:
            return {"ok": False, "error": "contact 为空"}
        path = str(image or "").strip()
        if path and not Path(path).is_file():
            return {"ok": False, "error": f"图片不存在：{path}"}
        if not path and not str(text or "").strip():
            return {"ok": False, "error": "image / text 至少要有一个"}
        use_owner = str(account or "bot").strip().lower() in ("owner", "me", "self", "主人")
        if use_owner:
            # 主人号不能借机器人源的备注表反查（那是两套通讯录），原名直接用。
            target = contact
            hwnd = await asyncio.to_thread(self._owner_hwnd)
            if dry:
                return {"ok": True, "dry": True, "target": target, "account": "owner",
                        "ownerHwnd": hwnd, "ownerWxid": owner_wxid,
                        "hasImage": bool(path), "hasText": bool(text)}
        else:
            target = await self._send_target(contact)
            if dry:
                return {"ok": True, "dry": True, "target": target, "account": "bot",
                        "hasImage": bool(path), "hasText": bool(text)}

        # 2026-12-02：全屏/游戏前台时，定时任务整条落盘暂存，退出全屏后
        # worker 自动发；不再在请求线程里干等 20 秒再让调度器重试。
        if self._defer_enabled():
            state = self._screen_state()
            # 2026-12-08 17:25：主人在用键鼠时也暂存（不抢、不丢）。
            # 原来只认全屏/游戏，定时发图会在主人操作时直接抢一次焦点。
            kb_busy = (not state.get("busy")) and _keyboard_busy(1.2)
            if state.get("busy") or kb_busy:
                reason = (str(state.get("reason") or "全屏/游戏前台")
                          if state.get("busy") else "主人在用键鼠")
                item_id = self._outbox_store.new_id()
                copied = []
                if path:
                    try:
                        copied = await asyncio.to_thread(
                            self._outbox_store.copy_media, item_id, [path], "image")
                    except MediaCopyError as exc:
                        return {"ok": False, "target": target, "busy": True, "error": str(exc)}
                if not copied and not str(text or "").strip():
                    return {"ok": False, "target": target,
                            "error": "全屏中且图片复制失败，暂存未建立"}
                record = {
                    "id": item_id,
                    "contact": contact,
                    "target": target,
                    "account": "owner" if use_owner else "bot",
                    "owner_wxid": str(owner_wxid or ""),
                    "text": str(text or ""),
                    "text_after_media": True,
                    "images": copied,
                    "files": [],
                    "voices": [],
                    "dedupe_key": f"task|{contact}|{text}|{path}",
                    "source": "task",
                }
                try:
                    record = await self._enqueue_outbox(record, reason)
                    if record.get("status") in ("unknown", "failed"):
                        return {"ok": False, "unknown": True, "id": record["id"],
                                "target": target, "error": "已有异常队列记录，请先核对"}
                except OSError as exc:
                    return {"ok": False, "error": str(exc), "sent": []}
                log.info("[adapter] 定时消息 → %s：%s，已暂存 %s", target, reason,
                         record.get("id"))
                return {"ok": True, "deferred": True, "busy": True,
                        "id": record.get("id"), "target": target,
                        "sent": [], "error": "",
                        "reason": state.get("reason")}

        if use_owner:
            if not hwnd:
                return {"ok": False, "account": "owner",
                        "error": "找不到你那个微信主窗（没登录，或与机器人窗口分不清）"}
            sender, err = await asyncio.to_thread(self._owner_sender, owner_wxid, hwnd)
            if not sender:
                return {"ok": False, "account": "owner", "error": err}
            self.bus.sender_ready = True
        else:
            try:
                sender = await asyncio.to_thread(self._ensure_sender)
                self.bus.sender_ready = True
            except Exception as e:  # noqa: BLE001
                self.bus.update(sender_ready=False, last_error=f"发送器未就绪：{e}")
                return {"ok": False, "error": f"发送器未就绪：{e}"}

        # 兜底：检查与真正发送之间刚好进入全屏，postmsg 会抛 ScreenBusy。
        from .sender.postmsg_sender import ScreenBusy

        sent: list[str] = []
        errors: list[str] = []

        async def _defer_fallback(reason: str, with_image: bool, with_text: bool):
            """检查后、真正发送前刚好进全屏：把还没发的部分入队，别让调度器反复重试。"""
            if not self._defer_enabled():
                return {"ok": False, "busy": True,
                        "error": f"屏幕全屏中，本次未发送：{reason}"}
            item_id = self._outbox_store.new_id()
            copied = []
            if with_image and path:
                try:
                    copied = await asyncio.to_thread(
                        self._outbox_store.copy_media, item_id, [path], "image")
                except MediaCopyError as exc:
                    return {"ok": False, "target": target, "busy": True, "error": str(exc)}
            body_text = str(text or "").strip() if with_text else ""
            if not copied and not body_text:
                return {"ok": False, "busy": True,
                        "error": f"屏幕全屏中，本次未发送：{reason}"}
            record = {
                "id": item_id, "contact": contact, "target": target,
                "account": "owner" if use_owner else "bot",
                "owner_wxid": str(owner_wxid or ""),
                "text": body_text, "text_after_media": True,
                "images": copied, "files": [], "voices": [],
                "dedupe_key": f"task|{contact}|{body_text}|{path if with_image else ''}",
                "source": "task",
            }
            try:
                record = await self._enqueue_outbox(record, reason)
                if record.get("status") in ("unknown", "failed"):
                    return {"ok": False, "unknown": True, "id": record["id"],
                            "target": target, "error": "已有异常队列记录，请先核对"}
            except OSError as exc:
                return {"ok": False, "error": str(exc), "sent": list(sent)}
            log.info("[adapter] 定时消息撞全屏，已暂存 %s → %s", record.get("id"), target)
            return {"ok": True, "deferred": True, "busy": True,
                    "id": record.get("id"), "target": target,
                    "sent": list(sent), "error": "",
                    "reason": reason}

        def uncertain(kind):
            return {"ok": False, "unknown": True, "target": target, "sent": list(sent),
                    "error": f"{kind}发送结果待核对，禁止自动重投"}

        if path:
            try:
                ok = await asyncio.to_thread(outbox.submit, sender, "image", target, path)
            except ScreenBusy as exc:
                return await _defer_fallback(str(exc), True, True)
            except Exception as e:  # noqa: BLE001
                self.bus.update(last_error=f"定时图片异常：{e}")
                log.exception("[adapter] 定时图片发送异常")
                return uncertain("图片")
            if ok is not True and ok is not False:
                return uncertain("图片")
            if ok:
                sent.append("image")
                self.bus.note_out(contact, "[图片]")
            else:
                errors.append("send_image 返回 False")
                return {"ok": False, "target": target, "sent": [], "error": errors[0]}
            log.info("[adapter] 定时图片 → %s：%s（%s）", target,
                     "ok" if ok else "FAIL", path)
        body = str(text or "").strip()
        if body:
            try:
                ok_t = await asyncio.to_thread(outbox.submit, sender, "text", target, body, None)
            except ScreenBusy as exc:
                result = await _defer_fallback(str(exc), False, True)
                result.setdefault("sent", list(sent))
                return result
            except Exception as e:  # noqa: BLE001
                self.bus.update(last_error=f"定时文本异常：{e}")
                log.exception("[adapter] 定时文本发送异常")
                return uncertain("文字")
            if ok_t is not True and ok_t is not False:
                return uncertain("文字")
            if ok_t:
                sent.append("text")
                self.bus.note_out(contact, body)
                self._remember_sent(contact, body)
            else:
                errors.append("send_text 返回 False")
            log.info("[adapter] 定时文本 → %s：%s", target, "ok" if ok_t else "FAIL")
        return {"ok": bool(sent) and not errors, "sent": sent, "target": target,
                "error": "；".join(errors)}

    async def test_send_pipeline(self, contact: str, text: str) -> dict:
        """走 AstrBot 出站同款 send_by_session，验证平台出站链路而非裸发送器。"""
        from types import SimpleNamespace

        from astrbot.core.message.message_event_result import MessageChain

        before = self.bus.out_count
        try:
            await self.send_by_session(
                SimpleNamespace(session_id=str(contact)),
                MessageChain(chain=[Plain(text=str(text))]),
            )
        except Exception as e:  # noqa: BLE001
            self.bus.update(last_error=f"管线发送失败：{e}")
            return {"ok": False, "error": str(e), "outCount": self.bus.out_count}
        return {"ok": self.bus.out_count > before, "outCount": self.bus.out_count}

    async def list_sessions(self) -> list[dict]:
        from .source_wcdb import SourceUnavailable

        # 用类名判断而不是 isinstance：插件热重载后旧实例的类对象已经不同
        if type(self.source).__name__ != "WcdbSource":
            raise SourceUnavailable("当前源不是 WCDB 直读（无法列会话）；请把 source_mode 设为 auto/wcdb")
        return await self.source.list_sessions()

    # ── 出站 ────────────────────────────────────────────────────────────────
    async def _send_target(self, contact: str) -> str:
        """会话 id → 微信能搜到的显示名；解析不到就退回原值。

        2026-11-13 根因：发送端把 ``123456789@chatroom`` 直接当搜索词，
        微信搜不到群 id，正文会被打进当前打开的会话（群里 @ 的回复因此丢）。
        群用 ``contact.nickName``，私聊优先备注、其次昵称。
        """
        contact = str(contact or "")
        if not contact:
            return contact
        hit = self._send_names.get(contact)
        if hit:
            return hit
        resolve = getattr(self.source, "resolve_contacts", None)
        if resolve is None:
            return contact
        try:
            items = await resolve([contact], timeout=8.0)
        except Exception as e:  # noqa: BLE001 解析失败不能挡发送，退回 id
            log.warning("[adapter] 发送目标解析失败 %s：%s（按原值发送）", contact, e)
            return contact
        for item in items or []:
            if not isinstance(item, dict) or str(item.get("username") or "") != contact:
                continue
            name = str(item.get("remark") or item.get("nickName") or "").strip()
            if name and name != contact:
                self._remember_send_name(contact, name)
                log.info("[adapter] 发送目标 %s → %s", contact, name)
                return name
        return contact

    def _remember_send_name(self, contact: str, name: str) -> None:
        """写入发送名缓存并做容量淘汰：dict 保序，超上限从最旧的开始丢。"""
        cache = self._send_names
        cache[contact] = name
        limit = int(getattr(self, "_send_names_max", 512) or 512)
        if len(cache) > limit:
            for old_key in list(cache)[: len(cache) - limit]:
                cache.pop(old_key, None)

    async def resolve_contact(self, target: str) -> str:
        """把主人说的会话名/群名解析成 session id。

        2026-12-02：主人在私聊里说“撤回项目群那条”，模型只拿到当前私聊的
        session id，于是 recall 只查私聊。这里允许 target 是群名的一部分：
        “项目群”会先去掉末尾“群”，再用“项目”去匹配“示例项目组”。
        返回空表示没匹配到，调用方应明确追问，不能默默撤当前会话。
        """
        raw = str(target or "").strip()
        if not raw:
            return ""
        if raw.endswith("@chatroom") or raw.startswith("wxid_"):
            return raw
        try:
            sessions = await self.list_sessions()
        except Exception as exc:  # noqa: BLE001
            log.warning("[adapter] 会话名解析失败 %s：%s", raw, exc)
            sessions = []
        # WCDB 会话列表偶发拿不到昵称；发送名缓存里通常已经有“示例项目组”
        # 这类实际发过的目标，补进来让“项目群”仍能解析。
        seen_ids = {str(s.get("username") or "") for s in sessions if isinstance(s, dict)}
        for cid, name in (getattr(self, "_send_names", {}) or {}).items():
            if cid and cid not in seen_ids:
                sessions.append({"username": cid, "nickname": name, "last": 0})
                seen_ids.add(cid)
        def _norm_name(value: str) -> str:
            return re.sub(r"\s+", "", str(value or "")).casefold()
        name_norm = _norm_name(raw)
        exact = [s for s in sessions
                 if isinstance(s, dict)
                 and (_norm_name(s.get("nickname")) == name_norm
                      or _norm_name(s.get("username")) == name_norm)]
        if exact:
            return str(exact[0].get("username") or "")
        probe = name_norm[:-1] if name_norm.endswith("群") else name_norm
        if len(probe) >= 2:
            hits = []
            for s in sessions:
                if not isinstance(s, dict):
                    continue
                nick = _norm_name(s.get("nickname"))
                if probe in nick or nick in probe:
                    hits.append(s)
            if len(hits) == 1:
                return str(hits[0].get("username") or "")
            if hits:
                hits.sort(key=lambda s: int(s.get("last") or 0), reverse=True)
                log.info("[adapter] 会话名 %r 命中多个，取最近：%s",
                         raw, hits[0].get("nickname"))
                return str(hits[0].get("username") or "")
        return ""

    async def resolve_contact_from_text(self, text: str) -> str:
        """从“撤回项目群那条”这类原话里猜目标会话；猜不到返回空。"""
        raw = str(text or "").strip()
        if not raw:
            return ""
        try:
            sessions = await self.list_sessions()
        except Exception:  # noqa: BLE001
            sessions = []
        seen_ids = {str(s.get("username") or "") for s in sessions if isinstance(s, dict)}
        for cid, name in (getattr(self, "_send_names", {}) or {}).items():
            if cid and cid not in seen_ids:
                sessions.append({"username": cid, "nickname": name, "last": 0})
                seen_ids.add(cid)
        # 先认完整群名：主人可能直接打“示例项目组”。
        for s in sessions:
            if not isinstance(s, dict):
                continue
            nick = str(s.get("nickname") or "").strip()
            if nick and nick in raw:
                return str(s.get("username") or "")
        # 再认“撤回项目群的那条”里的“项目群”；去掉“群”后做子串匹配。
        m = re.search(r"撤回\s*([^，。！？\s]{1,20}?)(?:的|那|里|群|消息|信息|吧|$)", raw)
        if not m:
            return ""
        probe = m.group(1).strip()
        if not probe or probe in ("刚才", "那条", "这条", "消息", "信息"):
            return ""
        return await self.resolve_contact(probe)

    def _remember_sent(self, contact: str, text: str) -> None:
        text = str(text or "").strip()
        if not text:
            return
        # 撤回失败提示本身也会被发到私聊；不能让它成为下一条“最近发送”，
        # 否则主人再说“撤回项目群那条”时会把这条失败提示撤掉。
        if text.startswith(("撤不了：", "没撤成：")):
            return
        now = time.time()
        bucket = self._sent_recent.setdefault(contact, [])
        bucket.append((now, text))
        # 只留最近 5 条 / 10 分钟，撤回工具够用即可
        # 2026-12-07：一条消息常被拆成 2-3 段 + 表情，只留 5 条会让
        # 「撤三条」凑不满候选。放宽到 8 条（仍受 10 分钟窗约束）。
        bucket[:] = [(t, x) for (t, x) in bucket if now - t <= 600][-8:]
        while len(self._sent_recent) > self._sent_recent_max:
            self._sent_recent.popitem(last=False)

    def last_sent_text(self, contact: str) -> str:
        bucket = self._sent_recent.get(contact) or []
        return bucket[-1][1] if bucket else ""

    def _guess_recent_session(self, exclude: str = "") -> str:
        """跨会话撤回：找鱼**最近发过言**的那个会话（自动模式）。

        2026-12-08 18:52 主人：「鱼在群聊中发了三条不恰当的信息，我在微信
        私聊或者 QQ 私聊点出撤回三条信息需要成功执行」。默认不点名群时，
        从 _sent_recent 里挑 2 分钟内有发送记录、且不是当前会话的最近一个。
        优先排除私聊（主人自己的 wxid），优先选群（@chatroom）。
        """
        now = time.time()
        cands: list[tuple[float, str]] = []
        for cid, items in (self._sent_recent or {}).items():
            if not cid or str(cid) == str(exclude or ""):
                continue
            recent = [x for x in (items or []) if now - x[0] <= 120]
            if not recent:
                continue
            latest = max(x[0] for x in recent)
            cands.append((latest, str(cid)))
        if not cands:
            return ""
        # 群优先，其次按时间新到旧
        cands.sort(key=lambda t: (0 if "@chatroom" in t[1] else 1, -t[0]))
        return cands[0][1]

    async def recall_cross_session(self, contact: str, target_hint: str = "",
                                   text: str = "", count: int = 1) -> tuple[bool, str]:
        """主人在 A 会话要求撤回 B 会话（群）里的消息。

        target_hint 非空 → resolve_contact 精确解析群名/群名片段；
        为空 → 自动找鱼最近发过言的会话。两者都不成立就明确报错，
        绝不默默撤当前会话（12-06 的教训）。
        """
        if target_hint:
            resolved = await self.resolve_contact(target_hint)
            if not resolved:
                return False, f"找不到会话「{target_hint}」"
            actual = resolved
            how = f"点名={target_hint}"
        else:
            actual = self._guess_recent_session(exclude=contact)
            if not actual:
                return False, "2 分钟内没有别的会话发过言，无法自动定位要撤的群"
            how = "自动定位最近发言会话"
        log.info("[adapter] 跨会话撤回 %s → %s（count=%d text=%r）",
                 how, actual, count, str(text)[:24])
        return await self.recall_last(actual, text=text, count=count, target="")

    async def recall_last(self, contact: str, text: str = "",
                          count: int = 1, target: str = "") -> tuple[bool, str]:
        """撤回指定会话 2 分钟内自己发的文字；text 指定则按原文定位。

        微信窗口是 2 分钟硬限制，不做 15 秒冷却/每小时 N 次那种配额；
        一次最多 3 条，按从新到旧逐条右键撤回。target 可以是群名/群名片段；
        主人在私聊里说“撤回项目群那条”时，必须靠它切到真正的群。
        """
        try:
            n = max(1, min(3, int(count or 1)))
        except (TypeError, ValueError):
            n = 1
        if target:
            resolved = await self.resolve_contact(target)
            if not resolved:
                return False, f"找不到会话「{target}」"
            contact = resolved
        # 2026-12-08 16:57 主人「把图片撤回链路跑通」：桥会把
        # 「（引用 昵称：[图片]）撤回这条信息」提取成 [图片] 再传进来，
        # 但工具/自检等其它调用方可能直接把整句原话塞给 text。
        # 这里再兜一层，保证只要原话带引用前缀就能定位到被引用内容，
        # 不会因为整句去匹配气泡而落空。
        if text:
            text = str(text or "").strip()
            m = re.search(
                r"[（(]\s*引用\s*[^：:）)]{1,32}\s*[：:]\s*(.{1,160}?)\s*[）)]",
                text)
            if m:
                text = str(m.group(1) or "").strip()
        now = time.time()
        all_bucket = list(self._sent_recent.get(contact) or [])
        bucket = [x for x in all_bucket if now - x[0] <= 120]
        if text:
            # 原话明确时不再被“发送记录”挡住：消息可能由旧进程/手动发送，
            # 记录里没有，但 UI 里还在 2 分钟窗口内，应该直接右键找。
            text = str(text or "").strip()
            target_name = await self._send_target(contact)
            if not self._require_sender_for_tool():
                return False, "发送器未就绪"
            sender = self._ensure_sender()
            if n <= 1:
                try:
                    ok, msg = await asyncio.to_thread(
                        sender.recall_message, target_name, text)
                except Exception as exc:  # noqa: BLE001
                    ok, msg = False, f"{type(exc).__name__}: {exc}"
                if ok:
                    self._sent_recent[contact] = [
                        x for x in (self._sent_recent.get(contact) or [])
                        if not (text in x[1])]
                    return ok, str(msg or "")
                # 2026-12-08：引用/原话定位失败时不要直接判死。
                # 旧行为是 return False，主人「撤回这条信息」引用了一张
                # 两分钟外的图时，连最近一条可撤的都撤不掉。落回发送记录
                # 撤最近一条，并明确记日志，不假装是「指定撤回成功」。
                if bucket:
                    log.info("[adapter] 指定撤回定位失败（%s），回退目标会话最近一条",
                             str(msg or "")[:60])
                    return await self.recall_last(contact, "", count=1, target="")
                return ok, str(msg or "")
            idx = next((i for i in range(len(bucket) - 1, -1, -1)
                        if text and text in bucket[i][1]), None)
            if idx is None:
                # 2026-12-06 21:43 主人实测「撤回不利索」：模型把主人私聊里
                # 她自己的回执（「笑死我了喵」「接住啦」）当成要撤的原文传进来，
                # 气泡根本不在目标群 → 一律「没找到刚发的」。
                # 指定原话在发送记录里找不到时，退回目标会话最近 n 条自己发的，
                # 别把回执文本拿去右键定位（那会撤到主人自己的话）。
                if bucket:
                    picks = bucket[-n:][::-1]
                    log.info("[adapter] 指定原话不在发送记录，改撤目标会话最近 %d 条",
                             len(picks))
                else:
                    try:
                        ok, msg = await asyncio.to_thread(
                            sender.recall_message, target_name, text)
                    except Exception as exc:  # noqa: BLE001
                        ok, msg = False, f"{type(exc).__name__}: {exc}"
                    return ok, str(msg or "")
            else:
                picks = bucket[max(0, idx - n + 1): idx + 1][::-1]
        else:
            if not bucket:
                # 只有显式 target 才允许跨会话回退；主人已经点名群时，
                # 不能因为群里暂时没有记录就转去撤私聊。
                if not target:
                    fallback = []
                    for other, items in self._sent_recent.items():
                        if other == contact:
                            continue
                        for ts, line in items:
                            if now - ts <= 120:
                                fallback.append((ts, other, line))
                    if fallback:
                        fallback.sort(key=lambda x: x[0])
                        _, actual, line = fallback[-1]
                        contact = actual
                        bucket = [(fallback[-1][0], line)]
                        log.info("[adapter] 撤回跨会话回退：当前会话无记录，改用 %s 的最近一条", contact)
            if not bucket and all_bucket:
                latest = max(all_bucket, key=lambda x: x[0])
                return False, (
                    "最近一条发送是 "
                    + time.strftime("%H:%M:%S", time.localtime(latest[0]))
                    + "，已经超过微信 2 分钟撤回窗口"
                )
            if not bucket:
                return False, "2 分钟内没有可撤回的发送记录"
            picks = bucket[-n:][::-1]
        target = await self._send_target(contact)
        if not self._require_sender_for_tool():
            return False, "发送器未就绪"
        sender = self._ensure_sender()
        # 2026-12-08 17:08 主人「提高速度 / 忙时怎么办」：
        # 批量撤回一次开窗、逐条右键（实测 3 条 50s → ~20s）；
        # 遇到「主人正在操作键鼠」不抢也不丢，转队列等空闲补撤。
        sender = self._ensure_sender()
        use_batch = len(picks) > 1 and hasattr(sender, "recall_messages")
        results: list[tuple[bool, str]] = []
        if use_batch:
            try:
                results = await asyncio.wait_for(
                    asyncio.to_thread(sender.recall_messages, target,
                                      [line for _t, line in picks]),
                    timeout=45.0)
            except asyncio.TimeoutError:
                results = [(False, "批量撤回超时") for _ in picks]
            except Exception as exc:  # noqa: BLE001
                results = [(False, f"{type(exc).__name__}: {exc}") for _ in picks]
        else:
            for _t, line in picks:
                try:
                    results.append(await asyncio.wait_for(
                        asyncio.to_thread(sender.recall_message, target, line),
                        timeout=30.0))
                except asyncio.TimeoutError:
                    results.append((False, "这一条超时（30s）"))
                except Exception as exc:  # noqa: BLE001
                    results.append((False, f"{type(exc).__name__}: {exc}"))
        ok_n, failed, busy = 0, 0, 0
        reasons: list[str] = []
        for (_t, line), (ok, msg) in zip(picks, results):
            if ok:
                ok_n += 1
                # 撤掉的从记录里摘掉，避免下一句再撤同一条。
                self._sent_recent[contact] = [
                    x for x in (self._sent_recent.get(contact) or [])
                    if x[1] != line or x[0] != _t]
            elif ("主人正在操作键鼠" in str(msg)
                  or "屏幕全屏中" in str(msg)):
                self._queue_recall(contact, target, line, _t)
                busy += 1
            else:
                failed += 1
                reasons.append(f"「{str(line)[:12]}」:{str(msg or '')[:40]}")
        if busy:
            self._ensure_recall_worker()
            return False, (f"排队中：你正忙，鱼记下了 {busy} 条，"
                           f"等你不忙再撤（本次已撤 {ok_n} 条）")
        if ok_n:
            tail = f"（{failed} 条没撤掉：{'；'.join(reasons[:2])}）" if failed else ""
            return True, f"已撤回 {ok_n}/{len(picks)} 条{tail}"
        return False, "；".join(reasons[:3]) or "撤回失败（可能超过 2 分钟）"

    # ── 忙时撤回队列：不抢键鼠、不丢指令 ─────────────────────────────────
    def _queue_recall(self, contact: str, target: str, text: str,
                      sent_ts: float) -> None:
        for q in self._recall_queue:
            if q["contact"] == contact and q["text"] == text:
                return
        self._recall_queue.append({
            "contact": contact, "target": target, "text": text,
            "sent_ts": sent_ts, "tries": 0,
        })
        log.info("[recall] 主人正忙，入队等空闲补撤：%s / %s",
                 contact, str(text)[:20])

    def _ensure_recall_worker(self) -> None:
        if self._recall_task is not None and not self._recall_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._recall_retry_loop())
        self._bg_tasks.add(task)  # 强引用，防止被 GC 吞掉
        task.add_done_callback(self._bg_tasks.discard)
        self._recall_task = task

    async def _recall_retry_loop(self) -> None:
        """每 1.5s 看一眼：键鼠安静了才动手；超过 2 分钟窗口就明确放弃。"""
        from .sender.uia_native import _idle_seconds
        try:
            while self._recall_queue:
                await asyncio.sleep(1.5)
                now = time.time()
                for q in list(self._recall_queue):
                    if now - q["sent_ts"] > 115:  # 留 5s 余量给微信硬窗口
                        self._recall_queue.remove(q)
                        log.warning("[recall] 排队项超过 2 分钟窗口，放弃：%s",
                                    str(q["text"])[:20])
                        await self._notify_recall_failed(q, "超过 2 分钟撤回窗口")
                if not self._recall_queue:
                    break
                # 红线：主人还在敲键盘/动鼠标就继续等，绝不抢。
                if _idle_seconds() < 1.5:
                    continue
                # 同一会话的排队项合并成一批，补撤也只开一次窗（提速）。
                head = self._recall_queue[0]
                batch = [q for q in self._recall_queue
                         if q["target"] == head["target"]][:3]
                texts = [q["text"] for q in batch]
                try:
                    res = await asyncio.wait_for(
                        asyncio.to_thread(self._ensure_sender().recall_messages,
                                          head["target"], texts),
                        timeout=45.0)
                except Exception as exc:  # noqa: BLE001
                    res = [(False, f"{type(exc).__name__}: {exc}")
                           for _ in batch]
                if len(res) < len(batch):
                    res += [(False, "批量返回结果不足")] * (len(batch) - len(res))
                all_busy = True
                for q, (ok, msg) in zip(batch, res):
                    if ok:
                        all_busy = False
                        self._recall_queue.remove(q)
                        self._sent_recent[q["contact"]] = [
                            x for x in (self._sent_recent.get(q["contact"]) or [])
                            if x[1] != q["text"]]
                        log.info("[recall] 排队项补撤成功：%s", str(q["text"])[:20])
                    elif ("主人正在操作键鼠" in str(msg)
                          or "屏幕全屏中" in str(msg)):
                        continue
                    else:
                        all_busy = False
                        q["tries"] += 1
                        if q["tries"] >= 3:
                            self._recall_queue.remove(q)
                            log.warning("[recall] 排队项重试 3 次仍失败：%s / %s",
                                        str(q["text"])[:20], str(msg)[:40])
                            await self._notify_recall_failed(q, str(msg))
                if all_busy:
                    continue
        finally:
            self._recall_task = None

    async def _notify_recall_failed(self, q: dict, why: str) -> None:
        """只在最终失败时回执一次；成功补撤不打扰主人。"""
        try:
            await asyncio.to_thread(
                self._ensure_sender().send_text, q["target"],
                f"刚才那条没撤成：{str(why)[:24]}", None)
        except Exception:  # noqa: BLE001
            pass

    async def poke(self, contact: str, text: str = "", side: str = "left") -> tuple[bool, str]:
        """拍一拍本会话里的目标。群聊要 text 定位目标刚说的话。"""
        target = await self._send_target(contact)
        if not self._require_sender_for_tool():
            return False, "发送器未就绪"
        sender = self._ensure_sender()
        return await asyncio.to_thread(sender.poke_message, target, text, side)

    _NATIVE_BOMB = "__native_wechat_bomb__"
    _EMOJI_ALIASES = {
        "流汗黄豆": "😅", "黄豆流汗": "😅", "笑哭": "😂", "破涕为笑": "😂",
        "捂脸哭": "🤦", "双手合十": "🙏", "便便": "💩",
        "滑稽": "😏", "阴险": "😏",
        # 2026-12-20 主人明确：炸弹走文本通道，不再点表情面板。
        # 原因：微信 4.2.1 起点表情面板全线失效（面板能开但点不中，
        # 输入框 Value 恒空），而老路径还卡 wait_user_idle，主人正在用
        # 键鼠就报「炸弹没发成，你正操作键鼠」——截图里那条就是这个。
        # 现在 [炸弹] 原样透传给微信，微信自己识别并转成原生炸弹表情，
        # 走 send_text（无焦点、不抢键鼠、不碰坐标）。
        # 注意：必须从别名表里移除哨兵映射，否则 _emoji_tokens 会把它
        # 转成 _NATIVE_BOMB，重新落回面板路径。
        "炸弹爆炸": "[炸弹]",
    }

    @classmethod
    def _emoji_tokens(cls, code: str, codes: list[str] | None = None) -> list[str]:
        raw = list(codes) if isinstance(codes, (list, tuple)) else (
            re.findall(r"\[[^\[\]\n]{1,8}\]|[^\s,，+、]+", str(codes)) if codes else [])
        if not raw:
            raw = re.findall(r"\[[^\[\]\n]{1,8}\]|[^\s,，+、]+", str(code or ""))
        tokens: list[str] = []
        for item in raw:
            s = str(item or "").strip()
            if not s:
                continue
            # 2026-12-15：微信内置表情码是开放的——[微笑]/[旺柴]/[让我看看]/
            # [社会社会]/[加油加油] 都靠微信自己识别，插件不该维护白名单。
            # 原来只放行 1~6 字、且裸名字（不带括号）一律拒绝，等于把「所有表情」
            # 卡成了一小撮别名。现在统一成：别名优先 → 其余 1~8 字名字原样透传。
            # 也与入站正则 \[[^\[\]\n]{1,8}\] 的上限对齐。
            if s in cls._EMOJI_ALIASES:
                tokens.append(cls._EMOJI_ALIASES[s])
                continue
            name = s[1:-1].strip() if s.startswith("[") and s.endswith("]") else s
            if name in cls._EMOJI_ALIASES:
                tokens.append(cls._EMOJI_ALIASES[name])
                continue
            # 2026-12-20：💣 也统一走文本通道。微信收到 [炸弹] 会自己转成
            # 原生炸弹表情，不再点面板、不卡键鼠。
            if name == "💣":
                tokens.append("[炸弹]")
                continue
            # Unicode emoji / 符号：😅、🌹、🙏、❤️ 等（无中文、无字母数字）。
            if len(s) <= 4 and not re.search(r"[\w\u4e00-\u9fff]", s):
                tokens.append(s)
                continue
            # 任意微信表情名，裸名字也认（模型常漏括号），统一包成 [name]。
            # 微信不认识的名字会退化成纯文本，不会报错、不会发出错东西。
            if re.fullmatch(r"[^\[\]\n\s]{1,8}", name):
                tokens.append(f"[{name}]")
                continue
            raise ValueError(f"不认识的表情码：{s}（表情名最多 8 个字）")
        if not tokens:
            raise ValueError("没解析出表情码")
        if len(tokens) > 3:
            raise ValueError("表情最多 3 个一组，别堆成串")
        return tokens

    async def send_emoji(self, contact: str, code: str = "",
                         count: int = 1,
                         codes: list[str] | None = None) -> tuple[bool, str]:
        """发微信表情：支持内置 [微笑] 码、Unicode 😅、以及混合 codes 列表。

        2026-11-29 主人要「三连」「阴阳怪气」：
        - [玫瑰] count=3 / 🌹 count=3 / 😅😅😅 都走同一条 send_text；
        - codes=["[流汗黄豆]", "[滑稽]"] 这种混搭也允许，最多 3 个；
          流汗黄豆映射 😅，滑稽映射 😏。
        炸弹是唯一例外：走 send_native_emoji 点微信表情面板，固定单发，
        绝不降级成 Unicode 💣（主人用截图验收过不是同一款）。
        """
        try:
            n = max(1, min(3, int(count or 1)))
        except (TypeError, ValueError):
            n = 1
        try:
            tokens = self._emoji_tokens(code, codes)
        except ValueError as exc:
            return False, str(exc)
        # 2026-11-29 主人二次验收：炸弹必须是表情面板里的原生炸弹，单发。
        # 只要命中炸弹就丢掉其它 codes/count，只发一颗；它和刷 MJ 一样是
        # 「单发触发彩蛋」，不是普通语气表情，也不是 Unicode 💣。
        if self._NATIVE_BOMB in tokens:
            tokens = [self._NATIVE_BOMB]
            n = 1
        if len(tokens) == 1:
            text = tokens[0] * n
        else:
            text = "".join(tokens[:3])
        target = await self._send_target(contact)
        if not self._require_sender_for_tool():
            return False, "发送器未就绪"
        # 2026-12-20：去掉表情专属的「全屏/键鼠空闲」闸门。
        # 表情现在全部走文本通道（send_text / PostMessage，无焦点、不抢键鼠），
        # 和普通文本发送行为一致。留着这两道闸门只会：
        #   1) 主人正在用键鼠时误报「表情暂缓」（截图 17:08 那条）
        #   2) 和文本路径行为不一致（文本从不检查键鼠）
        # token 仍是哨兵时（保留的面板兜底）才需要，但那条路径已不会被
        # 任何输入触发，所以这里统一去掉。
        sender = self._ensure_sender()
        if tokens == [self._NATIVE_BOMB]:
            # 原生炸弹：只能点微信表情面板插入，不能走 send_text。
            try:
                ok = await asyncio.to_thread(sender.send_native_emoji, target, "炸弹")
            except Exception as exc:  # noqa: BLE001
                return False, f"{type(exc).__name__}: {exc}"
            if ok:
                self._remember_sent(contact, "微信原生炸弹")
                self.bus.note_out(contact, "微信原生炸弹")
                # 2026-12-06 主人实测：工具返回里写「单发彩蛋」，模型把这几个词
                # 抄成回复「炸弹已单发，彩蛋触发，不配字。」——机制说明泄漏成正文。
                # 工具只报事实，不给模型可复述的机制词。
                return True, "已发出"
            return False, "原生炸弹发送失败（表情面板没点中）"
        try:
            ok = await asyncio.to_thread(sender.send_text, target, text, None)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"
        if ok:
            self._remember_sent(contact, text)
            self.bus.note_out(contact, text)
            return True, f"已发表情 {text}"
        return False, "表情发送失败"

    def _require_sender_for_tool(self) -> bool:
        try:
            return bool(self._ensure_sender())
        except Exception:  # noqa: BLE001
            return False

    async def send_by_session(self, session, message_chain, trace_id: str = "") -> None:
        """AstrBot 出站直调无焦点发送器。session.session_id = 微信会话（wxid/@chatroom）。"""
        contact = str(getattr(session, "session_id", "") or "")
        if not contact:
            log.error("[adapter] send_by_session 缺少会话 id")
            return
        tid = str(trace_id or "").strip() or obs.trace_id(message_id=id(message_chain))

        text_parts: list[str] = []
        images: list[str] = []
        files: list[str] = []
        voices: list[str] = []
        # 2026-12-04：At/Reply 不再静默丢弃。微信 PC 没有 OneBot 的 At/Reply 段，
        # UI 自动化也插不了带提醒的真 @ / 原生气泡；这里降级成文本，至少插件
        # 发出来的「@某人」「引用某句」不会凭空消失，日志也留一笔。
        at_prefix = ""
        reply_prefix = ""
        degraded: list[str] = []
        is_group = contact.endswith("@chatroom")
        for comp in (message_chain.chain or []):
            cname = type(comp).__name__
            if cname == "Plain":
                text_parts.append(str(getattr(comp, "text", "") or ""))
            elif cname == "Image":
                path = await self._resolve_image_file(comp)
                if path:
                    images.append(path)
                else:
                    self._note_media_drop("Image", comp)
            elif cname == "Video":
                # 视频按文件发（微信 PC 粘贴 mp4 会走文件气泡），跟 QQ 的 Video 段对齐。
                path = await self._resolve_image_file(comp, ".mp4")
                if path:
                    files.append(path)
                else:
                    self._note_media_drop("Video", comp)
            elif cname == "File":
                path = await self._resolve_image_file(comp, ".bin")
                if path:
                    files.append(path)
                else:
                    self._note_media_drop("File", comp, extra=str(getattr(comp, "name", "")))
            elif cname == "Record":
                # 2026-11-16 接线（用户拍板「路线一」）：语音气泡走虚拟声卡，
                # 但级别是「这一次发送期间临时借用录音端」，发完无条件还原——
                # 不常驻占默认/通信默认录音，否则会把游戏与语音软件的麦克风抢走
                # （实测游戏开麦直接哑掉）。
                if not bool(self.cfg.get("voice_enabled")):
                    log.info("[adapter] voice_enabled=false，Record 段跳过")
                    continue
                path = await self._resolve_image_file(comp, ".mp3")
                if not path:
                    self._note_media_drop("Record", comp)
                    continue
                mp3 = await asyncio.to_thread(self._to_mp3, path)
                if not mp3:
                    log.warning("[adapter] Record 音频转 mp3 失败，跳过：%s", path)
                    continue
                voices.append(mp3)
            elif cname in ("At", "AtAll"):
                if is_group:
                    qq = str(getattr(comp, "qq", "") or "")
                    name = str(getattr(comp, "name", "") or "").strip()
                    seg = ""
                    if cname == "AtAll" or qq == "all":
                        seg = "@所有人 "
                    elif name:
                        seg = f"@{name} "
                    elif qq:
                        seg = f"@{qq} "
                    if seg:
                        at_prefix += seg  # 多个 At 连写，不互相覆盖
                        degraded.append("At→文本")
                continue
            elif cname == "Reply":
                quoted = str(getattr(comp, "message_str", "") or "").strip()
                if quoted:
                    reply_prefix = f"「{quoted[:80]}」\n"
                    degraded.append("Reply→文本")
                continue
            elif cname in ("Nodes", "Node"):
                # 2026-12-14 事故：鱼把回复包成合并转发（Nodes）发出来，
                # 微信没有这个概念，旧代码走 else 分支「忽略」→ 整条回复变空，
                # 主人只看到「思考中」然后什么都没有。
                # 这里把里面的 Node 逐条展开成文本（多条之间换行），别丢内容。
                def _flatten(comp_list) -> list[str]:
                    out: list[str] = []
                    for c in (comp_list or []):
                        cn = type(c).__name__
                        if cn == "Plain":
                            out.append(str(getattr(c, "text", "") or ""))
                        elif cn == "Image":
                            out.append("[图片]")
                        elif cn == "Record":
                            out.append("[语音]")
                        elif cn in ("Node", "Nodes"):
                            out.extend(_flatten(getattr(c, "content", None)
                                                or getattr(c, "nodes", None) or []))
                    return out

                inner = (getattr(comp, "nodes", None)
                         if cname == "Nodes" else [comp])
                chunks: list[str] = []
                for nd in (inner or []):
                    parts = _flatten(getattr(nd, "content", None) or [])
                    line = "".join(parts).strip()
                    if line:
                        chunks.append(line)
                if chunks:
                    text_parts.append("\n".join(chunks))
                    degraded.append(f"{cname}→文本")
                else:
                    log.warning("[adapter] %s 展开后为空，忽略", cname)
                continue
            else:
                log.warning("[adapter] 未支持的组件 %s，忽略", cname)
                obs.failure("adapter", "UNSUPPORTED_COMPONENT", trace=tid,
                            retryable=False, session=contact, component=cname)

        body = "".join(text_parts)
        if at_prefix or reply_prefix:
            body = body.lstrip()  # @昵称 已在前缀里带了空格，这里不再叠一层
        text = (at_prefix + reply_prefix + body).strip()
        if degraded:
            log.info("[adapter] 组件降级为文本：%s（session=%s）",
                     "/".join(degraded), contact)
        obs.event("adapter", "send_begin", trace=tid,
                  session=contact, text=obs.preview(text),
                  images=len(images), files=len(files), voices=len(voices),
                  components=[type(c).__name__ for c in (message_chain.chain or [])])
        target = await self._send_target(contact)
        # 语音标记（2026-11-16）：模型想「用嘴说」时在回复里带 [[voice]]，
        # 这里剥掉标记、用火山 TTS 合成一条语音；合成失败就老实发文字。
        marker = str(self.cfg.get("voice_marker") or "")
        if marker and marker in text and bool(self.cfg.get("voice_enabled")):
            spoken = " ".join(text.replace(marker, "").split()).strip()
            mp3 = await self._tts_to_mp3(spoken) if spoken else ""
            if mp3:
                voices.append(mp3)
                text = ""
            else:
                text = spoken

        # 最后一道兜底放在语音标记兑现之后：[[voice]] 已经被 TTS 消费掉，
        # 这里只剩桥没来得及处理的 STICKER/PIC 等控制暗号，绝不能原样进微信。
        text, marker_stripped = _strip_control_markers(text)
        if marker_stripped:
            log.warning("[adapter] 出站文本残留暗号，已丢弃标记：%r",
                        "".join(text_parts)[:100])
        # 2026-12-02：纯文字也不在全屏时抢一次前台。postmsg 的 WM_CHAR 不抢键盘，
        # 但 Qt 点会话行会自抬前台；直接暂存，退出全屏后自动续发，不弹 QQ。
        if text and not (images or files or voices) and self._defer_enabled():
            state = self._screen_state()
            if state.get("busy"):
                record = await self._queue_chat_message(
                    contact=contact, target=target, text=text,
                    images=[], files=[], voices=[],
                    reason=str(state.get("reason") or "全屏/游戏前台"),
                    trace_id=tid,
                )
                log.info("[adapter] 全屏中，纯文字已暂存 %s → %s（%s）",
                         record.get("id"), target, state.get("reason"))
                return
        # 2026-12-02：媒体/语音是全屏时抢前台的那一类。整条消息（含文字）
        # 落盘暂存，退出全屏后按原顺序续发；不再等 10 分钟丢视频。
        if (images or files or voices) and self._defer_enabled():
            state = self._screen_state()
            if state.get("busy"):
                record = await self._queue_chat_message(
                    contact=contact, target=target, text=text,
                    images=images, files=files, voices=voices,
                    reason=str(state.get("reason") or "全屏/游戏前台"),
                    trace_id=tid,
                )
                log.info("[adapter] 全屏中，消息已暂存 %s → %s（%s）",
                         record.get("id"), target, state.get("reason"))
                return
        try:
            sender = await asyncio.to_thread(self._ensure_sender)
            self.bus.sender_ready = True
        except Exception as e:  # noqa: BLE001
            self.bus.update(sender_ready=False, last_error=f"发送器未就绪：{e}")
            log.error("[adapter] 发送器未就绪，本条丢弃：%s", e)
            _record_send_failure(
                "init", target, "WC_SENDER_INIT_FAIL", _exc_text(e),
                trace=tid, stage="sender", retryable=False,
                error_type=type(e).__name__,
            )
            obs.failure("sender", "SENDER_INIT_FAIL", e, trace=tid,
                        retryable=False, session=contact, target=target)
            return

        if text and not voices:
            # 有语音就只发语音：同一句话既打字又说一遍，群里会像复读机。
            err_text = ""
            err_type = ""
            try:
                ok = await asyncio.to_thread(sender.send_text, target, text, None)
            except Exception as e:  # noqa: BLE001
                ok = False
                err_text = _exc_text(e)
                err_type = type(e).__name__
                self.bus.update(last_error=f"发送异常：{e}")
                log.exception("[adapter] 文本发送异常")
            log.info("[adapter] 文本 → %s：%s", target, "ok" if ok else "FAIL")
            obs.event("sender", "text_result", trace=tid, target=target,
                      ok=bool(ok), text=obs.preview(text))
            if ok:
                obs.inc("sendTextOk")
                self.bus.note_out(contact, text)
                self._remember_sent(contact, text)
                _clear_send_failure("text", target)
            else:
                obs.inc("sendTextFail")
                state = self._screen_state()
                if state.get("busy") and self._defer_enabled():
                    # 这条仍带着图片/文件/语音时，必须整条入队：只暂存文字会把
                    # 媒体留在调用栈外丢掉（事故里的视频就是这么没的）。
                    try:
                        record = await self._queue_chat_message(
                            contact=contact, target=target, text=text,
                            images=images, files=files, voices=voices,
                            reason=str(state.get("reason") or "全屏/游戏前台"),
                            trace_id=tid,
                        )
                    except (MediaCopyError, OSError):
                        # 已上报告警；避免上游把可能已发出的段落整条重发。
                        return
                    log.info("[adapter] 全屏中文本发送失败，整条已暂存 %s → %s",
                             record.get("id"), target)
                    return
                fail_detail = err_text or "send_text 返回 False；看日志里的 [POSTMSG✗]/[SINGLE] 行"
                _record_send_failure(
                    "text", target, "WC_TEXT_SEND_FAIL", fail_detail,
                    trace=tid, stage="sender", retryable=True,
                    error_type=err_type,
                )
                obs.failure("sender", "TEXT_SEND_FAIL", fail_detail, trace=tid,
                            retryable=True, session=contact, target=target,
                            error_type=err_type, text=obs.preview(text))
        # 2026-12-02：媒体/语音只在真正开始发之前做一次即时检查；全屏就把
        # 剩余媒体整体落盘，不再在这里 sleep 600 秒后丢掉。
        from .sender.postmsg_sender import ScreenBusy

        async def _screen_gate(label: str) -> bool:
            state = self._screen_state()
            if state.get("busy"):
                log.info("[adapter] 全屏中，%s 转入暂存（%s）", label, state.get("reason"))
                return False
            return True

        async def _queue_media_tail(label: str, images_tail: list[str],
                                    files_tail: list[str], voices_tail: list[str]) -> None:
            if not (images_tail or files_tail or voices_tail):
                return
            if not self._defer_enabled():
                log.warning("[adapter] fullscreen_defer_enabled=false，%s 剩余媒体未暂存", label)
                return
            state = self._screen_state()
            try:
                record = await self._queue_chat_message(
                    contact=contact, target=target, text="",
                    images=images_tail, files=files_tail, voices=voices_tail,
                    reason=str(state.get("reason") or "全屏/游戏前台"),
                    trace_id=tid,
                )
            except (MediaCopyError, OSError):
                # 已上报告警；避免上游把可能已发出的段落整条重发。
                return
            log.info("[adapter] 全屏中，%s剩余媒体已暂存 %s → %s",
                     label, record.get("id"), target)

        for idx, path in enumerate(images):
            if not await _screen_gate("图片"):
                await _queue_media_tail("图片", images[idx:], files, voices)
                return
            err_text = ""
            err_type = ""
            try:
                ok = await asyncio.to_thread(sender.send_image, target, path)
            except ScreenBusy:
                await _queue_media_tail("图片", images[idx:], files, voices)
                return
            except Exception as e:  # noqa: BLE001
                ok = False
                err_text = _exc_text(e)
                err_type = type(e).__name__
                self.bus.update(last_error=f"图片发送异常：{e}")
                log.exception("[adapter] 图片发送异常")
            log.info("[adapter] 图片 → %s：%s（%s）", target, "ok" if ok else "FAIL", path)
            obs.event("sender", "image_result", trace=tid, target=target,
                      ok=bool(ok), file=Path(path).name)
            if ok:
                obs.inc("sendMediaOk")
                self.bus.note_out(contact, "[图片]")
                _clear_send_failure("image", target)
            else:
                # 发送期间可能进入全屏或开始操作键鼠，其他失败不进入全屏队列。
                state = self._screen_state()
                # 2026-12-08 17:25：原来只认「全屏/游戏」，但发送器在
                # 「主人在用键鼠」时也会放弃（已改抛 ScreenBusy）。
                # 那种情况同样该暂存续发，不该丢。
                kb_busy = _keyboard_busy()
                if (state.get("busy") or kb_busy) and self._defer_enabled():
                    await _queue_media_tail("图片", images[idx:], files, voices)
                    return
                obs.inc("sendMediaFail")
                fail_detail = err_text or f"图片未落地：{Path(path).name}"
                _record_send_failure(
                    "image", target, "WC_IMAGE_SEND_FAIL", fail_detail,
                    trace=tid, stage="sender", retryable=True,
                    error_type=err_type, extra={"file": Path(path).name},
                )
                obs.failure("sender", "IMAGE_SEND_FAIL", fail_detail, trace=tid,
                            retryable=True, session=contact, target=target,
                            error_type=err_type, file=Path(path).name)
        for idx, path in enumerate(files):
            if not await _screen_gate("文件"):
                await _queue_media_tail("文件", [], files[idx:], voices)
                return
            err_text = ""
            err_type = ""
            try:
                ok = await asyncio.to_thread(sender.send_file, target, path)
            except ScreenBusy:
                await _queue_media_tail("文件", [], files[idx:], voices)
                return
            except Exception as e:  # noqa: BLE001
                ok = False
                err_text = _exc_text(e)
                err_type = type(e).__name__
                self.bus.update(last_error=f"文件发送异常：{e}")
                log.exception("[adapter] 文件发送异常")
            log.info("[adapter] 文件 → %s：%s（%s）", target, "ok" if ok else "FAIL", path)
            obs.event("sender", "file_result", trace=tid, target=target,
                      ok=bool(ok), file=Path(path).name)
            if ok:
                obs.inc("sendMediaOk")
                self.bus.note_out(contact, f"[文件] {Path(path).name}")
                _clear_send_failure("file", target)
            else:
                # 文件与图片使用相同的忙碌检查，暂存未发送的剩余媒体。
                state = self._screen_state()
                if (state.get("busy") or _keyboard_busy()) and self._defer_enabled():
                    await _queue_media_tail("文件", [], files[idx:], voices)
                    return
                obs.inc("sendMediaFail")
                fail_detail = err_text or f"文件未落地：{Path(path).name}"
                _record_send_failure(
                    "file", target, "WC_FILE_SEND_FAIL", fail_detail,
                    trace=tid, stage="sender", retryable=True,
                    error_type=err_type, extra={"file": Path(path).name},
                )
                obs.failure("sender", "FILE_SEND_FAIL", fail_detail, trace=tid,
                            retryable=True, session=contact, target=target,
                            error_type=err_type, file=Path(path).name)

        for idx, mp3 in enumerate(voices):
            # 2026-11-17 主人红线（原话：微信鱼不管做什么，都不能干扰我打游戏，
            # 抢键盘抢麦什么的都不行）：全屏期间语音暂存等待，绝不抢前台、
            # 不注键、不动录音端（守门助手见上，图片/文件同款）。
            if not await _screen_gate("语音"):
                await _queue_media_tail("语音", [], [], voices[idx:])
                return
            channel, borrow = self._voice_runtime()
            voice_state = "voice"
            fallback_text = ""
            err_text = ""
            err_type = ""
            try:
                ok = await asyncio.to_thread(
                    sender.send_voice, target, mp3, channel, borrow,
                    str(self.cfg.get("voice_device_key") or "VB-Audio"),
                )
            except ScreenBusy:
                await _queue_media_tail("语音", [], [], voices[idx:])
                return
            except Exception as e:  # noqa: BLE001
                ok = False
                err_text = _exc_text(e)
                err_type = type(e).__name__
                self.bus.update(last_error=f"语音发送异常：{e}")
                log.exception("[adapter] 语音发送异常")
            if ok == "voice_too_long":
                # 超 60s：微信不让发，退回当普通文件发，别把内容丢掉
                voice_state = "file"
                log.warning("[adapter] 语音超过 60s，改按文件发送：%s", mp3)
                try:
                    ok = await asyncio.to_thread(sender.send_file, target, mp3)
                except Exception as e:  # noqa: BLE001
                    ok = False
                    err_text = _exc_text(e)
                    err_type = type(e).__name__
                    log.exception("[adapter] 语音超长转文件失败")
            if ok is False and str(self.cfg.get("voice_stt_url") or "").strip():
                # 2026-12-05 主人拍板「彻底改」：语音发送失败**不再用 STT 转写补发**，
                # 而是把这个失败**如实抛给调用方**，由上层（主动消息插件）发模型原文。
                #
                # 根因（15:49 实锤）：STT 把 TTS 语音转写回文字时质量极差，发出
                # 「咦米饭贵宾太安静了，我耳朵都直棱累了。」这种错字乱码——模型原文是
                # 正常的 20 字，是转写把它毁了；而 send_by_session 不抛异常、返回 None，
                # 上层以为语音送达，结果只收到一条乱码。
                #
                # 现在：不做任何猜测性补发，标记失败并在最后抛出 VoiceSendFailed，
                # 让上层用手里现成的原文补发正确文字。
                voice_state = "none"
                log.info(
                    "[adapter] 语音发送失败，按彻底改方案不做STT转写，交由上层补发原文：%s",
                    Path(mp3).name,
                )
            log.info("[adapter] 语音[%s] → %s：%s（%s）", voice_state, target,
                     "ok" if ok else "FAIL", Path(mp3).name)
            obs.event("sender", "voice_result", trace=tid, target=target,
                      ok=bool(ok), state=voice_state, file=Path(mp3).name)
            # 关键：降级文字发送成功也会让 ok=True；不能再统一记成 [语音]，
            # 否则看板会留下一条实际没发出去的幽灵语音。
            if ok:
                obs.inc("sendMediaOk")
                if voice_state == "voice":
                    self.bus.note_out(contact, "[语音]")
                elif voice_state == "file":
                    self.bus.note_out(contact, f"[文件] {Path(mp3).name}")
                elif voice_state == "text" and fallback_text:
                    self.bus.note_out(contact, fallback_text)
                _clear_send_failure("voice", target)
            else:
                obs.inc("sendMediaFail")
                fail_detail = err_text or f"语音/降级文字均未落地：{Path(mp3).name}"
                _record_send_failure(
                    "voice", target, "WC_VOICE_SEND_FAIL", fail_detail,
                    trace=tid, stage="sender", retryable=True,
                    error_type=err_type, extra={"file": Path(mp3).name},
                )
                obs.failure("sender", "VOICE_SEND_FAIL", fail_detail, trace=tid,
                            retryable=True, session=contact, target=target,
                            error_type=err_type, file=Path(mp3).name)
                # 2026-12-05 彻底改：把语音失败如实抛给上层，让主动消息插件
                # 用自己手里的原文补发（不再由 STT 猜）。
                raise RuntimeError(f"WC_VOICE_SEND_FAIL: {fail_detail}")

    def _voice_tts_fields(self) -> dict:
        """插件语音凭据；插件三项全空时回落到 AstrBot 的 volc-tts provider。

        2026-11-29 修「鱼不再发语音」：schema 写着凭据与 cmd_config 同源，
        但 _tts_to_mp3 只读插件自己的 voice_tts_*，三项全空就必然合成失败。
        回落只补空项，插件显式填了值仍以插件为准。
        """
        appid = str(self.cfg.get("voice_tts_appid") or "").strip()
        token = str(self.cfg.get("voice_tts_token") or "").strip()
        speaker = str(self.cfg.get("voice_tts_voice") or "").strip()
        resource = str(self.cfg.get("voice_tts_resource") or "").strip()
        if appid and token and speaker:
            return {"appid": appid, "token": token, "speaker": speaker,
                    "resource": resource or "seed-icl-2.0", "speech_rate": 0}
        try:
            cmd = Path(__file__).resolve().parents[3] / "cmd_config.json"
            data = json.loads(cmd.read_text(encoding="utf-8"))
            for src in data.get("provider_sources") or []:
                if str(src.get("id") or "") != "volc-tts":
                    continue
                if src.get("enable", True) is False:
                    break
                appid = appid or str(src.get("appid") or "").strip()
                token = token or str(src.get("token") or "").strip()
                speaker = speaker or str(src.get("voice") or "").strip()
                resource = resource or str(src.get("resource") or "").strip()
                try:
                    rate = int(src.get("speech_rate") or 0)
                except (TypeError, ValueError):
                    rate = 0
                log.info("[adapter] 语音 TTS 凭据空缺，回落到 cmd_config volc-tts")
                break
        except (OSError, ValueError, TypeError) as exc:
            log.warning("[adapter] 读取 cmd_config volc-tts 失败：%s", exc)
        try:
            rate = locals().get("rate", 0) or 0
        except Exception:  # noqa: BLE001
            rate = 0
        return {"appid": appid, "token": token, "speaker": speaker,
                "resource": resource or "seed-icl-2.0", "speech_rate": rate}

    async def _tts_to_mp3(self, text: str) -> str:
        """文本 → mp3（火山 seed-icl 单向流）。未配置或失败返回空串。"""
        from .voice_tts import VolcanoTTS

        f = self._voice_tts_fields()
        tts = VolcanoTTS(
            appid=f["appid"], token=f["token"], speaker=f["speaker"],
            resource=f["resource"],
            speech_rate=f.get("speech_rate", 0),
        )
        if not tts.ready:
            # 2026-12-08：火山凭据为空（主人没配），但鱼要能主动开口说话。
            # 环境里 edge_tts 可用，自动回退到免费 Edge TTS。
            from .voice_tts import EdgeTTS
            edge = EdgeTTS(
                voice=str(self.cfg.get("voice_tts_edge_voice") or "zh-CN-XiaoxiaoNeural"),
                rate=str(self.cfg.get("voice_tts_edge_rate") or "+0%"),
            )
            if not edge.ready:
                log.warning("[adapter] 火山未配置且 edge_tts 不可用，[[voice]] 标记失效")
                return ""
            log.info("[adapter] 火山 TTS 未配置，回退 Edge TTS（voice=%s）", edge.voice)
            return await edge.synth(text, tempfile.gettempdir())
        return await tts.synth(text, tempfile.gettempdir())

    def _voice_runtime(self):
        """惰性建语音播放通道（第一次发语音才建，不拖慢插件启动）。

        VoicePlaybackChannel 走 VB-CABLE，必须借默认录音端；
        SoundpadChannel 走 APO 注入真实麦克风，borrow 恒为 None。
        """
        if getattr(self, "_voice_chan", None) is None:
            ff = str(self.cfg.get("voice_ffmpeg_dir") or "")
            backend = str(self.cfg.get("voice_backend") or "soundpad").strip().lower()
            if backend == "soundpad":
                from .sender.soundpad_backend import SoundpadChannel

                self._voice_chan = SoundpadChannel(
                    exe=str(self.cfg.get("soundpad_exe") or ""),
                    appid=str(self.cfg.get("soundpad_appid") or "629520"),
                    voice_file=str(self.cfg.get("soundpad_voice_file") or ""),
                    title=str(self.cfg.get("soundpad_title") or "wechat_voice"),
                    ffmpeg_dir=ff,
                )
                self._voice_borrow = None
                log.info("[adapter] 语音运行时：Soundpad 后端（APO 注入，不借录音端）")
            else:
                from .sender.voice_playback import VoicePlaybackChannel
                from .voice_device import RecordingBorrow

                self._voice_chan = VoicePlaybackChannel(ffmpeg_dir=ff)
                self._voice_borrow = RecordingBorrow(
                    device_name=str(self.cfg.get("voice_record_device") or "CABLE Output"))
                log.info("[adapter] 语音运行时：VB-CABLE 后端 播放设备关键字=%r 录音端=%r",
                         self.cfg.get("voice_device_key") or "VB-Audio",
                         self.cfg.get("voice_record_device") or "CABLE Output")
        return self._voice_chan, self._voice_borrow

    def _mp3_to_wav(self, mp3: str) -> str:
        """mp3 → 16k 单声道 wav（本地 STT 的输入口径），失败返回空串。"""
        import shutil as _sh
        import subprocess as _sp

        ff = str(self.cfg.get("voice_ffmpeg_dir") or "")
        ffmpeg = Path(ff) / "ffmpeg.exe"
        if not ffmpeg.is_file():
            ffmpeg = _sh.which("ffmpeg") or ""
        if not ffmpeg:
            return ""
        out = Path(tempfile.gettempdir()) / f"voice_fb_{abs(hash(mp3)) % 10**10}.wav"
        cmd = [str(ffmpeg), "-y", "-v", "error", "-i", mp3,
               "-ar", "16000", "-ac", "1", str(out)]
        try:
            r = _sp.run(cmd, capture_output=True, timeout=60,
                        creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        except Exception:  # noqa: BLE001
            return ""
        return str(out) if r.returncode == 0 and out.is_file() and out.stat().st_size > 0 else ""

    async def _voice_stt_fallback(self, mp3: str) -> str:
        """语音发送失败 → 本地 SenseVoice（OpenAI 兼容 multipart）转写补发文字。

        转写失败/端点没起/结果为空都返回空串——降级不成就维持「宁可不说」。
        """
        url = str(self.cfg.get("voice_stt_url") or "").strip()
        if not url:
            return ""
        try:
            wav = await asyncio.to_thread(self._mp3_to_wav, mp3)
            if not wav:
                return ""
            import aiohttp

            async with aiohttp.ClientSession() as http:
                form = aiohttp.FormData()
                form.add_field("file", Path(wav).read_bytes(),
                               filename="audio.wav", content_type="audio/wav")
                async with http.post(url, data=form,
                                     timeout=aiohttp.ClientTimeout(total=90)) as r:
                    if r.status != 200:
                        log.warning("[adapter] 降级转写 HTTP %s", r.status)
                        return ""
                    data = await r.json(content_type=None)
            return str((data or {}).get("text") or "").strip()
        except Exception as e:  # noqa: BLE001
            log.warning("[adapter] 语音降级转写失败：%s", e)
            return ""

    def _to_mp3(self, path: str) -> str:
        """任意音频 → mp3。已是 mp3 就原样用；否则 ffmpeg 转（顺带截到 60s）。"""
        import shutil
        import subprocess

        p = Path(path)
        if not p.is_file():
            return ""
        if p.suffix.lower() == ".mp3":
            return str(p)
        ff_dir = str(self.cfg.get("voice_ffmpeg_dir") or "")
        ffmpeg = str(Path(ff_dir) / "ffmpeg.exe")
        if not Path(ffmpeg).is_file():
            ffmpeg = shutil.which("ffmpeg") or ""
        if not ffmpeg:
            log.error("[adapter] 找不到 ffmpeg，无法把 %s 转成 mp3", p.suffix)
            return ""
        out = Path(tempfile.gettempdir()) / f"wx_voice_{abs(hash(path)) % 10**10}.mp3"
        cmd = [ffmpeg, "-y", "-v", "error", "-i", str(p), "-t", "60",
               "-ac", "2", "-ar", "44100", "-b:a", "64k", str(out)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:  # noqa: BLE001
            log.error("[adapter] 语音转码异常：%s", e)
            return ""
        if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
            return str(out)
        log.error("[adapter] 语音转码失败 rc=%s err=%s", r.returncode,
                  (r.stderr or "").strip()[-300:])
        return ""

    async def _resolve_image_file(self, comp, suffix: str = ".jpg") -> str | None:
        """Image/Video/File 组件 → 本地文件路径（本地直用；base64/URL 落临时文件）。"""
        try:
            file = str(getattr(comp, "file", "") or "")
            if not file:
                file = str(getattr(comp, "path", "") or "")
            # 组件里的路径可能是 file:///D:/x.png 形式；Path.exists() 对这种
            # 字符串恒为 False，会导致图片被静默丢弃（2026-11-14 表情包事故）。
            if file.startswith("file://"):
                from urllib.parse import unquote

                file = unquote(file[7:])
                if file.startswith("/") and len(file) > 2 and file[2] == ":":
                    file = file[1:]  # 去掉 Windows 盘符前的多余斜杠
            if file and Path(file).exists():
                return file
            if file.startswith("base64://"):
                import base64 as _b64

                raw = _b64.b64decode(file[9:])
                p = Path(tempfile.gettempdir()) / f"vchatgo_{abs(hash(file)) % 10**10}.png"
                p.write_bytes(raw)
                return str(p)
            url = getattr(comp, "url", "") or file
            if str(url).startswith(("http://", "https://")):
                import aiohttp

                p = (
                    Path(tempfile.gettempdir())
                    / f"vchatgo_{abs(hash(url)) % 10**10}{suffix}"
                )
                async with aiohttp.ClientSession() as http:
                    async with http.get(str(url), timeout=aiohttp.ClientTimeout(total=30)) as r:
                        if r.status == 200:
                            p.write_bytes(await r.read())
                            return str(p)
        except Exception:  # noqa: BLE001
            log.exception("[adapter] 媒体组件解析失败")
        return None

    def _note_media_drop(self, kind: str, comp, extra: str = "") -> None:
        """2026-11-27 审计 WF-14：媒体组件解析不到文件时，除日志外也写进看板状态。

        原来只打一行 warning，发送端丢图的真正原因（file/url 字段长什么样）
        在 /api/wechat 的健康块里看不到，只能翻日志。现在两者都有。
        """
        detail = (
            f"{kind} 组件取不到本地文件：file={getattr(comp, 'file', '')!r} "
            f"url={getattr(comp, 'url', '')!r}"
        )
        if extra:
            detail += f" name={extra!r}"
        log.warning("[adapter] %s", detail)
        try:
            self.bus.update(last_error=detail[:200])
        except Exception:  # noqa: BLE001
            pass

class VchatGOMessageEvent(AstrMessageEvent):
    """微信事件：把 AstrBot 的「发送」接回本适配器的无焦点发送器。

    AstrMessageEvent.send() 基类实现只做三件事：记 trace、埋点、置
    _has_send_oper=True——它**不投递**。真正发送靠各平台的事件子类自己重写
    send()。之前这里直接用了基类，于是 agent 生成的每条回复都写进了空气：
    outCount 恒为 0、adapter 一行发送日志都没有，只有 platform_guard 直调
    send_by_session 才偶尔走到发送端（2026-11-14 查实）。

    2026-11-14 修：继承基类并重写 send()，保留基类记账行为后再投递给
    VchatGOAdapter.send_by_session。
    """

    async def send(self, message) -> None:
        await super().send(message)
        if message is None or not getattr(message, "chain", None):
            return
        try:
            from astrbot.core.platform.message_session import MessageSession
            from astrbot.core.platform.message_type import MessageType
        except Exception as e:  # noqa: BLE001
            log.error("[adapter] 事件发送缺少消息会话组件：%s", e)
            return
        group_id = str(self.get_group_id() or "").strip()
        if group_id and group_id != "0":
            session = MessageSession(
                self.get_platform_id(), MessageType.GROUP_MESSAGE, group_id
            )
        else:
            session = MessageSession(
                self.get_platform_id(),
                MessageType.FRIEND_MESSAGE,
                str(self.session_id or self.get_sender_id()),
            )
        # 注意 self.platform 只是 PlatformMetadata，拿不到平台实例；
        # 适配器在 _on_message 里把自己挂到 _wechat_adapter 上。
        adapter = getattr(self, "_wechat_adapter", None)
        if adapter is None:
            log.error("[adapter] 事件没有关联适配器，无法发送：%s", session.session_id)
            return
        try:
            await adapter.send_by_session(
                session, message,
                trace_id=str(getattr(self, "dsh_trace_id", "") or ""),
            )
        except Exception as e:  # noqa: BLE001
            trace_id = str(getattr(self, "dsh_trace_id", "") or "")
            _record_send_failure(
                "event", str(session.session_id or ""), "WC_EVENT_SEND_FAILED",
                _exc_text(e), trace=trace_id, stage="adapter",
                retryable=False, error_type=type(e).__name__,
            )
            obs.failure("adapter", "EVENT_SEND_FAILED", e,
                        trace=trace_id,
                        retryable=False, session=str(session.session_id or ""))
            log.exception(
                "[adapter] 事件发送失败（%s）：%s", session.session_id, e
            )
