# -*- coding: utf-8 -*-
"""astrbot_plugin_vchatgo — 微信平台适配器插件。

import 即完成适配器注册（adapter.py 顶部的 @register_platform_adapter）。
本类承载插件生命周期、配置播种、设置页 Web API 与插件日志环形缓冲；
收发全部走 VchatGOAdapter（插件页见 pages/settings）。
"""
from __future__ import annotations

from collections import deque
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.star import Context, Star
from astrbot.api.event import AstrMessageEvent, filter

try:
    from astrbot.api.star import register
except ImportError:  # 老版本兼容（同 dsh_bridge 口径）
    from astrbot.api.register import register

from .vchatgo import adapter  # noqa: F401,E402  触发注册
from .vchatgo import obs
from .vchatgo.adapter import VchatGOAdapter  # noqa: F401,E402  re-export
from .vchatgo.config import effective_config, seed_patch
from .vchatgo.status import PLUGIN_VERSION
from .vchatgo.webapi import VchatGOWebAPI

_LOG_TAGS = ("[wcdb]", "[adapter]", "[weflow]", "[vchatgo]", "[status]", "[wechat]")

_GATE_HELP = (
    "微信暂存队列：\n"
    "直接说「发吧」「现在发」「第 3 条别发了」都行，不用记命令。\n"
    "/wxgate list  查看待发及待核对任务\n"
    "/wxgate resolve <完整ID> sent|retry|discard  核实已发、未发重试或放弃余下内容\n"
    "/wxgate send <序号|all>  立刻发\n"
    "/wxgate drop <序号|all>  取消\n"
    "/wxgate notify-test  测试掉线通知（发一条样本，看能不能收到）\n"
    "普通暂存空闲后自动发。待核对项不会自动重发，先查看微信记录。"
)


def _gate_command_text(event: AstrMessageEvent) -> str:
    text = str(getattr(event, "message_str", "") or "").strip()
    text = re.sub(r"^[/!]?(?:wxgate|wx门|微信门)(?:\s+|$)", "", text, flags=re.I)
    return text.strip()


@register(
    "astrbot_plugin_vchatgo",
    "IMFKGO",
    "VchatGO 微信平台适配器：WCDB 直读 / WeFlow SSE 回退 + 无焦点发送（含平台侧设置页）",
    PLUGIN_VERSION,
)
class VchatGOPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        # 保留 AstrBotConfig（带 save_config / revision 防覆盖），不要退化成普通 dict
        self.config = config if isinstance(config, dict) else {}
        self.log_ring: deque[str] = deque(maxlen=500)
        self._log_sink = None
        self._seed_config()
        self._install_log_sink()

    # ── 配置播种：首次把平台条目里的值搬进插件配置 ──────────────────────────
    def _seed_config(self) -> None:
        try:
            if not isinstance(self.config, dict) or self.config.get("_seeded"):
                return
            plat = self._platform_cfg()
            if not plat:
                return
            patch = seed_patch(plat)
            self.config.update(patch)
            save = getattr(self.config, "save_config", None)
            if save:
                save()
            logger.info("[vchatgo] 首次播种配置（来源：cmd_config 平台条目）：%s",
                        sorted(k for k in patch if k != "_seeded"))
        except Exception as exc:  # noqa: BLE001 播种失败不阻断加载
            logger.warning("[vchatgo] 配置播种失败：%s", exc)

    # ── 插件日志 → 设置页「日志」分区 ────────────────────────────────────────
    def _install_log_sink(self) -> None:
        try:
            from loguru import logger as _lg

            self._log_sink = _lg.add(
                self._log_sink_fn, level="INFO",
                filter=lambda r: any(tag in r["message"] for tag in _LOG_TAGS),
            )
        except Exception:  # noqa: BLE001
            pass
        # 2026-11-17：astrbot.api.logger 是 std logging（astrbot.plugin.<名字>）的
        # 包装，loguru sink 收不到插件日志——设置页「日志」分区一直是空的。
        # 补一个 std handler 挂到本插件的 logger 上，tag 过滤同 _LOG_TAGS。
        try:
            import logging as _logging

            class _RingHandler(_logging.Handler):
                def emit(self, record: _logging.LogRecord) -> None:
                    # 2026-11-17 教训：emit 里抛异常会把整个插件加载炸掉（
                    # 首版 formatTime 传参写反，LogRecord 被当 self，播种日志一打
                    # 就 AttributeError）。emit 永远不抛。
                    try:
                        msg = record.getMessage()
                        if any(tag in msg for tag in _LOG_TAGS):
                            stamp = time.strftime(
                                "%m-%d %H:%M:%S", time.localtime(record.created))
                            self._outer._log_sink_fn(f"{stamp} {msg}")
                    except Exception:  # noqa: BLE001
                        pass

            handler = _RingHandler()
            handler._outer = self  # type: ignore[attr-defined]
            _logging.getLogger("astrbot.plugin.astrbot_plugin_vchatgo").addHandler(handler)
        except Exception:  # noqa: BLE001 日志通道失败不阻断加载
            pass

    def _log_sink_fn(self, message) -> None:
        try:
            self.log_ring.append(str(message).rstrip())
        except Exception:  # noqa: BLE001
            pass

    async def initialize(self) -> None:
        eff = effective_config()
        logger.info(
            "[vchatgo] 插件已加载 v%s；源=%s poll=%ss sessions=%d bot=%s backfill=%smin",
            PLUGIN_VERSION, eff.get("source_mode"), eff.get("poll_sec"),
            len(eff.get("sessions") or []), eff.get("bot_wxid") or "(空)",
            eff.get("backfill_minutes"))
        try:
            obs.event("lifecycle", "plugin_loaded",
                      version=PLUGIN_VERSION,
                      source=str(eff.get("source_mode") or ""),
                      poll_sec=eff.get("poll_sec"),
                      sessions=len(eff.get("sessions") or []))
            obs.set_gauge("sourceMode", str(eff.get("source_mode") or ""))
            obs.flush_metrics(force=True)
        except Exception:  # noqa: BLE001
            logger.warning("[vchatgo] 观测层启动事件写入失败", exc_info=True)

        self.web_api = VchatGOWebAPI(self)
        self.web_api.register()
        # 2026-12-02：付给适配器一个 QQ 发送函数，用于全屏暂存的确认提示。
        try:
            adapter.set_qq_notifier(self._send_qq_message)
        except Exception:  # noqa: BLE001
            logger.warning("[vchatgo] QQ 通知器注入失败", exc_info=True)

        missing = [k for k in ("bot_wxid", "sessions") if not (self.config.get(k) or eff.get(k))]
        if missing:
            logger.warning("[vchatgo] 配置缺 %s——适配器实例起来后收发会受限", missing)

    def _wechat_adapter_for(self, event: AstrMessageEvent):
        adapter = getattr(event, "_wechat_adapter", None)
        if adapter is None:
            try:
                adapter = self.context.get_platform_inst(event.get_platform_id())
            except Exception:  # noqa: BLE001
                adapter = None
        if type(adapter).__name__ != "VchatGOAdapter":
            return None
        return adapter

    def _wechat_contact(self, event: AstrMessageEvent) -> str:
        for obj in (getattr(event, "message_obj", None), event):
            sid = str(getattr(obj, "session_id", "") or "").strip()
            if sid:
                return sid
        return ""

    @filter.llm_tool(name="wechat_recall")
    async def llm_wechat_recall(self, event: AstrMessageEvent, text: str = "",
                                count: int = 1, target: str = ""):
        """把鱼刚在微信发出去的文字撤回。只认用户明确指令，不靠鱼每轮自省。

        **只支持微信**：QQ（aiocqhttp / NapCat）会话调用本工具会直接返回
        「当前不是微信会话，撤回不可用」。桥没有记录 QQ 出站 message_id，
        delete_msg 无从下手。此时如实告诉主人「QQ 这边撤不动」，
        不要反复调本工具、不要假装已撤、也不要自己重发一句「我收回」当作撤回。

        什么时候用：
        - 主人说「撤回」「说错了」「刚才那句不算」「别留这句」「发错人了/发重了」；
        - 只撤鱼自己发的文字，用户的消息不撤。
        - 不要每轮自己扫描「有没有说错」；发送前本地守卫已经拦了空话/重复/暗号残留。

        怎么用：
        - 刚发完就撤最稳；微信只给 2 分钟窗口，超过就撤不了，直接告诉主人。
        - **主人在私聊里点名另一个群/会话时，必须传 target**，例如「撤回机械群那条」
          就传 target="机械群"；不要只撤当前私聊。target 可以是群名或群名片段。
        - 留空 target 才是撤当前会话。
        - 默认撤目标会话最近一条；count 可以 1~3，连着发了几条就一次撤 3 条。
        - 指定更早的一条就把原话放进 text，会从那条开始往前撤。
        - 撤完不要自动补「已撤回」这种客服话，主人问再说。
        - 这是 UI 操作，全屏中会返回「暂缓」，不要连续重试。
        - **没撤够/失败时别自己硬试**：如实说还差几条，然后按主人意思
          调 dsh_connector_send_prompt 让后台补救（不用预先配置）；
          主人若发了 /dsh 指令，那是固定通道，别重复派活。

        Args:
            text(string): 可选，要撤回的原话。留空则用目标会话最近一条发送记录。
            count(number): 撤几条，1~3，默认 1。
            target(string): 可选，目标群/会话名或片段；主人在私聊里说别的群时必须传。
        """
        adapter = self._wechat_adapter_for(event)
        if adapter is None:
            yield "当前不是微信会话，撤回不可用。"
            return
        contact = self._wechat_contact(event)
        if not contact:
            yield "拿不到当前微信会话，撤回中止。"
            return
        raw_target = str(target or "").strip()
        if raw_target:
            resolved = await adapter.resolve_contact(raw_target)
            if not resolved:
                yield f"找不到会话「{raw_target}」，撤回中止。"
                return
            contact = resolved
        else:
            guessed = await adapter.resolve_contact_from_text(
                str(getattr(event, "message_str", "") or ""))
            if guessed:
                contact = guessed
        ok, msg = await adapter.recall_last(contact, text, count)
        # 2026-12-07 双通道：只要 requested>actual 或失败，就把"还差几条"说清，
        # 并明确告诉模型可以调 dsh 后台补救（无需预先配置）。
        try:
            want = max(1, min(3, int(count or 1)))
        except (TypeError, ValueError):
            want = 1
        got = 0
        m = re.search(r"已撤回\s*(\d+)\s*条", str(msg or ""))
        if m:
            got = int(m.group(1))
        if ok and got and got < want:
            yield (f"只撤了 {got}/{want} 条，还差 {want - got} 条：{msg}。"
                   f"别重复硬试；按主人意思调 dsh_connector_send_prompt 让后台补救，"
                   f"或让主人发 /dsh 指令。")
            return
        if not ok:
            yield (f"没撤成：{msg}。别自己连续重试；如实告诉主人，"
                   f"需要补救就调 dsh_connector_send_prompt（无需预先配置），"
                   f"或让主人发 /dsh。")
            return
        yield "撤回成功。" + str(msg or "")

    @filter.llm_tool(name="wechat_pat")
    async def llm_wechat_pat(self, event: AstrMessageEvent, text: str = ""):
        """在微信里拍一拍对方。这是打招呼、撒娇、提醒、表示「我在」的小动作，不是催命。

        什么时候用：
        - 对方说「拍一拍我」「拍拍我」「拍我一下」「戳我一下」时，直接调用；
        - 对方刚来、刚发消息，鱼想表示看到了、想凑过去；
        - 想撒娇、想提醒对方看消息、被对方拍了回拍一下；
        - 不要用来发脾气、催回复、刷存在感，也不要连拍。

        怎么用：
        - 私聊可以直接拍对方，不用 text；
        - 群聊必须把对方刚说的一句话放进 text，工具靠这句话定位他的头像；
          不给 text 只会拍最后一条消息的发送者，容易拍错人；
        - text 只放一句短原文，不要放昵称或解释；
        - 一次最多拍一下，对方没回应就等，不要接着拍。
        - 这是 UI 操作，会和全屏游戏/演示错开；全屏中会返回「暂缓」，
          不要连续重试。

        Args:
            text(string): 可选；群聊里目标刚发的一句话，用来定位他的消息。
        """
        adapter = self._wechat_adapter_for(event)
        if adapter is None:
            yield "当前不是微信会话，拍一拍不可用。"
            return
        contact = self._wechat_contact(event)
        if not contact:
            yield "拿不到当前微信会话，拍一拍中止。"
            return
        # 如果 text 是刚发出去的自己的话，就拍右头像；否则默认拍对方左头像。
        side = "right" if text and adapter.last_sent_text(contact) == text.strip() else "left"
        ok, msg = await adapter.poke(contact, text, side)
        yield ("拍到了。" if ok else "没拍成：") + msg

    @filter.llm_tool(name="wechat_emoji")
    async def llm_wechat_emoji(self, event: AstrMessageEvent, code: str = "[微笑]",
                               count: int = 1, codes: list = None):
        """发微信表情，当语气用，不是表情包图片。

        什么时候用：
        - 想表达开心、委屈、得意、无语、困，但不想多打字；
        - 对方先发了表情，回一个同气质的；
        - 阴阳怪气/嘲讽别人时可以用组合，比如「流汗黄豆 + 滑稽」；
        - 不要拿它当主回复，不要连发表情代替说话。

        微信炸弹是特例（2026-11-29 主人）：`code` 写 `[炸弹]` 或 `💣`，
        **一次只发一个、正文留空**，发的是微信表情面板里的原生炸弹
        （黑弹体+橙色爆炸星，带掉落爆炸动效），不是 Unicode 文本炸弹；
        它跟抖音/B站刷 MJ 一样是「单发触发彩蛋」，不是普通语气表情。
        只在对方整条就是一个梗/抽象话/炸裂发言、没有正事可回时用；
        不配字、不连发、不当句尾表情。`count` 对炸弹无效，固定 1 颗。

        怎么用：
        - code 写微信内置表情码 `[微笑]`/`[玫瑰]`/`[强]`/`[捂脸]`，
          **任意微信表情名都能用**：[旺柴]/[让我看看]/[社会社会]/[加油加油]/
          [奸笑]/[菜狗]/[打脸]…… 面板里有的都行，不用记名单，也不用等我加；
          漏写括号写「旺柴」也认。名字最多 8 个字。
        - 也可以直接写 Unicode 😅/🌹/🙏/💩；
        - count 1~3：count=3 就是三连（三个玫瑰、三个点赞）；
        - 混搭用 codes 列表，例如 codes=["[流汗黄豆]", "[滑稽]"]，最多 3 个；
        - [流汗黄豆] 映射成 😅，[滑稽] 映射成 😏，都是 Unicode 直发；
        - 炸弹 [炸弹]/炸弹/💣 例外：走微信原生表情面板，不接受 Unicode 替代；
        - 表情发出后 UIA 名字会变成图形，不能再用 wechat_recall 按原文撤回；
          发错了就让它留着，或补一句人话，不要硬撤。
        - 这是 UI 操作，全屏中会返回「暂缓」，不要连续重试。

        Args:
            code(string): 单个微信表情码或 Unicode emoji；炸弹写 [炸弹] 或 💣。
            count(number): 同一个表情发几个，1~3，默认 1；炸弹固定 1。
            codes(array): 混搭表情列表，最多 3 个；填了它就以它为准。
        """
        adapter = self._wechat_adapter_for(event)
        if adapter is None:
            yield "当前不是微信会话，发表情不可用。"
            return
        contact = self._wechat_contact(event)
        if not contact:
            yield "拿不到当前微信会话，发表情中止。"
            return
        ok, msg = await adapter.send_emoji(contact, code, count, codes)
        # 2026-12-06 主人实测：炸弹单发后模型补「炸弹已单发，彩蛋触发，不配字。」
        # 把机制词当正文说出来。打个标记，让桥的 on_decorating_result 拦掉这类
        # 纯汇报正文（真正有内容的回复照常放行）。
        if ok and ("炸弹" in str(code or "") or "💣" in str(code or "")):
            try:
                event.set_extra("dsh_bomb_sent", True)
            except Exception:  # noqa: BLE001
                pass
        yield ("表情发出去了。" if ok else "没发成：") + msg

    # ── 全屏暂存：QQ 确认/取消（2026-12-02）─────────────────────────────────
    async def _send_qq_message(self, platform_id: str, session_id: str, text: str,
                               images: list | None = None) -> bool:
        """给主人 QQ 发确认提示；有暂存媒体时把图片一并附上，不显示文件名。"""
        if not session_id:
            return False
        try:
            from astrbot.api.message_components import Image, Plain
            from astrbot.core.message.message_event_result import MessageChain
            from astrbot.core.platform.message_session import MessageSession
            from astrbot.core.platform.message_type import MessageType
        except Exception as exc:  # noqa: BLE001
            logger.warning("[vchatgo] QQ 消息组件导入失败：%s", exc)
            return False
        try:
            inst = self.context.get_platform_inst(platform_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[vchatgo] 找不到 QQ 平台 %s：%s", platform_id, exc)
            inst = None
        if inst is None:
            logger.warning("[vchatgo] QQ 平台 %s 不在线，暂存提示未发", platform_id)
            return False
        try:
            session = MessageSession(platform_id, MessageType.FRIEND_MESSAGE, session_id)
            chain = [Plain(text=text)]
            for p in (images or [])[:4]:
                try:
                    if os.path.isfile(p):
                        chain.append(Image.fromFileSystem(p))
                except Exception as exc:  # noqa: BLE001 单张图失败不影响清单
                    logger.warning("[vchatgo] 暂存图片附上失败 %s：%s", p, exc)
            await inst.send_by_session(session, MessageChain(chain=chain))
            logger.info("[vchatgo] 已通过 %s 给 %s 发暂存提示（含 %d 张媒体）",
                        platform_id, session_id, len(chain) - 1)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[vchatgo] QQ 暂存提示发送失败：%s", exc)
            return False

    def _gate_owner_ok(self, event: AstrMessageEvent) -> tuple[bool, str]:
        """确认命令只允许主人 QQ 用；别人拿到 ID 也不能替主人发。"""
        ad = adapter._CURRENT_ADAPTER
        if ad is None:
            return False, "微信适配器还没起来。"
        owner = str(ad._owner_qq() or "").strip()
        sender = str(event.get_sender_id() or "").strip()
        if not owner:
            return False, "没有配置 fullscreen_owner_qq（或 platform_guard.ownerQQ），拒绝确认。"
        if sender != owner:
            return False, "只允许主人确认。"
        return True, ""

    # 2026-12-09：主人不想打 /wxgate send <ID>。私聊直接说「现在发」即可。
    # 2026-12-13：正则只是快速通道（不吃 LLM、零延迟），根本解法是下面的
    # llm_tool「wechat_outbox」——主人怎么说都由模型判断意图，别名不再穷举。
    @filter.regex(
        r"^(现在发|现在就发|立刻发|马上发|立即发|全部发|都发了吧|"
        r"发吧|发呗|发|都发|全发|发出去吧?|发了吧|"
        r"把暂存(的)?(都)?发了?|把暂存的?发出去)$"
    )
    async def wxgate_natural_send(self, event: AstrMessageEvent):
        """主人私聊说「现在发」= /wxgate send all；队列空时不打扰。"""
        try:
            from astrbot.core.platform.message_type import MessageType
            if event.get_message_type() != MessageType.FRIEND_MESSAGE:
                return
        except Exception:  # noqa: BLE001
            return
        ok_owner, _why = self._gate_owner_ok(event)
        if not ok_owner:
            return
        ad = adapter._CURRENT_ADAPTER
        if ad is None or not list(getattr(ad, "_outbox_items", []) or []):
            # 平时没有暂存队列时，「现在发」就是普通聊天，别抢话
            return
        event.stop_event()
        _ok, msg = await ad.deferred_confirm("all")
        yield event.plain_result(msg)

    @filter.command("wxgate", alias={"wx门", "微信门"})
    async def wxgate(self, event: AstrMessageEvent):
        """微信全屏暂存列表、QQ 确认发送、取消。"""
        # 暂存列表包含微信会话名，只能在主人私聊里回，别在群里泄露。
        try:
            from astrbot.core.platform.message_type import MessageType
            if event.get_message_type() != MessageType.FRIEND_MESSAGE:
                yield event.plain_result("微信暂存确认只走私聊，别在群里发。")
                return
        except Exception:
            yield event.plain_result("无法确认私聊来源，暂存操作已取消。")
            return
        text = _gate_command_text(event)
        if not text or text.casefold() in ("help", "帮助", "?", "？"):
            yield event.plain_result(_GATE_HELP)
            return
        ok_owner, why = self._gate_owner_ok(event)
        if not ok_owner:
            yield event.plain_result(why)
            return
        ad = adapter._CURRENT_ADAPTER
        if ad is None:
            yield event.plain_result("微信适配器没在跑，暂存队列不可用。")
            return
        parts = text.split(None, 1)
        action = parts[0].casefold()
        spec = parts[1].strip() if len(parts) > 1 else ""
        if action == "resolve":
            try:
                platform = str(event.get_platform_id() or "")
            except Exception:
                platform = ""
            if not platform or platform != ad._qq_platform_id():
                yield event.plain_result("请在配置的 QQ 机器人私聊中核对。")
                return
            fields = spec.split()
            if len(fields) != 2:
                yield event.plain_result("用法：/wxgate resolve <完整ID> sent|retry|discard")
                return
            _, reply = await ad.deferred_resolve(fields[0], fields[1].casefold())
            yield event.plain_result(reply)
            return
        if action in ("list", "列表", "pending", "待发", "status", "状态"):
            yield event.plain_result(await ad.deferred_list())
            return
        if action in ("send", "发", "confirm", "确认"):
            ok, msg = await ad.deferred_confirm(spec or "all")
            yield event.plain_result(msg)
            return
        if action in ("drop", "取消", "cancel", "delete", "删除"):
            ok, msg = await ad.deferred_drop(spec or "all")
            yield event.plain_result(msg)
            return
        # 2026-12-16：掉线通知自检。主人要「自己跑一遍模拟验证」但不占键鼠，
        # 这里给一条命令，走**真实的** _notify_offline（QQ 优先 → Toast 降级），
        # 但不真的藏窗口，只是发一条样本通知让你确认能收到。
        if action in ("notify-test", "通知测试", "notifytest", "测试通知"):
            lines = ["【微信鱼通知自检】"]
            try:
                await ad._notify_offline(
                    "这是一条自检样本：如果你看到它，说明掉线通知链路是通的。"
                    "（真实掉线时会自动发这条，并附掉线原因）")
                lines.append("已按「掉线」样式发出，请检查 QQ / 系统通知。")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"掉线样式发送异常：{type(exc).__name__}: {exc}")
            try:
                await ad._system_toast("微信鱼通知自检", "系统通知通道测试，看到即正常")
                lines.append("系统通知（Toast）也已发一条。")
            except Exception as exc:  # noqa: BLE001
                lines.append(f"Toast 发送异常：{type(exc).__name__}: {exc}")
            healer = getattr(ad, "_tree_healer", None)
            if healer is not None:
                snap = healer.snapshot()
                lines.append(
                    f"树自愈：{'在跑' if snap.get('alive') else '已停'}，"
                    f"间隔 {snap.get('interval')}s，累计自愈 {snap.get('healCount')} 次")
            yield event.plain_result("\n".join(lines))
            return
        # 只回一个 ID 也当成确认，少打字。
        if text.startswith("wxg-"):
            ok, msg = await ad.deferred_confirm(text)
            yield event.plain_result(msg)
            return
        yield event.plain_result(_GATE_HELP)

    @filter.llm_tool(name="wechat_outbox")
    async def llm_wechat_outbox(self, event: AstrMessageEvent,
                                action: str = "send", target: str = "all"):
        """操作微信全屏暂存队列（主人在 QQ 私聊发的待发消息清单）。

        什么时候用：主人看到「【微信暂存】… 条待发」的提示后，用自然语言要求
        立刻发送、取消、或查看这些消息。例如「发吧」「把那几条发了」「现在就发」、
        「第 3 条别发了」「取消图片那条」「看看还压着几条」。主人明确表达了
        对暂存消息的处置意图才调，别平时自作主张扫队列。

        Args:
            action(string): send=立即发送；drop=取消丢弃；list=只查看清单。
            target(string): all=全部；也可填清单里的序号（如 "3" 或 "第3条"），
                            或内容片段（如 "图片"、"梗"）来选中单条。
        """
        ok_owner, why = self._gate_owner_ok(event)
        if not ok_owner:
            yield why
            return
        ad = adapter._CURRENT_ADAPTER
        if ad is None:
            yield "微信适配器没在跑，暂存队列不可用。"
            return
        act = str(action or "send").strip().casefold()
        spec = str(target or "all").strip()
        if act in ("list", "查看", "状态", "看看", "status"):
            yield await ad.deferred_list()
            return
        # 内容片段 → 序号：让「取消图片那条」也能落地
        if spec and spec.casefold() not in ("all", "全部", "*") and not re.fullmatch(
                r"(?:第)?\s*\d+\s*(?:条|个)?", spec):
            active = ad._active_outbox()
            hits = [i for i in active if spec in str(i.get("text") or "")
                    or any(spec in str(Path(str(p)).name) for p in
                           (i.get("images") or []) + (i.get("files") or []))]
            if hits:
                spec = str(hits[0].get("id") or "")
            elif len(active) == 1:
                spec = str(active[0].get("id") or "")
        if act in ("drop", "cancel", "取消", "删", "删除", "别发", "不发"):
            ok, msg = await ad.deferred_drop(spec or "all")
        else:
            ok, msg = await ad.deferred_confirm(spec or "all")
        yield msg

    def _platform_cfg(self) -> dict:
        try:
            for p in self.context.get_config().get("platform", []) or []:
                if isinstance(p, dict) and p.get("type") == "weixin_vchatgo":
                    return p
        except Exception:  # noqa: BLE001
            pass
        return {}

    async def terminate(self) -> None:
        if self._log_sink is not None:
            try:
                from loguru import logger as _lg

                _lg.remove(self._log_sink)
            except Exception:  # noqa: BLE001
                pass
            self._log_sink = None
        try:
            obs.event("lifecycle", "plugin_unload")
            obs.flush_metrics(force=True)
        except Exception:  # noqa: BLE001
            pass
        logger.info("[vchatgo] 插件卸载；适配器实例由平台管理器统一注销")
